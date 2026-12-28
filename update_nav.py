"""手动更新净值数据库，也供服务端定时任务直接调用。"""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
import time
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import HTTPError

from collectors import (
    BocomShareBrowser,
    ChinaWealthVerificationRequired,
    JiaoYinCollector,
    PuYinCollector,
    SchroderCollector,
    ZhongYinCollector,
)
from storage import MAX_HOLDING_DAYS, FinanceStore, normalize_puyin_risk

if os.name == "nt":
    import msvcrt
else:
    import fcntl


HISTORY_FAILURE_COOLDOWN_HOURS = 30
JIAOYIN_SYNC_DELAY = float(os.getenv("FINANCE_JIAOYIN_DELAY", "0.35"))
JIAOYIN_SHARE_ERROR_LIMIT = 5
ZHONGYIN_SYNC_DELAY = float(os.getenv("FINANCE_ZHONGYIN_DELAY", "0.8"))
PUYIN_SYNC_DELAY = float(os.getenv("FINANCE_PUYIN_DELAY", "0.3"))
JIAOYIN_HISTORY_DELAY = float(os.getenv("FINANCE_JIAOYIN_HISTORY_DELAY", "1.5"))
ZHONGYIN_HISTORY_DELAY = float(os.getenv("FINANCE_ZHONGYIN_HISTORY_DELAY", "1.0"))
MIN_HISTORY_RECORDS = 30
HISTORY_BACKFILL_BATCH = int(os.getenv("FINANCE_HISTORY_BACKFILL_BATCH", "50"))
SCHRODER_CATALOG = "schroder-products.json"
SCHRODER_SEED_CATALOG = "schroder-products.seed.json"
SCHRODER_KNOWN_SHARES = ("182681017A", "182681061A", "182681082B")
BOCOM_CATALOG = "bocom-products.json"


def read_schroder_catalog(data_dir: Path) -> dict[str, dict]:
    products = {}
    for name in (SCHRODER_SEED_CATALOG, SCHRODER_CATALOG):
        try:
            with (data_dir / name).open("r", encoding="utf-8") as handle:
                for product in json.load(handle):
                    code = product["productCode"]
                    registered = products.get(code, {}).get("registrationCode")
                    if registered and not product.get("registrationCode"):
                        product["registrationCode"] = registered
                    products[code] = product
        except FileNotFoundError:
            pass
    return products


def read_products(data_dir: Path, *, include_long_holding: bool = False) -> list[dict]:
    catalog = data_dir / "products.json"
    with catalog.open("r", encoding="utf-8") as handle:
        products = json.load(handle)
    try:
        with (data_dir / "discovered-products.json").open("r", encoding="utf-8") as handle:
            products.extend(json.load(handle))
    except FileNotFoundError:
        pass
    products.extend(read_schroder_catalog(data_dir).values())
    try:
        with (data_dir / BOCOM_CATALOG).open(encoding="utf-8") as handle:
            bocom_products = {(item["issuer"], item["fundCode"]): item for item in json.load(handle)}
    except FileNotFoundError:
        bocom_products = {}
    # The discovery file is intentionally append-only from the UI's point of view,
    # but issuer/code pairs remain unique if a later lookup refreshes a record.
    unique = {}
    for product in products:
        code = str(product.get("productCode") or product.get("fundCode") or "").strip()
        if code:
            bocom = bocom_products.get((product.get("issuer"), str(product.get("fundCode") or code)), {})
            for field in ("bocomTags", "bocomShareRegisterCode"):
                if field in bocom:
                    product[field] = bocom[field]
            product["holdingDays"] = int(product.get("holdingDays") or product.get("holding_days") or 0)
            if product.get("issuer") == "浦银理财":
                product["riskLevel"] = normalize_puyin_risk(product.get("riskLevel") or product.get("risk_level"))
            unique[f'{product.get("issuer", "")}:{code}'] = product
    return [product for product in unique.values() if include_long_holding or product["holdingDays"] <= MAX_HOLDING_DAYS]


def cache_key(product: dict) -> str:
    return f'{product.get("issuer", "")}:{product.get("fundCode") or product.get("productCode")}'


def is_forbidden(exc: Exception) -> bool:
    return isinstance(exc, HTTPError) and exc.code == 403


def fetch_history(product: dict, collector: JiaoYinCollector | ZhongYinCollector | PuYinCollector) -> list[dict]:
    """按机构调用官网净值接口获取历史。"""
    issuer = product.get("issuer")
    fund_code = product.get("fundCode") or product.get("productCode")
    if issuer == "交银理财":
        return collector.official_history(product)
    if issuer == "中银理财":
        return ZhongYinCollector._history(fund_code)
    if issuer == "浦银理财":
        return collector._history(product)
    return product.get("navHistory", [])


