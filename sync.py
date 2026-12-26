"""数据同步入口。

这里保留统一入口，后续将交银/中银的公开数据适配器接入后，
可以在不改 Web 页面和收益计算的情况下替换 data/products.json。
"""

from collectors import JiaoYinCollector, PuYinCollector, SourceRegistry, ZhongYinCollector
import json
from pathlib import Path
import argparse
from contextlib import closing
from storage import MAX_HOLDING_DAYS, FinanceStore, read_import_file


def show_source_status() -> None:
    for item in SourceRegistry().status():
        print(f"{item['issuer']}: {item['status']} - {item['message']}")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="导入产品与净值数据")
    parser.add_argument("--input", type=Path, help="JSON 或 CSV 文件")
    parser.add_argument("--source", default="手工导入", help="数据来源名称")
    parser.add_argument("--live", action="store_true", help="从公开官网同步产品目录和净值")
    parser.add_argument("--issuer", choices=["jiaoyin", "zhongyin", "puyin", "all", "both"], default="all")
    parser.add_argument("--limit", type=int, default=0, help="每个机构最多同步产品数，0 表示同步完整目录")
    parser.add_argument("--keyword", default="", help="按产品名称或代码定向同步交银产品")
    args = parser.parse_args()
    root = Path(__file__).resolve().parent
    data_file = root / "data" / "products.json"
    if args.live:
        collectors = []
        if args.issuer in ("jiaoyin", "both", "all"):
            collectors.append(JiaoYinCollector())
        if args.issuer in ("zhongyin", "both", "all"):
            collectors.append(ZhongYinCollector())
        if args.issuer in ("puyin", "all"):
            collectors.append(PuYinCollector())
        existing = [
            item for item in json.loads(data_file.read_text(encoding="utf-8"))
            if item.get("holdingDays", 0) <= MAX_HOLDING_DAYS
        ]
        live = []
        for collector in collectors:
            print(f"正在同步 {collector.issuer} ...")
            if isinstance(collector, JiaoYinCollector):
                live.extend(collector.collect(args.limit, args.keyword))
            elif isinstance(collector, PuYinCollector):
                with closing(collector):
                    live.extend(collector.collect(args.limit))
            else:
                live.extend(collector.collect(args.limit))
        issuers = {item["issuer"] for item in live}
        if args.keyword and args.issuer == "jiaoyin":
            codes = {item["fundCode"] for item in live}
            merged = [item for item in existing if not (item.get("issuer") == "交银理财" and item.get("fundCode") in codes)] + live
        else:
            # 全量目录同步不能丢掉旧产品已经采集的历史净值。
            existing_by_fund = {
                (item.get("issuer"), item.get("fundCode")): item
                for item in existing
                if item.get("fundCode")
            }
            merged_live = []
            for item in live:
                previous = existing_by_fund.get((item.get("issuer"), item.get("fundCode")))
                if previous:
                    history = {nav.get("date"): nav for nav in previous.get("navHistory", []) if nav.get("date")}
                    history.update({nav.get("date"): nav for nav in item.get("navHistory", []) if nav.get("date")})
                    item["navHistory"] = [history[key] for key in sorted(history)]
                    if item.get("productCode") == item.get("fundCode") and previous.get("productCode"):
                        item["productCode"] = previous["productCode"]
                merged_live.append(item)
            merged = [item for item in existing if item.get("issuer") not in issuers] + merged_live
        temp_file = data_file.with_suffix(".tmp")
        temp_file.write_text(json.dumps(merged, ensure_ascii=False, indent=2), encoding="utf-8")
        temp_file.replace(data_file)
        store = FinanceStore(root / "data" / "finance.db")
        for issuer in issuers:
            store.import_products([item for item in live if item["issuer"] == issuer], f"{issuer}官网")
        print(f"同步完成，共写入 {len(live)} 个产品")
    elif args.input:
        store = FinanceStore(root / "data" / "finance.db")
        print(f"已导入 {store.import_products(read_import_file(args.input), args.source)} 个产品")
    else:
        show_source_status()
