"""手动更新净值数据库，也供服务端定时任务直接调用。"""

from __future__ import annotations

import argparse
import errno
import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator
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


JIAOYIN_SYNC_DELAY = float(os.getenv("FINANCE_JIAOYIN_DELAY", "0.35"))
JIAOYIN_SHARE_ERROR_LIMIT = 5
ZHONGYIN_SYNC_DELAY = float(os.getenv("FINANCE_ZHONGYIN_DELAY", "0.8"))
PUYIN_SYNC_DELAY = float(os.getenv("FINANCE_PUYIN_DELAY", "0.3"))
JIAOYIN_HISTORY_DELAY = float(os.getenv("FINANCE_JIAOYIN_HISTORY_DELAY", "1.5"))
ZHONGYIN_HISTORY_DELAY = float(os.getenv("FINANCE_ZHONGYIN_HISTORY_DELAY", "1.0"))
SCHRODER_CATALOG = "schroder-products.json"
SCHRODER_SEED_CATALOG = "schroder-products.seed.json"
SCHRODER_KNOWN_SHARES = ("182681017A", "182681061A", "182681082B")
BOCOM_CATALOG = "bocom-products.json"
BOCOM_TAG_CACHE = "bocom-tags.json"


def read_bocom_catalog(path: Path) -> dict[tuple[str, str], dict]:
    try:
        with path.open(encoding="utf-8") as handle:
            return {(item["issuer"], str(item["fundCode"])): item for item in json.load(handle)}
    except FileNotFoundError:
        return {}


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
    bocom_products = read_bocom_catalog(data_dir / BOCOM_CATALOG)
    bocom_tags = read_bocom_catalog(data_dir / BOCOM_TAG_CACHE)
    # The discovery file is intentionally append-only from the UI's point of view,
    # but issuer/code pairs remain unique if a later lookup refreshes a record.
    unique = {}
    for product in products:
        code = str(product.get("productCode") or product.get("fundCode") or "").strip()
        if code:
            identity = (product.get("issuer"), str(product.get("fundCode") or code))
            bocom = bocom_products.get(identity, {})
            for field in ("bocomTags", "bocomShareRegisterCode"):
                if field in bocom:
                    product[field] = bocom[field]
            if identity in bocom_tags:
                product["bocomTags"] = list(dict.fromkeys([
                    *(product.get("bocomTags") or []), *bocom_tags[identity]["bocomTags"],
                ]))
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


def bocom_share_register_code(product: dict, jiaoyin: JiaoYinCollector) -> str:
    issuer = product.get("issuer")
    if not issuer:
        return ""
    if issuer == jiaoyin.issuer:
        return jiaoyin.share_register_code(product)
    if "bocomShareRegisterCode" in product:
        return str(product["bocomShareRegisterCode"] or "").strip()
    if issuer == SchroderCollector.issuer and product.get("shareCode"):
        return "JS"
    if issuer == PuYinCollector.issuer and (
        "交通银行" in (product.get("bank") or "") or "交享版" in (product.get("name") or "")
    ):
        return "66"
    return ""


