from datetime import date
from typing import Protocol

from ..models import Adjustment, DailyPrice, MarketQueryResult, Quote, StockInfo


class MarketDataProvider(Protocol):
    source: str

    def search_symbol(self, query: str, limit: int = 10) -> list[StockInfo]: ...

    def get_quote(self, symbol: str) -> Quote: ...

    def get_daily(
        self, symbol: str, start: date, end: date, adjust: Adjustment
    ) -> list[DailyPrice]: ...

    def get_trade_calendar(self, start: date, end: date) -> list[date]: ...

    def query(self, name: str, params: dict) -> MarketQueryResult: ...
