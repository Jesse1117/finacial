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
from contextlib import closing, contextmanager
from datetime import date, datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unicodedata import normalize
from urllib.parse import parse_qs, urlparse

from auth import AuthStore, RegistrationUnavailable, SessionStore
from collectors import NingBoCollector, PuYinCollector
from storage import MAX_HOLDING_DAYS, FinanceStore, normalize_nav_date
from update_nav import BOCOM_CATALOG, BOCOM_TAG_CACHE, PUYIN_CHANNEL_CATALOG, SCHRODER_CATALOG, SCHRODER_SEED_CATALOG, cache_key, log_update, read_products as read_nav_products, refresh_all_latest, resolve_puyin_share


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
DEFAULT_SYNC_TIME = "06:00"
DAILY_SYNC_TIME = os.getenv("FINANCE_SYNC_TIME", DEFAULT_SYNC_TIME)
QUOTA_MONITOR_DEFAULT_INTERVAL = int(os.getenv("FINANCE_QUOTA_INTERVAL", "60"))
QUOTA_MONITOR_MIN_INTERVAL = 30
QUOTA_MONITOR_MAX_INTERVAL = 3600
QUOTA_MONITOR_LOCK = threading.Lock()
PRODUCT_CACHE_LOCK = threading.Lock()
PRODUCT_LIST_LOCK = threading.Lock()
# Keep the latest filtered data and sorted result for paging and sort changes.
PRODUCT_DATA_CACHE: tuple[tuple, float, list[dict]] | None = None
PRODUCT_LIST_CACHE: tuple[tuple, float, list[dict]] | None = None
NBCB_LOOKUP_CACHE: dict[str, dict | None] = {}
CHINA_TIMEZONE = timezone(timedelta(hours=8))


def read_products() -> list[dict]:
    return read_nav_products(DB_FILE.parent)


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


def discover_nbcb_product(keyword: str) -> dict | None:
    """Resolve an exact Ningbo Bank directory code once, then use local storage."""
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
    if product:
        save_discovered_product(product)
        product = resolve_puyin_share(product)
    with PRODUCT_CACHE_LOCK:
        NBCB_LOOKUP_CACHE[normalized] = product
    return product


def ensure_store_seeded() -> None:
    with closing(STORE.connect()) as db:
        has_products = db.execute("SELECT 1 FROM products LIMIT 1").fetchone() is not None
    if not has_products:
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


def annualized_return(latest: dict, start: dict | None) -> float | None:
    if not start:
        return None
    elapsed = (parse_iso(latest["date"]) - parse_iso(start["date"])).days
    if elapsed <= 0 or start["unitNav"] <= 0 or latest["unitNav"] <= 0:
        return None
    try:
        value = (latest["unitNav"] / start["unitNav"]) ** (365 / elapsed) - 1
    except OverflowError:
        return None
    return value if math.isfinite(value) else None


def nav_window_dates(day: str | None) -> tuple[str, ...]:
    if not day:
        return ()
    end = parse_iso(day)
    return tuple((end - timedelta(days=days)).isoformat() for days in (7, 30))


