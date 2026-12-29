"""手动更新净值数据库，也供服务端定时任务直接调用。"""

from __future__ import annotations

import argparse
import errno
import json
import os
import sqlite3
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
from datetime import datetime
from functools import partial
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
    is_request_timeout,
)
from storage import MAX_HOLDING_DAYS, FinanceStore, normalize_puyin_risk

if os.name == "nt":
    import msvcrt
else:
    import fcntl


JIAOYIN_SYNC_DELAY = float(os.getenv("FINANCE_JIAOYIN_DELAY", "0.35"))
JIAOYIN_SHARE_WORKERS = max(1, min(2, int(os.getenv("FINANCE_JIAOYIN_SHARE_WORKERS", "1"))))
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
TIMEOUT_RETRY_DELAY = 600
TIMEOUT_MAX_ATTEMPTS = 5
LOG_FILE = (Path(sys.executable) if getattr(sys, "frozen", False) else Path(__file__)).resolve().with_name("server.log")
_warned_log_failure = False


def log_update(message: str, *, file=None) -> None:
    """Append each update message and keep the terminal output live."""
    global _warned_log_failure
    try:
        with LOG_FILE.open("a", encoding="utf-8") as log:
            log.write(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {message}\n")
    except OSError as exc:
        if not _warned_log_failure:
            print(f"[nav-update] 无法写入 {LOG_FILE}：{exc}", file=sys.stderr, flush=True)
            _warned_log_failure = True
    print(message, file=file, flush=True)


def report_progress(stage: str, unit: str, processed: int, total: int, _matched: int = 0, *, detail: str = "") -> None:
    if total and (processed <= 1 or processed == total or processed % 5 == 0):
        log_update(f"[nav-progress] {stage} {processed}/{total} {unit}（{processed / total:.1%}）{detail}")


class RetryClients(ExitStack):
    """Reuse collectors during one retry pass and close them before the next wait."""

    def __init__(self):
        super().__init__()
        self.collectors = {}

    def get(self, collector_type):
        if collector_type not in self.collectors:
            collector = collector_type()
            if close := getattr(collector, "close", None):
                self.callback(close)
            self.collectors[collector_type] = collector
        return self.collectors[collector_type]


class TimeoutRetries:
    def __init__(self, store: FinanceStore):
        self.store = store
        self.pending: dict[tuple[str, str], tuple[float, Callable[[RetryClients], int]]] = {}

    def add(self, source: str, product: dict, delay: float, retry: Callable[[RetryClients], int]) -> None:
        product_id = str(product.get("id") or product.get("fundCode") or product["productCode"])
        key = source, product_id
        if key not in self.pending:
            self.pending[key] = (delay, retry)
            log_update(f"[nav-retry] {source} {product_id} 超时，主轮结束后补查")

    def run(self) -> bool:
        pending, self.pending = self.pending, {}
        if not pending:
            return True
        recovered = written = failed = 0
        blocked = set()
        for attempt in range(2, TIMEOUT_MAX_ATTEMPTS + 1):
            if attempt > 2:
                log_update(f"[nav-retry] {len(pending)} 个查询仍超时，10 分钟后继续")
                time.sleep(TIMEOUT_RETRY_DELAY)
            stage = f"超时补查第 {attempt}/{TIMEOUT_MAX_ATTEMPTS} 次"
            total = len(pending)
            report_progress(stage, "项", 0, total)
            next_pass = {}
            with RetryClients() as clients:
                first = True
                for index, ((source, product_id), task) in enumerate(pending.items(), 1):
                    if source in blocked:
                        failed += 1
                        log_update(f"[nav-retry] {source} {product_id} 未补查，来源拒绝访问或要求人工验证")
                        report_progress(stage, "项", index, total)
                        continue
                    delay, retry = task
                    if not first and delay > 0:
                        time.sleep(delay)
                    first = False
                    try:
                        written += retry(clients)
                        recovered += 1
                        log_update(f"[nav-retry] {source} {product_id} 第 {attempt} 次查询成功")
                    except Exception as exc:
                        log_update(f"[nav-retry] {source} {product_id} 第 {attempt}/{TIMEOUT_MAX_ATTEMPTS} 次查询失败：{exc}")
                        if is_request_timeout(exc) and attempt < TIMEOUT_MAX_ATTEMPTS:
                            next_pass[(source, product_id)] = task
                        else:
                            failed += 1
                        if is_forbidden(exc) or isinstance(exc, ChinaWealthVerificationRequired):
                            blocked.add(source)
                    report_progress(stage, "项", index, total)
            pending = next_pass
            if not pending:
                break
        message = f"补查成功 {recovered} 个，未补查成功 {failed} 个，净值写入 {written} 条"
        status = "success" if not failed else "partial" if recovered else "failed"
        self.store.record_run("净值超时补查", status, message, written)
        log_update(f"[nav-retry] {message}")
        return failed == 0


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
            for field in ("bocomTags", "bocomShareRegisterCode", "shareCode"):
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
        any(bank in (product.get("bank") or "") for bank in ("交通银行", "交行"))
        or "交享版" in (product.get("name") or "")
        or "沃德优选" in (product.get("bocomTags") or ())
    ):
        return "66"
    return ""


