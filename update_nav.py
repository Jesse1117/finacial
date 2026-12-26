"""手动更新净值数据库，也供服务端定时任务直接调用。"""

from __future__ import annotations

import argparse
import errno
import json
import os
import sys
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path
from urllib.error import HTTPError

from collectors import JiaoYinCollector, PuYinCollector, ZhongYinCollector, normalize_date, post_jiaoyin
from storage import MAX_HOLDING_DAYS, FinanceStore, normalize_puyin_risk

if os.name == "nt":
    import msvcrt
else:
    import fcntl


HISTORY_FAILURE_COOLDOWN_HOURS = 30
JIAOYIN_SYNC_DELAY = float(os.getenv("FINANCE_JIAOYIN_DELAY", "0.35"))
ZHONGYIN_SYNC_DELAY = float(os.getenv("FINANCE_ZHONGYIN_DELAY", "0.8"))
PUYIN_SYNC_DELAY = float(os.getenv("FINANCE_PUYIN_DELAY", "0.3"))
JIAOYIN_HISTORY_DELAY = float(os.getenv("FINANCE_JIAOYIN_HISTORY_DELAY", "1.5"))
ZHONGYIN_HISTORY_DELAY = float(os.getenv("FINANCE_ZHONGYIN_HISTORY_DELAY", "1.0"))
MIN_HISTORY_RECORDS = 30
HISTORY_BACKFILL_BATCH = int(os.getenv("FINANCE_HISTORY_BACKFILL_BATCH", "50"))


def read_products(data_dir: Path, *, include_long_holding: bool = False) -> list[dict]:
    catalog = data_dir / "products.json"
    discovered = data_dir / "discovered-products.json"
    with catalog.open("r", encoding="utf-8") as handle:
        products = json.load(handle)
    if discovered.exists():
        with discovered.open("r", encoding="utf-8") as handle:
            products.extend(json.load(handle))
    # The discovery file is intentionally append-only from the UI's point of view,
    # but issuer/code pairs remain unique if a later lookup refreshes a record.
    unique = {}
    for product in products:
        code = str(product.get("productCode") or product.get("fundCode") or "").strip()
        if code:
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
        detail = post_jiaoyin("queryJylcProductDetail.do", {"c_fundcode": fund_code, "c_productcode": ""})
        detail_product = detail.get("result", {}).get("jylcProductBo") or {}
        registration = detail_product.get("c_productcode") or product.get("productCode") or fund_code
        history = JiaoYinCollector._history(fund_code, registration)
        if not history and detail_product.get("f_netvalue"):
            history = [{
                "date": normalize_date(detail_product.get("d_date") or detail_product.get("d_cdate")),
                "unitNav": float(detail_product["f_netvalue"]),
                "collectedAt": datetime.now().isoformat(timespec="seconds"),
            }]
        return history
    if issuer == "中银理财":
        return ZhongYinCollector._history(fund_code)
    if issuer == "浦银理财":
        return collector._history(product)
    return product.get("navHistory", [])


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
            if isinstance(collector, PuYinCollector):
                latest = collector.collect_latest(request_delay=delay, products=issuer_products)
            else:
                latest = collector.collect_latest(request_delay=delay)
            records = []
            for nav in latest:
                product = by_key.get(f"{collector.issuer}:{nav.get('fundCode')}")
                if product:
                    code = product.get("productCode") or product.get("fundCode", "")
                    records.append((cache_key(product), collector.issuer, code, product.get("fundCode") or code, nav))
            written = store.cache_latest_batch(records)
            history_written = 0
            history_failed = False
            cooldown = store.issuer_cooldown(collector.issuer, HISTORY_FAILURE_COOLDOWN_HOURS)
            if not cooldown:
                counts = store.history_counts(issuer_products)
                targets = [
                    item for item in issuer_products
                    if counts.get(cache_key(item), 0) < MIN_HISTORY_RECORDS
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


def refresh_all_latest(db_path: Path, *, prune_only: bool = False) -> int:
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

        catalog = read_products(db_path.parent, include_long_holding=True)
        store = FinanceStore(db_path)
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
        print("[nav-update] 更新完成" if success else "[nav-update] 部分更新失败，请查看以上日志", flush=True)
        return 0 if success else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="手动全量更新净值数据库")
    parser.add_argument(
        "--data-dir", type=Path, default=Path(__file__).resolve().parent / "data",
        help="包含 products.json 和 finance.db 的目录（默认使用项目的 data 目录）",
    )
    parser.add_argument("--prune-only", action="store_true", help="只清理最短持有期超过 30 天的产品和净值")
    args = parser.parse_args()
    try:
        return refresh_all_latest(args.data_dir / "finance.db", prune_only=args.prune_only)
    except (OSError, ValueError) as exc:
        print(f"[nav-update] 更新失败：{exc}", file=sys.stderr, flush=True)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