def update_jiaoyin_shares(
    store: FinanceStore, collector: JiaoYinCollector, products: list[dict], delay: float,
) -> dict[str, int]:
    targets = [product for product in products if collector.share_register_code(product)]
    if not targets:
        return {}
    updated = {}
    consecutive_errors = 0
    with closing(BocomShareBrowser()) as browser:
        try:
            browser.open()
        except Exception as exc:
            print(f"[nav-update] 交行分享页浏览器启动失败，交银改用官网：{exc}", flush=True)
            return updated
        for index, product in enumerate(targets):
            if index and delay > 0:
                time.sleep(delay)
            code = product.get("productCode") or product["fundCode"]
            fund_code = product.get("fundCode") or code
            key = cache_key(product)
            try:
                history = collector.share_history(product, browser)
                if not history:
                    raise ValueError("分享页没有净值记录")
            except Exception as exc:
                print(f"[nav-update] 交银 {fund_code} 分享页查询失败，改用官网：{exc}", flush=True)
                # Missing data for an individual product doesn't indicate an outage.
                consecutive_errors = 0 if isinstance(exc, ValueError) else consecutive_errors + 1
                if consecutive_errors >= JIAOYIN_SHARE_ERROR_LIMIT:
                    print("[nav-update] 交行分享页连续请求失败，本轮剩余交银产品改用官网", flush=True)
                    break
                continue
            consecutive_errors = 0
            store.save_nav_history(code, history, "交通银行公开产品页")
            store.cache_history(key, collector.issuer, fund_code, history, full=True)
            updated[key] = len(history)
    return updated


def update_latest(store: FinanceStore, products: list[dict]) -> bool:
    """更新全部已接入机构的净值，保留原有历史并按批次补拉。"""
    failed = False
    by_key = {cache_key(item): item for item in products}
    collectors = [
        (JiaoYinCollector(), JIAOYIN_SYNC_DELAY, JIAOYIN_HISTORY_DELAY),
        (ZhongYinCollector(), ZHONGYIN_SYNC_DELAY, ZHONGYIN_HISTORY_DELAY),
        (PuYinCollector(), PUYIN_SYNC_DELAY, max(PUYIN_SYNC_DELAY, 0.8)),
    ]
    for collector, delay, history_delay in collectors:
        try:
            issuer_products = [item for item in products if item.get("issuer") == collector.issuer]
            if not issuer_products:
                continue
            shared = {}
            if isinstance(collector, JiaoYinCollector):
                shared = update_jiaoyin_shares(store, collector, issuer_products, delay)
                latest = collector.collect_latest(request_delay=delay) if len(shared) < len(issuer_products) else []
            elif isinstance(collector, PuYinCollector):
                latest = collector.collect_latest(request_delay=delay, products=issuer_products)
            else:
                latest = collector.collect_latest(request_delay=delay)
            records = []
            for nav in latest:
                product = by_key.get(f"{collector.issuer}:{nav.get('fundCode')}")
                if product and cache_key(product) not in shared:
                    code = product.get("productCode") or product.get("fundCode", "")
                    records.append((cache_key(product), collector.issuer, code, product.get("fundCode") or code, nav))
            written = store.cache_latest_batch(records) + len(shared)
            history_written = sum(shared.values())
            history_failed = False
            cooldown = store.issuer_cooldown(collector.issuer, HISTORY_FAILURE_COOLDOWN_HOURS)
            if not cooldown:
                counts = store.history_counts(issuer_products)
                targets = [
                    item for item in issuer_products
                    if cache_key(item) not in shared
                    and counts.get(cache_key(item), 0) < MIN_HISTORY_RECORDS
                    and not store.full_failure(cache_key(item), HISTORY_FAILURE_COOLDOWN_HOURS)
                ][:HISTORY_BACKFILL_BATCH]
                for index, product in enumerate(targets):
                    if index:
                        time.sleep(history_delay)
                    key = cache_key(product)
                    code = product.get("productCode") or product.get("fundCode", "")
                    fund_code = product.get("fundCode") or code
                    try:
                        history = fetch_history(product, collector)
                        if history:
                            store.save_nav_history(code, history, product.get("source", "官网净值"))
                            store.cache_history(key, collector.issuer, fund_code, history, full=True)
                            if len(history) >= MIN_HISTORY_RECORDS:
                                store.mark_full_success(key, collector.issuer, fund_code)
                            history_written += len(history)
                    except Exception as exc:
                        failed = True
                        history_failed = True
                        store.mark_full_failure(key, collector.issuer, fund_code, str(exc))
                        print(f"[history-sync] {product.get('id')} failed: {exc}", flush=True)
                        if is_forbidden(exc):
                            store.mark_issuer_cooldown(collector.issuer, "历史接口返回 HTTP 403，暂停该机构历史请求")
                            break
            message = f"最新净值写入 {written} 条，历史补拉写入 {history_written} 条"
            if isinstance(collector, JiaoYinCollector):
                message += f"，交行分享页更新 {len(shared)} 个产品"
            status = "partial" if history_failed else "success"
            store.record_run(f"{collector.issuer}每日净值", status, message, written)
            print(f"[nav-update] {collector.issuer} {message}", flush=True)
        except Exception as exc:
            failed = True
            store.record_run(f"{collector.issuer}每日净值", "failed", f"本次更新失败，保留已落库数据：{exc}", 0)
            print(f"[nav-update] {collector.issuer} failed: {exc}", flush=True)
        finally:
            if isinstance(collector, PuYinCollector):
                collector.close()
    return not failed