def iter_bocom_shares(
    jiaoyin: JiaoYinCollector, products: list[dict], *, history: bool = False, on_timeout=None,
) -> Iterator[tuple[dict, dict]]:
    """Read NAV, performance and Ward tags for products sold through BOCOM."""
    by_issuer: dict[str, list[tuple[dict, str]]] = {}
    for product in products:
        register_code = bocom_share_register_code(product, jiaoyin)
        if register_code:
            by_issuer.setdefault(product["issuer"], []).append((product, register_code))
    if not by_issuer:
        return

    total = sum(len(targets) for targets in by_issuer.values())
    worker_count = min(total, JIAOYIN_SHARE_WORKERS)
    log_update(f"[nav-progress] 交行分享页共 {total} 个产品，正在启动浏览器（并发 {worker_count}）")
    with ExitStack() as resources:
        starting = []
        for _ in range(worker_count):
            executor = resources.enter_context(ThreadPoolExecutor(max_workers=1))
            browser = BocomShareBrowser()
            # The synchronous Playwright browser must be opened, used and closed on the same thread.
            resources.callback(lambda pool=executor, client=browser: pool.submit(client.close).result())
            starting.append((executor, browser, executor.submit(browser.open)))
        workers = []
        startup_timed_out = False
        for executor, browser, started in starting:
            try:
                started.result()
            except Exception as exc:
                startup_timed_out |= is_request_timeout(exc)
                log_update(f"[nav-update] 交行分享页浏览器启动失败：{exc}")
            else:
                workers.append((executor, browser))
        if not workers:
            if on_timeout is not None and startup_timed_out:
                for targets in by_issuer.values():
                    for product, register_code in targets:
                        on_timeout(product, register_code)
            return
        next_start = time.monotonic()
        for issuer, targets in by_issuer.items():
            consecutive_errors = 0
            confirmed = checked = 0
            reused = fallback = reuse_no_data = 0
            reuse_seconds = fallback_seconds = 0.0
            stage = f"{issuer} 交行分享页{'历史' if history else '最新'}"
            remaining = iter(targets)
            available = workers.copy()
            pending = {}
            stopped = False
            report_progress(stage, "个产品", 0, len(targets))
            while True:
                while available and not stopped and (target := next(remaining, None)) is not None:
                    product, register_code = target
                    executor, browser = available.pop()
                    if (delay := next_start - time.monotonic()) > 0:
                        time.sleep(delay)
                    fund_code = str(product.get("fundCode") or product["productCode"])
                    share_code = str(product.get("shareCode") or fund_code)
                    started_at = time.monotonic()
                    future = executor.submit(
                        browser.read_share,
                        share_code, register_code, issuer,
                        latest_only=not history, response_history=history,
                    )
                    pending[future] = (executor, browser, product, register_code, share_code, started_at)
                    next_start = time.monotonic() + JIAOYIN_SYNC_DELAY
                if not pending:
                    break
                done, _ = wait(pending, return_when=FIRST_COMPLETED)
                for future in done:
                    executor, browser, product, register_code, share_code, started_at = pending.pop(future)
                    available.append((executor, browser))
                    checked += 1
                    elapsed = time.monotonic() - started_at
                    mode = browser.last_share_mode
                    if mode == "逐页补查":
                        fallback += 1
                        fallback_seconds += elapsed
                        if fallback <= 3:
                            log_update(f"[nav-progress] {issuer} {share_code} {mode}，{browser.last_share_fallback}，"
                                  f"本次 {elapsed:.1f} 秒")
                    elif mode == "复用" and future.exception() is None:
                        reused += 1
                        reuse_seconds += elapsed
                    try:
                        disclosed = future.result()
                    except ValueError:
                        # Some individual shares are unavailable.
                        consecutive_errors = 0
                    except Exception as exc:
                        timed_out = is_request_timeout(exc)
                        consecutive_errors = 0 if timed_out else consecutive_errors + 1
                        if timed_out and on_timeout is not None:
                            on_timeout(product, register_code)
                        log_update(f"[nav-update] {issuer} {share_code} 分享页查询失败：{exc}")
                        rejected = isinstance(exc, HTTPError) and exc.code in (401, 403, 429)
                        if not stopped and (rejected or consecutive_errors >= JIAOYIN_SHARE_ERROR_LIMIT):
                            stopped = True
                            log_update(f"[nav-update] {issuer} 分享页请求失败，停止发起该机构的新查询")
                    else:
                        consecutive_errors = 0
                        if on_timeout is not None and (disclosed.get("navTimedOut") or disclosed.get("wardTimedOut")):
                            on_timeout(product, register_code)
                        if "沃德优选" in (disclosed.get("bocomTags") or []):
                            confirmed += 1
                        if mode == "复用" and not (disclosed.get("navHistory") or disclosed.get("shareMetrics")):
                            reuse_no_data += 1
                        yield product, disclosed
                    progress_detail = (f"，复用成功 {reused}（累计 {reuse_seconds:.1f} 秒），"
                                       f"复用无净值或业绩 {reuse_no_data}，逐页补查 {fallback}（累计 {fallback_seconds:.1f} 秒）")
                    if checked < len(targets) and not stopped:
                        report_progress(stage, "个产品", checked, len(targets), detail=progress_detail)
            log_update(f"[nav-progress] {stage} 已查询 {checked}/{len(targets)} 个产品（{checked / len(targets):.1%}）"
                  f"{progress_detail}，确认沃德优选 {confirmed} 个")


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


