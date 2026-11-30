"""项目开放的补充数据查询及参数定义。"""

import re

from .models import DataError, stock_code


QUERIES = {
    "market-quotes": ("分页查询 A 股快照", "/api/a-share/prices/snapshot", "market_page"),
    "index-quote": ("指数或板块快照", "/api/a-share-index/prices/snapshot", "index_many"),
    "index-daily": ("指数或板块日 K", "/api/a-share-index/prices/historical", "index window"),
    "sectors": ("同花顺板块目录", "/api/a-share-index/catalog/ths-index-list", "tag"),
    "sector-members": ("板块或指数成分股", "/api/a-share-index/constituents/ths-stock-list", "index"),
    "stock-sectors": ("个股所属行业及板块", "/api/a-share-index/constituents/ths-index-list-by-stock", "stock"),
    "stock-directory": ("A 股证券目录分页", "/api/meta/tickers/list", "market_page"),
    "valuation": ("个股最新估值", "/api/a-share/valuations/snapshot", "stock_many"),
    "stock-hot-rank": ("个股热榜排名走势", "/api/a-share/special-data/hot-stock-rank-trend", "stock natural_window"),
    "stock-anomaly": ("个股当日异动解读", "/api/a-share/special-data/anomaly-analysis-stock", "stock_many"),
    "income-statement": ("利润表", "/api/a-share/financials/income-statements", "stock statements"),
    "balance-sheet": ("资产负债表", "/api/a-share/financials/balance-sheets", "stock statements"),
    "cash-flow-statement": ("现金流量表", "/api/a-share/financials/cash-flow-statements", "stock statements"),
    "financial-indicators": ("财务指标", "/api/a-share/financials/indicators", "stock report"),
    "auction": ("集合竞价及流通市值", "/api/a-share/auction/snapshot", "stock_many stage"),
    "capital-flow": ("资金流快照", "/api/a-share/capital-flow/snapshot", "stock"),
    "capital-flow-history": ("资金流历史", "/api/a-share/capital-flow/historical", "stock window interval"),
    "high-frequency": ("个股或指数高频动向分时", "/api/a-share/high-frequency/intraday", "index date"),
    "chip-dates": ("筹码形态可用日期", "/api/a-share/special-data/chip-shape-dates", ""),
    "chip-stocks": ("筹码形态股票列表", "/api/a-share/special-data/chip-shape-stocks", "shape date page"),
    "dragon-tiger": ("龙虎榜", "/api/a-share/special-data/dragon-tiger-list", "date board"),
    "limit-up-stats": ("封板与连板统计", "/api/a-share/special-data/limit-up-statistics", "date"),
    "limit-up-pool": ("涨停股票池", "/api/a-share/special-data/limit-up-pool", "pool"),
    "limit-down-pool": ("跌停股票池", "/api/a-share/special-data/limit-down-pool", "pool"),
    "limit-break-pool": ("炸板股票池", "/api/a-share/special-data/limit-break-pool", "pool"),
    "stock-news": ("个股分时新闻", "/api/news/stock/timeline-list", "stock offset"),
    "news-events": ("行业及市场事件检索", "/api/news/events/search", "events"),
    "news-article": ("资讯正文详情", "/api/news/article/detail", "article"),
    "notice-detail": ("已知公告序号的公告解读", "/api/news/notice/detail", "seq"),
}

CLIENT_ONLY = frozenset({
    "capital-flow", "capital-flow-history", "high-frequency", "chip-dates", "chip-stocks", "news-events",
})


def query_defaults(name, params):
    if name == "index-daily":
        return {"interval": "1d", **params}
    if name == "stock-directory":
        return {"offset": 0, "limit": 100, **params, "asset_type": "a-share"}
    return params


def _index_code(value: str) -> str:
    code = value.strip().upper() if isinstance(value, str) else ""
    if not re.fullmatch(r"[0-9]{6}\.(SH|SZ|BJ|TI)", code):
        raise DataError("请输入带市场后缀的完整同花顺代码")
    return code


def _bounded(low, high):
    def parse(value):
        number = int(value)
        if not low <= number <= high:
            raise ValueError()
        return number
    return parse