def save_schroder_catalog(store: FinanceStore, products: list[dict]) -> int:
    codes = {item["productCode"] for item in products}
    with closing(store.connect()) as db:
        collisions = codes.intersection(
            row[0] for row in db.execute("SELECT product_code FROM products WHERE issuer <> ?", (SchroderCollector.issuer,))
        )
    if collisions:
        raise ValueError(f"施罗德产品代码与其他机构重复：{', '.join(sorted(collisions))}")
    store.import_products(products, SchroderCollector.issuer)
    records = [
        (cache_key(item), SchroderCollector.issuer, item["productCode"], item["fundCode"],
         max(item["navHistory"], key=lambda nav: nav["date"]))
        for item in products if item["navHistory"]
    ]
    written = store.cache_latest_batch(records)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=store.db_path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(products, handle, ensure_ascii=False, indent=2)
            handle.close()
            temporary.replace(store.db_path.parent / SCHRODER_CATALOG)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)
    return written


def update_schroder(store: FinanceStore, *, interactive: bool = False) -> bool:
    with closing(SchroderCollector(interactive=interactive)) as collector:
        try:
            products = read_schroder_catalog(store.db_path.parent)
            verification_required = False
            if interactive or not products:
                try:
                    for item in collector.collect():
                        code = item["productCode"]
                        products[code] = {**item, **products.get(code, {})}
                except ChinaWealthVerificationRequired as exc:
                    verification_required = True
                    print(f"[nav-update] 施罗德目录更新未完成：{exc}", flush=True)
                except Exception as exc:
                    print(f"[nav-update] 施罗德目录更新未完成：{exc}", flush=True)
            known_registrations = {item.get("registrationCode") for item in products.values() if item.get("shareCode")}
            products = {
                code: item for code, item in products.items()
                if item.get("shareCode") or item.get("registrationCode") not in known_registrations
            }
            codes = set(SCHRODER_KNOWN_SHARES) | {item["shareCode"] for item in products.values() if item.get("shareCode")}
            updated = 0
            fallback_count = 0
            failures = []
            history_written = 0
            for code in sorted(codes):
                item = products.get(code, {})
                source = "交通银行公开产品页"
                try:
                    disclosed = collector.share_data(code)
                    if not disclosed.get("navHistory"):
                        raise ValueError("交行分享页没有净值记录")
                except Exception as share_error:
                    if verification_required or not item.get("registrationCode"):
                        failures.append(code)
                        print(f"[nav-update] 施罗德份额 {code} 更新失败：{share_error}", flush=True)
                        continue
                    try:
                        disclosed = {
                            "navHistory": collector.history(item),
                            "navSourceUrl": f"{collector.detail_url}?prodRegCode={item['registrationCode']}",
                        }
                        source = "中国理财网"
                    except Exception as fallback_error:
                        if isinstance(fallback_error, ChinaWealthVerificationRequired):
                            verification_required = True
                        failures.append(code)
                        print(f"[nav-update] 施罗德份额 {code} 更新失败：交行 {share_error}，理财网 {fallback_error}", flush=True)
                        continue
                try:
                    holding = disclosed.get("holdingDays")
                    if holding is None:
                        holding = item.get("holdingDays")
                    if holding is None or holding > MAX_HOLDING_DAYS:
                        continue
                    merged = {**item, **{key: value for key, value in disclosed.items() if value not in (None, "")}}
                    merged.update(id=item.get("id", f"schroder-{code}"), issuer=collector.issuer,
                                  productCode=code, fundCode=code, shareCode=code, holdingDays=holding,
                                  shortName=merged["name"], source=source)
                    merged.setdefault("sourceUrl", merged["navSourceUrl"])
                    history = {nav["date"]: nav for nav in item.get("navHistory", [])}
                    for nav in disclosed["navHistory"]:
                        day = nav["date"]
                        history[day] = {**history.get(day, {}), **nav}
                    merged["navHistory"] = list(history.values())
                    products[code] = merged
                    updated += 1
                    fallback_count += source == "中国理财网"
                    history_written += len(disclosed["navHistory"])
                except Exception as exc:
                    failures.append(code)
                    print(f"[nav-update] 施罗德份额 {code} 更新失败：{exc}", flush=True)
            if not products:
                raise RuntimeError("没有可导入的施罗德产品")
            save_schroder_catalog(store, list(products.values()))
            message = f"产品 {len(products)} 个，本次更新 {updated} 个（中国理财网补拉 {fallback_count} 个），净值 {history_written} 条"
            if failures:
                message += f"，未取得 {len(failures)} 个份额"
            status = "success" if not failures else "partial" if updated else "failed"
            store.record_run(collector.issuer, status, message, history_written)
            print(f"[nav-update] {collector.issuer} {message}", flush=True)
            return status == "success"
        except Exception as exc:
            store.record_run(collector.issuer, "failed", str(exc))
            print(f"[nav-update] {collector.issuer} failed: {exc}", flush=True)
            return False