def log_ward_counts(path: Path) -> None:
    counts: dict[str, int] = {}
    for (issuer, _), product in read_bocom_catalog(path).items():
        if "沃德优选" in (product.get("bocomTags") or []):
            counts[issuer] = counts.get(issuer, 0) + 1
    total = sum(counts.values())
    by_issuer = "，".join(f"{issuer} {count} 个" for issuer, count in sorted(counts.items())) or "暂无机构标记"
    log_update(f"[nav-update] 沃德产品累计 {total} 个（{by_issuer}）")


def save_shared_nav(store: FinanceStore, product: dict, disclosed: dict, *, history: bool) -> int:
    rows = disclosed.get("navHistory") or []
    if not rows:
        if metrics := disclosed.get("shareMetrics"):
            store.save_share_metrics(cache_key(product), metrics)
        return 0
    if not history:
        rows = disclosed.get("responseNavHistory") or [max(rows, key=lambda nav: nav["date"])]
    code = product.get("productCode") or product["fundCode"]
    store.cache_history(cache_key(product), product["issuer"], product.get("fundCode") or code, rows,
                        full=True, mark_full=history, product_code=code, source="交通银行公开产品页",
                        replace_share_metrics=True)
    return len(rows)


def retry_bocom_product(
    store: FinanceStore, product: dict, register_code: str, clients: RetryClients, *, history: bool,
) -> int:
    issuer = product["issuer"]
    share_code = str(product.get("shareCode") or product.get("fundCode") or product["productCode"])
    disclosed = clients.get(BocomShareBrowser).read_share(
        share_code, register_code, issuer, latest_only=not history, response_history=history,
    )
    if tag := ward_tag(product, disclosed):
        save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, [tag])
    if disclosed.get("navTimedOut"):
        raise TimeoutError("交行分享页未收到净值")
    written = save_shared_nav(store, product, disclosed, history=history)
    if disclosed.get("wardTimedOut"):
        raise TimeoutError("交行分享页未收到沃德信息")
    if not written and not disclosed.get("shareMetrics"):
        raise ValueError("交行分享页没有返回净值记录")
    return written


def defer_bocom_timeout(retries: TimeoutRetries, history: bool, product: dict, register_code: str) -> None:
    mode = "历史" if history else "最新"
    retries.add(f'{product["issuer"]}分享页{mode}', product, JIAOYIN_SYNC_DELAY,
                partial(retry_bocom_product, retries.store, product, register_code, history=history))


def retry_puyin_latest(store: FinanceStore, product: dict, clients: RetryClients) -> int:
    rows = clients.get(PuYinCollector)._latest(product)
    if not rows:
        raise ValueError("浦银官网没有返回最新净值")
    code = product.get("productCode") or product["fundCode"]
    return store.cache_latest_batch([(cache_key(product), product["issuer"], code, product.get("fundCode") or code, rows[0])])


def retry_official_latest(store: FinanceStore, product: dict, collector_type, clients: RetryClients) -> int:
    collector = clients.get(collector_type)
    rows = collector.latest_for_product(product)
    if not rows:
        raise ValueError(f"{collector.issuer} 官网没有返回净值记录")
    latest = max(rows, key=lambda nav: nav["date"])
    code = product.get("productCode") or product["fundCode"]
    return store.cache_latest_batch([(cache_key(product), collector.issuer, code, product.get("fundCode") or code, latest)])