def register_queries(commands, parse_date, parse_as_of):
    for name, (help_text, _, options) in QUERIES.items():
        command = commands.add_parser(name, help=help_text)
        command.add_argument("--local", action="store_true", help="回读相同参数的最近一次已入库响应")
        command.add_argument("--as-of", type=parse_as_of, help="与 --local 联用，限制可见时点")
        for option in options.split():
            _add_option(command, option, parse_date)


def _add_option(command, option, parse_date):
    if option in ("stock", "index"):
        command.add_argument("thscode", metavar="代码")
    elif option in ("stock_many", "index_many"):
        command.add_argument("thscodes", metavar="代码", nargs="+")
    elif option == "window":
        command.add_argument("--start", required=True, type=parse_date)
        command.add_argument("--end", required=True, type=parse_date)
    elif option == "natural_window":
        command.add_argument("--start", dest="start_date", required=True, type=parse_date)
        command.add_argument("--end", dest="end_date", required=True, type=parse_date)
    elif option == "interval":
        command.add_argument("--interval", choices=("1d", "1m"), default="1d")
    elif option == "date":
        command.add_argument("--date", type=parse_date)
    elif option == "tag":
        command.add_argument("--tag", choices=("cn_concept", "region", "tszs", "industry"),
                             default="cn_concept")
    elif option == "statements":
        command.add_argument("--period", choices=("annual", "quarterly"), default="annual")
        command.add_argument("--limit", type=_bounded(1, 20), default=4)
    elif option == "report":
        command.add_argument("report", metavar="报告期")
    elif option == "stage":
        command.add_argument("--stage", choices=("live", "final"), default="final")
    elif option == "shape":
        command.add_argument("shape", choices=("double_peak", "high_position_dense",
                                               "low_position_dense", "low_position_locked"))
    elif option == "page":
        command.add_argument("--page", type=_bounded(1, 2**31 - 1), default=1)
        command.add_argument("--size", type=_bounded(1, 20), default=20)
    elif option == "pool":
        command.add_argument("--date", dest="date_ms", type=parse_date)
        command.add_argument("--page", type=_bounded(1, 2**31 - 1), default=1)
        command.add_argument("--size", type=_bounded(1, 200), default=50)
    elif option == "market_page":
        command.add_argument("--offset", type=_bounded(0, 2**31 - 1), default=0)
        command.add_argument("--limit", type=_bounded(1, 100), default=100)
    elif option == "board":
        command.add_argument("--board-type", choices=("all", "org", "hot_money"), default="all")
    elif option == "offset":
        command.add_argument("--offset", default="first")
    elif option == "events":
        command.add_argument("query")
        command.add_argument("--start", dest="standard_start_time", type=parse_date)
        command.add_argument("--end", dest="standard_end_time", type=parse_date)
        command.add_argument("--size", type=_bounded(1, 100), default=20)
    elif option == "article":
        command.add_argument("client_type", choices=("WEB", "WEB_ENCRYPTED", "PC", "PC_LIST"))
        command.add_argument("encoded_seq")
    elif option == "seq":
        command.add_argument("seq")


def query_params(args):
    params = {key: value for key, value in vars(args).items()
              if key not in ("db", "command", "local", "as_of") and value is not None}
    options = QUERIES[args.command][2].split()
    if "thscode" in params:
        normalize = stock_code if "stock" in options else _index_code
        params["thscode"] = normalize(params["thscode"])
    if "thscodes" in params:
        normalize = stock_code if "stock_many" in options else _index_code
        codes = params["thscodes"]
        maximum = 10 if "index_many" in options else (50 if args.command == "stock-anomaly" else 100)
        if len(codes) > maximum:
            raise DataError("查询代码数量超出限制")
        params["thscodes"] = ",".join(dict.fromkeys(normalize(code) for code in codes))
    if "report" in params and not re.fullmatch(r"[0-9]{4}-[1-4]", params["report"]):
        raise DataError("报告期格式为 YYYY-1 至 YYYY-4")
    if "query" in params and not 1 <= len(params["query"].strip()) <= 200:
        raise DataError("事件关键词须为 1 至 200 个字符")
    return params
