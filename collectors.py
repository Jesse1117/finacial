from __future__ import annotations

import base64
import html
import json
import os
import re
import shutil
import subprocess
import time
import uuid
from collections import deque
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import date, datetime
from urllib.error import HTTPError, URLError
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen


from storage import MAX_HOLDING_DAYS, normalize_puyin_risk


USER_AGENT = "FinanceRadar/0.1 (personal research tool)"
JIAOYIN_REFERER = "https://www.bocommwm.com/BankCommSite/shtml/jylc/cn/2503328/2503403/list.shtml?channelId=2503328"
REQUEST_TIMEOUT = 12


def is_request_timeout(exc: Exception) -> bool:
    if isinstance(exc, HTTPError):
        return exc.code in (408, 504)
    if isinstance(exc, URLError) and isinstance(exc.reason, Exception):
        return is_request_timeout(exc.reason)
    if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
        return True
    if exc.__cause__ is not None and is_request_timeout(exc.__cause__):
        return True
    message = str(exc).lower()
    if isinstance(exc, URLError):
        return "timed out" in message
    return any(marker in message for marker in ("timeouterror: signal timed out", "net::err_timed_out", "net::err_connection_timed_out"))


@dataclass
class CollectorStatus:
    name: str
    issuer: str
    mode: str
    status: str
    message: str
    lastRun: str | None = None


def fetch_text(
    url: str,
    data: bytes | None = None,
    content_type: str | None = None,
    extra_headers: dict[str, str] | None = None,
) -> str:
    headers = {"User-Agent": USER_AGENT, "Accept": "text/html,application/json,*/*"}
    if content_type:
        headers["Content-Type"] = content_type
    if extra_headers:
        headers.update(extra_headers)
    request = Request(url, data=data, headers=headers, method="POST" if data else "GET")
    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        return response.read().decode("utf-8", errors="replace")


def fetch_json(url: str, payload: dict | None = None) -> dict:
    if payload is None:
        return json.loads(fetch_text(url))
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    return json.loads(fetch_text(url, body, "application/json"))


def post_jiaoyin(path: str, payload: dict) -> dict:
    message = {"REQ_HEAD": {"TRAN_PROCESS": "", "TRAN_ID": ""}, "REQ_BODY": payload}
    body = urlencode({"REQ_MESSAGE": json.dumps(message, ensure_ascii=False)}).encode("utf-8")
    response = json.loads(fetch_text(
        f"https://www.bocommwm.com/SITE/{path}",
        body,
        "application/x-www-form-urlencoded; charset=UTF-8",
        {
            "Accept": "application/json, text/javascript, */*; q=0.01",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Origin": "https://www.bocommwm.com",
            "Referer": JIAOYIN_REFERER,
            "X-Requested-With": "XMLHttpRequest",
        },
    ))
    return response.get("RSP_BODY", {})


def strip_html(value: str) -> str:
    return re.sub(r"\s+", " ", html.unescape(re.sub(r"<[^>]+>", "", value))).strip()


def class_text(block: str, class_name: str) -> str:
    match = re.search(rf'class=["\'][^"\']*\b{re.escape(class_name)}\b[^"\']*["\'][^>]*>(.*?)</div>', block, re.S | re.I)
    return strip_html(match.group(1)) if match else ""


def risk_code(value: str) -> str:
    match = re.search(r"R([1-5])", value or "")
    if match:
        return f"R{match.group(1)}"
    if "高风险" in value:
        return "R5"
    if "中高" in value:
        return "R4"
    if "中等" in value or "中风险" in value:
        return "R3"
    if "中低" in value:
        return "R2"
    if "低风险" in value:
        return "R1"
    return value or ""


def holding_days(name: str) -> int:
    match = re.search(r"(\d+)\s*天", name or "")
    return int(match.group(1)) if match else (1 if "日开" in name else 0)


def normalize_date(value: str | None) -> str | None:
    if not value:
        return None
    value = str(value).split(".")[0].replace("/", "-")
    if re.fullmatch(r"\d{8}", value):
        return f"{value[:4]}-{value[4:6]}-{value[6:]}"
    return value[:10]


NBCB_ENDPOINT = "https://e.nbcb.com.cn/zhongtai/finance/prds/p-onsale-channel"
NBCB_PAGE_URL = "https://www.nbcb.com.cn/individual_client/grlccp/"