def note_page_timeout(issuer: str, timeouts: list[int], page: int, exc: Exception) -> None:
    timeouts.append(page)
    log_update(f"[nav-update] {issuer} 官网第 {page} 页超时：{exc}")


def defer_puyin_batch(retries: TimeoutRetries, batch: list[dict], exc: Exception) -> None:
    log_update(f"[nav-update] 浦银理财这一批查询超时（{len(batch)} 个产品）：{exc}")
    for product in batch:
        retries.add("浦银理财官网最新", product, PUYIN_SYNC_DELAY,
                    partial(retry_puyin_latest, retries.store, product))


def update_latest(store: FinanceStore, products: list[dict], *, retries: TimeoutRetries | None = None) -> bool:
    """更新最新净值，并保存同一分享页响应已经返回的历史。"""
    success = True
    jiaoyin = JiaoYinCollector()
    shared = {}
    extra_history = {}
    performance_counts = {}
    tags = []
    on_timeout = partial(defer_bocom_timeout, retries, False) if retries is not None else None
    with closing(iter_bocom_shares(jiaoyin, products, on_timeout=on_timeout)) as shares:
        for product, disclosed in shares:
            if tag := ward_tag(product, disclosed):
                tags.append(tag)
            issuer = product["issuer"]
            if not (disclosed.get("navHistory") or disclosed.get("shareMetrics")):
                continue
            try:
                written = save_shared_nav(store, product, disclosed, history=False)
                shared.setdefault(issuer, set()).add(cache_key(product))
                if written:
                    extra_history[issuer] = extra_history.get(issuer, 0) + written - 1
                else:
                    performance_counts[issuer] = performance_counts.get(issuer, 0) + 1
            except (OSError, ValueError, sqlite3.Error) as exc:
                success = False
                log_update(f"[nav-update] {cache_key(product)} 分享页净值写入失败：{exc}")
    try:
        save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, tags)
    except (OSError, ValueError, KeyError) as exc:
        success = False
        log_update(f"[nav-update] 沃德标签保存失败：{exc}")
    collectors = [
        (jiaoyin, JIAOYIN_SYNC_DELAY),
        (ZhongYinCollector(), ZHONGYIN_SYNC_DELAY),
        (PuYinCollector(), PUYIN_SYNC_DELAY),
    ]
    for collector, delay in collectors:
        is_puyin = isinstance(collector, PuYinCollector)
        issuer_products = {
            cache_key(item): item for item in products
            if item.get("issuer") == collector.issuer
            and (not is_puyin or bocom_share_register_code(item, jiaoyin))
        }
        if not issuer_products:
            continue
        run_name = f"{collector.issuer}每日净值"
        from_share = shared.get(collector.issuer, set())
        completed = set(from_share)
        performance_count = performance_counts.get(collector.issuer, 0)
        written = len(completed) - performance_count
        timed_out_pages = []
        error = None
        pending_before = len(retries.pending) if retries is not None else 0
        try:
            if len(completed) == len(issuer_products):
                batches = ()
            else:
                stage = f"{collector.issuer} 官网最新净值"
                log_update(f"[nav-progress] {stage} 开始查询，待核对 {len(issuer_products) - len(completed)} 个产品")
                progress = partial(report_progress, stage, "批" if is_puyin else "页")
                if is_puyin:
                    on_timeout = partial(defer_puyin_batch, retries) if retries is not None else None
                    batches = collector.iter_latest_batches(
                        request_delay=delay, progress=progress,
                        products=[item for key, item in issuer_products.items() if key not in completed],
                        on_timeout=on_timeout,
                    )
                else:
                    on_timeout = partial(note_page_timeout, collector.issuer, timed_out_pages) if retries is not None else None
                    batches = collector.iter_latest_batches(request_delay=delay, progress=progress, on_timeout=on_timeout)
            for latest in batches:
                records = []
                for nav in latest:
                    key = f"{collector.issuer}:{nav.get('fundCode')}"
                    product = issuer_products.get(key)
                    if product and key not in from_share:
                        code = product.get("productCode") or product["fundCode"]
                        records.append((key, collector.issuer, code, product.get("fundCode") or code, nav))
                written += store.cache_latest_batch(records)
                completed.update(record[0] for record in records)
        except Exception as exc:
            if retries is not None and not is_puyin and is_request_timeout(exc):
                note_page_timeout(collector.issuer, timed_out_pages, 1, exc)
            else:
                error = exc
                success = False
        finally:
            if is_puyin:
                collector.close()
        if timed_out_pages and retries is not None:
            for key, product in issuer_products.items():
                if key not in completed:
                    retries.add(f"{collector.issuer}官网最新", product, delay,
                                partial(retry_official_latest, store, product, type(collector)))
        pending_count = len(retries.pending) - pending_before if retries is not None else 0
        status = ("partial" if completed else "failed") if error or pending_count else "success"
        message = f"最新净值写入 {written} 条"
        if from_share:
            message += f"，分享页 {len(from_share)} 个产品（其中业绩 {performance_count} 个），随响应补写历史 {extra_history.get(collector.issuer, 0)} 条"
        if error:
            message += f"，官网查询失败：{error}"
        if pending_count:
            message += f"，超时待补查 {pending_count} 个产品"
        store.record_run(run_name, status, message, written)
        log_update(f"[nav-update] {collector.issuer} {message}")
    schroder = SchroderCollector.issuer
    return update_schroder_latest(
        store, shared.get(schroder, set()), extra_history.get(schroder, 0),
        performance_count=performance_counts.get(schroder, 0), retries=retries,
    ) and success


