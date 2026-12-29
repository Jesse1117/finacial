from __future__ import annotations

import csv
import json
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path


MAX_HOLDING_DAYS = 30
BOCOM_SHARE_NAV_SOURCE = "交通银行公开产品页"
SQLITE_BUSY_TIMEOUT_SECONDS = 30
LEGACY_NAV_DATE = """(
    nav_date NOT GLOB '[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]'
    OR nav_date < '0001-01-01'
    OR date(nav_date, '+0 days') IS NOT nav_date
)"""


SCHEMA = """
CREATE TABLE IF NOT EXISTS products (
  id TEXT PRIMARY KEY,
  product_code TEXT NOT NULL UNIQUE,
  name TEXT NOT NULL,
  short_name TEXT NOT NULL DEFAULT '',
  issuer TEXT NOT NULL,
  bank TEXT NOT NULL DEFAULT '',
  risk_level TEXT NOT NULL DEFAULT '',
  operation_mode TEXT NOT NULL DEFAULT '',
  holding_days INTEGER NOT NULL DEFAULT 0,
  currency TEXT NOT NULL DEFAULT '人民币',
  inception_date TEXT,
  source TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nav_history (
  product_code TEXT NOT NULL,
  nav_date TEXT NOT NULL,
  unit_nav REAL NOT NULL,
  cumulative_nav REAL,
  daily_return REAL,
  source TEXT NOT NULL DEFAULT '',
  collected_at TEXT NOT NULL,
  PRIMARY KEY (product_code, nav_date),
  FOREIGN KEY (product_code) REFERENCES products(product_code)
);
CREATE TABLE IF NOT EXISTS source_runs (
  source TEXT PRIMARY KEY,
  status TEXT NOT NULL,
  message TEXT NOT NULL,
  run_at TEXT NOT NULL,
  imported_count INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS source_cooldowns (
  issuer TEXT PRIMARY KEY,
  blocked_at TEXT NOT NULL,
  message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS nav_cache (
  cache_key TEXT NOT NULL,
  nav_date TEXT NOT NULL,
  unit_nav REAL NOT NULL,
  cumulative_nav REAL,
  collected_at TEXT NOT NULL,
  PRIMARY KEY (cache_key, nav_date)
);
CREATE TABLE IF NOT EXISTS nav_cache_meta (
  cache_key TEXT PRIMARY KEY,
  issuer TEXT NOT NULL,
  fund_code TEXT NOT NULL,
  latest_fetched_at TEXT,
  full_fetched_at TEXT,
  full_failed_at TEXT,
  full_failure_message TEXT,
  last_accessed_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS share_metrics (
  cache_key TEXT PRIMARY KEY,
  performance_date TEXT NOT NULL,
  income_per_ten_thousand REAL,
  annualized_7d REAL
);
CREATE TABLE IF NOT EXISTS quota_monitors (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  product_key TEXT NOT NULL UNIQUE,
  issuer TEXT NOT NULL DEFAULT '宁波银行',
  product_code TEXT NOT NULL,
  product_name TEXT NOT NULL DEFAULT '',
  source_url TEXT NOT NULL DEFAULT '',
  threshold REAL NOT NULL,
  interval_seconds INTEGER NOT NULL DEFAULT 60,
  enabled INTEGER NOT NULL DEFAULT 1,
  last_quota REAL,
  last_checked_at TEXT,
  last_success_at TEXT,
  last_alerted_at TEXT,
  alert_active INTEGER NOT NULL DEFAULT 0,
  last_error TEXT NOT NULL DEFAULT '',
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS quota_alerts (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  monitor_id INTEGER NOT NULL,
  quota REAL NOT NULL,
  threshold REAL NOT NULL,
  message TEXT NOT NULL,
  created_at TEXT NOT NULL,
  acknowledged_at TEXT,
  FOREIGN KEY (monitor_id) REFERENCES quota_monitors(id)
);
CREATE INDEX IF NOT EXISTS idx_quota_alerts_pending ON quota_alerts(acknowledged_at, id);
"""


def normalize_nav_date(value: object) -> str | None:
    """统一官网和历史导入中常见的净值日期格式。"""
    if value in (None, ""):
        return None
    text = str(value).split("T", 1)[0].split(".", 1)[0].replace("/", "-")
    if len(text) == 8 and text.isdigit():
        return f"{text[:4]}-{text[4:6]}-{text[6:]}"
    return text[:10]


def nav_sort_key(item: dict) -> tuple[datetime, str]:
    value = normalize_nav_date(item.get("date"))
    try:
        parsed = datetime.strptime(value or "", "%Y-%m-%d")
    except ValueError:
        parsed = datetime.min
    return parsed, str(item.get("collectedAt") or "")