def iter_bocom_shares(
    jiaoyin: JiaoYinCollector, products: list[dict], *, history: bool = False,
) -> Iterator[tuple[dict, dict]]:
    """Read portfolio tags and yield each share result as it arrives."""
    by_issuer: dict[str, list[tuple[dict, str]]] = {}
    for product in products:
        register_code = bocom_share_register_code(product, jiaoyin)
        if register_code:
            by_issuer.setdefault(product["issuer"], []).append((product, register_code))
    if not by_issuer:
        return

    with closing(BocomShareBrowser()) as browser:
        try:
            browser.open()
        except Exception as exc:
            print(f"[nav-update] 交行分享页浏览器启动失败：{exc}", flush=True)
            return
        first = True
        for issuer, targets in by_issuer.items():
            consecutive_errors = 0
            confirmed = 0
            for product, register_code in targets:
                if not first and JIAOYIN_SYNC_DELAY > 0:
                    time.sleep(JIAOYIN_SYNC_DELAY)
                first = False
                fund_code = str(product.get("fundCode") or product["productCode"])
                share_code = str(product.get("shareCode") or fund_code)
                try:
                    disclosed = browser.read_share(
                        share_code, register_code, issuer, include_nav=issuer in (jiaoyin.issuer, SchroderCollector.issuer),
                        latest_only=not history, response_history=history,
                    )
                except ValueError:
                    # Some individual shares are unavailable.
                    consecutive_errors = 0
                    continue
                except Exception as exc:
                    consecutive_errors += 1
                    print(f"[nav-update] {issuer} {share_code} 分享页查询失败：{exc}", flush=True)
                    if consecutive_errors >= JIAOYIN_SHARE_ERROR_LIMIT:
                        print(f"[nav-update] {issuer} 分享页连续请求失败，结束该机构本轮分享页查询", flush=True)
                        break
                    continue
                consecutive_errors = 0
                if "沃德优选" in (disclosed.get("bocomTags") or []):
                    confirmed += 1
                yield product, disclosed
            print(f"[nav-update] {issuer} 分享页确认沃德优选 {confirmed} 个", flush=True)


def ward_tag(product: dict, disclosed: dict) -> dict | None:
    if "沃德优选" not in (disclosed.get("bocomTags") or []):
        return None
    return {
        "issuer": product["issuer"], "fundCode": str(product.get("fundCode") or product["productCode"]),
        "bocomTags": ["沃德优选"],
    }


def write_catalog(path: Path, products: list[dict]) -> None:
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as handle:
        temporary = Path(handle.name)
        try:
            json.dump(products, handle, ensure_ascii=False, indent=2)
            handle.close()
            temporary.replace(path)
        finally:
            handle.close()
            temporary.unlink(missing_ok=True)


def save_bocom_tags(path: Path, tags: list[dict]) -> None:
    if not tags:
        return
    catalog = read_bocom_catalog(path)
    changes = {(item["issuer"], item["fundCode"]): item for item in tags}
    if any(catalog.get(key) != item for key, item in changes.items()):
        catalog.update(changes)
        write_catalog(path, list(catalog.values()))


