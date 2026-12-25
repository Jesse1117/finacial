from __future__ import annotations

import argparse
import json
import math
import mimetypes
import os
import re
import socket
import sys
import threading
import time
from contextlib import contextmanager
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
from urllib.error import HTTPError

from auth import AuthStore, RegistrationUnavailable, SessionStore
from collectors import JiaoYinCollector, NingBoCollector, PuYinCollector, ZhongYinCollector, normalize_date, post_jiaoyin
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
AUTH_ATTEMPTS: dict[tuple[str, str], list[float]] = {}
LOGIN_LOCK = threading.Lock()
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
QUOTA_MONITOR_LOCK = threading.Lock()
PRODUCT_CACHE_LOCK = threading.Lock()
PRODUCT_LIST_LOCK = threading.Lock()
# Keep one result so successive pages can share the same sorted list.
PRODUCT_LIST_CACHE: tuple[tuple, float, list[dict]] | None = None
NBCB_LOOKUP_CACHE: dict[str, dict | None] = {}
CHINA_TIMEZONE = timezone(timedelta(hours=8))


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
    history = product.get("navHistory") or []
    if product.get("issuer") != "宁波银行":
        history = history + STORE.product_history(product.get("productCode", ""), product.get("fundCode"))
    return normalize_history(history + STORE.cached_history(cache_key(product)))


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
    inception = result.get("inceptionDate")
    try:
        today = datetime.now(CHINA_TIMEZONE).date()
        age = (today - parse_iso(inception)).days if inception else -1
        result["ageDays"] = age if age >= 0 else None
    except ValueError:
        result["ageDays"] = None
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


def add_daily_income(items: list[dict]) -> list[dict]:
    """列表页只读已经落库的净值，绝不在翻页时访问银行官网。"""
    targets = []
    for item in items:
        latest_date = item.get("latestNavDate")
        previous_date = (parse_iso(latest_date) - timedelta(days=1)).isoformat() if latest_date else None
        code = item.get("productCode") if item.get("issuer") != "宁波银行" else None
        targets.append((cache_key(item), code, previous_date))
    previous_values = STORE.unit_nav_on_dates([
        (key, code, day) for key, code, day in targets if day is not None
    ])
    result = []
    for item, (key, _, previous_date) in zip(items, targets):
        previous_nav = previous_values.get((key, previous_date))
        if previous_nav is None and previous_date:
            previous_nav = next(
                (nav.get("unitNav") for nav in reversed(item.get("navHistory") or []) if nav.get("date") == previous_date),
                None,
            )
        latest_nav = item.get("latestNav")
        income = None
        if previous_nav is not None and latest_nav is not None and previous_nav > 0 and latest_nav > 0:
            value = (latest_nav - previous_nav) / previous_nav * 10_000
            if math.isfinite(value):
                income = value
        result.append({**item, "incomePerTenThousand": income})
    return result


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
    key = (filters, revision, datetime.now(CHINA_TIMEZONE).date())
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
    if sort not in {
        "name", "issuer", "riskLevel", "holdingDays", "latestNav", "latestNavDate",
        "annualized7d", "annualized30d", "incomePerTenThousand", "ageDays",
    }:
        sort = "annualized30d"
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

    if sort == "incomePerTenThousand":
        enriched = add_daily_income(enriched)

    text_sort = sort in {"name", "issuer", "riskLevel", "latestNavDate"}

    def sort_value(item: dict):
        value = item.get(sort)
        if value in (None, ""):
            return None
        if text_sort:
            return str(value).casefold()
        try:
            number = float(value)
        except (ValueError, TypeError):
            return None
        return number if math.isfinite(number) else None

    values = [(sort_value(item), item) for item in enriched]
    available = [(value, item) for value, item in values if value is not None]
    available.sort(key=lambda pair: pair[0], reverse=order != "asc")
    return [item for _, item in available] + [item for value, item in values if value is None]