class FinanceStore:
    def __init__(self, db_path: Path):
        self.db_path = db_path
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with closing(self.connect()) as db, db:
            mode = db.execute("PRAGMA journal_mode").fetchone()[0]
            if mode != "wal":
                mode = db.execute("PRAGMA journal_mode=WAL").fetchone()[0]
            if mode != "wal":
                raise sqlite3.OperationalError("无法为净值数据库启用 WAL 模式")
            db.executescript("BEGIN IMMEDIATE;\n" + SCHEMA)
            db.execute(f"CREATE INDEX IF NOT EXISTS idx_nav_cache_legacy_date ON nav_cache(cache_key) WHERE {LEGACY_NAV_DATE}")
            columns = {row[1] for row in db.execute("PRAGMA table_info(nav_cache_meta)").fetchall()}
            if "full_failed_at" not in columns:
                db.execute("ALTER TABLE nav_cache_meta ADD COLUMN full_failed_at TEXT")
            if "full_failure_message" not in columns:
                db.execute("ALTER TABLE nav_cache_meta ADD COLUMN full_failure_message TEXT")

    def connect(self):
        db = sqlite3.connect(self.db_path, timeout=SQLITE_BUSY_TIMEOUT_SECONDS)
        db.row_factory = sqlite3.Row
        return db

    def prune_long_holding_products(self, catalog: list[dict]) -> int:
        """Delete products above the holding limit and their net values atomically."""
        excluded = [item for item in catalog if item["holdingDays"] > MAX_HOLDING_DAYS]
        retained = [item for item in catalog if item["holdingDays"] <= MAX_HOLDING_DAYS]
        retained_codes = {code for item in retained for code in (item.get("productCode"), item.get("fundCode")) if code}
        retained_keys = {
            f'{item.get("issuer", "")}:{code}'
            for item in retained for code in (item.get("productCode"), item.get("fundCode")) if code
        }
        with closing(self.connect()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            long_rows = db.execute("SELECT issuer, product_code FROM products WHERE holding_days > ?", (MAX_HOLDING_DAYS,))
            targets = {(row["issuer"], row["product_code"]) for row in long_rows}
            cache_keys = {f"{issuer}:{code}" for issuer, code in targets}
            history_codes = {code for _, code in targets}
            for item in excluded:
                issuer = item.get("issuer", "")
                code = str(item.get("productCode") or item["fundCode"]).strip()
                fund_code = str(item.get("fundCode") or code).strip()
                targets.add((issuer, code))
                cache_keys.update((f"{issuer}:{code}", f"{issuer}:{fund_code}"))
                history_codes.update((code, fund_code))

            deleted = db.executemany("DELETE FROM products WHERE issuer = ? AND product_code = ?", targets).rowcount
            db.executemany(
                """DELETE FROM nav_history WHERE product_code = ?
                   AND NOT EXISTS (SELECT 1 FROM products WHERE product_code = nav_history.product_code)""",
                ((code,) for code in history_codes - retained_codes),
            )
            surviving_keys = {f'{row["issuer"]}:{row["product_code"]}' for row in db.execute("SELECT issuer, product_code FROM products")}
            cache_targets = [(key,) for key in cache_keys - retained_keys - surviving_keys]
            db.executemany("DELETE FROM nav_cache WHERE cache_key = ?", cache_targets)
            db.executemany("DELETE FROM nav_cache_meta WHERE cache_key = ?", cache_targets)
            db.executemany("DELETE FROM share_metrics WHERE cache_key = ?", cache_targets)
        return deleted

    def import_products(self, products: list[dict], source: str = "导入文件") -> int:
        now = datetime.now().isoformat(timespec="seconds")
        count = 0
        with closing(self.connect()) as db, db:
            for item in products:
                item = normalize_product(item)
                days = int(item.get("holdingDays") or item.get("holding_days") or 0)
                if days > MAX_HOLDING_DAYS:
                    continue
                code = str(item.get("productCode") or item.get("product_code") or "").strip()
                name = str(item.get("name") or item.get("prodName") or "").strip()
                if not code or not name:
                    continue
                db.execute(
                    """INSERT INTO products
                    (id, product_code, name, short_name, issuer, bank, risk_level,
                     operation_mode, holding_days, currency, inception_date, source,
                     source_url, updated_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(product_code) DO UPDATE SET
                     name=excluded.name, short_name=excluded.short_name,
                     issuer=excluded.issuer, bank=excluded.bank,
                     risk_level=excluded.risk_level, operation_mode=excluded.operation_mode,
                     holding_days=excluded.holding_days, currency=excluded.currency,
                     inception_date=excluded.inception_date, source=excluded.source,
                     source_url=excluded.source_url, updated_at=excluded.updated_at""",
                    (
                        str(item.get("id") or code), code, name,
                        item.get("shortName") or item.get("short_name") or name,
                        item.get("issuer") or item.get("orgName") or "",
                        item.get("bank") or item.get("distributor") or "",
                        item.get("riskLevel") or item.get("risk_level") or "",
                        item.get("operationMode") or item.get("operation_mode") or "",
                        days,
                        item.get("currency") or "人民币", item.get("inceptionDate") or item.get("inception_date"),
                        item.get("source") or source, item.get("sourceUrl") or "", now,
                    ),
                )
                for nav in item.get("navHistory", []):
                    self._insert_nav(db, code, nav, item.get("source") or source, now)
                count += 1
            db.execute(
                "INSERT INTO source_runs(source,status,message,run_at,imported_count) VALUES(?,?,?,?,?) "
                "ON CONFLICT(source) DO UPDATE SET status=excluded.status,message=excluded.message,"
                "run_at=excluded.run_at,imported_count=excluded.imported_count",
                (source, "success", "导入完成", now, count),
            )
        return count

    @staticmethod
    def _insert_nav(db, product_code: str, nav: dict, source: str, now: str):
        nav_date = normalize_nav_date(nav.get("date") or nav.get("navDate") or nav.get("nav_date"))
        unit_nav = nav.get("unitNav") or nav.get("unit_nav")
        if not nav_date or unit_nav in (None, ""):
            return
        db.execute(
            """INSERT INTO nav_history(product_code,nav_date,unit_nav,cumulative_nav,daily_return,source,collected_at)
               VALUES(?,?,?,?,?,?,?) ON CONFLICT(product_code,nav_date) DO UPDATE SET
               unit_nav=excluded.unit_nav,cumulative_nav=excluded.cumulative_nav,
               daily_return=excluded.daily_return,source=excluded.source,collected_at=excluded.collected_at""",
            (product_code, nav_date, float(unit_nav), nav.get("cumulativeNav"), nav.get("dailyReturn"), source, nav.get("collectedAt") or now),
        )

    def source_runs(self) -> list[dict]:
        with closing(self.connect()) as db, db:
            return [dict(row) for row in db.execute("SELECT * FROM source_runs ORDER BY source").fetchall()]

    def save_nav(self, product_code: str, nav: dict, source: str = "官网净值") -> None:
        """写入一条净值，按产品和净值日去重。"""
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            self._insert_nav(db, product_code, nav, source, now)

    def save_nav_history(self, product_code: str, history: list[dict], source: str = "官网净值") -> None:
        """写入一组净值，保留已有日期并更新同日数据。"""
        if not history:
            return
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            for nav in history:
                self._insert_nav(db, product_code, nav, source, now)

    def cache_latest_batch(self, records: list[tuple[str, str, str, str, dict]]) -> int:
        """批量写入各产品最新净值，避免每日同步为每个产品单独开连接。"""
        if not records:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        written = 0
        with closing(self.connect()) as db, db:
            for cache_key, issuer, product_code, fund_code, nav in records:
                nav_date = normalize_nav_date(nav.get("date"))
                unit_nav = nav.get("unitNav")
                if not nav_date or unit_nav in (None, ""):
                    continue
                collected_at = nav.get("collectedAt") or now
                db.execute(
                    """INSERT INTO nav_cache(cache_key,nav_date,unit_nav,cumulative_nav,collected_at)
                       VALUES(?,?,?,?,?) ON CONFLICT(cache_key,nav_date) DO UPDATE SET
                       unit_nav=excluded.unit_nav,cumulative_nav=excluded.cumulative_nav,collected_at=excluded.collected_at""",
                    (cache_key, nav_date, float(unit_nav), nav.get("cumulativeNav"), collected_at),
                )
                db.execute(
                    """INSERT INTO nav_cache_meta(cache_key,issuer,fund_code,latest_fetched_at,last_accessed_at)
                       VALUES(?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                       issuer=excluded.issuer,fund_code=excluded.fund_code,
                       latest_fetched_at=excluded.latest_fetched_at,last_accessed_at=excluded.last_accessed_at""",
                    (cache_key, issuer, fund_code, now, now),
                )
                self._insert_nav(db, product_code, nav, nav.get("source") or f"{issuer}每日净值", now)
                db.execute("DELETE FROM share_metrics WHERE cache_key = ? AND performance_date <= ?", (cache_key, nav_date))
                written += 1
        return written

    def save_share_metrics(self, cache_key: str, metrics: dict) -> None:
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT INTO share_metrics VALUES (?, ?, ?, ?)
                   ON CONFLICT(cache_key) DO UPDATE SET
                   performance_date=excluded.performance_date,
                   income_per_ten_thousand=excluded.income_per_ten_thousand,
                   annualized_7d=excluded.annualized_7d
                   WHERE excluded.performance_date >= share_metrics.performance_date""",
                (cache_key, metrics["date"], metrics.get("incomePerTenThousand"), metrics.get("annualized7d")),
            )

    def share_metrics_map(self, cache_keys: set[str]) -> dict[str, dict]:
        keys = list(cache_keys)
        metrics = {}
        with closing(self.connect()) as db:
            for start in range(0, len(keys), 500):
                batch = keys[start:start + 500]
                placeholders = ", ".join("?" for _ in batch)
                for row in db.execute(f"SELECT * FROM share_metrics WHERE cache_key IN ({placeholders})", batch):
                    metrics[row["cache_key"]] = {
                        "date": row["performance_date"],
                        "incomePerTenThousand": row["income_per_ten_thousand"],
                        "annualized7d": row["annualized_7d"],
                    }
        return metrics

    def latest_cache_map(self, cache_keys: set[str] | None = None) -> dict[str, dict]:
        if cache_keys is not None and not cache_keys:
            return {}
        latest = {}
        ranks = {}
        with closing(self.connect()) as db:
            db.execute("BEGIN")
            keys = list(cache_keys) if cache_keys is not None else [
                row[0] for row in db.execute("SELECT DISTINCT cache_key FROM nav_cache")
            ]
            legacy = {row[0] for row in db.execute(f"SELECT DISTINCT cache_key FROM nav_cache WHERE {LEGACY_NAV_DATE}")}
            for offset in range(0, len(keys), 400):
                batch = keys[offset:offset + 400]
                placeholders = ", ".join("(?, ?)" for _ in batch)
                rows = db.execute(
                    f"""WITH targets(cache_key, legacy) AS (VALUES {placeholders})
                        SELECT nav.cache_key, nav.nav_date, nav.unit_nav, nav.cumulative_nav, nav.collected_at
                        FROM targets JOIN nav_cache AS nav ON nav.cache_key = targets.cache_key
                        WHERE targets.legacy = 1
                        UNION ALL
                        SELECT nav.cache_key, nav.nav_date, nav.unit_nav, nav.cumulative_nav, nav.collected_at
                        FROM targets JOIN nav_cache AS nav ON nav.rowid = (
                            SELECT rowid FROM nav_cache
                            WHERE cache_key = targets.cache_key ORDER BY nav_date DESC LIMIT 1
                        )
                        WHERE targets.legacy = 0""",
                    [value for key in batch for value in (key, int(key in legacy))],
                )
                for row in rows:
                    key = row["cache_key"]
                    item = {
                        "date": normalize_nav_date(row["nav_date"]), "unitNav": row["unit_nav"],
                        "cumulativeNav": row["cumulative_nav"], "collectedAt": row["collected_at"],
                    }
                    if key not in legacy:
                        latest[key] = item
                        continue
                    rank = nav_sort_key(item)
                    if key not in ranks or rank > ranks[key]:
                        ranks[key] = rank
                        latest[key] = item
        return latest

    def history_counts(self, products: list[dict]) -> dict[str, int]:
        """统计每个产品本地已有的净值日期数量，供同步任务决定是否补历史。"""
        if not products:
            return {}
        product_codes = {str(item.get("productCode")) for item in products if item.get("productCode")}
        cache_keys = {f'{item.get("issuer", "")}:{item.get("fundCode") or item.get("productCode")}' for item in products}
        code_counts: dict[str, int] = {}
        cache_counts: dict[str, int] = {}
        with closing(self.connect()) as db, db:
            history_rows = db.execute("SELECT product_code,nav_date FROM nav_history").fetchall()
            cache_rows = db.execute("SELECT cache_key,nav_date FROM nav_cache").fetchall()
        code_dates: dict[str, set[str | None]] = {}
        for row in history_rows:
            code_dates.setdefault(row["product_code"], set()).add(normalize_nav_date(row["nav_date"]))
        cache_dates: dict[str, set[str | None]] = {}
        for row in cache_rows:
            cache_dates.setdefault(row["cache_key"], set()).add(normalize_nav_date(row["nav_date"]))
        code_counts = {key: len(values) for key, values in code_dates.items()}
        cache_counts = {key: len(values) for key, values in cache_dates.items()}
        result = {}
        for item in products:
            key = f'{item.get("issuer", "")}:{item.get("fundCode") or item.get("productCode")}'
            code_count = code_counts.get(str(item.get("productCode")), 0)
            cache_count = cache_counts.get(key, 0)
            result[key] = max(code_count, cache_count)
        return result

    def record_run(self, source: str, status: str, message: str, imported_count: int = 0) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT INTO source_runs(source,status,message,run_at,imported_count) VALUES(?,?,?,?,?)
                   ON CONFLICT(source) DO UPDATE SET status=excluded.status,message=excluded.message,
                   run_at=excluded.run_at,imported_count=excluded.imported_count""",
                (source, status, message, now, imported_count),
            )

    def mark_issuer_cooldown(self, issuer: str, message: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT INTO source_cooldowns(issuer,blocked_at,message) VALUES(?,?,?)
                   ON CONFLICT(issuer) DO UPDATE SET blocked_at=excluded.blocked_at,message=excluded.message""",
                (issuer, now, message[:500]),
            )

    def issuer_cooldown(self, issuer: str, cooldown_hours: int = 30) -> dict | None:
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT blocked_at,message FROM source_cooldowns WHERE issuer=?", (issuer,)).fetchone()
        if not row:
            return None
        try:
            blocked_at = datetime.fromisoformat(row[0])
        except ValueError:
            return None
        if (datetime.now() - blocked_at).total_seconds() >= cooldown_hours * 3600:
            return None
        return {"blockedAt": row[0], "message": row[1]}

    def product_history(self, product_code: str, fallback_code: str | None = None) -> list[dict]:
        codes = [code for code in (product_code, fallback_code) if code]
        if not codes:
            return []
        placeholders = ",".join("?" for _ in codes)
        with closing(self.connect()) as db, db:
            rows = db.execute(
                f"SELECT nav_date,unit_nav,cumulative_nav,collected_at FROM nav_history "
                f"WHERE product_code IN ({placeholders}) ORDER BY nav_date",
                codes,
            ).fetchall()
        history = [
            {"date": normalize_nav_date(row["nav_date"]), "unitNav": row["unit_nav"], "cumulativeNav": row["cumulative_nav"], "collectedAt": row["collected_at"]}
            for row in rows
        ]
        return sorted(history, key=nav_sort_key)

    def unit_nav_on_dates(self, requests: list[tuple[str, str | None, str]]) -> dict[tuple[str, str], float]:
        if not requests:
            return {}
        result = {}
        batch_size = 300
        with closing(self.connect()) as db:
            for offset in range(0, len(requests), batch_size):
                batch = requests[offset:offset + batch_size]
                placeholders = ",".join("(?,?,?)" for _ in batch)
                rows = db.execute(
                    f"""WITH targets(cache_key, product_code, nav_date) AS (VALUES {placeholders})
                        SELECT targets.cache_key, targets.nav_date, COALESCE(cache.unit_nav, history.unit_nav) AS unit_nav
                        FROM targets
                        LEFT JOIN nav_cache AS cache
                          ON cache.cache_key = targets.cache_key AND cache.nav_date = targets.nav_date
                        LEFT JOIN nav_history AS history
                          ON history.product_code = targets.product_code AND history.nav_date = targets.nav_date""",
                    [value for request in batch for value in request],
                )
                result.update({(row["cache_key"], row["nav_date"]): row["unit_nav"]
                               for row in rows if row["unit_nav"] is not None})
        return result

    def nav_at_or_before_dates(
        self, requests: list[tuple[str, str | None, str]],
    ) -> dict[tuple[str, str], dict]:
        """Find the closest stored NAV on or before each requested date."""
        result = {}
        batch_size = 300
        with closing(self.connect()) as db:
            for offset in range(0, len(requests), batch_size):
                batch = requests[offset:offset + batch_size]
                placeholders = ",".join("(?,?,?)" for _ in batch)
                rows = db.execute(
                    f"""WITH targets(cache_key, product_code, target_date) AS (VALUES {placeholders})
                        SELECT t.cache_key, t.target_date, c.nav_date AS cache_date, c.unit_nav AS cache_nav,
                               h.nav_date AS history_date, h.unit_nav AS history_nav
                        FROM targets AS t
                        LEFT JOIN nav_cache AS c ON c.rowid = (
                            SELECT rowid FROM nav_cache WHERE cache_key = t.cache_key AND nav_date <= t.target_date
                            ORDER BY nav_date DESC LIMIT 1
                        )
                        LEFT JOIN nav_history AS h ON h.rowid = (
                            SELECT rowid FROM nav_history WHERE product_code = t.product_code AND nav_date <= t.target_date
                            ORDER BY nav_date DESC LIMIT 1
                        )""",
                    [value for request in batch for value in request],
                )
                for row in rows:
                    cache_date = row["cache_date"] or ""
                    history_date = row["history_date"] or ""
                    if cache_date and cache_date >= history_date:
                        result[row["cache_key"], row["target_date"]] = {"date": cache_date, "unitNav": row["cache_nav"]}
                    elif history_date:
                        result[row["cache_key"], row["target_date"]] = {"date": history_date, "unitNav": row["history_nav"]}
        return result

    def share_nav_changes(self, requests: set[tuple[str, str]]) -> dict[tuple[str, str], float | None]:
        """Return disclosed changes for dates stored from the bank share page."""
        if not requests:
            return {}
        changes = {}
        keys = list(requests)
        with closing(self.connect()) as db:
            for offset in range(0, len(keys), 400):
                batch = keys[offset:offset + 400]
                placeholders = ",".join("(?,?)" for _ in batch)
                rows = db.execute(
                    f"""WITH targets(product_code, nav_date) AS (VALUES {placeholders})
                        SELECT h.product_code, h.nav_date, h.daily_return
                        FROM targets AS t JOIN nav_history AS h
                            ON h.product_code = t.product_code AND h.nav_date = t.nav_date
                        WHERE h.source = ?""",
                    [*(value for key in batch for value in key), BOCOM_SHARE_NAV_SOURCE],
                )
                changes.update({(row["product_code"], row["nav_date"]): row["daily_return"] for row in rows})
        return changes

    def mark_full_success(self, cache_key: str, issuer: str, fund_code: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT INTO nav_cache_meta(cache_key,issuer,fund_code,full_fetched_at,last_accessed_at)
                   VALUES(?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                   issuer=excluded.issuer,fund_code=excluded.fund_code,
                   full_fetched_at=excluded.full_fetched_at,full_failed_at=NULL,
                   full_failure_message=NULL,last_accessed_at=excluded.last_accessed_at""",
                (cache_key, issuer, fund_code, now, now),
            )

    def full_fetch_succeeded(self, cache_key: str) -> bool:
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT full_fetched_at FROM nav_cache_meta WHERE cache_key=?", (cache_key,)).fetchone()
        return bool(row and row[0])

    def cache_history(
        self, cache_key: str, issuer: str, fund_code: str, history: list[dict], full: bool = False,
        *, product_code: str | None = None, source: str = "官网净值", mark_full: bool = True,
        replace_share_metrics: bool = False, skip_covered_history: bool = False,
    ) -> int:
        """Write NAV rows and return the number actually stored."""
        if not history:
            return 0
        now = datetime.now().isoformat(timespec="seconds")
        values = history if full else history[-1:]
        written = 0
        with closing(self.connect()) as db, db:
            if skip_covered_history:
                dates = {
                    day: nav for nav in values
                    if (day := normalize_nav_date(nav.get("date"))) and nav.get("unitNav") not in (None, "")
                }
                values = [dates[day] for day in sorted(dates)]
                if len(values) > 1:
                    # Check before the upserts in the same write transaction.
                    db.execute("BEGIN IMMEDIATE")
                    previous_date = normalize_nav_date(values[-2]["date"])
                    covered = db.execute(
                        """SELECT 1 FROM nav_cache WHERE cache_key = ? AND nav_date = ?
                           UNION ALL
                           SELECT 1 FROM nav_history WHERE product_code IN (?, ?) AND nav_date = ?
                           LIMIT 1""",
                        (cache_key, previous_date, product_code, fund_code if product_code else None, previous_date),
                    ).fetchone()
                    if covered:
                        values = values[-1:]
                        mark_full = False
            if replace_share_metrics:
                db.execute("DELETE FROM share_metrics WHERE cache_key = ?", (cache_key,))
            for nav in values:
                nav_date = normalize_nav_date(nav.get("date"))
                unit_nav = nav.get("unitNav")
                if not nav_date or unit_nav in (None, ""):
                    continue
                db.execute(
                    """INSERT INTO nav_cache(cache_key,nav_date,unit_nav,cumulative_nav,collected_at)
                       VALUES(?,?,?,?,?) ON CONFLICT(cache_key,nav_date) DO UPDATE SET
                       unit_nav=excluded.unit_nav,cumulative_nav=excluded.cumulative_nav,collected_at=excluded.collected_at""",
                    (cache_key, nav_date, float(unit_nav), nav.get("cumulativeNav"), nav.get("collectedAt") or now),
                )
                if product_code:
                    self._insert_nav(db, product_code, nav, source, now)
                written += 1
            db.execute(
                """INSERT INTO nav_cache_meta(cache_key,issuer,fund_code,latest_fetched_at,full_fetched_at,full_failed_at,full_failure_message,last_accessed_at)
                   VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                   issuer=excluded.issuer,fund_code=excluded.fund_code,
                   latest_fetched_at=excluded.latest_fetched_at,
                   full_fetched_at=CASE WHEN excluded.full_fetched_at IS NOT NULL THEN excluded.full_fetched_at ELSE nav_cache_meta.full_fetched_at END,
                   full_failed_at=CASE WHEN excluded.full_fetched_at IS NOT NULL THEN NULL ELSE nav_cache_meta.full_failed_at END,
                   full_failure_message=CASE WHEN excluded.full_fetched_at IS NOT NULL THEN NULL ELSE nav_cache_meta.full_failure_message END,
                   last_accessed_at=excluded.last_accessed_at""",
                (cache_key, issuer, fund_code, now, now if full and mark_full else None, None, None, now),
            )
        return written

    def mark_full_failure(self, cache_key: str, issuer: str, fund_code: str, message: str) -> None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT INTO nav_cache_meta(cache_key,issuer,fund_code,latest_fetched_at,full_fetched_at,full_failed_at,full_failure_message,last_accessed_at)
                   VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(cache_key) DO UPDATE SET
                   issuer=excluded.issuer,fund_code=excluded.fund_code,
                   full_failed_at=excluded.full_failed_at,full_failure_message=excluded.full_failure_message,
                   last_accessed_at=excluded.last_accessed_at""",
                (cache_key, issuer, fund_code, None, None, now, message[:500], now),
            )

    def full_failure(self, cache_key: str, cooldown_hours: int = 30) -> dict | None:
        with closing(self.connect()) as db, db:
            row = db.execute(
                "SELECT full_failed_at,full_failure_message FROM nav_cache_meta WHERE cache_key=?",
                (cache_key,),
            ).fetchone()
        if not row or not row[0]:
            return None
        try:
            failed_at = datetime.fromisoformat(row[0])
        except ValueError:
            return None
        if (datetime.now() - failed_at).total_seconds() >= cooldown_hours * 3600:
            return None
        return {"failedAt": row[0], "message": row[1] or "官网暂时限制访问"}

    def cached_history(self, cache_key: str) -> list[dict]:
        with closing(self.connect()) as db:
            rows = db.execute(
                "SELECT nav_date,unit_nav,cumulative_nav,collected_at FROM nav_cache WHERE cache_key=? ORDER BY nav_date",
                (cache_key,),
            ).fetchall()
        history = [
            {"date": normalize_nav_date(row["nav_date"]), "unitNav": row["unit_nav"], "cumulativeNav": row["cumulative_nav"], "collectedAt": row["collected_at"]}
            for row in rows
        ]
        return sorted(history, key=nav_sort_key)

    def cache_fresh(self, cache_key: str, full: bool = False, max_age_hours: int = 24) -> bool:
        field = "full_fetched_at" if full else "latest_fetched_at"
        with closing(self.connect()) as db, db:
            row = db.execute(f"SELECT {field} FROM nav_cache_meta WHERE cache_key=?", (cache_key,)).fetchone()
        if not row or not row[0]:
            return False
        try:
            return (datetime.now() - datetime.fromisoformat(row[0])).total_seconds() < max_age_hours * 3600
        except ValueError:
            return False

    def prune_full_history(self, max_products: int = 300) -> None:
        with closing(self.connect()) as db, db:
            keep = db.execute(
                "SELECT cache_key FROM nav_cache_meta WHERE full_fetched_at IS NOT NULL ORDER BY last_accessed_at DESC LIMIT ?",
                (max_products,),
            ).fetchall()
            keep_keys = {row[0] for row in keep}
            candidates = db.execute("SELECT cache_key FROM nav_cache_meta WHERE full_fetched_at IS NOT NULL").fetchall()
            for row in candidates:
                if row[0] not in keep_keys:
                    db.execute("DELETE FROM nav_cache WHERE cache_key=?", (row[0],))
                    db.execute("DELETE FROM nav_cache_meta WHERE cache_key=?", (row[0],))

    def list_quota_monitors(self, enabled_only: bool = False) -> list[dict]:
        where = " WHERE enabled=1" if enabled_only else ""
        with closing(self.connect()) as db, db:
            rows = db.execute(
                f"SELECT * FROM quota_monitors{where} ORDER BY enabled DESC, updated_at DESC, id DESC"
            ).fetchall()
        return [dict(row) for row in rows]

    def get_quota_monitor(self, monitor_id: int) -> dict | None:
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT * FROM quota_monitors WHERE id=?", (monitor_id,)).fetchone()
        return dict(row) if row else None

    def save_quota_monitor(
        self,
        product_key: str,
        issuer: str,
        product_code: str,
        product_name: str,
        source_url: str,
        threshold: float,
        interval_seconds: int,
    ) -> dict:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            db.execute(
                """INSERT INTO quota_monitors
                   (product_key,issuer,product_code,product_name,source_url,threshold,interval_seconds,created_at,updated_at)
                   VALUES(?,?,?,?,?,?,?,?,?)
                   ON CONFLICT(product_key) DO UPDATE SET
                   issuer=excluded.issuer,product_code=excluded.product_code,
                   product_name=CASE WHEN excluded.product_name<>'' THEN excluded.product_name ELSE quota_monitors.product_name END,
                   source_url=CASE WHEN excluded.source_url<>'' THEN excluded.source_url ELSE quota_monitors.source_url END,
                   threshold=excluded.threshold,interval_seconds=excluded.interval_seconds,
                   enabled=1,updated_at=excluded.updated_at""",
                (product_key, issuer, product_code, product_name, source_url, threshold, interval_seconds, now, now),
            )
            row = db.execute("SELECT * FROM quota_monitors WHERE product_key=?", (product_key,)).fetchone()
        return dict(row)

    def update_quota_monitor(self, monitor_id: int, **fields) -> dict | None:
        allowed = {"product_name", "source_url", "threshold", "interval_seconds", "enabled"}
        updates = [(key, value) for key, value in fields.items() if key in allowed]
        if not updates:
            return self.get_quota_monitor(monitor_id)
        updates.append(("updated_at", datetime.now().isoformat(timespec="seconds")))
        assignments = ", ".join(f"{key}=?" for key, _ in updates)
        with closing(self.connect()) as db, db:
            db.execute(f"UPDATE quota_monitors SET {assignments} WHERE id=?", [value for _, value in updates] + [monitor_id])
            row = db.execute("SELECT * FROM quota_monitors WHERE id=?", (monitor_id,)).fetchone()
        return dict(row) if row else None

    def delete_quota_monitor(self, monitor_id: int) -> bool:
        with closing(self.connect()) as db, db:
            db.execute("DELETE FROM quota_alerts WHERE monitor_id=?", (monitor_id,))
            result = db.execute("DELETE FROM quota_monitors WHERE id=?", (monitor_id,))
        return result.rowcount > 0

    def record_quota_success(self, monitor_id: int, quota: float, product_name: str = "") -> dict | None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            row = db.execute("SELECT * FROM quota_monitors WHERE id=?", (monitor_id,)).fetchone()
            if not row:
                return None
            crossed = quota > float(row["threshold"]) and not bool(row["alert_active"])
            alert_id = None
            if crossed:
                message = f"{row['product_name'] or product_name or row['product_code']} 可售额度 {quota:.4f} 万元，已超过提醒金额 {float(row['threshold']):.4f} 万元"
                cursor = db.execute(
                    "INSERT INTO quota_alerts(monitor_id,quota,threshold,message,created_at) VALUES(?,?,?,?,?)",
                    (monitor_id, quota, row["threshold"], message, now),
                )
                alert_id = cursor.lastrowid
            db.execute(
                """UPDATE quota_monitors SET product_name=CASE WHEN ?<>'' THEN ? ELSE product_name END,
                   last_quota=?,last_checked_at=?,last_success_at=?,last_alerted_at=CASE WHEN ? THEN ? ELSE last_alerted_at END,
                   alert_active=?,last_error='',updated_at=? WHERE id=?""",
                (product_name, product_name, quota, now, now, crossed, now, 1 if quota > float(row["threshold"]) else 0, now, monitor_id),
            )
            updated = db.execute("SELECT * FROM quota_monitors WHERE id=?", (monitor_id,)).fetchone()
        result = dict(updated) if updated else None
        if result is not None:
            result["alertId"] = alert_id
        return result

    def record_quota_failure(self, monitor_id: int, message: str) -> dict | None:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            db.execute(
                "UPDATE quota_monitors SET last_checked_at=?,last_error=?,updated_at=? WHERE id=?",
                (now, message[:500], now, monitor_id),
            )
            row = db.execute("SELECT * FROM quota_monitors WHERE id=?", (monitor_id,)).fetchone()
        return dict(row) if row else None

    def pending_quota_alerts(self, limit: int = 20) -> list[dict]:
        with closing(self.connect()) as db, db:
            rows = db.execute(
                """SELECT a.*,m.product_code,m.product_name,m.issuer
                   FROM quota_alerts a JOIN quota_monitors m ON m.id=a.monitor_id
                   WHERE a.acknowledged_at IS NULL ORDER BY a.id LIMIT ?""",
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def acknowledge_quota_alert(self, alert_id: int) -> bool:
        now = datetime.now().isoformat(timespec="seconds")
        with closing(self.connect()) as db, db:
            result = db.execute(
                "UPDATE quota_alerts SET acknowledged_at=? WHERE id=? AND acknowledged_at IS NULL",
                (now, alert_id),
            )
        return result.rowcount > 0


def read_import_file(path: Path) -> list[dict]:
    if path.suffix.lower() == ".json":
        value = json.loads(path.read_text(encoding="utf-8"))
        return value if isinstance(value, list) else value.get("items", value.get("data", []))
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return list(csv.DictReader(handle))


HEADER_ALIASES = {
    "产品名称": "name", "产品简称": "shortName", "登记编码": "productCode",
    "产品登记编码": "productCode", "发行机构": "issuer", "理财子公司": "issuer",
    "代销银行": "bank", "销售机构": "bank", "风险等级": "riskLevel",
    "运作模式": "operationMode", "运作方式": "operationMode", "最短持有期": "holdingDays",
    "期限": "holdingDays", "币种": "currency", "成立日期": "inceptionDate",
    "净值日期": "navDate", "单位净值": "unitNav", "累计净值": "cumulativeNav",
    "日涨幅": "dailyReturn", "来源": "source", "来源地址": "sourceUrl",
}


def normalize_puyin_risk(value: object) -> str:
    code = str(value or "").strip()
    return {"01": "R1", "02": "R2", "03": "R3"}.get(code, code)


def normalize_product(item: dict) -> dict:
    """将官方导出中常见的中文列名转换成内部字段名。"""
    normalized = {}
    for key, value in item.items():
        normalized[HEADER_ALIASES.get(str(key).strip(), str(key).strip())] = value
    if normalized.get("issuer") == "浦银理财":
        normalized["riskLevel"] = normalize_puyin_risk(normalized.get("riskLevel") or normalized.get("risk_level"))
    if normalized.get("holdingDays"):
        digits = "".join(char for char in str(normalized["holdingDays"]) if char.isdigit())
        normalized["holdingDays"] = int(digits or 0)
    if normalized.get("navDate") and normalized.get("unitNav") not in (None, ""):
        normalized["navHistory"] = [{
            "date": normalize_nav_date(normalized["navDate"]),
            "unitNav": normalized["unitNav"],
            "cumulativeNav": normalized.get("cumulativeNav"),
            "dailyReturn": normalized.get("dailyReturn"),
        }]
    return normalized