def update_latest(store: FinanceStore, products: list[dict]) -> bool:
    """更新最新净值，并保存同一分享页响应已经返回的历史。"""
    success = True
    jiaoyin = JiaoYinCollector()
    shared = {jiaoyin.issuer: set(), SchroderCollector.issuer: set()}
    extra_history = dict.fromkeys(shared, 0)
    tags = []
    with closing(iter_bocom_shares(jiaoyin, products)) as shares:
        for product, disclosed in shares:
            if tag := ward_tag(product, disclosed):
                tags.append(tag)
            issuer = product["issuer"]
            if issuer not in shared or not disclosed.get("navHistory"):
                continue
            latest = max(disclosed["navHistory"], key=lambda nav: nav["date"])
            history = disclosed.get("responseNavHistory") or [latest]
            code = product.get("productCode") or product["fundCode"]
            fund_code = product.get("fundCode") or code
            try:
                store.cache_history(cache_key(product), issuer, fund_code, history, full=True, mark_full=False,
                                    product_code=code, source="交通银行公开产品页")
                shared[issuer].add(cache_key(product))
                extra_history[issuer] += len(history) - 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                success = False
                print(f"[nav-update] {issuer} {fund_code} 分享页净值写入失败：{exc}", flush=True)
    try:
        save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, tags)
    except (OSError, ValueError, KeyError) as exc:
        success = False
        print(f"[nav-update] 沃德标签保存失败：{exc}", flush=True)
    collectors = [
        (jiaoyin, JIAOYIN_SYNC_DELAY),
        (ZhongYinCollector(), ZHONGYIN_SYNC_DELAY),
        (PuYinCollector(), PUYIN_SYNC_DELAY),
    ]
    for collector, delay in collectors:
        issuer_products = {cache_key(item): item for item in products if item.get("issuer") == collector.issuer}
        if not issuer_products:
            continue
        run_name = f"{collector.issuer}每日净值"
        from_share = shared.get(collector.issuer, set())
        written = len(from_share)
        batches_written = 0
        try:
            fallback_error = None
            if isinstance(collector, JiaoYinCollector):
                latest = []
                if len(from_share) < len(issuer_products):
                    try:
                        official = collector.collect_latest(request_delay=delay)
                        latest = [nav for nav in official if f"{collector.issuer}:{nav.get('fundCode')}" not in from_share]
                    except Exception as exc:
                        fallback_error = exc
                batches = (latest,)
            elif isinstance(collector, PuYinCollector):
                batches = collector.iter_latest_batches(request_delay=delay, products=list(issuer_products.values()))
            else:
                batches = (collector.collect_latest(request_delay=delay),)
            for latest in batches:
                records = []
                for nav in latest:
                    product = issuer_products.get(f"{collector.issuer}:{nav.get('fundCode')}")
                    if product:
                        code = product.get("productCode") or product["fundCode"]
                        records.append((cache_key(product), collector.issuer, code, product.get("fundCode") or code, nav))
                written += store.cache_latest_batch(records)
                batches_written += 1
            message = f"最新净值写入 {written} 条"
            status = "success"
            if isinstance(collector, JiaoYinCollector):
                message += f"，分享页 {len(from_share)} 个产品，随响应补写历史 {extra_history[collector.issuer]} 条"
            if fallback_error is not None:
                success = False
                status = "partial" if written else "failed"
                message += f"，官网查询失败：{fallback_error}"
            store.record_run(run_name, status, message, written)
            print(f"[nav-update] {collector.issuer} {message}", flush=True)
        except Exception as exc:
            success = False
            status = "partial" if written else "failed"
            message = f"已写入 {written} 条，更新失败：{exc}"
            if isinstance(collector, PuYinCollector):
                message = f"已完成 {batches_written} 批，{message}"
            store.record_run(run_name, status, message, written)
            print(f"[nav-update] {collector.issuer} {message}", flush=True)
        finally:
            if isinstance(collector, PuYinCollector):
                collector.close()
    schroder = SchroderCollector.issuer
    return update_schroder_latest(store, shared[schroder], extra_history[schroder]) and success


def update_history(store: FinanceStore, products: list[dict]) -> bool:
    """对全部已接入产品重新查询历史，覆盖同一日期的旧净值。"""
    success = True
    collectors = [
        (JiaoYinCollector(), JIAOYIN_HISTORY_DELAY),
        (ZhongYinCollector(), ZHONGYIN_HISTORY_DELAY),
        (PuYinCollector(), max(PUYIN_SYNC_DELAY, 0.8)),
    ]
    for collector, delay in collectors:
        targets = [item for item in products if item.get("issuer") == collector.issuer]
        if not targets:
            continue
        run_name = f"{collector.issuer}历史净值"
        updated = written = 0
        shared = set()
        tag_error = False
        try:
            print(f"[history-sync] {collector.issuer} 开始补拉 {len(targets)} 个产品", flush=True)
            if isinstance(collector, JiaoYinCollector):
                tags = []
                with closing(iter_bocom_shares(collector, targets, history=True)) as shares:
                    for product, disclosed in shares:
                        if tag := ward_tag(product, disclosed):
                            tags.append(tag)
                        history = disclosed.get("navHistory")
                        if not history:
                            continue
                        code = product.get("productCode") or product["fundCode"]
                        fund_code = product.get("fundCode") or code
                        key = cache_key(product)
                        store.cache_history(key, collector.issuer, fund_code, history, full=True,
                                            product_code=code, source="交通银行公开产品页")
                        shared.add(key)
                        written += len(history)
                        updated += 1
                try:
                    save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, tags)
                except (OSError, ValueError, KeyError) as exc:
                    tag_error = True
                    print(f"[history-sync] 沃德标签保存失败：{exc}", flush=True)
                print(f"[history-sync] {collector.issuer} 分享页已更新 {updated} 个产品，官网待查 {len(targets) - updated} 个", flush=True)
            fallback = (product for product in targets if cache_key(product) not in shared)
            for index, product in enumerate(fallback):
                if index and delay > 0:
                    time.sleep(delay)
                code = product.get("productCode") or product["fundCode"]
                fund_code = product.get("fundCode") or code
                try:
                    history = fetch_history(product, collector)
                    if not history:
                        raise ValueError("官网没有返回净值记录")
                    store.cache_history(cache_key(product), collector.issuer, fund_code, history, full=True,
                                        product_code=code, source=product.get("source") or "官网净值")
                    written += len(history)
                    updated += 1
                except Exception as exc:
                    print(f"[history-sync] {collector.issuer} {fund_code} 未更新：{exc}", flush=True)
                    if is_forbidden(exc):
                        print(f"[history-sync] {collector.issuer} 官网拒绝访问（HTTP 403），结束该机构本轮历史查询", flush=True)
                        break
        except Exception as exc:
            print(f"[history-sync] {collector.issuer} 历史净值更新异常：{exc}", flush=True)
        finally:
            if isinstance(collector, PuYinCollector):
                collector.close()
        status = "success" if updated == len(targets) and not tag_error else "partial" if updated else "failed"
        success = status == "success" and success
        message = f"产品更新 {updated}/{len(targets)} 个，历史净值写入 {written} 条"
        store.record_run(run_name, status, message, written)
        print(f"[history-sync] {collector.issuer} {message}", flush=True)
    return success