def refresh_all_latest(db_path: Path, *, prune_only: bool = False, schroder_only: bool = False, interactive: bool = False) -> int:
    """运行一次更新。返回 0 表示成功，1 表示更新有失败，2 表示已有任务。"""
    db_path = db_path.resolve()
    lock_path = db_path.with_name(db_path.name + "-nav-update.lock")
    # 保留锁文件，用操作系统文件锁协调 CLI 与定时进程。退出时自动释放。
    with lock_path.open("a+b") as lock:
        try:
            if os.name == "nt":
                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno not in (errno.EACCES, errno.EAGAIN):
                raise
            print("[nav-update] 已有净值更新正在运行，请稍后重试。", flush=True)
            return 2

        store = FinanceStore(db_path)
        if schroder_only and not prune_only:
            return 0 if update_schroder(store, interactive=interactive) else 1
        catalog = read_products(db_path.parent, include_long_holding=True)
        deleted = store.prune_long_holding_products(catalog)
        print(f"[nav-update] 已清理最短持有期超过 {MAX_HOLDING_DAYS} 天的产品：{deleted} 个", flush=True)
        if prune_only:
            return 0
        products = [item for item in catalog if item["holdingDays"] <= MAX_HOLDING_DAYS]
        with closing(store.connect()) as db:
            needs_seed = db.execute("SELECT 1 FROM products LIMIT 1").fetchone() is None
        if needs_seed:
            store.import_products(products, "本地产品目录")
        print(f"[nav-update] 开始全量更新 {db_path}", flush=True)
        success = update_latest(store, products)
        success = update_schroder(store, interactive=interactive) and success
        print("[nav-update] 更新完成" if success else "[nav-update] 部分更新失败，请查看以上日志", flush=True)
        return 0 if success else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="手动全量更新净值数据库")
    parser.add_argument(
        "--data-dir", type=Path, default=Path(__file__).resolve().parent / "data",
        help="包含 products.json 和 finance.db 的目录（默认使用项目的 data 目录）",
    )
    parser.add_argument("--prune-only", action="store_true", help="只清理最短持有期超过 30 天的产品和净值")
    parser.add_argument("--issuer", choices=["all", "schroder"], default="all", help="更新全部机构，或只更新施罗德交银理财")
    parser.add_argument("--interactive", action="store_true", help="打开浏览器，由操作员完成施罗德披露页面的安全验证")
    args = parser.parse_args()
    if args.interactive and (args.issuer != "schroder" or args.prune_only):
        parser.error("--interactive 仅适用于 --issuer schroder")
    try:
        return refresh_all_latest(args.data_dir / "finance.db", prune_only=args.prune_only,
                                  schroder_only=args.issuer == "schroder", interactive=args.interactive)
    except (OSError, ValueError) as exc:
        print(f"[nav-update] 更新失败：{exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
