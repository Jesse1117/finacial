from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import socket
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.error import HTTPError

from auth import AuthStore, SessionStore
from collectors import JiaoYinCollector, NingBoCollector, PuYinCollector, SourceRegistry, ZhongYinCollector, normalize_date, post_jiaoyin
from storage import MAX_HOLDING_DAYS, FinanceStore, normalize_nav_date


RESOURCE_DIR = Path(__file__).resolve().parent
ROOT = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else RESOURCE_DIR
DATA_FILE = ROOT / "data" / "products.json"
DISCOVERED_PRODUCTS_FILE = ROOT / "data" / "discovered-products.json"
DB_FILE = ROOT / "data" / "finance.db"
WEB_DIR = RESOURCE_DIR / "web"
USERS_FILE = ROOT / "data" / "users.json"
STORE = FinanceStore(DB_FILE)
AUTH = AuthStore(USERS_FILE)
SESSIONS = SessionStore(max_age_hours=24)
LOGIN_ATTEMPTS: dict[str, list[float]] = {}
LOGIN_LOCK = threading.Lock()
CACHE_MAX_PRODUCTS = 300
CACHE_MAX_AGE_HOURS = 24
HISTORY_FAILURE_COOLDOWN_HOURS = 30
DAILY_SYNC_TIME = os.getenv("FINANCE_SYNC_TIME", "00:00")
JIAOYIN_SYNC_DELAY = float(os.getenv("FINANCE_JIAOYIN_DELAY", "0.35"))
ZHONGYIN_SYNC_DELAY = float(os.getenv("FINANCE_ZHONGYIN_DELAY", "0.8"))
PUYIN_SYNC_DELAY = float(os.getenv("FINANCE_PUYIN_DELAY", "0.3"))
JIAOYIN_HISTORY_DELAY = float(os.getenv("FINANCE_JIAOYIN_HISTORY_DELAY", "1.5"))
ZHONGYIN_HISTORY_DELAY = float(os.getenv("FINANCE_ZHONGYIN_HISTORY_DELAY", "1.0"))
MIN_HISTORY_RECORDS = 30
HISTORY_BACKFILL_BATCH = int(os.getenv("FINANCE_HISTORY_BACKFILL_BATCH", "50"))
QUOTA_MONITOR_DEFAULT_INTERVAL = int(os.getenv("FINANCE_QUOTA_INTERVAL", "60"))
QUOTA_MONITOR_MIN_INTERVAL = 30
QUOTA_MONITOR_MAX_INTERVAL = 3600
SYNC_LOCK = threading.Lock()
QUOTA_MONITOR_LOCK = threading.Lock()
SYNC_STATE = {
    "running": False, "lastStartedAt": None, "lastFinishedAt": None,
    "message": "等待每日净值更新", "mode": "latest", "issuer": None, "page": 0,
    "pageCount": 0, "productCount": 0, "written": 0, "percent": 0, "errors": {},
}
PRODUCT_CACHE_LOCK = threading.Lock()
PRODUCT_LIST_LOCK = threading.Lock()
# Keep one result so successive pages can share the same sorted list.
PRODUCT_LIST_CACHE: tuple[tuple, float, list[dict]] | None = None
NBCB_LOOKUP_CACHE: dict[str, dict | None] = {}


def read_products() -> list[dict]:
    with DATA_FILE.open("r", encoding="utf-8") as handle:
        products = json.load(handle)
    if DISCOVERED_PRODUCTS_FILE.exists():
        with DISCOVERED_PRODUCTS_FILE.open("r", encoding="utf-8") as handle:
            products.extend(json.load(handle))
    # The discovery file is intentionally append-only from the UI's point of view,
    # but issuer/code pairs remain unique if a later lookup refreshes a record.
    unique = {}
    for product in products:
        code = str(product.get("productCode") or product.get("fundCode") or "").strip()
        if code:
            unique[f'{product.get("issuer", "")}:{code}'] = product
    return [product for product in unique.values() if product.get("holdingDays", 0) <= MAX_HOLDING_DAYS]