def save_official_history(store: FinanceStore, product: dict, collector) -> int:
    history = fetch_history(product, collector)
    if not history:
        raise ValueError("官网没有返回净值记录")
    code = product.get("productCode") or product["fundCode"]
    store.cache_history(cache_key(product), collector.issuer, product.get("fundCode") or code, history, full=True,
                        product_code=code, source=product.get("source") or "官网净值")
    return len(history)


def retry_official_history(store: FinanceStore, product: dict, collector_type, clients: RetryClients) -> int:
    return save_official_history(store, product, clients.get(collector_type))


def update_history(store: FinanceStore, products: list[dict], *, retries: TimeoutRetries | None = None) -> bool:
    """对全部已接入产品重新查询历史，覆盖同一日期的旧净值。"""
    success = True
    jiaoyin = JiaoYinCollector()
    collectors = [
        (jiaoyin, JIAOYIN_HISTORY_DELAY),
        (ZhongYinCollector(), ZHONGYIN_HISTORY_DELAY),
        (PuYinCollector(), max(PUYIN_SYNC_DELAY, 0.8)),
    ]
    for collector, delay in collectors:
        targets = [item for item in products if item.get("issuer") == collector.issuer]
        if not targets:
            continue
        run_name = f"{collector.issuer}历史净值"
        updated = written = deferred = performance_count = 0
        shared = set()
        tag_error = False
        try:
            log_update(f"[history-sync] {collector.issuer} 开始补拉 {len(targets)} 个产品")
            if any(bocom_share_register_code(item, jiaoyin) for item in targets):
                tags = []
                on_timeout = partial(defer_bocom_timeout, retries, True) if retries is not None else None
                with closing(iter_bocom_shares(jiaoyin, targets, history=True, on_timeout=on_timeout)) as shares:
                    for product, disclosed in shares:
                        if tag := ward_tag(product, disclosed):
                            tags.append(tag)
                        count = save_shared_nav(store, product, disclosed, history=True)
                        if count or disclosed.get("shareMetrics"):
                            shared.add(cache_key(product))
                            written += count
                            updated += 1
                            performance_count += count == 0
                try:
                    save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, tags)
                except (OSError, ValueError, KeyError) as exc:
                    tag_error = True
                    log_update(f"[history-sync] 沃德标签保存失败：{exc}")
                log_update(f"[history-sync] {collector.issuer} 分享页已更新 {updated} 个产品，官网待查 {len(targets) - updated} 个")
            fallback = [product for product in targets if cache_key(product) not in shared]
            stage = f"{collector.issuer} 官网历史净值"
            report_progress(stage, "个产品", 0, len(fallback))
            for index, product in enumerate(fallback, 1):
                if index > 1 and delay > 0:
                    time.sleep(delay)
                fund_code = product.get("fundCode") or product["productCode"]
                try:
                    written += save_official_history(store, product, collector)
                    updated += 1
                except Exception as exc:
                    log_update(f"[history-sync] {collector.issuer} {fund_code} 未更新：{exc}")
                    if retries is not None and is_request_timeout(exc):
                        retries.add(f"{collector.issuer}官网历史", product, delay,
                                    partial(retry_official_history, store, product, type(collector)))
                        deferred += 1
                    if is_forbidden(exc):
                        log_update(f"[history-sync] {collector.issuer} 官网拒绝访问（HTTP 403），结束该机构本轮历史查询")
                        break
                finally:
                    report_progress(stage, "个产品", index, len(fallback))
        except Exception as exc:
            log_update(f"[history-sync] {collector.issuer} 历史净值更新异常：{exc}")
        finally:
            if isinstance(collector, PuYinCollector):
                collector.close()
        status = "success" if updated == len(targets) and not tag_error else "partial" if updated else "failed"
        success = updated + deferred == len(targets) and not tag_error and success
        message = f"产品更新 {updated}/{len(targets)} 个，历史净值写入 {written} 条"
        if performance_count:
            message += f"，分享页业绩 {performance_count} 个"
        if deferred:
            message += f"，超时待补查 {deferred} 个产品"
        store.record_run(run_name, status, message, written)
        log_update(f"[history-sync] {collector.issuer} {message}")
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
                                product_code=item["productCode"], source=item["source"],
                                replace_share_metrics=item["source"] == "交通银行公开产品页")
        written = sum(len(item["navHistory"]) for item in fetched)
    else:
        written = store.cache_latest_batch([
            (cache_key(item), item["issuer"], item["productCode"], item["fundCode"], item["navHistory"][0])
            for item in fetched
        ])
    write_catalog(store.db_path.parent / SCHRODER_CATALOG, products)
    return written