def fetch_nbcb_json(params: dict) -> dict:
    """读取宁波银行公开理财目录接口。

    宁波银行网关目前允许 finance 路由使用普通请求，但要求动态网关头。
    使用系统 curl 是为了兼容 Windows 上该站点的 TLS 协商；不保存 cookie，也不登录。
    """
    query = urlencode(params)
    now = str(int(time.time() * 1000))
    headers = [
        "Accept: application/json, text/plain, */*",
        f"Referer: {NBCB_PAGE_URL}",
        "X-GW-BACK-HTTP-METHOD: GET",
        "X_GW_APP_ID: 1101",
        "X-GW-DATA-ENCRYPT-ID: 110101",
        f"submitTimestamp: {now}_0",
        f"X-GW-NONCE: {uuid.uuid4()}",
        f"X-GW-TIME: {now}",
        "X-GW-TIME-OFFSET: 0",
    ]
    curl = shutil.which("curl.exe") or shutil.which("curl")
    if not curl:
        raise RuntimeError("未找到 curl，无法访问宁波银行公开接口")
    command = [curl, "--http1.1", "--tlsv1.2", "--silent", "--show-error", "--max-time", "30", "-A", USER_AGENT]
    for header in headers:
        command.extend(["-H", header])
    command.append(f"{NBCB_ENDPOINT}?{query}")
    result = subprocess.run(
        command,
        capture_output=True,
        text=False,
        timeout=35,
        check=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw_stdout = result.stdout or b""
    try:
        stdout = raw_stdout.decode("utf-8")
    except UnicodeDecodeError:
        stdout = raw_stdout.decode("gb18030", errors="replace")
    stderr = (result.stderr or b"").decode("utf-8", errors="replace")
    if result.returncode != 0:
        safe_stderr = stderr.strip()[:300].encode("ascii", "backslashreplace").decode("ascii")
        raise RuntimeError(f"宁波银行接口请求失败：{safe_stderr}")
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise RuntimeError("宁波银行接口返回了无法解析的数据") from exc
    head = payload.get("head") or {}
    if head.get("H_STATUS") != "000000":
        raise RuntimeError(f"宁波银行接口未成功：{head.get('H_MSG') or head.get('H_STATUS') or '未知错误'}")
    return payload.get("body") or {}


class BaseCollector:
    issuer = ""
    mode = "待配置"
    source = ""

    def status(self) -> CollectorStatus:
        return CollectorStatus(
            name=f"{self.issuer}净值采集器",
            issuer=self.issuer,
            mode=self.mode,
            status="ready",
            message=f"已发现公开数据入口，可运行 live 同步。来源：{self.source}",
            lastRun=None,
        )


class JiaoYinCollector(BaseCollector):
    issuer = "交银理财"
    mode = "交行 App 分享页 + 官网公开净值接口"
    source = "https://www.bocommwm.com/"
    list_url = "https://www.bocommwm.com/BankCommSite/shtml/jylc/cn/2503328/list.shtml?channelId=2503328"
    default_share_register_code = "JY"

    def share_register_code(self, product: dict) -> str:
        default = os.getenv("FINANCE_JIAOYIN_SHARE_REGISTER_CODE", self.default_share_register_code)
        return str(product.get("bocomShareRegisterCode", default) or "").strip()

    def collect(self, limit: int = 20, keyword: str = "") -> list[dict]:
        """同步交银产品。

        交银首页只有少量热销产品，完整产品表在 iframe 中通过公开接口查询。
        keyword 用于按产品名称或代码补采，适合定向补齐历史持仓产品。
        """
        keyword = keyword.strip()
        cards = self._query_cards(limit, keyword)
        if not cards and not keyword.strip():
            cards = self._hot_cards(limit)
        products = []
        for card in cards:
            # 全量同步先使用列表行，避免为几千个产品逐一请求详情和历史净值。
            # 指定代码/名称时再补齐详情，保证定向查询的数据完整。
            row = card.get("listRow") or {}
            product = row
            if keyword:
                detail = post_jiaoyin("queryJylcProductDetail.do", {"c_fundcode": card["fundCode"], "c_productcode": ""})
                product = detail.get("result", {}).get("jylcProductBo") or row
            display_name = self._display_name(product.get("c_fundname") or card["name"])
            days = holding_days(display_name)
            if days > MAX_HOLDING_DAYS:
                continue
            registration = product.get("c_productcode") or card["fundCode"]
            history = []
            if keyword:
                history = self._history(card["fundCode"], registration)
            if not history and product.get("f_netvalue") not in (None, "", "--"):
                history = [{
                    "date": normalize_date(product.get("d_date") or product.get("d_cdate")),
                    "unitNav": float(product["f_netvalue"]),
                    "collectedAt": datetime.now().isoformat(timespec="seconds"),
                }]
            products.append({
                "id": f"jym-live-{card['fundCode']}",
                "productCode": registration,
                "fundCode": card["fundCode"],
                "name": display_name,
                "shortName": display_name,
                "issuer": self.issuer,
                "bank": product.get("c_agencyno") or "交通银行",
                "riskLevel": risk_code(product.get("c_level", "")),
                "operationMode": "开放式净值型",
                "holdingDays": days,
                "currency": product.get("c_moneytype") or "人民币",
                "inceptionDate": normalize_date(product.get("d_setupdate")),
                "source": "交银理财官网",
                "sourceUrl": card["sourceUrl"],
                "navHistory": history,
            })
        return products

    def _query_cards(self, limit: int, keyword: str) -> list[dict]:
        return [card for batch in self._iter_card_batches(limit, keyword) for card in batch]

    def _iter_card_batches(
        self, limit: int, keyword: str, request_delay: float = 0.0, progress=None, *, on_timeout=None,
    ) -> Iterator[list[dict]]:
        page_size = 15
        seen = set()
        params = {
            "pageStart": 1,
            "pageEnd": page_size,
            "product": "personal",
            "keyWord": keyword,
            "asc": None,
        }
        count = post_jiaoyin("queryJylcProductInfoCount.do", params).get("result", 0) or 0
        if not count:
            return
        page_count = (count + page_size - 1) // page_size
        if limit > 0:
            page_count = min(page_count, (limit + page_size - 1) // page_size)
        for page_index in range(1, page_count + 1):
            if page_index > 1 and request_delay > 0:
                time.sleep(request_delay)
            page_start = 1 + (page_index - 1) * page_size
            params = {
                "pageStart": page_start,
                "pageEnd": page_start + page_size - 1,
                "product": "personal",
                "keyWord": keyword,
                "asc": None,
            }
            try:
                rows = post_jiaoyin("queryJylcProductInfo.do", params).get("result", []) or []
            except Exception as exc:
                if on_timeout is None or not is_request_timeout(exc):
                    raise
                on_timeout(page_index, exc)
                continue
            if progress:
                progress(page_index, page_count, len(seen) + len(rows))
            cards = []
            for row in rows:
                fund_code = str(row.get("c_fundcode") or "").strip()
                if not fund_code or fund_code in seen:
                    continue
                seen.add(fund_code)
                cards.append({
                    "fundCode": fund_code,
                    "name": row.get("c_fundname") or fund_code,
                    "sourceUrl": f"https://www.bocommwm.com/BankCommSite/shtml/jylc/cn/2503328/2503403/list.shtml?channelId=2503328&c_fundcode={fund_code}",
                    "listRow": row,
                })
                if limit > 0 and len(seen) >= limit:
                    yield cards
                    return
            yield cards
            if len(rows) < page_size:
                break

    def collect_latest(self, request_delay: float = 0.35, progress=None) -> list[dict]:
        """按产品目录接口获取最新净值，不请求逐产品详情或历史。"""
        return [nav for batch in self.iter_latest_batches(request_delay, progress) for nav in batch]

    def iter_latest_batches(self, request_delay: float, progress=None, *, on_timeout=None) -> Iterator[list[dict]]:
        for cards in self._iter_card_batches(0, "", request_delay, progress, on_timeout=on_timeout):
            yield self._latest_from_cards(cards)

    def latest_for_product(self, product: dict) -> list[dict]:
        code = str(product.get("fundCode") or product["productCode"])
        cards = self._query_cards(0, code)
        return self._latest_from_cards([card for card in cards if card["fundCode"] == code])

    @staticmethod
    def _latest_from_cards(cards: list[dict]) -> list[dict]:
        now = datetime.now().isoformat(timespec="seconds")
        latest = []
        for card in cards:
            row = card.get("listRow") or {}
            if holding_days(row.get("c_fundname") or card["name"]) > MAX_HOLDING_DAYS:
                continue
            value = row.get("f_netvalue")
            nav_date = normalize_date(row.get("d_date") or row.get("d_cdate"))
            if value not in (None, "", "--") and nav_date:
                latest.append({
                    "fundCode": card["fundCode"],
                    "date": nav_date,
                    "unitNav": float(value),
                    "collectedAt": now,
                })
        return latest

    def _hot_cards(self, limit: int) -> list[dict]:
        page = fetch_text(self.list_url)
        cards = []
        pattern = re.compile(r'<a\s+([^>]*class=["\'][^"\']*productdetails[^"\']*["\'][^>]*)>(.*?)</a>', re.S | re.I)
        seen = set()
        for match in pattern.finditer(page):
            attributes, block = match.groups()
            href_match = re.search(r'href=["\']([^"\']+)["\']', attributes, re.I)
            if not href_match:
                continue
            href = href_match.group(1)
            fund_match = re.search(r"c_fundcode=([^&\"']+)", href)
            if not fund_match or fund_match.group(1) in seen:
                continue
            fund_code = fund_match.group(1)
            seen.add(fund_code)
            cards.append({"fundCode": fund_code, "name": class_text(block, "HPBoxsT1"), "sourceUrl": "https://www.bocommwm.com" + href, "listRow": {}})
            if len(cards) >= limit:
                break
        return cards

    @staticmethod
    def _display_name(value: str) -> str:
        value = re.sub(r"^交银理财", "", value or "").strip()
        return re.sub(r"理财产品$", "", value).strip() or value

    def official_history(self, product: dict) -> list[dict]:
        fund_code = product.get("fundCode") or product["productCode"]
        detail = post_jiaoyin("queryJylcProductDetail.do", {"c_fundcode": fund_code, "c_productcode": ""})
        row = detail.get("result", {}).get("jylcProductBo") or {}
        registration = row.get("c_productcode") or product.get("productCode") or fund_code
        return self._history(fund_code, registration)

    @staticmethod
    def _history(fund_code: str, registration: str) -> list[dict]:
        payload = post_jiaoyin("queryJylcBreakDetail.do", {
            "c_fundcode": fund_code, "c_interestway": "0", "c_productcode": registration,
            "type": "max", "queryList": 1,
        })
        values = payload.get("result", {}).get("profitList", []) or []
        now = datetime.now().isoformat(timespec="seconds")
        return [
            {"date": normalize_date(item.get("d_cdate") or item.get("d_date")), "unitNav": float(item["f_netvalue"]), "cumulativeNav": float(item.get("f_totalnetvalue") or item["f_netvalue"]), "collectedAt": now}
            for item in values if item.get("f_netvalue") not in (None, "", "--") and normalize_date(item.get("d_cdate") or item.get("d_date"))
        ]


class ZhongYinCollector(BaseCollector):
    issuer = "中银理财"
    mode = "官网 JSON + 净值接口"
    source = "https://www.bocwm.cn/"
    api_url = "https://www.bocwm.cn/webApi/cms/product/queryStaticProducts"

    def collect_latest(self, request_delay: float = 0.8, progress=None) -> list[dict]:
        """分页获取产品列表中的最新净值，不请求逐产品历史。"""
        return [nav for batch in self.iter_latest_batches(request_delay, progress) for nav in batch]

    def iter_latest_batches(self, request_delay: float, progress=None, *, on_timeout=None) -> Iterator[list[dict]]:
        payload = self._list_payload()
        page_size = payload["pageSize"]
        first = fetch_json(self.api_url, payload)
        data = first.get("data", {})
        total = int(data.get("total") or 0)
        page_count = (total + page_size - 1) // page_size
        rows = list(data.get("rows", []) or [])
        seen = len(rows)
        if progress:
            progress(1, page_count, seen)
        yield self._latest_from_rows(rows)
        for page_no in range(2, page_count + 1):
            if request_delay > 0:
                time.sleep(request_delay)
            payload["pageNo"] = page_no
            try:
                rows = fetch_json(self.api_url, payload).get("data", {}).get("rows", []) or []
            except Exception as exc:
                if on_timeout is None or not is_request_timeout(exc):
                    raise
                on_timeout(page_no, exc)
                continue
            seen += len(rows)
            if progress:
                progress(page_no, page_count, seen)
            yield self._latest_from_rows(rows)

    @staticmethod
    def _list_payload(keyword: str = "") -> dict:
        return {
            "style": "", "timeLimit": "", "riskLevel": "", "currency": "", "productTypeName": "",
            "productClass": [5], "investorRange": "/151/183", "productKeyword": keyword, "pageNo": 1, "pageSize": 100,
        }

    def latest_for_product(self, product: dict) -> list[dict]:
        code = str(product.get("fundCode") or product["productCode"])
        data = fetch_json(self.api_url, self._list_payload(code)).get("data", {})
        return self._latest_from_rows([row for row in data.get("rows") or [] if str(row.get("productCode")) == code])

    @staticmethod
    def _latest_from_rows(rows: list[dict]) -> list[dict]:
        now = datetime.now().isoformat(timespec="seconds")
        return [
            {
                "fundCode": row.get("productCode"),
                "date": normalize_date(row.get("releaseDate")),
                "unitNav": float(row["shareNetWorth"]),
                "cumulativeNav": float(row.get("cumulativeNetWorth") or row["shareNetWorth"]),
                "collectedAt": now,
            }
            for row in rows
            if row.get("productCode") and row.get("shareNetWorth") not in (None, "", "--") and row.get("releaseDate")
            and holding_days(row.get("productName") or "") <= MAX_HOLDING_DAYS
        ]

    def collect(self, limit: int = 0) -> list[dict]:
        payload = self._list_payload()
        page_size = payload["pageSize"]
        first = fetch_json(self.api_url, payload)
        data = first.get("data", {})
        total = int(data.get("total") or 0)
        page_count = (total + page_size - 1) // page_size
        if limit > 0:
            page_count = min(page_count, (limit + page_size - 1) // page_size)
        rows = list(data.get("rows", []) or [])
        for page_no in range(2, page_count + 1):
            payload["pageNo"] = page_no
            response = fetch_json(self.api_url, payload)
            rows.extend(response.get("data", {}).get("rows", []) or [])
        if limit > 0:
            rows = rows[:limit]
        products = []
        for row in rows:
            fund_code = row.get("productCode") or ""
            days = holding_days(row.get("productName") or "")
            if not fund_code or days > MAX_HOLDING_DAYS:
                continue
            history = []
            if row.get("shareNetWorth") not in (None, "", "--") and row.get("releaseDate"):
                history = [{
                    "date": normalize_date(row.get("releaseDate")),
                    "unitNav": float(row["shareNetWorth"]),
                    "cumulativeNav": float(row.get("cumulativeNetWorth") or row["shareNetWorth"]),
                    "collectedAt": datetime.now().isoformat(timespec="seconds"),
                }]
            products.append({
                "id": f"bocwm-live-{fund_code}",
                "productCode": fund_code,
                "fundCode": fund_code,
                "name": row.get("productName") or fund_code,
                "shortName": row.get("productName") or fund_code,
                "issuer": self.issuer,
                "bank": "中国银行",
                "riskLevel": risk_code(row.get("riskLevel", "")),
                "operationMode": "开放式净值型",
                "holdingDays": days,
                "currency": "人民币",
                "inceptionDate": row.get("releaseDate"),
                "source": "中银理财官网",
                "sourceUrl": "https://www.bocwm.cn/html/1" + (row.get("productDetailUrl") or ""),
                "navHistory": history,
            })
        return products

    @staticmethod
    def _history(fund_code: str) -> list[dict]:
        url = "https://www.bocwm.cn/webApi/cms/productNetWorth/getNetWorthImageByCode?" + urlencode({"productCode": fund_code})
        response = fetch_json(url)
        now = datetime.now().isoformat(timespec="seconds")
        dates = response.get("dateList", []) or []
        units = response.get("shareNetWorthList", []) or []
        totals = response.get("cumulativeNetWorthList", []) or []
        return [
            {"date": normalize_date(day), "unitNav": float(unit), "cumulativeNav": float(totals[index]) if index < len(totals) and totals[index] else float(unit), "collectedAt": now}
            for index, (day, unit) in enumerate(zip(dates, units)) if unit not in (None, "", "--")
        ]


class PuYinCollector(BaseCollector):
    issuer = "浦银理财"
    mode = "官网 JSON 产品目录 + 净值接口"
    source = "https://www.spdb-wm.com/financialProducts/"
    api_url = "https://www.spdb-wm.com/api/search"

    def __init__(self):
        self._resources = ExitStack()
        self._page = None

    def close(self) -> None:
        self._page = None
        self._resources.close()

    def _open_page(self):
        if self._page is None:
            try:
                from playwright.sync_api import sync_playwright
            except ImportError as exc:
                raise RuntimeError("浦银采集需要安装 Playwright，请参阅 README") from exc

            with ExitStack() as resources:
                playwright = resources.enter_context(sync_playwright())
                channel = os.getenv("FINANCE_PUYIN_BROWSER_CHANNEL") or ("msedge" if os.name == "nt" else None)
                browser = playwright.chromium.launch(channel=channel, timeout=30_000)
                resources.callback(browser.close)
                page = browser.new_page()
                response = page.goto(self.source, wait_until="domcontentloaded", timeout=30_000)
                if response is None:
                    raise RuntimeError("浦银官网查询页无响应")
                if not response.ok:
                    raise HTTPError(self.source, response.status, "浦银官网查询页加载失败", {}, None)
                self._page = page
                self._resources = resources.pop_all()
        return self._page

    def read_public_files(self, urls: list[str], max_bytes: int) -> dict[str, bytes | RuntimeError]:
        page = self._open_page()
        replies = page.evaluate(
            """async ({urls, maxBytes}) => Promise.all(urls.map(async (url) => {
                try {
                    const response = await fetch(url, {
                        redirect: 'error',
                        signal: AbortSignal.timeout(25000),
                    });
                    if (!response.ok) throw new Error(`HTTP ${response.status}`);
                    const reader = response.body.getReader();
                    const chunks = [];
                    let size = 0;
                    for (;;) {
                        const {done, value} = await reader.read();
                        if (done) break;
                        size += value.length;
                        if (size > maxBytes) {
                            await reader.cancel();
                            throw new Error('文件超过下载大小限制');
                        }
                        chunks.push(value);
                    }
                    const encoded = await new Promise((resolve, reject) => {
                        const file = new FileReader();
                        file.onload = () => resolve(file.result.split(',', 2)[1]);
                        file.onerror = () => reject(file.error);
                        file.readAsDataURL(new Blob(chunks));
                    });
                    return [url, encoded, null];
                } catch (error) {
                    return [url, null, String(error)];
                }
            }))""",
            {"urls": urls, "maxBytes": max_bytes},
        )
        return {url: RuntimeError(f"{url}：{error}") if error else base64.b64decode(encoded)
                for url, encoded, error in replies}

    def _fetch_json(self, payload: dict) -> dict:
        # Run fetch in the Chromium page so it uses the browser's HTTPS stack.
        status, body = self._open_page().evaluate(
            """async ({url, payload}) => {
                const response = await fetch(url, {
                    method: 'POST',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify(payload),
                    redirect: 'error',
                    signal: AbortSignal.timeout(30000),
                });
                return [response.status, await response.text()];
            }""",
            {"url": self.api_url, "payload": payload},
        )
        if not 200 <= status < 300:
            raise HTTPError(self.api_url, status, "浦银官网接口请求失败", {}, None)
        response = json.loads(body)
        if not isinstance(response, dict) or not isinstance(response.get("data"), dict):
            raise ValueError("浦银官网返回的净值数据格式异常")
        return response

    @staticmethod
    def _payload(child: int, page: int, size: int, searchword: str = "") -> dict:
        return {
            "chlid": child, "cutsize": 150, "dynexpr": [], "dynidx": 1,
            "extopt": [], "orderby": "", "page": page, "size": size,
            "searchword": searchword,
        }

    @staticmethod
    def _active_rows(rows: list[dict]) -> list[dict]:
        # 官网状态：9 已发行、5 募集中、10 到期。私募也不在本项目公开目录中。
        return [row for row in rows if row.get("raiseType") != "2" and row.get("prodStatus") != "10"]

    def _catalog(self) -> list[dict]:
        response = self._fetch_json(self._payload(1007, 1, 99999))
        return self._active_rows(response.get("data", {}).get("content", []) or [])

    @staticmethod
    def _display_rows(rows: list[dict]) -> list[dict]:
        grouped: dict[str, dict] = {}
        order: list[str] = []
        for row in rows:
            code = str(row.get("registCode") or "")
            if not code:
                continue
            if code not in grouped:
                grouped[code] = {"mother": None, "children": []}
                order.append(code)
            if row.get("subFlag") == "S":
                grouped[code]["children"].append(row)
            elif grouped[code]["mother"] is None:
                grouped[code]["mother"] = row
        result = []
        for code in order:
            group = grouped[code]
            mother = group["mother"]
            if group["children"]:
                result.extend((child, mother or child) for child in group["children"])
            elif mother:
                result.append((mother, mother))
        return result

    @staticmethod
    def _product(sale: dict, mother: dict) -> dict:
        is_share = sale.get("subFlag") == "S"
        code = str(sale.get("saleCode") if is_share else sale.get("prodCode") or sale.get("registCode") or "").strip()
        name = sale.get("saleName") or mother.get("prodName") or code
        return {
            "id": f"spdbwm-live-{code}", "productCode": code, "fundCode": code,
            "registrationCode": mother.get("registCode") or sale.get("registCode") or "",
            "saleCode": sale.get("saleCode") or "", "subFlag": sale.get("subFlag") or "M",
            "name": name, "shortName": name, "issuer": "浦银理财", "bank": "浦发银行",
            "riskLevel": risk_code(normalize_puyin_risk(mother.get("riskLevel") or sale.get("riskLevel"))),
            "operationMode": {"1": "封闭式", "2": "开放式"}.get(sale.get("prodMode") or mother.get("prodMode"), ""),
            "holdingDays": holding_days(name),
            "currency": {"CNY": "人民币"}.get(sale.get("currency") or mother.get("currency"), sale.get("currency") or "人民币"),
            "inceptionDate": None, "source": "浦银理财官网",
            "sourceUrl": f"https://www.spdb-wm.com/financialProducts/cpxq.shtml?REAL_PRD_CODE={code}",
            "navHistory": [],
        }

    def collect(self, limit: int = 0) -> list[dict]:
        products = [self._product(sale, mother) for sale, mother in self._display_rows(self._catalog())]
        eligible = [product for product in products if product["holdingDays"] <= MAX_HOLDING_DAYS]
        return eligible[:limit] if limit > 0 else eligible

    @staticmethod
    def _searchword(product: dict) -> str:
        if product.get("subFlag") == "S":
            return f"(subShareCode='{product.get('saleCode') or product.get('fundCode')}')"
        return f"(prodRegCode='{product.get('registrationCode') or product.get('fundCode')}')"

    def _query_nav(self, product: dict, size: int = 999) -> list[dict]:
        response = self._fetch_json(self._payload(1008, 1, size, self._searchword(product)))
        return response.get("data", {}).get("content", []) or []

    @staticmethod
    def _to_history(rows: list[dict]) -> list[dict]:
        now = datetime.now().isoformat(timespec="seconds")
        result = []
        for row in rows:
            value = row.get("shareNetVal")
            day = normalize_date(row.get("netValueDate"))
            if value in (None, "", "--") or not day:
                continue
            result.append({
                "date": day, "unitNav": float(value),
                "cumulativeNav": float(row.get("acumltNetVal") or value), "collectedAt": now,
            })
        return result

    def _history(self, product: dict) -> list[dict]:
        return self._to_history(self._query_nav(product, 999))

    def _latest(self, product: dict) -> list[dict]:
        history = self._to_history(self._query_nav(product, 1))
        return history[-1:] if history else []

    def collect_latest(self, request_delay: float = 0.3, progress=None, products: list[dict] | None = None) -> list[dict]:
        """收集全部批次的最新净值。"""
        return [nav for batch in self.iter_latest_batches(request_delay, progress, products) for nav in batch]

    def iter_latest_batches(
        self, request_delay: float = 0.3, progress=None, products: list[dict] | None = None, *, on_timeout=None,
    ) -> Iterator[list[dict]]:
        """每批查完就交给调用方，恢复迭代后再等待并请求下一批。"""
        targets = self.collect() if products is None else [
            item for item in products if item.get("holdingDays", 0) <= MAX_HOLDING_DAYS
        ]
        seen = set()
        batch_size = 50
        batches = [targets[index:index + batch_size] for index in range(0, len(targets), batch_size)]
        for batch_index, batch in enumerate(batches, start=1):
            terms = []
            by_share: dict[str, dict] = {}
            by_registration: dict[str, dict] = {}
            for item in batch:
                if item.get("subFlag") == "S":
                    code = str(item.get("saleCode") or item.get("fundCode") or "")
                    field = "subShareCode"
                    by_share[code] = item
                else:
                    code = str(item.get("registrationCode") or item.get("fundCode") or "")
                    field = "prodRegCode"
                    by_registration[code] = item
                if code:
                    terms.append(f"{field}='{code}'")
            if not terms:
                continue
            searchword = "(" + " or ".join(terms) + ")"
            try:
                response = self._fetch_json(self._payload(1008, 1, 20000, searchword))
            except Exception as exc:
                if on_timeout is None or not is_request_timeout(exc):
                    raise
                on_timeout(batch, exc)
                if request_delay > 0 and batch_index < len(batches):
                    time.sleep(request_delay)
                continue
            rows = response.get("data", {}).get("content", []) or []
            matched = []
            # 官网接口按净值日期倒序返回；每个 share/registration 首次出现的记录就是最新值。
            for row in rows:
                share_code = str(row.get("subShareCode") or "")
                registration = str(row.get("prodRegCode") or "")
                item = by_share.get(share_code) or by_registration.get(registration)
                match_code = share_code if share_code in by_share else registration
                if item and match_code not in seen:
                    values = self._to_history([row])
                    if values:
                        seen.add(match_code)
                        matched.append({"fundCode": str(item.get("fundCode")), **values[-1]})
            if progress:
                progress(batch_index, len(batches), len(seen))
            yield matched
            if request_delay > 0 and batch_index < len(batches):
                time.sleep(request_delay)


class ChinaWealthVerificationRequired(RuntimeError):
    """The public disclosure site is asking the operator to verify access."""


class BocomShareBrowser(BaseCollector):
    share_url = "https://mbank.95559.com.cn/mobs6/wm/WM1/NWM1001.html"
    nav_route = "PRDAFD0002.ajax"
    metrics_route = "PRDAFD0003.ajax"
    detail_route = "PRDAFD0007.ajax"
    share_form_fields = {
        "bcm_channel", "cardDateLost", "category", "fivePointLost", "isNewJump", "isWap",
        "method", "ninePageCode", "pageCode", "processCode", "servNm", "targetPageCode",
    }

    def __init__(self, *, interactive: bool = False):
        self._resources = ExitStack()
        self._browser = None
        self._interactive = interactive
        self._share_page = None
        self._share_templates = {}
        self.last_share_mode = "打开页面"
        self.last_share_fallback = ""

    def close(self) -> None:
        self._share_page = None
        self._share_templates.clear()
        self._browser = None
        self._resources.close()

    def open(self) -> None:
        if self._browser is None:
            from playwright.sync_api import sync_playwright

            with ExitStack() as resources:
                playwright = resources.enter_context(sync_playwright())
                channel = os.getenv("FINANCE_PUYIN_BROWSER_CHANNEL") or ("msedge" if os.name == "nt" else None)
                self._browser = playwright.chromium.launch(channel=channel, headless=not self._interactive, timeout=30_000)
                resources.callback(self._browser.close)
                self._resources = resources.pop_all()

    def _new_page(self):
        self.open()
        page = self._browser.new_page()
        page.set_default_timeout(20_000)
        return page

    @staticmethod
    def _nav(day: str, unit: str, cumulative: str = "") -> dict | None:
        day = normalize_date(day)
        if not day or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day) or not re.fullmatch(r"\d+(?:\.\d+)?", unit):
            return None
        row = {"date": day, "unitNav": float(unit)}
        if re.fullmatch(r"\d+(?:\.\d+)?", cumulative):
            row["cumulativeNav"] = float(cumulative)
        return row

    @classmethod
    def _response_nav_history(cls, payload: object, code: str, *, legacy_table: bool = False) -> list[dict]:
        """Read the net-value table from the share page's AJAX response."""
        pending = [payload]
        history = {}
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if any(str(value.get(key) or code).strip() != code for key in ("prdCode", "productNo")):
                    continue
                pending.extend(item for key, item in value.items() if key != "dataList")
                rows = value.get("dataList")
                titles = value.get("titleList")
                if not isinstance(titles, list):
                    titles = []
                if isinstance(rows, list) and (titles or (legacy_table and "maxlength" in value and "maxBtnText" in value)):
                    if titles:
                        labels = [str(title.get("name", "") if isinstance(title, dict) else title) for title in titles]
                        day_index = next((idx for idx, label in enumerate(labels) if "日期" in label), None)
                        unit_index = next((idx for idx, label in enumerate(labels)
                                           if "单位净值" in label and "累计" not in label), None)
                        if day_index is None or unit_index is None:
                            continue
                        cumulative_index = next((idx for idx, label in enumerate(labels) if "累计" in label and "净值" in label), None)
                        change_index = next((idx for idx, label in enumerate(labels) if "涨跌幅" in label or "日增长率" in label), None)
                    else:
                        day_index, unit_index, cumulative_index, change_index = 0, 1, 2, 3
                    column_count = len(titles) or 4
                    for row in rows:
                        if not isinstance(row, list) or len(row) != column_count:
                            continue
                        change = str(row[change_index] or "").strip() if change_index is not None else ""
                        percent_change = re.fullmatch(r"[+-]?\d+(?:\.\d+)?%", change)
                        if not titles and change not in ("", "-", "--", "—") and not percent_change:
                            continue
                        cumulative = str(row[cumulative_index]).strip() if cumulative_index is not None else ""
                        nav = cls._nav(str(row[day_index]).strip(), str(row[unit_index]).strip(), cumulative)
                        if not nav:
                            continue
                        try:
                            date.fromisoformat(nav["date"])
                        except ValueError:
                            continue
                        if percent_change:
                            nav["dailyReturn"] = float(change[:-1]) / 100
                        history.setdefault(nav["date"], nav)
            elif isinstance(value, list):
                pending.extend(value)
        return [history[day] for day in sorted(history)]

    @classmethod
    def _response_share_metrics(cls, payload: object, code: str) -> dict:
        """Read the latest per-ten-thousand income and seven-day yield table."""
        pending = [payload]
        metrics = {}
        while pending:
            value = pending.pop()
            if isinstance(value, dict):
                if any(str(value.get(key) or code).strip() != code for key in ("prdCode", "productNo")):
                    continue
                pending.extend(item for key, item in value.items() if key != "dataList")
                rows = value.get("dataList")
                titles = value.get("titleList")
                if not isinstance(rows, list) or not isinstance(titles, list):
                    continue
                labels = [str(title.get("name", "") if isinstance(title, dict) else title) for title in titles]
                day_index = next((idx for idx, label in enumerate(labels) if "日期" in label), None)
                income_index = next((idx for idx, label in enumerate(labels) if "万份收益" in label), None)
                annualized_index = next((idx for idx, label in enumerate(labels)
                                         if "七日年化" in label or "7日年化" in label), None)
                if day_index is None or (income_index is None and annualized_index is None):
                    continue
                for row in rows:
                    if not isinstance(row, list) or len(row) != len(labels):
                        continue
                    day = normalize_date(str(row[day_index]).strip())
                    if not day or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", day):
                        continue
                    try:
                        date.fromisoformat(day)
                    except ValueError:
                        continue
                    item = {"date": day}
                    if income_index is not None:
                        raw_income = str(row[income_index]).strip().replace(",", "")
                        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?", raw_income):
                            item["incomePerTenThousand"] = float(raw_income)
                    if annualized_index is not None:
                        raw_annualized = str(row[annualized_index]).strip().replace(",", "")
                        if re.fullmatch(r"[+-]?\d+(?:\.\d+)?%", raw_annualized):
                            item["annualized7d"] = float(raw_annualized[:-1]) / 100
                    if len(item) > 1 and (not metrics or item["date"] > metrics["date"]):
                        metrics = item
            elif isinstance(value, list):
                pending.extend(value)
        return metrics

    @staticmethod
    def _response_has_ward_banner(payload: object, code: str) -> bool:
        """Match the banner observed on a confirmed Ward product's detail response."""
        pending = [(payload, False)]
        while pending:
            value, matched = pending.pop()
            if isinstance(value, list):
                pending.extend((item, matched) for item in value)
                continue
            if not isinstance(value, dict):
                continue
            codes = {str(value[field]).strip() for field in ("prdCode", "productNo") if value.get(field)}
            if codes and codes != {code}:
                continue
            matched = matched or bool(codes)
            banner = value.get("brandHeaderImageInfo")
            if matched and isinstance(banner, dict) and str(banner.get("brandHeaderImageFlag")) == "4":
                return True
            pending.extend((item, matched) for item in value.values())
        return False

    @staticmethod
    def _share_product_codes(payload: dict) -> set[str]:
        nodes = [payload]
        codes = set()
        while nodes:
            node = nodes.pop()
            if isinstance(node, dict):
                codes.update(str(node[key]).strip() for key in ("prdCode", "productNo") if node.get(key))
                nodes.extend(node.values())
            elif isinstance(node, list):
                nodes.extend(node)
        return codes

    def _read_reused_share(self, code: str, register_code: str, *, include_nav: bool, latest_only: bool) -> dict | None:
        def query(routes):
            requests = []
            for route in routes:
                endpoint, fields = self._share_templates[route]
                requests.append((route, endpoint, {**fields, "productNo": code, "registerCode": register_code}))
            replies = self._share_page.evaluate(
                """async requests => Promise.all(requests.map(async ([route, path, fields]) => {
                try {
                    const response = await fetch(path, {
                        method: "POST",
                        headers: {"Content-Type": "application/x-www-form-urlencoded; charset=UTF-8", "Accept": "application/json"},
                        body: new URLSearchParams(fields),
                        signal: AbortSignal.timeout(12000),
                        redirect: "error"
                    });
                    const payload = response.ok ? await response.json() : null;
                    return [route, response.status, payload];
                } catch (error) {
                    return [route, error.name === "TimeoutError" ? 408 : 0, null];
                }
            }))""", requests,
            )
            payloads = {}
            for route, status, payload in replies:
                if status in (401, 403, 429):
                    endpoint, _ = self._share_templates[route]
                    raise HTTPError(endpoint, status, "交行分享页拒绝查询", {}, None)
                if status == 200 and isinstance(payload, dict) and isinstance(payload.get("RSP_BODY"), dict):
                    payloads[route] = payload
                else:
                    reason = "超时" if status in (408, 504) else f"无有效响应（HTTP {status}）" if status else "请求失败"
                    self.last_share_fallback = f"{route} {reason}"
            return payloads

        routes = (self.detail_route, self.nav_route) if include_nav else (self.detail_route,)
        if self._share_page.is_closed() or any(route not in self._share_templates for route in routes):
            self.last_share_fallback = "复用页面已关闭或缺少请求模板"
            return None
        payloads = query(routes)
        detail = payloads.get(self.detail_route)
        if not detail:
            return None
        if self._share_product_codes(detail) != {code}:
            self.last_share_fallback = "沃德响应未能确认产品代码"
            return None
        tags = ["沃德优选"] if self._response_has_ward_banner(detail, code) else []
        result = {"bocomTags": tags, "wardTimedOut": False}
        if not include_nav:
            return result
        nav = payloads.get(self.nav_route)
        if nav is None:
            return None
        if self._share_product_codes(nav) - {code}:
            self.last_share_fallback = "净值响应的产品代码不符"
            return None
        rows = self._response_nav_history(nav, code, legacy_table=True)
        metrics = {}
        if not rows:
            if self.metrics_route not in self._share_templates:
                self.last_share_fallback = "缺少业绩请求模板"
                return None
            performance = query((self.metrics_route,)).get(self.metrics_route)
            if performance is None:
                return None
            if self._share_product_codes(performance) - {code}:
                self.last_share_fallback = "业绩响应的产品代码不符"
                return None
            metrics = self._response_share_metrics(performance, code)
            # Both data endpoints responded for this verified share. Let the
            # caller use its official-source fallback if neither has data.
        result.update(navHistory=rows[-1:] if latest_only else rows, shareMetrics=metrics, navTimedOut=False)
        if latest_only:
            result["responseNavHistory"] = rows
        return result

    def read_share(
        self, code: str, register_code: str, issuer_label: str, *, include_nav: bool = True,
        latest_only: bool = False, response_history: bool = False,
    ) -> dict:
        from playwright.sync_api import Error as PlaywrightError

        self.last_share_mode = "打开页面"
        self.last_share_fallback = ""
        can_reuse = not self._interactive and (latest_only or response_history or not include_nav)
        if can_reuse and self._share_page is not None:
            self.last_share_mode = "复用"
            try:
                result = self._read_reused_share(
                    code, register_code, include_nav=include_nav, latest_only=latest_only and not response_history,
                )
            except PlaywrightError:
                self.last_share_fallback = "复用页面请求异常"
                result = None
            if result is not None:
                return result
            self.last_share_mode = "逐页补查"

        page = self._new_page()
        templates = {}
        origin = urlsplit(self.share_url)

        def capture_form(request):
            url = urlsplit(request.url)
            route = url.path.rsplit("/", 1)[-1]
            if ((url.scheme, url.netloc) != (origin.scheme, origin.netloc) or request.method != "POST"
                    or route not in (self.nav_route, self.metrics_route, self.detail_route)):
                return
            fields = dict(parse_qsl(request.post_data or "", keep_blank_values=True))
            if fields.get("productNo") == code and fields.get("registerCode") == register_code:
                endpoint = urlunsplit((url.scheme, url.netloc, url.path, "", ""))
                templates[route] = (endpoint, {key: value for key, value in fields.items() if key in self.share_form_fields})

        try:
            if can_reuse:
                page.on("request", capture_form)
            result = self._read_share_page(
                page, code, register_code, issuer_label, include_nav=include_nav,
                latest_only=latest_only, response_history=response_history,
            )
            if can_reuse:
                page.remove_listener("request", capture_form)
                self._share_templates.update(templates)
                # The page requests either NAV or performance. Both use the same
                # form and service path, with only the process code changed.
                for source, target in ((self.nav_route, self.metrics_route), (self.metrics_route, self.nav_route)):
                    if source in templates and target not in self._share_templates:
                        endpoint, fields = templates[source]
                        base = endpoint.rsplit("/", 1)[0]
                        self._share_templates[target] = (f"{base}/{target}", {**fields, "processCode": target.removesuffix(".ajax")})
                if self._share_page is None or self._share_page.is_closed():
                    self._share_page = page
            return result
        finally:
            if page is not self._share_page:
                page.close()

    def _read_share_page(
        self, page, code: str, register_code: str, issuer_label: str, *, include_nav: bool = True,
        latest_only: bool = False, response_history: bool = False,
    ) -> dict:
        """Read one public share page and its own net-value response."""
        from playwright.sync_api import Error as PlaywrightError
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        with ExitStack() as resources:
            url = self.share_url + "?" + urlencode({"productNo": code, "registerCode": register_code, "channelShare": "wxhy"})
            origin = urlsplit(url)
            nav_route = self.nav_route
            metrics_route = self.metrics_route
            detail_route = self.detail_route
            responses = {}
            finished_responses = deque()
            pending_requests = set()
            failed_requests = set()
            last_activity = time.monotonic()

            def is_share_request(request):
                target = urlsplit(request.url)
                return (request.resource_type in ("xhr", "fetch")
                        and (target.scheme, target.netloc) == (origin.scheme, origin.netloc)
                        and target.path.rsplit("/", 1)[-1] in (nav_route, metrics_route, detail_route))

            def watch_request(request):
                nonlocal last_activity
                if is_share_request(request):
                    pending_requests.add(request)
                    last_activity = time.monotonic()

            def finish_request(request):
                nonlocal last_activity
                if request in pending_requests:
                    pending_requests.remove(request)
                    last_activity = time.monotonic()
                    if response := responses.pop(request, None):
                        finished_responses.append(response)

            def fail_request(request):
                nonlocal last_activity
                if request in pending_requests:
                    pending_requests.remove(request)
                    failed_requests.add(request)
                    responses.pop(request, None)
                    last_activity = time.monotonic()

            def watch_response(response):
                if response.request in pending_requests:
                    responses[response.request] = response

            page.on("request", watch_request)
            page.on("requestfinished", finish_request)
            page.on("requestfailed", fail_request)
            page.on("response", watch_response)
            for event, listener in (("request", watch_request), ("requestfinished", finish_request),
                                    ("requestfailed", fail_request), ("response", watch_response)):
                resources.callback(page.remove_listener, event, listener)
            response = page.goto(url, wait_until="domcontentloaded")
            if response and not response.ok:
                raise HTTPError(url, response.status, "交行分享页查询失败", {}, None)
            code_label = re.compile(rf"(?:[（(]\s*{re.escape(code)}\s*[）)]|^产品代码\s*[:：]\s*{re.escape(code)})$")
            issuer_labels = [issuer_label, issuer_label + "有限公司", issuer_label + "有限责任公司"]
            try:
                # The error dialog can be mounted with zero opacity before the data loads.
                state = page.wait_for_function(
                    """({pattern, issuers}) => {
                        function shown(element) {
                            return element?.checkVisibility({
                                opacityProperty: true, visibilityProperty: true
                            });
                        }
                        const lines = document.body.innerText.split('\\n').map(line => line.trim());
                        const code = new RegExp(pattern);
                        const hasIssuer = lines.some(line => issuers.includes(line)
                            || (line.startsWith(issuers[0]) && line.endsWith("理财产品")));
                        if (lines.some(line => code.test(line)) && hasIssuer) return "product";
                        const dialog = document.getElementById("dialogInnerDiv");
                        if (shown(dialog) && dialog.innerText.includes("产品太火爆了")) return "unavailable";
                        return false;
                    }""",
                    arg={"pattern": code_label.pattern, "issuers": issuer_labels},
                    timeout=20_000,
                ).json_value()
            except PlaywrightTimeout:
                raise TimeoutError("交行分享页 20 秒内未确认产品份额") from None
            if state == "unavailable":
                raise ValueError(f"交行分享页暂未提供产品份额 {code}")
            lines = [line.strip() for line in page.locator("body").inner_text().splitlines() if line.strip()]
            label = next((line for line in lines if code_label.search(line)), "")
            if not label or not any(line in issuer_labels or (line.startswith(issuer_label) and line.endswith("理财产品"))
                                    for line in lines):
                raise ValueError(f"交行分享页未确认产品份额 {code}")
            deadline = time.monotonic() + 20
            last_activity = time.monotonic()
            statuses = {}
            decoded_routes = set()
            by_date = {}
            share_metrics = {}
            has_ward = False
            while True:
                while finished_responses:
                    received = finished_responses.popleft()
                    route = urlsplit(received.url).path.rsplit("/", 1)[-1]
                    statuses.setdefault(route, []).append(received)
                    if not received.ok:
                        continue
                    try:
                        payload = received.json()
                    except (ValueError, PlaywrightError):
                        continue
                    if not isinstance(payload, (dict, list)):
                        continue
                    decoded_routes.add(route)
                    if route == detail_route:
                        has_ward |= self._response_has_ward_banner(payload, code)
                    elif include_nav and route == nav_route:
                        rows = self._response_nav_history(payload, code, legacy_table=True)
                        by_date.update((row["date"], row) for row in rows)
                    elif include_nav and not by_date:
                        metrics = self._response_share_metrics(payload, code)
                        if metrics and (not share_metrics or metrics["date"] > share_metrics["date"]):
                            share_metrics = metrics

                # A valid NAV takes precedence over performance. An open NAV request
                # must still finish before we can use performance as the fallback.
                nav_pending = any(urlsplit(request.url).path.endswith("/" + nav_route) for request in pending_requests)
                nav_ready = by_date or (share_metrics and nav_route in decoded_routes and not nav_pending)
                if detail_route in decoded_routes and (not include_nav or nav_ready):
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                if not pending_requests and time.monotonic() - last_activity >= 1:
                    break
                # Pump both request completion and failure events during the initial page load.
                page.wait_for_timeout(min(50, remaining * 1000))

            if by_date:
                share_metrics = {}
            response_rows = [by_date[day] for day in sorted(by_date)]
            tags = ["沃德优选"] if has_ward else []
            timed_out_routes = {urlsplit(request.url).path.rsplit("/", 1)[-1] for request in pending_requests}
            timed_out_routes.update(
                urlsplit(request.url).path.rsplit("/", 1)[-1]
                for request in failed_requests if "TIMED_OUT" in (request.failure or "")
            )
            details = statuses.get(detail_route, ())
            ward_timed_out = not tags and detail_route not in decoded_routes and (
                detail_route in timed_out_routes or any(item.status in (408, 504) for item in details)
            )
            tag_result = {"bocomTags": tags, "wardTimedOut": ward_timed_out}
            if not include_nav:
                if details and not ward_timed_out and not any(response.ok for response in details):
                    failed = details[-1]
                    raise HTTPError(failed.url, failed.status, "交行分享页沃德查询失败", {}, None)
                return tag_result
            nav_routes = (nav_route, metrics_route)
            nav_responses = [item for route in nav_routes for item in statuses.get(route, ())]
            has_data = bool(response_rows or share_metrics)
            if not has_data and not tags and nav_responses and not any(item.ok for item in nav_responses):
                failed = nav_responses[-1]
                raise HTTPError(failed.url, failed.status, "交行分享页净值查询失败", {}, None)
            nav_timed_out = not has_data and (
                any(route in timed_out_routes for route in nav_routes)
                or any(item.status in (408, 504) for item in nav_responses)
            )
            if nav_timed_out and not tags:
                raise TimeoutError(f"交行分享页未收到份额 {code} 的净值响应")
            if response_history:
                return {**tag_result, "navHistory": response_rows, "shareMetrics": share_metrics,
                        "navTimedOut": nav_timed_out}
            if latest_only:
                return {**tag_result, "navHistory": response_rows[-1:], "responseNavHistory": response_rows,
                        "shareMetrics": share_metrics, "navTimedOut": nav_timed_out}
            name = lines[lines.index(label) + 1] if lines.index(label) + 1 < len(lines) else label
            if not name.startswith(issuer_label.removesuffix("有限公司")):
                name = code_label.sub("", label).strip()
            term = lines[lines.index("投资期限") - 1] if "投资期限" in lines and lines.index("投资期限") > 0 else ""
            match = re.fullmatch(r"最低持有\s*(\d+)天", term)
            holding = int(match[1]) if match else (1 if term == "每日开放" and "日日开" in name else None)
            summary = lines[:lines.index("投资期限")] if "投资期限" in lines else []
            risk = re.search(r"^([1-5])R[（(]", "\n".join(summary), re.MULTILINE)
            inception = None
            published = None
            if "成立以来" in lines and lines.index("成立以来") + 3 < len(lines):
                start = lines.index("成立以来")
                period = re.fullmatch(r"(\d{4}/\d{2}/\d{2})-(\d{4}/\d{2}/\d{2})", lines[start + 1])
                annual = re.fullmatch(r"([+-]?\d+(?:\.\d+)?)%", lines[start + 3])
                if period:
                    inception = normalize_date(period[1])
                    if annual:
                        published = {"date": normalize_date(period[2]), "value": float(annual[1]) / 100}
            disclosed = {
                "name": name, "holdingDays": holding, "riskLevel": f"R{risk[1]}" if risk else "",
                "inceptionDate": inception, "publishedInceptionReturn": published,
                "bank": "交通银行", "navSourceUrl": url, "navHistory": response_rows,
            }
            if share_metrics:
                disclosed["shareMetrics"] = share_metrics
            if tags:
                disclosed["bocomTags"] = tags
            if ward_timed_out:
                disclosed["wardTimedOut"] = True
            if nav_timed_out:
                disclosed["navTimedOut"] = True
            return disclosed


class SchroderCollector(BocomShareBrowser):
    issuer = "施罗德交银理财"
    mode = "中国理财网公开披露页面"
    source = "https://xinxipilu.chinawealth.com.cn/prodType?jgbh=Z70070"
    detail_url = "https://xinxipilu.chinawealth.com.cn/queryMenu/prodType/prodTypeDetail"

    def _wait_for_data(self, page, content) -> None:
        verification = page.get_by_text("请完成安全验证", exact=True).filter(visible=True).first
        content.filter(visible=True).or_(verification).first.wait_for()
        if verification.is_visible():
            if not self._interactive:
                raise ChinaWealthVerificationRequired("中国理财网要求人工安全验证，可手动运行 --issuer schroder --interactive")
            print("请在浏览器中完成中国理财网的安全验证。", flush=True)
            verification.wait_for(state="hidden", timeout=180_000)
        content.first.wait_for()

    @staticmethod
    def _table_rows(table) -> list[list[str]]:
        return table.locator("tbody tr").evaluate_all(
            "rows => rows.map(row => Array.from(row.cells, cell => cell.innerText.trim()))"
        )

    @classmethod
    def _product(cls, row: list[str]) -> dict | None:
        if len(row) != 11:
            return None
        _, name, registration, status, _, mode, risk, term, share, unit, day = row
        if not re.fullmatch(r"Z70070\d+", registration) or status not in {"存续", "募集"} or "测试" in name:
            return None
        days = re.search(r"(\d+)\s*(?:个)?\s*(天|日|周|月|年)\s*(?:最短|最低)?持有", name)
        if days:
            holding = int(days[1]) * {"天": 1, "日": 1, "周": 7, "月": 30, "年": 365}[days[2]]
        elif "日日开" in name or "日开" in name or term == "每日" and "现金" in name:
            holding = 1
        else:
            return None
        if holding > MAX_HOLDING_DAYS or "封闭" in mode:
            return None

        share = share if re.fullmatch(r"[A-Za-z0-9]+", share) else ""
        code = share or registration
        latest = cls._nav(day, unit)
        risk_level = {"一": "R1", "二": "R2", "三": "R3", "四": "R4", "五": "R5"}.get(risk[:1], risk_code(risk))
        return {
            "id": f"schroder-{registration}-{code}", "name": name, "shortName": name,
            "issuer": cls.issuer, "bank": "", "productCode": code, "fundCode": code,
            "registrationCode": registration, "shareCode": share, "riskLevel": risk_level,
            "holdingDays": holding, "operationMode": mode,
            "source": "中国理财网", "sourceUrl": f"{cls.detail_url}?prodRegCode={registration}",
            "navHistory": [latest] if latest else [],
        }

    def collect(self, *, progress=None) -> list[dict]:
        from playwright.sync_api import TimeoutError as PlaywrightTimeout

        with ExitStack() as resources:
            page = self._new_page()
            resources.callback(page.close)
            response = page.goto(self.source, wait_until="domcontentloaded")
            if response and not response.ok:
                raise HTTPError(self.source, response.status, "中国理财网目录查询失败", {}, None)
            table = page.locator(".el-table").filter(has=page.locator(".table-column-click"))
            rows = table.locator("tbody tr")
            self._wait_for_data(page, rows.first)
            next_page = page.get_by_role("button", name="下一页", exact=True)
            products = {}
            seen_registrations = set()
            seen = 0
            total_text = page.locator(".el-pagination__total").inner_text()
            total = int(re.search(r"\d+", total_text)[0])
            while seen < total:
                batch = self._table_rows(table)
                numbers = [row[0] for row in batch]
                registrations = {row[2] for row in batch}
                if (not batch or numbers != [str(i) for i in range(seen + 1, seen + len(batch) + 1)]
                        or registrations & seen_registrations):
                    raise RuntimeError("施罗德目录换页后未返回新的产品数据")
                seen_registrations.update(registrations)
                for row in batch:
                    product = self._product(row)
                    if product:
                        products[product["id"]] = product
                seen += len(batch)
                if progress:
                    progress(seen, total)
                if seen < total:
                    next_page.click()
                    next_rows = rows.filter(
                        has=page.get_by_text(str(seen + 1), exact=True),
                        has_not=page.get_by_text(batch[0][2], exact=True),
                    )
                    try:
                        self._wait_for_data(page, next_rows.first)
                    except PlaywrightTimeout as exc:
                        displayed = self._table_rows(table)
                        if displayed and [row[2] for row in displayed] == [row[2] for row in batch]:
                            raise RuntimeError(f"中国理财网施罗德目录换页后仍返回上一页的 {len(displayed)} 条产品") from exc
                        raise
            if seen != total or not products:
                raise RuntimeError("施罗德产品列表未完整读取")
            return list(products.values())

    def history(self, product: dict) -> list[dict]:
        registration = product.get("registrationCode") or ""
        share_code = product.get("shareCode") or ""
        if not re.fullmatch(r"Z70070\d+", registration) or not re.fullmatch(r"[A-Za-z0-9]+", share_code):
            raise ValueError("缺少有效的施罗德登记编码或份额代码")
        from playwright.sync_api import expect

        with ExitStack() as resources:
            page = self._new_page()
            resources.callback(page.close)
            url = f"{self.detail_url}?prodRegCode={registration}"
            response = page.goto(url, wait_until="domcontentloaded")
            if response and not response.ok:
                raise HTTPError(url, response.status, "中国理财网详情查询失败", {}, None)
            nav_header = page.get_by_role("columnheader", name=re.compile(r"^份额累计净值\s*\("))
            table = page.locator(".el-table").filter(has=nav_header)
            self._wait_for_data(page, table)
            share_field = page.locator(".mb10").filter(has_text="子份额代码：").locator(".el-select").first
            share = share_field.locator("input")
            self._wait_for_data(page, share)
            if share.input_value() != share_code:
                share_field.click()
                option = page.get_by_role("listitem").filter(
                    has_text=re.compile(rf"^\s*{re.escape(share_code)}\s*$"), visible=True
                )
                with page.expect_response(lambda response: response.url.endswith("/product/getNetValueList")) as result:
                    option.click()
                nav_response = result.value
                if not nav_response.ok:
                    raise HTTPError(nav_response.url, nav_response.status, "中国理财网净值查询失败", {}, None)
                nav_response.finished()
                # Give the page a render cycle after the selected share's request completes.
                page.evaluate("() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)))")
                expect(share).to_have_value(share_code)
            date_cell = table.get_by_role("cell", name=re.compile(r"^\d{4}[/-]\d{2}[/-]\d{2}$"))
            self._wait_for_data(page, date_cell.first)
            history = [nav for row in self._table_rows(table) if len(row) >= 3 and (nav := self._nav(*row[:3]))]
            if not history:
                raise ValueError(f"中国理财网未披露份额 {share_code} 的净值")
            return history

    def share_data(self, code: str) -> dict:
        return self.read_share(code, "JS", self.issuer)


class NingBoCollector(BaseCollector):
    issuer = "宁波银行"
    mode = "官网产品目录 + 公开额度接口"
    source = NBCB_PAGE_URL

    @staticmethod
    def _row_product(row: dict) -> dict:
        """将宁波银行目录记录转换为理财雷达产品记录。

        宁波银行页面同时包含自营和代销产品，但它公开的是销售目录，
        不一定提供产品净值，因此这里允许 navHistory 为空。
        """
        code = str(row.get("prdCode") or row.get("productCode") or "").strip()
        name = str(row.get("prdName") or row.get("prdShortName") or code).strip()
        manager = str(row.get("taName") or row.get("issuerName") or "").strip()
        risk = risk_code(str(row.get("riskName") or row.get("riskLevel") or ""))
        deadline = str(row.get("prdDeadlineShow") or "")
        return {
            "id": f"nbcb-{code}",
            "productCode": code,
            "fundCode": code,
            "name": name,
            "shortName": name,
            "issuer": "宁波银行",
            "bank": "宁波银行（代销）",
            "managerName": manager,
            "distributionType": "代销",
            "riskLevel": risk,
            "operationMode": deadline or "净值型理财",
            "holdingDays": holding_days(deadline),
            "currency": "人民币",
            "inceptionDate": normalize_date(row.get("ipoStartDate")),
            "source": "宁波银行官网产品目录",
            "sourceUrl": NBCB_PAGE_URL,
            "navHistory": [],
        }

    def query_product(self, product_code: str) -> dict:
        """按产品代码精确查询宁波银行销售目录。"""
        code = str(product_code or "").strip()
        if not code:
            raise ValueError("宁波银行产品代码不能为空")
        body = fetch_nbcb_json({
            "turnPageBeginPos": 1,
            "turnPageShowNum": 10,
            "prdNameOrCode": code,
            "offSet": 1,
            "currPage": 1,
        })
        rows = body.get("list") or []
        item = next((row for row in rows if str(row.get("prdCode") or row.get("productCode") or "").strip().upper() == code.upper()), None)
        if not item:
            raise LookupError(f"宁波银行未找到产品代码 {code}")
        return self._row_product(item)

    def query_quota(self, product_code: str) -> dict:
        code = str(product_code or "").strip()
        if not code:
            raise ValueError("宁波银行产品代码不能为空")
        body = fetch_nbcb_json({
            "turnPageBeginPos": 1,
            "turnPageShowNum": 6,
            "prdNameOrCode": code,
            "offSet": 1,
            "currPage": 1,
        })
        rows = body.get("list") or []
        item = next((row for row in rows if str(row.get("prdCode") or row.get("productCode") or "").strip().upper() == code.upper()), None)
        if not item:
            raise LookupError(f"宁波银行未找到产品代码 {code}")
        try:
            quota = (float(item.get("perUseLimit") or 0) + float(item.get("adjustUseLimit") or 0)) / 10000
        except (TypeError, ValueError) as exc:
            raise RuntimeError("宁波银行返回的可售额度格式异常") from exc
        return {
            "productCode": str(item.get("prdCode") or code),
            "productName": str(item.get("prdName") or item.get("prdShortName") or code),
            "quota": quota,
            "status": str(item.get("status") or ""),
            "sourceUrl": f"{NBCB_PAGE_URL}?productCode={code}",
            "checkedAt": datetime.now().isoformat(timespec="seconds"),
        }


class SourceRegistry:
    def __init__(self):
        self.collectors = [JiaoYinCollector(), ZhongYinCollector(), PuYinCollector(), NingBoCollector()]

    def status(self) -> list[dict]:
        return [collector.status().__dict__ for collector in self.collectors]