def enrich(
    product: dict, history: list[dict] | None = None, include_history: bool = True,
    *, share_metrics: dict | None = None, nav_baselines: dict[tuple[str, str], dict] | None = None,
    share_changes: dict[tuple[str, str], float | None] | None = None,
) -> dict:
    history = normalize_history(history if history is not None else product.get("navHistory", []))
    latest = history[-1] if history else {}
    result = dict(product)
    if include_history:
        result["navHistory"] = history
    else:
        result.pop("navHistory", None)
    nav_date = latest.get("date")
    share_key = (product.get("productCode"), nav_date)
    result["latestNav"] = None if share_metrics else latest.get("unitNav")
    result["latestNavDate"] = None if share_metrics else nav_date
    result["latestCollectedAt"] = None if share_metrics else latest.get("collectedAt")
    result["latestCumulativeNav"] = None if share_metrics else latest.get("cumulativeNav")
    result["dailyReturn"] = None
    result["annualized7d"] = result["annualized30d"] = None
    result["latestDataDate"] = nav_date
    if share_metrics:
        result["shareMetrics"] = share_metrics
        result["latestDataDate"] = share_metrics["date"]
        result["annualized7d"] = share_metrics["annualized7d"]
        result["incomePerTenThousand"] = share_metrics["incomePerTenThousand"]
    else:
        if share_changes and share_key in share_changes:
            result["dailyReturn"] = share_changes[share_key]
        for field, target in zip(("annualized7d", "annualized30d"), nav_window_dates(nav_date)):
            start = next((nav for nav in reversed(history) if nav["date"] <= target), None)
            stored = nav_baselines.get((cache_key(product), target)) if nav_baselines else None
            if stored and (not start or stored["date"] >= start["date"]):
                start = stored
            result[field] = annualized_return(latest, start)
    inception = result.get("inceptionDate")
    try:
        today = datetime.now(CHINA_TIMEZONE).date()
        age = (today - parse_iso(inception)).days if inception else -1
        result["ageDays"] = age if age >= 0 else None
    except ValueError:
        result["ageDays"] = None
    if result["latestDataDate"]:
        age = (date.today() - parse_iso(result["latestDataDate"])).days
        result["freshness"] = "fresh" if age <= 2 else "stale" if age <= 7 else "outdated"
        result["freshnessDays"] = age
    else:
        result["freshness"] = "unknown"
        result["freshnessDays"] = None
    return result


def add_daily_income(items: list[dict]) -> list[dict]:
    """列表页只读已经落库的净值，绝不在翻页时访问银行官网。"""
    targets = []
    for item in items:
        latest_date = item.get("latestNavDate") if "incomePerTenThousand" not in item else None
        previous_date = (parse_iso(latest_date) - timedelta(days=1)).isoformat() if latest_date else None
        code = item.get("productCode") if item.get("issuer") != "宁波银行" else None
        targets.append((cache_key(item), code, previous_date))
    previous_values = STORE.unit_nav_on_dates([
        (key, code, day) for key, code, day in targets if day is not None
    ])
    result = []
    for item, (key, _, previous_date) in zip(items, targets):
        if "incomePerTenThousand" in item:
            result.append(item)
            continue
        previous_nav = previous_values.get((key, previous_date))
        if previous_nav is None and previous_date:
            previous_nav = next(
                (nav.get("unitNav") for nav in reversed(item.get("navHistory") or []) if nav.get("date") == previous_date),
                None,
            )
        latest_nav = item.get("latestNav")
        income = None
        if previous_nav is not None and latest_nav is not None and previous_nav > 0 and latest_nav > 0:
            value = (latest_nav - previous_nav) * 10_000
            if math.isfinite(value):
                income = value
        result.append({**item, "incomePerTenThousand": income})
    return result


def add_since_inception_returns(items: list[dict]) -> list[dict]:
    dates = []
    requests = []
    for item in items:
        try:
            inception = parse_iso(item["inceptionDate"])
            elapsed = (parse_iso(item["latestNavDate"]) - inception).days
        except (KeyError, TypeError, ValueError):
            inception, elapsed = None, 0
        dates.append((inception, elapsed))
        if elapsed > 0:
            code = item.get("productCode") if item.get("issuer") != "宁波银行" else None
            requests.append((cache_key(item), code, inception.isoformat()))

    initial_values = STORE.unit_nav_on_dates(requests)
    result = []
    for item, (inception, elapsed) in zip(items, dates):
        value = None
        if elapsed > 0:
            day = inception.isoformat()
            initial = initial_values.get((cache_key(item), day))
            if initial is None:
                initial = next((nav.get("unitNav") for nav in item.get("navHistory", []) if nav["date"] == day), None)
            latest = item.get("latestNav")
            if initial is not None and latest is not None and initial > 0 and latest > 0:
                try:
                    annualized = (latest / initial) ** (365 / elapsed) - 1
                    if math.isfinite(annualized):
                        value = annualized
                except OverflowError:
                    pass
        published = item.get("publishedInceptionReturn")
        if isinstance(published, dict) and published.get("date") == item.get("latestNavDate"):
            reported = published.get("value")
            if isinstance(reported, (int, float)) and math.isfinite(reported):
                value = reported
        result.append({**item, "annualizedSinceInception": value})
    return result


