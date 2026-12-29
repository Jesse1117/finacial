"""Build the PuYin share-to-bank catalog from public product documents."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from io import BytesIO
from pathlib import Path
from urllib.parse import quote, urljoin, urlsplit

from collectors import PuYinCollector
from update_nav import PUYIN_CHANNEL_CATALOG, read_products, write_catalog


DISCLOSURE_ROOT = "https://www.spdb-wm.com/financialProducts/"
DISCLOSURE_INDEXES = ("XXPL/XXPL.json", "cpsms/index.json")
PARSER_VERSION = 1
MAX_FILE_BYTES = 25_000_000
SHARE_CODE = re.compile(r"([A-Z][A-Z0-9]?)类份额[（(]销售代码[:：]?([A-Z0-9]{4,24})[）)]")
SELLING_BANK = re.compile(
    r"([A-Z][A-Z0-9]?)类份额(?:代理)?销售机构[:：](?:(?:销售机构)?名称[:：])?"
    r"([\u4e00-\u9fff]{2,26}?银行(?:股份有限公司|有限责任公司|有限公司)?)"
    r"(?=住所|地址|客户服务|联系电话|服务电话|[；;。]|$)"
)


def is_disclosure_url(url: str) -> bool:
    target = urlsplit(url)
    return (target.scheme, target.netloc) == ("https", "www.spdb-wm.com") and target.path.startswith("/financialProducts/")


def fetch_with_curl(curl: str, url: str) -> subprocess.CompletedProcess:
    return subprocess.run(
        [curl, "--fail", "--silent", "--show-error", "--max-time", "25", "--max-filesize", str(MAX_FILE_BYTES), "--", url],
        capture_output=True,
    )


class DisclosureFiles:
    def __init__(self, browser: PuYinCollector, pool: ThreadPoolExecutor):
        self.browser = browser
        self.pool = pool
        self.curl = shutil.which("curl.exe") or shutil.which("curl")

    def read(self, urls: list[str]) -> dict[str, bytes | RuntimeError]:
        files = {url: RuntimeError("文件地址不在浦银理财公开披露目录") for url in urls if not is_disclosure_url(url)}
        urls = list(dict.fromkeys(url for url in urls if url not in files))
        if self.curl:
            jobs = {url: self.pool.submit(fetch_with_curl, self.curl, url) for url in urls}
            retry = []
            for url, job in jobs.items():
                try:
                    response = job.result()
                except OSError as exc:
                    files[url] = RuntimeError(f"{url}：{exc}")
                    continue
                if response.returncode == 0:
                    files[url] = response.stdout
                else:
                    reason = response.stderr.decode("utf-8", errors="replace").strip()
                    if response.returncode == 35:
                        retry.append(url)
                        if self.curl:
                            print(f"浦银官网直连 TLS 握手失败，切换 Chromium：{reason or 'curl 错误 35'}", flush=True)
                            self.curl = None
                    else:
                        files[url] = RuntimeError(f"{url}：{reason or f'curl 错误 {response.returncode}'}")
            urls = retry

        # The same Playwright page stays on the caller's thread for the scan.
        for offset in range(0, len(urls), 3):
            batch = urls[offset:offset + 3]
            try:
                files.update(self.browser.read_public_files(batch, MAX_FILE_BYTES))
            except Exception as exc:
                files.update({url: RuntimeError(f"Chromium 下载失败：{exc}") for url in batch})
        return files


def latest_documents(files: DisclosureFiles, registrations: set[str]) -> dict[str, dict]:
    latest = {}
    for index in DISCLOSURE_INDEXES:
        url = urljoin(DISCLOSURE_ROOT, index)
        data = files.read([url])[url]
        if isinstance(data, RuntimeError):
            raise data
        for row in json.loads(data)["data"]:
            registration = row.get("CODE")
            if registration not in registrations or row.get("TYPE") != "0101":
                continue
            day = re.sub(r"[^0-9]", "", str(row.get("PUBDATE") or ""))[:8]
            if len(day) != 8:
                continue
            filename = row.get("PDFFILE")
            url = row.get("attribute") or (urljoin(DISCLOSURE_ROOT, "XXPL/" + quote(filename)) if filename else "")
            if not url or not urlsplit(url).path.lower().endswith(".pdf"):
                continue
            previous = latest.get(registration)
            if not previous or day > previous["published"]:
                latest[registration] = {"published": day, "documents": [url]}
            elif day == previous["published"] and url not in previous["documents"]:
                previous["documents"].append(url)
    return latest


def extract_share_banks(contents: bytes, registration: str) -> dict[str, list[str]]:
    from pypdf import PdfReader

    reader = PdfReader(BytesIO(contents))
    # The product overview spans several pages. Stop at the next section
    # before generic mentions of selling agents elsewhere in the document.
    text = "\n".join(page.extract_text(extraction_mode="layout") or "" for page in reader.pages[:12])
    text = re.sub(r"(?m)^.*第\s*\d+\s*页\s*[,，]\s*共\s*\d+\s*页\s*$", "", text)
    overview = re.sub(r"\s+", "", re.split(r"(?m)^\s*三[、.．]", text, maxsplit=1)[0])
    if registration not in overview:
        return {}
    by_class = {}
    for share_class, bank in SELLING_BANK.findall(overview):
        by_class.setdefault(share_class, set()).add(bank)
    shares = {}
    for share_class, code in SHARE_CODE.findall(overview):
        if share_class in by_class:
            shares.setdefault(code, set()).update(by_class[share_class])
    return {code: sorted(banks) for code, banks in shares.items()}


def scan_document(files: dict[str, bytes | RuntimeError], registration: str, version: dict) -> dict:
    shares = {}
    conflicted = set()
    for url in version["documents"]:
        contents = files[url]
        if isinstance(contents, RuntimeError):
            raise contents
        for code, banks in extract_share_banks(contents, registration).items():
            if code in shares and shares[code] != banks:
                conflicted.add(code)
            shares[code] = banks
    return {**version, "parserVersion": PARSER_VERSION,
            "shares": {code: banks for code, banks in shares.items() if code not in conflicted}}


def main() -> int:
    parser = argparse.ArgumentParser(description="从浦银理财官网说明书建立份额销售银行目录")
    parser.add_argument("--data-dir", type=Path, default=Path(__file__).resolve().parent / "data")
    parser.add_argument("--registration", action="append", default=[], help="只扫描指定登记编码，可重复指定")
    parser.add_argument("--limit", type=int, help="最多处理多少份尚未扫描的母产品，用于分批扫描")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit 必须大于 0")
    registrations = set(args.registration) or {
        item["registrationCode"] for item in read_products(args.data_dir)
        if item["issuer"] == PuYinCollector.issuer and item.get("registrationCode")
    }
    path = args.data_dir / PUYIN_CHANNEL_CATALOG
    with closing(PuYinCollector()) as browser, ThreadPoolExecutor(max_workers=3) as pool:
        return scan_channels(path, registrations, args.limit, DisclosureFiles(browser, pool), pool)


def scan_channels(
    path: Path, registrations: set[str], limit: int | None, files: DisclosureFiles, pool: ThreadPoolExecutor,
) -> int:
    try:
        catalog = json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
        versions = latest_documents(files, registrations)
    except (ValueError, OSError, RuntimeError) as exc:
        print(f"加载浦银公开说明书目录失败：{exc}", flush=True)
        return 1

    targets = [
        (registration, version) for registration, version in versions.items()
        if catalog.get(registration, {}).get("parserVersion") != PARSER_VERSION
        or any(catalog.get(registration, {}).get(key) != value for key, value in version.items())
    ]
    targets.sort(key=lambda item: (item[1]["published"], item[0]), reverse=True)
    if limit is not None:
        targets = targets[:limit]
    print(f"浦银母产品 {len(registrations)} 个，找到说明书 {len(versions)} 个，本次扫描 {len(targets)} 个", flush=True)
    scanned = failed = 0
    for offset in range(0, len(targets), 3):
        batch = targets[offset:offset + 3]
        contents = files.read([url for _, version in batch for url in version["documents"]])
        jobs = {registration: pool.submit(scan_document, contents, registration, version)
                for registration, version in batch}
        for registration, job in jobs.items():
            try:
                catalog[registration] = job.result()
                scanned += 1
            except Exception as exc:
                failed += 1
                if failed <= 5:
                    print(f"{registration} 说明书读取失败：{exc}", flush=True)
        if (scanned + failed) % 24 == 0 or scanned + failed == len(targets):
            write_catalog(path, dict(sorted(catalog.items())))
            print(f"本轮已处理 {scanned + failed}/{len(targets)}，失败 {failed} 个", flush=True)
    codes = {code for document in catalog.values() for code, banks in document["shares"].items()
             if any(bank in ("交通银行", "交通银行股份有限公司") for bank in banks)}
    print(f"当前目录已确认交行代销份额 {len(codes)} 个，文件 {path}", flush=True)
    return int(bool(failed))


if __name__ == "__main__":
    raise SystemExit(main())