def save_schroder_catalog(store: FinanceStore, products: list[dict], fetched: list[dict], *, history: bool) -> int:
    codes = {item["productCode"] for item in products}
    with closing(store.connect()) as db:
        collisions = codes.intersection(
            row[0] for row in db.execute("SELECT product_code FROM products WHERE issuer <> ?", (SchroderCollector.issuer,))
        )
    if collisions:
        raise ValueError(f"施罗德产品代码与其他机构重复：{', '.join(sorted(collisions))}")
    if fetched:
        store.import_products([{**item, "navHistory": []} for item in fetched], SchroderCollector.issuer)
    if history:
        for item in fetched:
            store.cache_history(cache_key(item), item["issuer"], item["fundCode"], item["navHistory"], full=True,
                                product_code=item["productCode"], source=item["source"])
        written = sum(len(item["navHistory"]) for item in fetched)
    else:
        written = store.cache_latest_batch([
            (cache_key(item), item["issuer"], item["productCode"], item["fundCode"], item["navHistory"][0])
            for item in fetched
        ])
    write_catalog(store.db_path.parent / SCHRODER_CATALOG, products)
    return written


def update_schroder_latest(store: FinanceStore, shared: set[str], extra_history: int) -> bool:
    """补齐交行分享页未更新的份额。"""
    issuer = SchroderCollector.issuer
    run_name = f"{issuer}每日净值"
    written = len(shared)
    status = "success"
    message = f"分享页 {written} 个产品，随响应补写历史 {extra_history} 条"
    try:
        products = read_schroder_catalog(store.db_path.parent)
        if products and all(cache_key(item) in shared for item in products.values()):
            catalog = []
        else:
            with closing(SchroderCollector()) as collector:
                catalog = collector.collect()
        known_registrations = {
            item.get("registrationCode") for item in [*products.values(), *catalog] if item.get("shareCode")
        }
        fetched = []
        for item in catalog:
            if cache_key(item) in shared:
                continue
            if not item.get("shareCode") and item.get("registrationCode") in known_registrations:
                continue
            if not item["navHistory"]:
                continue
            code = item["productCode"]
            previous = products.get(code, {})
            nav = max(item["navHistory"], key=lambda value: value["date"])
            history = {value["date"]: value for value in previous.get("navHistory", [])}
            if history and nav["date"] < max(history):
                continue
            history[nav["date"]] = {**history.get(nav["date"], {}), **nav}
            products[code] = {**item, **previous, "navHistory": list(history.values())}
            fetched.append({**products[code], "navHistory": [history[nav["date"]]]})
        if fetched:
            written += save_schroder_catalog(store, list(products.values()), fetched, history=False)
    except Exception as exc:
        status = "partial" if written else "failed"
        message += f"，中国理财网目录查询失败：{exc}"
    message = f"最新净值写入 {written} 条，{message}"
    store.record_run(run_name, status, message, written)
    print(f"[nav-update] {issuer} {message}", flush=True)
    return status == "success"