def refresh_all_latest() -> None:
    """由服务端定时更新净值，并为缺少历史的产品按批次补拉。"""
    print("[daily-sync] 开始全量更新", flush=True)
    products = read_products()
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
            written = STORE.cache_latest_batch(records)
            history_written = 0
            cooldown = STORE.issuer_cooldown(collector.issuer, HISTORY_FAILURE_COOLDOWN_HOURS)
            if not cooldown:
                counts = STORE.history_counts(issuer_products)
                targets = [
                    item for item in issuer_products
                    if counts.get(cache_key(item), 0) < MIN_HISTORY_RECORDS
                    and not STORE.full_failure(cache_key(item), HISTORY_FAILURE_COOLDOWN_HOURS)
                ][:HISTORY_BACKFILL_BATCH]
                for index, product in enumerate(targets):
                    if index:
                        time.sleep(history_delay)
                    key = cache_key(product)
                    code = product.get("productCode") or product.get("fundCode", "")
                    fund_code = product.get("fundCode") or code
                    try:
                        history = fetch_history(product)
                        if history:
                            STORE.save_nav_history(code, history, product.get("source", "官网净值"))
                            STORE.cache_history(key, collector.issuer, fund_code, history, full=True)
                            if len(history) >= MIN_HISTORY_RECORDS:
                                STORE.mark_full_success(key, collector.issuer, fund_code)
                            history_written += len(history)
                    except Exception as exc:
                        STORE.mark_full_failure(key, collector.issuer, fund_code, str(exc))
                        print(f"[history-sync] {product.get('id')} failed: {exc}", flush=True)
                        if is_forbidden(exc):
                            STORE.mark_issuer_cooldown(collector.issuer, "历史接口返回 HTTP 403，暂停该机构历史请求")
                            break
            message = f"最新净值写入 {written} 条，历史补拉写入 {history_written} 条"
            STORE.record_run(f"{collector.issuer}每日净值", "success", message, written)
            print(f"[daily-sync] {collector.issuer} {message}", flush=True)
        except Exception as exc:
            STORE.record_run(f"{collector.issuer}每日净值", "failed", f"本次更新失败，保留已落库数据：{exc}", 0)
            print(f"[daily-sync] {collector.issuer} failed: {exc}", flush=True)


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
        try:
            refresh_all_latest()
        except Exception as exc:
            print(f"[daily-sync] 全量更新失败：{exc}", flush=True)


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
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length <= 16_384:
                return {}
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            return body if isinstance(body, dict) else {}
        except ValueError:
            return {}

    def auth_limited(self, action: str) -> bool:
        now = time.time()
        key = (self.client_address[0], action)
        with LOGIN_LOCK:
            attempts = [stamp for stamp in AUTH_ATTEMPTS.get(key, []) if now - stamp < 600]
            AUTH_ATTEMPTS[key] = attempts
            return len(attempts) >= 5

    def record_auth_failure(self, action: str) -> None:
        with LOGIN_LOCK:
            AUTH_ATTEMPTS.setdefault((self.client_address[0], action), []).append(time.time())

    def register(self):
        if self.auth_limited("register"):
            self.send_json({"error": "注册尝试过于频繁，请 10 分钟后再试"}, 429)
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json({"error": "请从登录页提交注册表单"}, 415)
            return
        body = self.read_json_body()
        username, password = body.get("username"), body.get("password")
        if not isinstance(username, str) or not isinstance(password, str):
            self.send_json({"error": "请填写用户名和密码"}, 400)
            return
        try:
            AUTH.register_user(username, password)
        except RegistrationUnavailable as exc:
            self.record_auth_failure("register")
            self.send_json({"error": str(exc)}, 403)
        except ValueError as exc:
            self.send_json({"error": str(exc)}, 400)
        except OSError as exc:
            self.log_error("Failed to update the registration whitelist: %s", exc)
            self.send_json({"error": "暂时无法保存注册信息，请稍后重试"}, 503)
        else:
            self.send_json({"ok": True}, 201)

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
            page_items = products[start:start + page_size]
            if page_items and "incomePerTenThousand" not in page_items[0]:
                page_items = add_daily_income(page_items)
            self.send_json({
                "items": page_items,
                "total": total,
                "page": page,
                "pageSize": page_size,
                "pageCount": page_count,
                "asOf": datetime.now().isoformat(timespec="seconds"),
            })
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
                self.send_json(enrich(product, local_history(product)))
            else:
                self.send_json({"error": "产品不存在"}, 404)
            return
        self.serve_file(parsed.path)

    def do_POST(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/register":
            self.register()
            return
        if parsed.path == "/api/login":
            if self.auth_limited("login"):
                self.send_json({"error": "登录尝试过于频繁，请 10 分钟后再试"}, 429)
                return
            body = self.read_json_body()
            username = str(body.get("username", "")).strip()
            password = str(body.get("password", ""))
            if not AUTH.usernames():
                self.send_json({"error": "尚未配置白名单账号，请先在服务端创建用户"}, 503)
                return
            if not AUTH.authenticate(username, password):
                self.record_auth_failure("login")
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
