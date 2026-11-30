"""东方财富资金流经 AKShare 获取，保留适配层边界。"""

from threading import Lock
from time import sleep

from ..models import DataError, ProviderError

ENDPOINTS = {
    ("stock", "daily"): "stock_fund_flow_individual_hist_em",
    ("stock", "snapshot"): "stock_fund_flow_individual_rank_em",
    ("industry", "daily"): "stock_fund_flow_sector_hist_em",
    ("concept", "daily"): "stock_fund_flow_concept_hist_em",
    ("industry", "snapshot"): "stock_fund_flow_sector_rank_em",
    ("concept", "snapshot"): "stock_fund_flow_sector_rank_em",
}
_SETTINGS_LOCK = Lock()


class AKShareFlowProvider:
    data_source = "akshare"
    upstream_source = "eastmoney"

    def fetch(self, scope, interval, symbol, policy):
        endpoint = ENDPOINTS.get((scope, interval))
        if endpoint is None:
            raise DataError("当前 AKShare 适配器未提供该资金流粒度")
        try:
            import akshare
        except ImportError:
            raise ProviderError("请在项目环境安装 moneyflow 可选依赖") from None
        if interval == "daily" and scope == "stock":
            code, market = symbol.split(".")
            params = {"symbol": code, "market": market.lower()}
        elif interval == "daily":
            params = {"symbol": symbol}
        else:
            params = {"indicator": "今日"}
            if scope != "stock":
                params["sector_type"] = {"industry": "行业资金流", "concept": "概念资金流"}[scope]
        with _SETTINGS_LOCK:
            previous = akshare.get_timeout()
            akshare.set_timeout((policy.connect_timeout, policy.read_timeout))
            try:
                for attempt in range(policy.attempts):
                    try:
                        frame = getattr(akshare, endpoint)(**params)
                        return endpoint, akshare.__version__, frame.to_dict("records")
                    except KeyError as exc:
                        if interval == "daily" and scope != "stock" and exc.args == (symbol,):
                            raise DataError("东方财富目录未匹配该板块名称") from None
                        failure = type(exc).__name__
                    except (OSError, ValueError, TypeError, AttributeError) as exc:
                        failure = type(exc).__name__
                    if attempt + 1 < policy.attempts:
                        sleep(2 ** attempt)
                raise ProviderError(f"AKShare {endpoint} 失败（{failure}）")
            finally:
                akshare.set_timeout(previous)