def update_schroder_history(store: FinanceStore, *, interactive: bool = False) -> bool:
    with closing(SchroderCollector(interactive=interactive)) as collector:
        run_name = f"{collector.issuer}历史净值"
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
            fetched = []
            fallback_count = 0
            failures = []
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
                    fetched.append({**merged, "navHistory": [history[nav["date"]] for nav in disclosed["navHistory"]]})
                    fallback_count += source == "中国理财网"
                except Exception as exc:
                    failures.append(code)
                    print(f"[nav-update] 施罗德份额 {code} 更新失败：{exc}", flush=True)
            if not products:
                raise RuntimeError("没有可导入的施罗德产品")
            history_written = save_schroder_catalog(store, list(products.values()), fetched, history=True)
            message = f"产品 {len(products)} 个，本次更新 {len(fetched)} 个（中国理财网补拉 {fallback_count} 个），净值 {history_written} 条"
            if failures:
                message += f"，未取得 {len(failures)} 个份额"
            status = "success" if not failures else "partial" if fetched else "failed"
            store.record_run(run_name, status, message, history_written)
            print(f"[nav-update] {collector.issuer} {message}", flush=True)
            return status == "success"
        except Exception as exc:
            store.record_run(run_name, "failed", str(exc))
            print(f"[nav-update] {collector.issuer} failed: {exc}", flush=True)
            return False


def refresh_all_latest(
    db_path: Path, *, with_history: bool = False, history_only: bool = False,
    prune_only: bool = False, schroder_only: bool = False, interactive: bool = False,
) -> int:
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
        products = []
        if not schroder_only or prune_only:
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

        success = True
        if not history_only and not interactive:
            print(f"[nav-update] 开始更新最新净值 {db_path}", flush=True)
            if schroder_only:
                products = list(read_schroder_catalog(db_path.parent).values())
            success = update_latest(store, products)
        if with_history or history_only or interactive:
            print(f"[history-sync] 开始全量补拉历史净值 {db_path}", flush=True)
            if not schroder_only:
                success = update_history(store, products) and success
            success = update_schroder_history(store, interactive=interactive) and success
        print("[nav-update] 更新完成" if success else "[nav-update] 部分更新失败，请查看以上日志", flush=True)
        return 0 if success else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="手动更新净值数据库，默认只拉最新净值")
    parser.add_argument(
        "--data-dir", type=Path, default=Path(__file__).resolve().parent / "data",
        help="包含 products.json 和 finance.db 的目录（默认使用项目的 data 目录）",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--with-history", action="store_true", help="更新最新净值并补拉全部产品的历史净值")
    mode.add_argument("--history-only", action="store_true", help="只运行全部产品的历史净值补拉")
    mode.add_argument("--prune-only", action="store_true", help="只清理最短持有期超过 30 天的产品和净值")
    parser.add_argument("--issuer", choices=["all", "schroder"], default="all", help="更新全部机构，或只更新施罗德交银理财")
    parser.add_argument("--interactive", action="store_true", help="打开浏览器，由操作员完成施罗德披露页面的安全验证")
    args = parser.parse_args()
    if args.interactive and (args.issuer != "schroder" or args.prune_only):
        parser.error("--interactive 仅适用于 --issuer schroder")
    try:
        return refresh_all_latest(args.data_dir / "finance.db", prune_only=args.prune_only,
                                  schroder_only=args.issuer == "schroder", interactive=args.interactive,
                                  with_history=args.with_history, history_only=args.history_only)
    except (OSError, ValueError) as exc:
        print(f"[nav-update] 更新失败：{exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