def product_data_revision() -> tuple:
    revisions = []
    paths = (DATA_FILE, DISCOVERED_PRODUCTS_FILE, DB_FILE.parent / SCHRODER_SEED_CATALOG,
             DB_FILE.parent / SCHRODER_CATALOG, DB_FILE.parent / BOCOM_CATALOG,
             DB_FILE.parent / BOCOM_TAG_CACHE, DB_FILE.parent / PUYIN_CHANNEL_CATALOG,
             DB_FILE, DB_FILE.with_name(DB_FILE.name + "-wal"))
    for path in paths:
        try:
            stat = path.stat()
            revisions.append((stat.st_ino, stat.st_mtime_ns, stat.st_size))
        except FileNotFoundError:
            revisions.append(None)
    return tuple(revisions)


def query_products(params: dict[str, list[str]]) -> list[dict]:
    global PRODUCT_DATA_CACHE, PRODUCT_LIST_CACHE
    filters = tuple(params.get(key, [default])[0] for key, default in (
        ("issuer", ""), ("risk", ""), ("keyword", ""), ("maxHoldingDays", ""),
    ))
    sort, order = product_sort(params)
    ward_first = "sort" not in params
    revision = product_data_revision()
    data_key = (filters, revision, datetime.now(CHINA_TIMEZONE).date(), date.today())
    key = (data_key, sort, order, ward_first)
    with PRODUCT_LIST_LOCK:
        cached = PRODUCT_LIST_CACHE
        now = time.monotonic()
        if cached and cached[0] == key and now < cached[1]:
            return cached[2]
        data = PRODUCT_DATA_CACHE

    if not data or data[0] != data_key or now >= data[1]:
        products = build_product_results(params)
        data = (data_key, time.monotonic() + 120, products)
        # An exact-code lookup can add a product to the catalog.
        if products and product_data_revision() == revision:
            with PRODUCT_LIST_LOCK:
                PRODUCT_DATA_CACHE = data
    ordered = sort_product_results(data[2], sort, order, ward_first=ward_first)
    with PRODUCT_LIST_LOCK:
        if data is PRODUCT_DATA_CACHE:
            PRODUCT_LIST_CACHE = (key, data[1], ordered)
    return ordered


def normalize_search(text: str) -> str:
    return normalize("NFKC", text).casefold()


def fuzzy_contains(text: str, query: str) -> bool:
    """按字符顺序匹配，允许关键词字符之间隔着其他字符。"""
    position = 0
    for character in query:
        position = text.find(character, position)
        if position < 0:
            return False
        position += 1
    return True


def matches_keyword(product: dict, terms: list[str]) -> bool:
    fields = [
        normalize_search(str(product.get(field) or ""))
        for field in ("name", "shortName", "issuer", "productCode", "fundCode", "registrationCode", "bank", "managerName")
    ]
    return all(any(fuzzy_contains(field, term) for field in fields) for term in terms)