def save_discovered_product(product: dict) -> None:
    """Persist a product found through an exact official-directory lookup."""
    with PRODUCT_CACHE_LOCK:
        items = []
        if DISCOVERED_PRODUCTS_FILE.exists():
            with DISCOVERED_PRODUCTS_FILE.open("r", encoding="utf-8") as handle:
                items = json.load(handle)
        code = str(product.get("productCode") or "").strip()
        items = [item for item in items if str(item.get("productCode") or "").strip() != code]
        items.append(product)
        temp_file = DISCOVERED_PRODUCTS_FILE.with_suffix(".tmp")
        temp_file.write_text(json.dumps(items, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_file.replace(DISCOVERED_PRODUCTS_FILE)


def discover_nbcb_product(keyword: str, issuer: str) -> dict | None:
    """Resolve an exact Ningbo Bank directory code once, then use local storage."""
    if issuer and issuer != "宁波银行":
        return None
    code = keyword.strip()
    # 宁波银行公开销售代码为 10 位数字；只在完整代码输入后访问官网，
    # 避免用户逐字输入时对每个前缀都发起请求。
    if not re.fullmatch(r"\d{10}", code):
        return None
    normalized = code.upper()
    with PRODUCT_CACHE_LOCK:
        if normalized in NBCB_LOOKUP_CACHE:
            return NBCB_LOOKUP_CACHE[normalized]
    try:
        product = NingBoCollector().query_product(code)
        if product and product.get("holdingDays", 0) > MAX_HOLDING_DAYS:
            product = None
    except Exception as exc:
        print(f"[nbcb-product-lookup] {code} failed: {exc}", flush=True)
        product = None
    with PRODUCT_CACHE_LOCK:
        NBCB_LOOKUP_CACHE[normalized] = product
    if product:
        save_discovered_product(product)
    return product


def ensure_store_seeded() -> None:
    with STORE.connect() as db:
        count = db.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    if count == 0:
        STORE.import_products(read_products(), "本地演示数据")


def local_history(product: dict) -> list[dict]:
    """优先读取按基金代码缓存的历史，再读取首次导入的产品历史。"""
    key = cache_key(product)
    if STORE.full_fetch_succeeded(key):
        history = STORE.cached_history(key)
        if history:
            return history
    # Product codes from a bank's consignment directory can overlap with
    # another source's sales code. Never borrow that source's nav_history.
    if product.get("issuer") == "宁波银行":
        return product.get("navHistory", [])
    history = STORE.product_history(product.get("productCode", ""), product.get("fundCode"))
    return history


def parse_iso(value: str) -> date:
    return date.fromisoformat(normalize_nav_date(value) or value)


def normalize_history(history: list[dict] | None) -> list[dict]:
    by_date = {}
    for nav in history or []:
        nav_date = normalize_nav_date(nav.get("date") or nav.get("navDate") or nav.get("nav_date"))
        if nav_date:
            item = dict(nav)
            item["date"] = nav_date
            by_date[nav_date] = item
    return [by_date[key] for key in sorted(by_date)]


def annualized_return(history: list[dict], days: int) -> float | None:
    if len(history) < 2:
        return None
    latest = history[-1]
    target = parse_iso(latest["date"])
    start = next((item for item in history if (target - parse_iso(item["date"])).days >= days), None)
    if start is None:
        return None
    elapsed = (target - parse_iso(start["date"])).days
    if elapsed <= 0 or start["unitNav"] <= 0:
        return None
    return (latest["unitNav"] / start["unitNav"]) ** (365 / elapsed) - 1


def enrich(product: dict, history: list[dict] | None = None, include_history: bool = True) -> dict:
    history = normalize_history(history if history is not None else product.get("navHistory", []))
    latest = history[-1] if history else {}
    result = dict(product)
    if include_history:
        result["navHistory"] = history
    else:
        result.pop("navHistory", None)
    result["latestNav"] = latest.get("unitNav")
    result["latestNavDate"] = latest.get("date")
    result["latestCollectedAt"] = latest.get("collectedAt")
    result["annualized7d"] = annualized_return(history, 7)
    result["annualized30d"] = annualized_return(history, 30)
    if latest.get("date"):
        age = (date.today() - parse_iso(latest["date"])).days
        result["freshness"] = "fresh" if age <= 2 else "stale" if age <= 7 else "outdated"
        result["freshnessDays"] = age
    else:
        result["freshness"] = "unknown"
        result["freshnessDays"] = None
    return result


def cache_key(product: dict) -> str:
    return f'{product.get("issuer", "")}:{product.get("fundCode") or product.get("productCode")}'


def is_forbidden(exc: Exception) -> bool:
    return isinstance(exc, HTTPError) and exc.code == 403


def fetch_history(product: dict) -> list[dict]:
    """按机构调用官网净值接口，详情点击时获取完整历史。"""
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
        return PuYinCollector._history(product)
    return product.get("navHistory", [])


def fetch_latest(product: dict) -> list[dict]:
    """只获取最新一条净值，供列表页使用。"""
    issuer = product.get("issuer")
    fund_code = product.get("fundCode") or product.get("productCode")
    if issuer == "交银理财":
        detail = post_jiaoyin("queryJylcProductDetail.do", {"c_fundcode": fund_code, "c_productcode": ""})
        item = detail.get("result", {}).get("jylcProductBo") or {}
        if item.get("f_netvalue") not in (None, "", "--"):
            return [{
                "date": normalize_date(item.get("d_date") or item.get("d_cdate")),
                "unitNav": float(item["f_netvalue"]),
                "collectedAt": datetime.now().isoformat(timespec="seconds"),
            }]
        return []
    if issuer == "中银理财":
        history = ZhongYinCollector._history(fund_code)
        return history[-1:] if history else []
    if issuer == "浦银理财":
        return PuYinCollector._latest(product)
    return product.get("navHistory", [])[-1:]


def cached_or_fetch(product: dict, full: bool = False) -> list[dict]:
    key = cache_key(product)
    if full and STORE.full_fetch_succeeded(key):
        return STORE.cached_history(key)
    if not full and STORE.cache_fresh(key, full=False, max_age_hours=CACHE_MAX_AGE_HOURS):
        return STORE.cached_history(key)
    history = fetch_history(product) if full else fetch_latest(product)
    if history:
        STORE.cache_history(key, product.get("issuer", ""), product.get("fundCode") or product.get("productCode", ""), history, full=full)
        if full:
            STORE.mark_full_success(key, product.get("issuer", ""), product.get("fundCode") or product.get("productCode", ""))
            STORE.prune_full_history(CACHE_MAX_PRODUCTS)
    return history


def refresh_page_items(items: list[dict]) -> list[dict]:
    """列表页只读已经落库的净值，绝不在翻页时访问银行官网。"""
    return items


def product_data_revision() -> tuple:
    revisions = []
    for path in (DATA_FILE, DISCOVERED_PRODUCTS_FILE, DB_FILE, DB_FILE.with_name(DB_FILE.name + "-wal")):
        try:
            stat = path.stat()
            revisions.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            revisions.append(None)
    return tuple(revisions)


def query_products(params: dict[str, list[str]]) -> list[dict]:
    global PRODUCT_LIST_CACHE
    filters = tuple(params.get(key, [default])[0] for key, default in (
        ("issuer", ""), ("risk", ""), ("keyword", ""), ("maxHoldingDays", ""),
        ("sort", "annualized30d"), ("order", "desc"),
    ))
    revision = product_data_revision()
    key = (filters, revision, date.today())
    with PRODUCT_LIST_LOCK:
        cached = PRODUCT_LIST_CACHE
        if cached and cached[0] == key and time.monotonic() < cached[1]:
            return cached[2]

    products = build_product_results(params)
    if products and product_data_revision() == revision:
        with PRODUCT_LIST_LOCK:
            PRODUCT_LIST_CACHE = (key, time.monotonic() + 120, products)
    return products


def build_product_results(params: dict[str, list[str]]) -> list[dict]:
    products = read_products()
    issuer = params.get("issuer", [""])[0]
    risk = params.get("risk", [""])[0]
    raw_keyword = params.get("keyword", [""])[0].strip()
    keyword = raw_keyword.lower()
    max_days_raw = params.get("maxHoldingDays", [""])[0]
    sort = params.get("sort", ["annualized30d"])[0]
    order = params.get("order", ["desc"])[0]

    if issuer:
        products = [item for item in products if item["issuer"] == issuer]
    if risk:
        products = [item for item in products if item["riskLevel"] == risk]
    if keyword:
        products = [
            item for item in products
            if keyword in f'{item["name"]} {item["shortName"]} {item["issuer"]} {item.get("productCode", "")} {item.get("fundCode", "")} {item.get("bank", "")} {item.get("managerName", "")}'.lower()
        ]
    if max_days_raw:
        try:
            max_days = int(max_days_raw)
            products = [item for item in products if item["holdingDays"] <= max_days]
        except ValueError:
            pass

    # Try the official directory only when the local search found no match.
    if not products and (not issuer or issuer == "宁波银行") and re.fullmatch(r"\d{10}", raw_keyword):
        discovered = discover_nbcb_product(raw_keyword, issuer)
        if discovered:
            try:
                within_holding_limit = not max_days_raw or discovered.get("holdingDays", 0) <= int(max_days_raw)
            except ValueError:
                within_holding_limit = True
            if (not risk or discovered.get("riskLevel") == risk) and within_holding_limit:
                products.append(discovered)

    latest_map = STORE.latest_cache_map({cache_key(item) for item in products})
    enriched = []
    for item in products:
        latest = latest_map.get(cache_key(item))
        if latest:
            history = {nav["date"]: nav for nav in normalize_history(item.get("navHistory", []))}
            history[latest["date"]] = latest
            enriched.append(enrich(item, history=list(history.values())))
        else:
            enriched.append(enrich(item))

    def sort_key(item: dict):
        value = item.get(sort)
        if value is None:
            return (0, 0)
        if isinstance(value, (int, float)):
            return (1, float(value))
        return (1, str(value))

    enriched.sort(key=sort_key, reverse=order != "asc")
    return enriched


def refresh_all_latest(include_history: bool = False) -> dict:
    """低频更新最新净值；全量模式会为本地历史少于 30 条的产品补拉历史。"""
    if not SYNC_LOCK.acquire(blocking=False):
        return {"status": "busy", "message": "每日净值更新正在进行中"}
    started = datetime.now().isoformat(timespec="seconds")
    SYNC_STATE.update({
        "running": True, "lastStartedAt": started,
        "message": "正在按机构低频更新最新净值" if not include_history else "正在执行全量更新",
        "mode": "latest" if not include_history else "full",
        "issuer": None, "phase": "latest", "page": 0, "pageCount": 0,
        "productCount": 0, "written": 0, "historyTargets": 0, "historyDone": 0, "percent": 0, "errors": {},
    })
    totals = {}
    errors = {}
    try:
        products = read_products()
        by_key = {cache_key(item): item for item in products}
        collectors = [
            (JiaoYinCollector(), JIAOYIN_SYNC_DELAY),
            (ZhongYinCollector(), ZHONGYIN_SYNC_DELAY),
            (PuYinCollector(), PUYIN_SYNC_DELAY),
        ]
        for collector, delay in collectors:
            try:
                SYNC_STATE.update({"issuer": collector.issuer, "page": 0, "pageCount": 0, "productCount": 0, "message": f"正在连接{collector.issuer}官网"})

                def report_progress(page, page_count, product_count):
                    issuer_weight = 0 if collector.issuer == "交银理财" else 50
                    issuer_progress = (page / page_count * 20) if page_count else 0
                    SYNC_STATE.update({
                        "phase": "latest", "page": page, "pageCount": page_count, "productCount": product_count,
                        "percent": round(issuer_weight + issuer_progress, 1),
                        "message": f"正在读取{collector.issuer}：第 {page} / {page_count} 页",
                    })

                issuer_products = [item for item in products if item.get("issuer") == collector.issuer]
                if isinstance(collector, PuYinCollector):
                    latest = collector.collect_latest(request_delay=delay, progress=report_progress, products=issuer_products)
                else:
                    latest = collector.collect_latest(request_delay=delay, progress=report_progress)
                records = []
                for nav in latest:
                    product = by_key.get(f"{collector.issuer}:{nav.get('fundCode')}")
                    if not product:
                        continue
                    records.append((
                        cache_key(product), collector.issuer,
                        product.get("productCode") or product.get("fundCode", ""),
                        product.get("fundCode") or product.get("productCode", ""), nav,
                    ))
                written = STORE.cache_latest_batch(records)
                totals[collector.issuer] = written
                SYNC_STATE["written"] = sum(totals.values())
                issuer_weight = 0 if collector.issuer == "交银理财" else 50
                SYNC_STATE["percent"] = issuer_weight + 20
                if include_history:
                    counts = STORE.history_counts(issuer_products)
                    all_targets = [item for item in issuer_products if counts.get(cache_key(item), 0) < MIN_HISTORY_RECORDS]
                    cooldown = STORE.issuer_cooldown(collector.issuer, HISTORY_FAILURE_COOLDOWN_HOURS)
                    eligible = [item for item in all_targets if not STORE.full_failure(cache_key(item), HISTORY_FAILURE_COOLDOWN_HOURS)]
                    targets = eligible[:HISTORY_BACKFILL_BATCH] if not cooldown else []
                    SYNC_STATE.update({"phase": "history", "historyTargets": len(targets), "historyDone": 0})
                    if cooldown:
                        SYNC_STATE.update({
                            "message": f"{collector.issuer}历史接口处于冷却期，跳过历史请求；当前只更新最新净值",
                            "historyPending": len(all_targets),
                        })
                    history_written = 0
                    for index, product in enumerate(targets, start=1):
                        key = cache_key(product)
                        failure = STORE.full_failure(key, HISTORY_FAILURE_COOLDOWN_HOURS)
                        SYNC_STATE.update({
                            "phase": "history", "historyDone": index - 1,
                            "percent": round(issuer_weight + 20 + (index - 1) / max(len(targets), 1) * 30, 1),
                            "message": f"正在补拉{collector.issuer}历史：{index} / {len(targets)}",
                            "currentProduct": product.get("fundCode") or product.get("productCode", ""),
                        })
                        if failure:
                            continue
                        if index > 1:
                            history_delay = {
                                "交银理财": JIAOYIN_HISTORY_DELAY,
                                "中银理财": ZHONGYIN_HISTORY_DELAY,
                                "浦银理财": max(PUYIN_SYNC_DELAY, 0.8),
                            }.get(collector.issuer, 1.0)
                            time.sleep(history_delay)
                        try:
                            history = fetch_history(product)
                            if history:
                                product_code = product.get("productCode") or product.get("fundCode", "")
                                STORE.save_nav_history(product_code, history, product.get("source", "官网净值"))
                                STORE.cache_history(key, collector.issuer, product.get("fundCode") or product_code, history, full=True)
                                if len(history) >= MIN_HISTORY_RECORDS:
                                    STORE.mark_full_success(key, collector.issuer, product.get("fundCode") or product_code)
                                history_written += len(history)
                        except Exception as exc:
                            STORE.mark_full_failure(key, collector.issuer, product.get("fundCode") or product.get("productCode", ""), str(exc))
                            print(f"[history-sync] {product.get('id')} failed: {exc}", flush=True)
                            if is_forbidden(exc):
                                STORE.mark_issuer_cooldown(collector.issuer, "历史接口返回 HTTP 403，暂停该机构历史请求")
                                SYNC_STATE.update({
                                    "message": f"{collector.issuer}历史接口返回 403，已停止本轮历史请求并进入冷却",
                                    "historyDone": index,
                                    "historyPending": len(all_targets) - index,
                                })
                                break
                        SYNC_STATE.update({"historyDone": index, "written": sum(totals.values()) + history_written})
                    SYNC_STATE["percent"] = issuer_weight + 50
                run_message = "已更新最新净值，页面读取本地数据库"
                if include_history:
                    run_message += f"；本轮最多补拉 {HISTORY_BACKFILL_BATCH} 个历史不足 {MIN_HISTORY_RECORDS} 条的产品"
                STORE.record_run(f"{collector.issuer}每日净值", "success", run_message, written)
            except Exception as exc:
                totals[collector.issuer] = 0
                errors[collector.issuer] = str(exc)
                SYNC_STATE["errors"] = dict(errors)
                STORE.record_run(f"{collector.issuer}每日净值", "failed", f"本次更新失败，保留上次成功数据：{exc}", 0)
                print(f"[daily-sync] {collector.issuer} failed: {exc}", flush=True)
        finished = datetime.now().isoformat(timespec="seconds")
        message = "；".join(f"{issuer} {count} 条" for issuer, count in totals.items()) or "没有更新记录"
        if errors:
            message += "；失败：" + "；".join(f"{issuer}（{reason}）" for issuer, reason in errors.items())
        SYNC_STATE.update({
            "running": False, "lastFinishedAt": finished, "message": f"最近一次更新：{message}",
            "issuer": None, "phase": "complete", "page": 0, "pageCount": 0, "percent": 100, "errors": dict(errors),
        })
        return {"status": "completed", "totals": totals, "finishedAt": finished}
    finally:
        SYNC_LOCK.release()


def start_latest_sync() -> bool:
    if SYNC_STATE["running"]:
        return False
    threading.Thread(target=refresh_all_latest, kwargs={"include_history": False}, name="daily-nav-sync", daemon=True).start()
    return True


def start_full_sync() -> bool:
    if SYNC_STATE["running"]:
        return False
    threading.Thread(target=refresh_all_latest, kwargs={"include_history": True}, name="full-nav-sync", daemon=True).start()
    return True


def daily_sync_loop() -> None:
    while True:
        now = datetime.now()
        try:
            hour, minute = (int(part) for part in DAILY_SYNC_TIME.split(":", 1))
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (ValueError, TypeError):
            target = now.replace(hour=0, minute=0, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        print(f"[daily-sync] 下次全量更新：{target:%Y-%m-%d %H:%M}（本机时间）", flush=True)
        time.sleep((target - now).total_seconds())
        while not start_full_sync():
            time.sleep(30)


def quota_monitor_loop() -> None:
    """按监测项自己的间隔串行请求宁波银行，避免多个产品同时打到官网。"""
    collector = NingBoCollector()
    while True:
        try:
            now = datetime.now()
            for monitor in STORE.list_quota_monitors(enabled_only=True):
                last_checked = monitor.get("last_checked_at")
                try:
                    due = not last_checked or (now - datetime.fromisoformat(last_checked)).total_seconds() >= int(monitor["interval_seconds"])
                except (TypeError, ValueError):
                    due = True
                if not due:
                    continue
                if not QUOTA_MONITOR_LOCK.acquire(blocking=False):
                    break
                try:
                    try:
                        result = collector.query_quota(monitor["product_code"])
                        STORE.record_quota_success(monitor["id"], result["quota"], result.get("productName", ""))
                    except Exception as exc:
                        STORE.record_quota_failure(monitor["id"], str(exc))
                        print(f"[quota-monitor] {monitor['product_code']} failed: {exc}", flush=True)
                finally:
                    QUOTA_MONITOR_LOCK.release()
                time.sleep(0.2)
        except Exception as exc:
            print(f"[quota-monitor] loop failed: {exc}", flush=True)
        time.sleep(1)


def parse_monitor_id(path: str, prefix: str) -> int | None:
    if not path.startswith(prefix):
        return None
    value = path[len(prefix):].strip("/")
    try:
        return int(value)
    except ValueError:
        return None


def monitor_interval(value: object) -> int:
    try:
        seconds = int(value)
    except (TypeError, ValueError):
        seconds = QUOTA_MONITOR_DEFAULT_INTERVAL
    return max(QUOTA_MONITOR_MIN_INTERVAL, min(QUOTA_MONITOR_MAX_INTERVAL, seconds))


def monitor_threshold(value: object) -> float:
    try:
        threshold = float(value)
    except (TypeError, ValueError):
        raise ValueError("提醒金额必须是数字")
    if threshold < 0:
        raise ValueError("提醒金额不能小于 0")
    return threshold


class Handler(BaseHTTPRequestHandler):
    server_version = "FinanceAssistant/0.1"

    def log_message(self, fmt: str, *args):
        print(f"[{datetime.now():%H:%M:%S}] {fmt % args}")

    def send_json(self, payload: object, status: int = 200, headers: dict[str, str] | None = None):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def cookie_token(self) -> str | None:
        raw = self.headers.get("Cookie", "")
        for item in raw.split(";"):
            name, _, value = item.strip().partition("=")
            if name == "finance_session":
                return value
        return None

    def current_user(self) -> str | None:
        return SESSIONS.username(self.cookie_token())

    def require_auth(self, path: str) -> bool:
        if self.current_user():
            return True
        if path.startswith("/api/"):
            self.send_json({"error": "请先登录"}, 401)
        else:
            self.send_response(302)
            self.send_header("Location", "/login.html")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
        return False

    def read_json_body(self) -> dict:
        try:
            length = min(int(self.headers.get("Content-Length", "0")), 16_384)
            return json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except (ValueError, UnicodeDecodeError, json.JSONDecodeError):
            return {}

    def login_limited(self) -> bool:
        now = time.time()
        address = self.client_address[0]
        with LOGIN_LOCK:
            attempts = [stamp for stamp in LOGIN_ATTEMPTS.get(address, []) if now - stamp < 600]
            LOGIN_ATTEMPTS[address] = attempts
            return len(attempts) >= 5

    def record_login_failure(self) -> None:
        with LOGIN_LOCK:
            LOGIN_ATTEMPTS.setdefault(self.client_address[0], []).append(time.time())

    def cookie_flags(self) -> str:
        # Cloudflare terminates HTTPS before forwarding to the local HTTP service.
        return "; Secure" if self.headers.get("X-Forwarded-Proto", "").lower() == "https" else ""

    def public_get(self, path: str) -> bool:
        return path in {"/login.html", "/login.js", "/auth.css"} or path == "/api/auth/status"

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/auth/status":
            self.send_json({"configured": bool(AUTH.usernames()), "authenticated": bool(self.current_user())})
            return
        if not self.public_get(parsed.path) and not self.require_auth(parsed.path):
            return
        if parsed.path in {"/login.html", "/login.js", "/auth.css"}:
            self.serve_file(parsed.path)
            return
        ensure_store_seeded()
        if parsed.path == "/api/products":
            params = parse_qs(parsed.query)
            products = query_products(params)
            total = len(products)
            try:
                page_size = min(max(int(params.get("pageSize", [50])[0]), 10), 100)
            except ValueError:
                page_size = 50
            try:
                page = max(int(params.get("page", [1])[0]), 1)
            except ValueError:
                page = 1
            page_count = max((total + page_size - 1) // page_size, 1)
            page = min(page, page_count)
            start = (page - 1) * page_size
            page_items = refresh_page_items(products[start:start + page_size])
            self.send_json({
                "items": page_items,
                "total": total,
                "page": page,
                "pageSize": page_size,
                "pageCount": page_count,
                "asOf": datetime.now().isoformat(timespec="seconds"),
            })
            return
        if parsed.path == "/api/sync-status":
            self.send_json(SYNC_STATE)
            return
        if parsed.path == "/api/monitors":
            self.send_json({"items": STORE.list_quota_monitors()})
            return
        if parsed.path == "/api/monitor-alerts":
            self.send_json({"items": STORE.pending_quota_alerts()})
            return
        if parsed.path.startswith("/api/products/"):
            product_id = parsed.path.rsplit("/", 1)[-1]
            product = next((p for p in read_products() if p["id"] == product_id), None)
            if product:
                history_status = "cached"
                history_message = "已使用本地缓存"
                key = cache_key(product)
                try:
                    failure = STORE.full_failure(key, HISTORY_FAILURE_COOLDOWN_HOURS)
                    history = local_history(product)
                    if history and not STORE.full_fetch_succeeded(key):
                        STORE.cache_history(
                            key,
                            product.get("issuer", ""),
                            product.get("fundCode") or product.get("productCode", ""),
                            history,
                            full=len(history) > 1,
                        )
                        if len(history) > 1:
                            STORE.mark_full_success(
                                key,
                                product.get("issuer", ""),
                                product.get("fundCode") or product.get("productCode", ""),
                            )
                    if failure:
                        history = history or STORE.cached_history(key) or product.get("navHistory", [])
                        if history:
                            history_status = "cached"
                            history_message = f"已读取本地缓存（{len(history)} 条）；历史净值暂未完整，已暂停重复访问官网"
                        else:
                            history_status = "unavailable"
                            history_message = "暂无本地净值缓存，历史数据暂未获取"
                    elif history and STORE.full_fetch_succeeded(key):
                        history_status = "cached"
                        history_message = "已使用本地历史净值"
                    elif history and len(history) == 1:
                        history_status = "cached"
                        history_message = "已使用本地净值记录"
                    else:
                        history = fetch_history(product)
                        if history:
                            STORE.save_nav_history(product.get("productCode") or product.get("fundCode", ""), history, product.get("source", "官网净值"))
                            is_full_history = len(history) >= MIN_HISTORY_RECORDS
                            STORE.cache_history(
                                key,
                                product.get("issuer", ""),
                                product.get("fundCode") or product.get("productCode", ""),
                                history,
                                full=is_full_history,
                            )
                            if is_full_history:
                                STORE.mark_full_success(key, product.get("issuer", ""), product.get("fundCode") or product.get("productCode", ""))
                                STORE.prune_full_history(CACHE_MAX_PRODUCTS)
                                history_status = "live"
                                history_message = "已从官网更新完整历史"
                            else:
                                STORE.mark_full_failure(
                                    key,
                                    product.get("issuer", ""),
                                    product.get("fundCode") or product.get("productCode", ""),
                                    "官网返回的历史记录不足 30 条",
                                )
                                history_status = "cached"
                                history_message = f"已读取官网返回的 {len(history)} 条净值；历史记录不足 30 条"
                        else:
                            history = history or product.get("navHistory", [])
                            history_status = "unavailable"
                            history_message = "官网暂未返回历史净值，当前显示已缓存的净值"
                except Exception as exc:
                    print(f"[detail] {product_id} failed: {exc}", flush=True)
                    STORE.mark_full_failure(
                        key,
                        product.get("issuer", ""),
                        product.get("fundCode") or product.get("productCode", ""),
                        str(exc),
                    )
                    history = STORE.cached_history(key) or product.get("navHistory", [])
                    if history:
                        history_status = "cached"
                        history_message = f"已读取本地缓存（{len(history)} 条）；历史净值暂未完整"
                    else:
                        history_status = "unavailable"
                        history_message = "暂无本地净值缓存，历史数据暂未获取"
                result = enrich(product, history or product.get("navHistory", []))
                result["historyStatus"] = history_status
                result["historyMessage"] = history_message
                self.send_json(result)
            else:
                self.send_json({"error": "产品不存在"}, 404)
            return
        if parsed.path == "/api/sources":
            runs = {item["source"]: item for item in STORE.source_runs()}
            sources = SourceRegistry().status()
            for source in sources:
                run = runs.get("本地演示数据")
                if run:
                    source["lastRun"] = run["run_at"]
            self.send_json({"items": sources, "runs": list(runs.values())})
            return
        if parsed.path == "/api/source-runs":
            self.send_json({"items": STORE.source_runs()})
            return
        self.serve_file(parsed.path)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/login":
            if self.login_limited():
                self.send_json({"error": "登录尝试过于频繁，请 10 分钟后再试"}, 429)
                return
            body = self.read_json_body()
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            if not AUTH.usernames():
                self.send_json({"error": "尚未配置白名单账号，请先在服务端创建用户"}, 503)
                return
            if not AUTH.authenticate(username, password):
                self.record_login_failure()
                self.send_json({"error": "用户名或密码错误"}, 401)
                return
            token = SESSIONS.create(username)
            self.send_json({"ok": True, "username": username}, headers={
                "Set-Cookie": f"finance_session={token}; Max-Age=86400; Path=/; HttpOnly; SameSite=Strict{self.cookie_flags()}",
            })
            return
        if parsed.path == "/api/logout":
            SESSIONS.delete(self.cookie_token())
            self.send_json({"ok": True}, headers={
                "Set-Cookie": f"finance_session=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict{self.cookie_flags()}",
            })
            return
        if not self.require_auth(parsed.path):
            return
        if parsed.path == "/api/monitors":
            body = self.read_json_body()
            product_code = str(body.get("productCode") or body.get("product_code") or "").strip()
            if not product_code or len(product_code) > 80:
                self.send_json({"error": "请填写有效的宁波银行产品代码"}, 400)
                return
            try:
                threshold = monitor_threshold(body.get("threshold"))
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
                return
            monitor = STORE.save_quota_monitor(
                f"nbcb:{product_code.upper()}",
                "宁波银行",
                product_code,
                str(body.get("productName") or body.get("product_name") or "").strip(),
                str(body.get("sourceUrl") or NingBoCollector.source),
                threshold,
                monitor_interval(body.get("intervalSeconds")),
            )
            self.send_json(monitor, 201)
            return
        if parsed.path.startswith("/api/monitors/") and parsed.path.endswith("/check"):
            monitor_id = parse_monitor_id(parsed.path[:-6], "/api/monitors/")
            monitor = STORE.get_quota_monitor(monitor_id) if monitor_id is not None else None
            if not monitor:
                self.send_json({"error": "监测项不存在"}, 404)
                return
            try:
                result = NingBoCollector().query_quota(monitor["product_code"])
                updated = STORE.record_quota_success(monitor_id, result["quota"], result.get("productName", ""))
                self.send_json({"monitor": updated, "result": result})
            except Exception as exc:
                updated = STORE.record_quota_failure(monitor_id, str(exc))
                self.send_json({"error": str(exc), "monitor": updated}, 502)
            return
        if parsed.path.startswith("/api/monitor-alerts/") and parsed.path.endswith("/ack"):
            alert_id = parse_monitor_id(parsed.path[:-4], "/api/monitor-alerts/")
            if alert_id is None or not STORE.acknowledge_quota_alert(alert_id):
                self.send_json({"error": "告警不存在或已确认"}, 404)
            else:
                self.send_json({"ok": True})
            return
        if parsed.path == "/api/sync":
            started = start_full_sync()
            self.send_json({
                "status": "started" if started else "busy",
                "message": "已开始全量净值更新" if started else "全量净值更新正在进行中",
            }, 202 if started else 409)
            return
        if parsed.path == "/api/sync-latest":
            started = start_latest_sync()
            self.send_json({
                "status": "started" if started else "busy",
                "message": "已开始只更新当前净值" if started else "净值更新正在进行中",
            }, 202 if started else 409)
            return
        self.send_error(404)

    def do_PATCH(self):
        parsed = urlparse(self.path)
        if not self.require_auth(parsed.path):
            return
        monitor_id = parse_monitor_id(parsed.path, "/api/monitors/")
        if monitor_id is None:
            self.send_error(404)
            return
        monitor = STORE.get_quota_monitor(monitor_id)
        if not monitor:
            self.send_json({"error": "监测项不存在"}, 404)
            return
        body = self.read_json_body()
        fields = {}
        if "threshold" in body:
            try:
                fields["threshold"] = monitor_threshold(body["threshold"])
            except ValueError as exc:
                self.send_json({"error": str(exc)}, 400)
                return
        if "intervalSeconds" in body:
            fields["interval_seconds"] = monitor_interval(body["intervalSeconds"])
        if "enabled" in body:
            fields["enabled"] = 1 if bool(body["enabled"]) else 0
        if "productName" in body:
            fields["product_name"] = str(body["productName"] or "").strip()
        updated = STORE.update_quota_monitor(monitor_id, **fields)
        self.send_json(updated)

    def do_DELETE(self):
        parsed = urlparse(self.path)
        if not self.require_auth(parsed.path):
            return
        monitor_id = parse_monitor_id(parsed.path, "/api/monitors/")
        if monitor_id is None or not STORE.delete_quota_monitor(monitor_id):
            self.send_json({"error": "监测项不存在"}, 404)
            return
        self.send_json({"ok": True})

    def serve_file(self, requested: str):
        relative = "index.html" if requested in ("", "/") else requested.lstrip("/")
        candidate = (WEB_DIR / relative).resolve()
        if WEB_DIR not in candidate.parents and candidate != WEB_DIR:
            self.send_error(403)
            return
        if not candidate.is_file():
            self.send_error(404)
            return
        body = candidate.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", mimetypes.guess_type(candidate.name)[0] or "application/octet-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@contextmanager
def configured_server():
    parser = argparse.ArgumentParser(description="智能理财助手 Web 原型")
    parser.add_argument("--host", default=os.getenv("FINANCE_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.getenv("FINANCE_PORT", "8080")))
    args = parser.parse_args()
    with ThreadingHTTPServer((args.host, args.port), Handler, bind_and_activate=False) as httpd:
        # Windows SO_REUSEADDR can let a second server bind the same port.
        if hasattr(socket, "SO_EXCLUSIVEADDRUSE"):
            httpd.allow_reuse_address = False
            httpd.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        httpd.server_bind()
        httpd.server_activate()
        ensure_store_seeded()
        threading.Thread(target=daily_sync_loop, name="daily-sync-scheduler", daemon=True).start()
        threading.Thread(target=quota_monitor_loop, name="quota-monitor", daemon=True).start()
        print(f"Finance Assistant running at http://{args.host}:{args.port}")
        yield httpd


def main():
    with configured_server() as httpd:
        try:
            httpd.serve_forever()
        except KeyboardInterrupt:
            print("\nStopping server")


if __name__ == "__main__":
    main()
