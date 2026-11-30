"""P0 同步和指标窗口的默认策略。"""

from datetime import date, timedelta

INITIAL_DAILY_YEARS = 5
MAX_REQUEST_DAYS = 3650
DAILY_ANALYSIS_BARS = 250
DAILY_INDICATOR_BARS = 1250
WEEKLY_INDICATOR_BARS = 250
WEEKLY_ANALYSIS_BARS = 104
MONTHLY_ANALYSIS_BARS = 60
EXPMA120_WARMUP_BARS = 600
RECENT_REVISION_DAYS = 7
REVISION_RECHECK_HOURS = 24
BATCH_ATTEMPTS = 3
RETRY_BASE_SECONDS = 1
FINANCIAL_HISTORY_QUARTERS = 20
FINANCIAL_DISPLAY_QUARTERS = 8
HOT_RANK_DAYS = 30


def years_before(day: date, years: int) -> date:
    try:
        return day.replace(year=day.year - years)
    except ValueError:
        return day.replace(year=day.year - years, day=28)


def request_ranges(start: date, end: date):
    while start <= end:
        last = min(end, start + timedelta(days=MAX_REQUEST_DAYS - 1))
        yield start, last
        start = last + timedelta(days=1)