def save_schroder_latest(
    store: FinanceStore, products: dict[str, dict], catalog: list[dict], shared: set[str],
) -> int:
    known_registrations = {
        item.get("registrationCode") for item in [*products.values(), *catalog] if item.get("shareCode")
    }
    fetched = []
    for item in catalog:
        if cache_key(item) in shared or not item["navHistory"]:
            continue
        if not item.get("shareCode") and item.get("registrationCode") in known_registrations:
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
    return save_schroder_catalog(store, list(products.values()), fetched, history=False) if fetched else 0


def retry_schroder_catalog(store: FinanceStore, shared: set[str], clients: RetryClients, *, interactive: bool) -> int:
    collector = clients.get(partial(SchroderCollector, interactive=True) if interactive else SchroderCollector)
    catalog = collect_schroder_directory(collector)
    return save_schroder_latest(store, read_schroder_catalog(store.db_path.parent), catalog, shared)


def collect_schroder_directory(collector: SchroderCollector) -> list[dict]:
    stage = f"{collector.issuer} 中国理财网目录"
    log_update(f"[nav-progress] {stage} 开始查询")
    return collector.collect(progress=partial(report_progress, stage, "条"))


def defer_schroder_catalog(
    retries: TimeoutRetries, products: dict[str, dict], shared: set[str], *, interactive: bool = False,
) -> None:
    outstanding = [str(item.get("id") or item["productCode"]) for item in products.values() if cache_key(item) not in shared]
    if outstanding:
        log_update(f"[nav-update] 施罗德目录超时，待核对产品：{', '.join(outstanding)}")
    retries.add("施罗德中国理财网目录", {"id": "Z70070"}, 0,
                partial(retry_schroder_catalog, retries.store, shared, interactive=interactive))


def update_schroder_latest(
    store: FinanceStore, shared: set[str], extra_history: int, *, performance_count: int = 0,
    retries: TimeoutRetries | None = None,
) -> bool:
    """补齐交行分享页未更新的份额。"""
    issuer = SchroderCollector.issuer
    run_name = f"{issuer}每日净值"
    written = len(shared) - performance_count
    status = "success"
    deferred = False
    products = {}
    message = f"分享页 {len(shared)} 个产品（其中业绩 {performance_count} 个），随响应补写历史 {extra_history} 条"
    try:
        products = read_schroder_catalog(store.db_path.parent)
        if not products or any(cache_key(item) not in shared for item in products.values()):
            with closing(SchroderCollector()) as collector:
                catalog = collect_schroder_directory(collector)
            written += save_schroder_latest(store, products, catalog, shared)
    except Exception as exc:
        status = "partial" if written or shared else "failed"
        message += f"，中国理财网目录查询失败：{exc}"
        if retries is not None and is_request_timeout(exc):
            defer_schroder_catalog(retries, products, shared)
            deferred = True
            message += "，目录待补查"
    message = f"最新净值写入 {written} 条，{message}"
    store.record_run(run_name, status, message, written)
    log_update(f"[nav-update] {issuer} {message}")
    return status == "success" or deferred


