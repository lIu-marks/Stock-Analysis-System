import argparse
import json
import logging
import platform
from pathlib import Path
import shutil
import sys
from datetime import date, datetime
from uuid import UUID

import duckdb

from .models import MARKET_TZ, MarketError, iso_date
from .key_levels import LevelConfig
from .plan_history import read_plan, render_chapter, save_plan, verify_saved_plan
from .moneyflow import FlowPolicy, MoneyFlowService
from .providers.akshare import AKShareFlowProvider
from .providers.hithink import HiThinkProvider
from .queries import QUERIES, query_params, register_queries
from .research_data import stock_research_data
from .services import MarketService
from .storage import MarketStorage


def _parse_date(value):
    try:
        return iso_date(value)
    except MarketError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from None


def _parse_as_of(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.utcoffset() is not None:
            return parsed
    except ValueError:
        pass
    raise argparse.ArgumentTypeError("时间须为含时区的 ISO 8601 日期时间")


def _parser():
    parser = argparse.ArgumentParser(description="本地 A 股行情系统")
    parser.add_argument("--db", default="data/market.duckdb", help="DuckDB 文件路径")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("init", help="初始化数据库")
    migrate = commands.add_parser("migrate", help="备份数据库并升级结构")
    migrate.add_argument("--backup", type=Path, required=True)
    commands.add_parser("doctor", help="检查运行环境、SDK、数据库和真实鉴权")
    commands.add_parser("status", help="查看数据库状态")
    initialize = commands.add_parser("initialize-daily", help="首次同步单股五年双口径日K")
    initialize.add_argument("symbol")
    initialize.add_argument("--end", type=_parse_date, required=True)
    search = commands.add_parser("search", help="远程搜索股票")
    search.add_argument("query")
    search.add_argument("--limit", type=int, default=10)
    quote = commands.add_parser("quote", help="获取并保存最新行情快照")
    quote.add_argument("symbol")
    member_history = commands.add_parser("sector-member-history", help="读取保存的成分观测及变更")
    member_history.add_argument("sector")
    member_history.add_argument("--as-of", type=_parse_as_of)
    performance = commands.add_parser("stock-sector-performance", help="读取个股与所属板块的同期涨跌幅")
    performance.add_argument("symbol")
    performance.add_argument("--start", type=_parse_date, required=True)
    performance.add_argument("--end", type=_parse_date, required=True)
    performance.add_argument("--sector", action="append", default=[], help="板块代码，可重复指定；默认行业")
    performance.add_argument("--refresh", action="store_true", help="同步所需的板块数据")
    report = commands.add_parser("stock-report-data", help="从 DuckDB 读取盘后研判所需数据")
    report.add_argument("symbol")
    report.add_argument("--start", type=_parse_date, required=True)
    report.add_argument("--end", type=_parse_date, required=True)
    report.add_argument("--sector", action="append", default=[], help="板块代码，可重复指定")
    report.add_argument("--notice-seq", action="append", default=[], help="已知公告序号，可重复指定")
    report.add_argument("--refresh", action="store_true", help="采集或更新辅助数据后回读")
    report.add_argument("--plan-as-of", type=_parse_as_of, help="历史关键价位使用的原生成时点")
    levels = commands.add_parser("trade-plan", help="计算关键价位及 V3.0 第十章")
    levels.add_argument("symbol")
    levels.add_argument("--end", type=_parse_date, required=True)
    levels.add_argument("--as-of", type=_parse_as_of)
    levels.add_argument("--entry", type=float)
    levels.add_argument("--config", type=Path, help="关键价位参数 JSON")
    levels.add_argument("--save", type=Path, help="以新文件冻结计算结果")
    levels.add_argument("--chapter", action="store_true", help="输出 V3.0 第十章 Markdown")
    verification = commands.add_parser("verify-trade-plan", help="使用后续日K验证原始预案")
    verification.add_argument("snapshot", type=Path)
    verification.add_argument("--end", type=_parse_date, required=True)
    research = commands.add_parser("stock-research-data", help="回读个股财务、估值、热度和异动")
    research.add_argument("symbol")
    research.add_argument("--as-of", type=_parse_as_of, help="严格限制为该时点已采集的数据")
    research.add_argument("--refresh", action="store_true", help="同步最新研究数据后回读")
    for name, title in (("moneyflow-sync", "采集并验证资金流"), ("moneyflow", "查询已独立验真的资金流")):
        flow = commands.add_parser(name, help=title)
        flow.add_argument("symbol", nargs="?" if name == "moneyflow-sync" else None)
        flow.add_argument("--scope", choices=("stock", "industry", "concept"), default="stock")
        flow.add_argument("--interval", choices=("daily", "snapshot"), default="daily")
        flow.add_argument("--start", type=_parse_date, required=name == "moneyflow")
        flow.add_argument("--end", type=_parse_date, required=name == "moneyflow")
        if name == "moneyflow-sync":
            flow.add_argument("--policy", type=Path, help="验证容限 JSON")
            flow.add_argument("--refresh", action="store_true")
        else:
            flow.add_argument("--upstream", default="eastmoney")
    capital_flow = commands.add_parser("capital-flow-local", help="按日期读取本地资金流明细")
    capital_flow.add_argument("symbol")
    capital_flow.add_argument("--start", type=_parse_date, required=True)
    capital_flow.add_argument("--end", type=_parse_date, required=True)
    capital_flow.add_argument("--interval", choices=("1d", "1m", "snapshot"), default="1d")
    for name, help_text in (
        ("sync", "同步单股历史日K"),
        ("daily", "查询本地日K"),
        ("indicators", "计算本地日K指标"),
        ("technical-indicators", "计算前复权日线、周线及月线指标"),
    ):
        command = commands.add_parser(name, help=help_text)
        command.add_argument("symbol")
        command.add_argument("--start", type=_parse_date, required=True)
        command.add_argument("--end", type=_parse_date, required=True)
        if name != "technical-indicators":
            command.add_argument("--adjust", choices=("none", "forward", "backward"), default="none")
        else:
            command.add_argument("--latest", action="store_true", help="每个周期仅返回最近两根K的指标")
            command.add_argument("--warmup", action="store_true", help="从库中补取请求起点前的历史预热样本")
        if name == "sync":
            command.add_argument("--refresh", action="store_true", help="刷新整个指定窗口")
        if name == "daily":
            command.add_argument("--as-of", type=_parse_as_of, help="只读取该时点已可用的历史版本")
    register_queries(commands, _parse_date, _parse_as_of)
    return parser


def _doctor(storage, provider):
    checks = {"python": {"ok": sys.version_info >= (3, 11), "version": platform.python_version()}}
    try:
        with storage.connect() as con:
            con.execute("SELECT 1").fetchone()
            checks["database"] = {"ok": True, "version": duckdb.__version__}
    except (duckdb.Error, OSError) as exc:
        checks["database"] = {"ok": False, "error": type(exc).__name__}
    try:
        checks["sdk"] = {"ok": True, **provider.sdk_status()}
    except MarketError as exc:
        checks["sdk"] = {"ok": False, "error": str(exc)}
    try:
        hits = provider.search_symbol("002938.SZ", limit=1)
        if not hits or hits[0].symbol != "002938.SZ":
            raise MarketError("鉴权探测未返回预期股票")
        checks["authentication"] = {"ok": True}
    except MarketError as exc:
        checks["authentication"] = {"ok": False, "error": str(exc)}
    return checks


def _json_default(value):
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    if isinstance(value, UUID):
        return str(value)
    raise TypeError(f"无法序列化 {type(value).__name__}")


def _migrate(storage, backup):
    if not storage.path.is_file() or backup.exists():
        raise MarketError("迁移源须存在，且备份路径须为尚未存在的文件")
    with storage.connect() as con:
        con.execute("CHECKPOINT")
    with storage.path.open("rb") as source, backup.open("xb") as target:
        shutil.copyfileobj(source, target)
    with duckdb.connect(str(backup), read_only=True) as checkpoint:
        checkpoint.execute("SHOW TABLES").fetchall()
    with storage.connect() as con:
        with storage.transaction(con):
            storage.migrate(con)
            version = con.execute("SELECT max(version) FROM schema_versions").fetchone()[0]
    return {"path": str(storage.path.resolve()), "backup": str(backup.resolve()), "schema_version": version}


def main(argv=None):
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8")
    args = _parser().parse_args(argv)
    storage = MarketStorage(args.db)
    remote = (args.command in QUERIES and not args.local
              or args.command in ("doctor", "search", "quote", "sync", "initialize-daily", "moneyflow-sync")
              or args.command in ("stock-sector-performance", "stock-report-data", "stock-research-data") and args.refresh)
    provider = HiThinkProvider() if remote else None
    service = MarketService(storage, provider)
    exit_code = 0
    try:
        if args.command == "doctor":
            result = _doctor(storage, provider)
            exit_code = int(any(not check["ok"] for check in result.values()))
        elif args.command == "init":
            with storage.connect():
                result = {"path": str(storage.path.resolve()), "initialized": True}
        elif args.command == "migrate":
            result = _migrate(storage, args.backup)
        elif args.command == "status":
            result = service.status()
        elif args.command == "search":
            result = service.search(args.query, args.limit)
        elif args.command == "quote":
            result = service.quote(args.symbol)
        elif args.command == "technical-indicators":
            result = service.technical_indicators(args.symbol, args.start, args.end, warmup=args.warmup)
            if args.latest:
                for period in ("daily", "weekly", "monthly"):
                    result[period]["rows"] = result[period]["rows"][-2:]
        elif args.command in QUERIES:
            if args.as_of and not args.local:
                raise MarketError("--as-of 只能与 --local 联用")
            params = query_params(args)
            result = (service.local_query(args.command, params, as_of=args.as_of)
                      if args.local else service.query(args.command, params))
        elif args.command == "sector-member-history":
            result = service.sector_member_history(args.sector, args.as_of or datetime.now(MARKET_TZ))
        elif args.command == "stock-sector-performance":
            result = service.stock_sector_performance(args.symbol, args.start, args.end, args.sector,
                                                      refresh=args.refresh)
        elif args.command == "stock-report-data":
            result = service.stock_report_data(args.symbol, args.start, args.end, sectors=args.sector,
                                               notice_seqs=args.notice_seq, refresh=args.refresh, plan_as_of=args.plan_as_of)
        elif args.command == "trade-plan":
            try:
                config = LevelConfig(**json.loads(args.config.read_text(encoding="utf-8"))) if args.config else None
            except (TypeError, ValueError) as exc:
                raise MarketError("关键价位参数 JSON 或字段无效") from exc
            result = service.trade_plan(args.symbol,args.end,as_of=args.as_of,config=config,entry=args.entry)
            chapter = None
            if args.chapter:
                template = Path("skill/盘后研判模版 V3.0.md").read_text(encoding="utf-8")
                chapter = render_chapter(result,template)
            if args.save:
                save_plan(args.save,result)
            if chapter is not None:
                print(chapter,end="")
                return 0
        elif args.command == "verify-trade-plan":
            result = verify_saved_plan(service,read_plan(args.snapshot),args.end)
        elif args.command == "stock-research-data":
            result = stock_research_data(service, args.symbol, as_of=args.as_of, refresh=args.refresh)
        elif args.command == "moneyflow-sync":
            try:
                policy = FlowPolicy(**json.loads(args.policy.read_text(encoding="utf-8"))) if args.policy else FlowPolicy()
            except (TypeError, ValueError) as exc:
                raise MarketError("资金流配置 JSON 或字段无效") from exc
            result = MoneyFlowService(service, AKShareFlowProvider(), policy=policy).sync(
                args.scope, args.symbol, args.interval, args.start, args.end, refresh=args.refresh,
            )
        elif args.command == "moneyflow":
            result = MoneyFlowService(service).query(args.scope, args.symbol, args.upstream, args.interval,
                                                      args.start, args.end)
        elif args.command == "capital-flow-local":
            result = service.capital_flow(args.symbol, args.start, args.end, args.interval)
        elif args.command == "initialize-daily":
            result = service.initialize_daily(args.symbol, args.end)
        elif args.command == "daily" and args.as_of:
            result = service.daily_as_of(args.symbol, args.start, args.end, args.adjust, args.as_of)
        else:
            operation = getattr(service, args.command)
            params = {"refresh": args.refresh} if args.command == "sync" else {}
            result = operation(args.symbol, args.start, args.end, args.adjust, **params)
        print(json.dumps(result, ensure_ascii=False, allow_nan=False, default=_json_default))
    except MarketError as exc:
        logging.error("%s", exc)
        return 1
    except (duckdb.Error, OSError) as exc:
        logging.error("数据库操作失败（%s）", type(exc).__name__)
        return 1
    return exit_code