def build_product_results(params: dict[str, list[str]]) -> list[dict]:
    catalog = read_products()
    products = catalog
    issuer = params.get("issuer", [""])[0]
    risk = params.get("risk", [""])[0]
    raw_keyword = normalize_search(params.get("keyword", [""])[0]).strip()
    terms = raw_keyword.split()
    max_days_raw = params.get("maxHoldingDays", [""])[0]
    if issuer:
        products = [item for item in products if item["issuer"] == issuer]
    if risk:
        products = [item for item in products if item["riskLevel"] == risk]
    if terms:
        products = [item for item in products if matches_keyword(item, terms)]
    if max_days_raw:
        try:
            max_days = int(max_days_raw)
            products = [item for item in products if item["holdingDays"] <= max_days]
        except ValueError:
            pass

    # Look up new codes only. Filters can hide a share already in the catalog.
    if (
        not products and issuer in ("", "宁波银行", PuYinCollector.issuer)
        and re.fullmatch(r"\d{10}", raw_keyword)
        and not any(
            raw_keyword == item.get(field)
            for item in catalog
            for field in ("productCode", "saleCode", "nbcbSaleCode")
        )
    ):
        discovered = discover_nbcb_product(raw_keyword)
        if discovered and (not issuer or discovered["issuer"] == issuer):
            try:
                within_holding_limit = not max_days_raw or discovered.get("holdingDays", 0) <= int(max_days_raw)
            except ValueError:
                within_holding_limit = True
            if (not risk or discovered.get("riskLevel") == risk) and within_holding_limit:
                products.append(discovered)

    keys = {cache_key(item) for item in products}
    latest_map = STORE.latest_cache_map(keys)
    metrics_map = STORE.share_metrics_map(keys)
    snapshots = []
    targets = []
    share_targets = set()
    for item in products:
        key = cache_key(item)
        latest = latest_map.get(key)
        history = normalize_history(item.get("navHistory"))
        if latest:
            history.append(latest)
        if history and key not in metrics_map:
            day = max(nav["date"] for nav in history)
            code = item.get("productCode") if item.get("issuer") != "宁波银行" else None
            targets.extend((key, code, target) for target in nav_window_dates(day))
            if code:
                share_targets.add((code, day))
        snapshots.append((item, key, history))
    baselines = STORE.nav_at_or_before_dates(targets) if targets else {}
    changes = STORE.share_nav_changes(share_targets)
    return [enrich(item, history=history, share_metrics=metrics_map.get(key), nav_baselines=baselines, share_changes=changes)
            for item, key, history in snapshots]


def product_sort(params: dict[str, list[str]]) -> tuple[str, str]:
    sort = params.get("sort", ["annualized30d"])[0]
    if sort not in {
        "name", "issuer", "bank", "riskLevel", "holdingDays", "latestNav", "latestNavDate",
        "annualized7d", "annualized30d", "annualizedSinceInception", "incomePerTenThousand", "dailyReturn", "ageDays",
    }:
        sort = "annualized30d"
    return sort, params.get("order", ["desc"])[0]


def sort_product_results(enriched: list[dict], sort: str, order: str, *, ward_first: bool = False) -> list[dict]:
    if sort == "incomePerTenThousand":
        enriched = add_daily_income(enriched)
    elif sort == "annualizedSinceInception":
        enriched = add_since_inception_returns(enriched)

    text_sort = sort in {"name", "issuer", "bank", "riskLevel", "latestNavDate"}

    def sort_value(item: dict):
        value = item.get("latestDataDate" if sort == "latestNavDate" else sort)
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
    ordered = [item for _, item in available] + [item for value, item in values if value is None]
    if ward_first:
        ordered.sort(key=lambda item: "沃德优选" not in (item.get("bocomTags") or []))
    return ordered


def daily_sync_loop() -> None:
    while True:
        now = datetime.now()
        try:
            hour, minute = (int(part) for part in DAILY_SYNC_TIME.split(":", 1))
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        except (ValueError, TypeError):
            hour, minute = map(int, DEFAULT_SYNC_TIME.split(":"))
            target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= now:
            target += timedelta(days=1)
        log_update(f"[daily-sync] 下次最新净值更新：{target:%Y-%m-%d %H:%M}（服务器本机时间）")
        time.sleep((target - now).total_seconds())
        try:
            while refresh_all_latest(DB_FILE) == 2:
                time.sleep(60)
        except Exception as exc:
            log_update(f"[daily-sync] 最新净值更新失败：{exc}")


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
            if any("incomePerTenThousand" not in item for item in page_items):
                page_items = add_daily_income(page_items)
            if page_items and "annualizedSinceInception" not in page_items[0]:
                page_items = add_since_inception_returns(page_items)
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
                key = cache_key(product)
                history = local_history(product)
                metrics = STORE.share_metrics_map({key}).get(key)
                code = product.get("productCode")
                changes = STORE.share_nav_changes(
                    {(code, history[-1]["date"])} if history and code and not metrics and product["issuer"] != "宁波银行" else set()
                )
                item = enrich(product, history, share_metrics=metrics, share_changes=changes)
                self.send_json(add_since_inception_returns([item])[0])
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