def merge_schroder_history(item: dict, code: str, disclosed: dict, source: str) -> tuple[dict, dict] | None:
    holding = disclosed.get("holdingDays")
    if holding is None:
        holding = item.get("holdingDays")
    if holding is None or holding > MAX_HOLDING_DAYS:
        return None
    merged = {**item, **{key: value for key, value in disclosed.items()
                         if key not in ("wardTimedOut", "shareMetrics") and value not in (None, "")}}
    merged.update(id=item.get("id", f"schroder-{code}"), issuer=SchroderCollector.issuer,
                  productCode=code, fundCode=code, shareCode=code, holdingDays=holding,
                  shortName=merged["name"], source=source)
    merged.setdefault("sourceUrl", merged["navSourceUrl"])
    history = {nav["date"]: nav for nav in item.get("navHistory", [])}
    for nav in disclosed["navHistory"]:
        day = nav["date"]
        history[day] = {**history.get(day, {}), **nav}
    merged["navHistory"] = list(history.values())
    fetched = {**merged, "navHistory": [history[nav["date"]] for nav in disclosed["navHistory"]]}
    return merged, fetched


def retry_schroder_history(store: FinanceStore, code: str, clients: RetryClients, *, official: bool) -> int:
    products = read_schroder_catalog(store.db_path.parent)
    item = products.get(code, {})
    collector = clients.get(SchroderCollector)
    if official:
        disclosed = {"navHistory": collector.history(item),
                     "navSourceUrl": f"{collector.detail_url}?prodRegCode={item['registrationCode']}"}
        source = "中国理财网"
    else:
        disclosed = collector.share_data(code)
        source = "交通银行公开产品页"
        if tag := ward_tag({"issuer": collector.issuer, "fundCode": code}, disclosed):
            save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, [tag])
    if disclosed.get("navTimedOut"):
        raise TimeoutError("交行分享页未收到净值")
    if not (disclosed.get("navHistory") or disclosed.get("shareMetrics")):
        if disclosed.get("wardTimedOut"):
            raise TimeoutError("交行分享页未收到沃德信息")
        raise ValueError("没有返回净值记录")
    result = merge_schroder_history(item, code, disclosed, source)
    if result is None:
        return 0
    products[code], fetched = result
    written = save_schroder_catalog(store, list(products.values()), [fetched], history=True)
    if metrics := disclosed.get("shareMetrics"):
        store.save_share_metrics(cache_key(fetched), metrics)
    if disclosed.get("wardTimedOut"):
        raise TimeoutError("交行分享页未收到沃德信息")
    return written


def defer_schroder_history(retries: TimeoutRetries, item: dict, code: str, *, official: bool) -> None:
    source = "施罗德中国理财网历史" if official else "施罗德分享页历史"
    retries.add(source, item or {"productCode": code}, JIAOYIN_HISTORY_DELAY,
                partial(retry_schroder_history, retries.store, code, official=official))


def update_schroder_history(
    store: FinanceStore, *, interactive: bool = False, retries: TimeoutRetries | None = None,
) -> bool:
    with closing(SchroderCollector(interactive=interactive)) as collector:
        run_name = f"{collector.issuer}历史净值"
        try:
            products = read_schroder_catalog(store.db_path.parent)
            verification_required = False
            directory_deferred = False
            if interactive or not products:
                try:
                    for item in collect_schroder_directory(collector):
                        code = item["productCode"]
                        products[code] = {**item, **products.get(code, {})}
                except ChinaWealthVerificationRequired as exc:
                    verification_required = True
                    log_update(f"[nav-update] 施罗德目录更新未完成：{exc}")
                except Exception as exc:
                    if retries is not None and is_request_timeout(exc):
                        defer_schroder_catalog(retries, products, set(), interactive=interactive)
                        directory_deferred = True
                    elif is_forbidden(exc):
                        verification_required = True
                    log_update(f"[nav-update] 施罗德目录更新未完成：{exc}")
            known_registrations = {item.get("registrationCode") for item in products.values() if item.get("shareCode")}
            products = {
                code: item for code, item in products.items()
                if item.get("shareCode") or item.get("registrationCode") not in known_registrations
            }
            codes = set(SCHRODER_KNOWN_SHARES) | {item["shareCode"] for item in products.values() if item.get("shareCode")}
            fetched = []
            fallback_count = performance_count = 0
            failures = []
            deferred = 0
            stage = f"{collector.issuer} 历史净值"
            for index, code in enumerate(sorted(codes)):
                report_progress(stage, "个份额", index, len(codes))
                item = products.get(code, {})
                source = "交通银行公开产品页"
                timed_out = False
                try:
                    disclosed = collector.share_data(code)
                    if tag := ward_tag({"issuer": collector.issuer, "fundCode": code}, disclosed):
                        save_bocom_tags(store.db_path.parent / BOCOM_TAG_CACHE, [tag])
                    if disclosed.get("navTimedOut"):
                        raise TimeoutError("交行分享页未收到净值")
                    if retries is not None and disclosed.get("wardTimedOut"):
                        defer_schroder_history(retries, item, code, official=False)
                        timed_out = True
                    if not (disclosed.get("navHistory") or disclosed.get("shareMetrics")):
                        raise ValueError("交行分享页没有净值记录")
                except Exception as share_error:
                    if retries is not None and is_request_timeout(share_error):
                        defer_schroder_history(retries, item, code, official=False)
                        timed_out = True
                    if verification_required or not item.get("registrationCode"):
                        disclosed = {}
                        log_update(f"[nav-update] 施罗德份额 {code} 更新失败：{share_error}")
                    else:
                        try:
                            disclosed = {
                                "navHistory": collector.history(item),
                                "navSourceUrl": f"{collector.detail_url}?prodRegCode={item['registrationCode']}",
                            }
                            source = "中国理财网"
                        except Exception as fallback_error:
                            disclosed = {}
                            if is_forbidden(fallback_error) or isinstance(fallback_error, ChinaWealthVerificationRequired):
                                verification_required = True
                            if retries is not None and is_request_timeout(fallback_error):
                                defer_schroder_history(retries, item, code, official=True)
                                timed_out = True
                            log_update(f"[nav-update] 施罗德份额 {code} 更新失败：交行 {share_error}，理财网 {fallback_error}")
                deferred += timed_out
                if not disclosed:
                    if not timed_out:
                        failures.append(code)
                    continue
                try:
                    result = merge_schroder_history(item, code, disclosed, source)
                    if result is None:
                        continue
                    products[code], saved = result
                    if metrics := disclosed.get("shareMetrics"):
                        store.save_share_metrics(cache_key(saved), metrics)
                        performance_count += 1
                    fetched.append(saved)
                    fallback_count += source == "中国理财网"
                except Exception as exc:
                    failures.append(code)
                    log_update(f"[nav-update] 施罗德份额 {code} 更新失败：{exc}")
            report_progress(stage, "个份额", len(codes), len(codes))
            if not products and not (deferred or directory_deferred):
                raise RuntimeError("没有可导入的施罗德产品")
            history_written = save_schroder_catalog(store, list(products.values()), fetched, history=True) if products else 0
            message = f"产品 {len(products)} 个，本次更新 {len(fetched)} 个（中国理财网补拉 {fallback_count} 个），净值 {history_written} 条"
            if performance_count:
                message += f"，分享页业绩 {performance_count} 个"
            if failures:
                message += f"，未取得 {len(failures)} 个份额"
            if deferred:
                message += f"，超时待补查 {deferred} 个份额"
            if directory_deferred:
                message += "，目录待补查"
            status = "success" if not (failures or deferred or directory_deferred) else "partial" if fetched else "failed"
            store.record_run(run_name, status, message, history_written)
            log_update(f"[nav-update] {collector.issuer} {message}")
            return not failures
        except Exception as exc:
            store.record_run(run_name, "failed", str(exc))
            log_update(f"[nav-update] {collector.issuer} failed: {exc}")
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
            log_update("[nav-update] 已有净值更新正在运行，请稍后重试。")
            return 2

        store = FinanceStore(db_path)
        products = []
        if not schroder_only or prune_only:
            catalog = read_products(db_path.parent, include_long_holding=True)
            deleted = store.prune_long_holding_products(catalog)
            log_update(f"[nav-update] 已清理最短持有期超过 {MAX_HOLDING_DAYS} 天的产品：{deleted} 个")
            if prune_only:
                return 0
            products = [item for item in catalog if item["holdingDays"] <= MAX_HOLDING_DAYS]
            with closing(store.connect()) as db:
                needs_seed = db.execute("SELECT 1 FROM products LIMIT 1").fetchone() is None
            if needs_seed:
                store.import_products(products, "本地产品目录")

        success = True
        retries = TimeoutRetries(store)
        if not history_only and not interactive:
            log_update(f"[nav-update] 开始更新最新净值 {db_path}")
            if schroder_only:
                products = list(read_schroder_catalog(db_path.parent).values())
            success = update_latest(store, products, retries=retries)
        if with_history or history_only or interactive:
            log_update(f"[history-sync] 开始全量补拉历史净值 {db_path}")
            if not schroder_only:
                success = update_history(store, products, retries=retries) and success
            success = update_schroder_history(store, interactive=interactive, retries=retries) and success
        success = retries.run() and success
        log_ward_counts(db_path.parent / BOCOM_TAG_CACHE)
        log_update("[nav-update] 更新完成" if success else "[nav-update] 部分更新失败，请查看以上日志")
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
    except (OSError, ValueError, sqlite3.Error) as exc:
        log_update(f"[nav-update] 更新失败：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
