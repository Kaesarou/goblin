"""Curated, fail-closed exchange calendar for *research shadow* only.

2026-28 NYSE scheduled full-day closures and half-days were checked against
https://www.nyse.com/trade/hours-calendars and Nasdaq. Euronext Paris 2026-27
against https://www.euronext.com/en/trading/trading-hours-holidays.
Unscheduled suspensions are NOT covered; do not use for live order authority.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from app.instruments.models import AssetClass

US_HOLIDAYS = {
    2026: {(1, 1), (1, 19), (2, 16), (4, 3), (5, 25), (6, 19),
           (7, 3), (9, 7), (11, 26), (12, 25)},
    2027: {(1, 1), (1, 18), (2, 15), (3, 26), (5, 31), (6, 18),
           (7, 5), (9, 6), (11, 25), (12, 24)},
    2028: {(1, 17), (2, 21), (4, 14), (5, 29), (6, 19),
           (7, 4), (9, 4), (11, 23), (12, 25)},
}
US_EARLY_CLOSES = {
    2026: {(11, 27), (12, 24)},
    2027: {(11, 26)},
    2028: {(7, 3), (11, 24)},
}
PARIS_HOLIDAYS = {
    2026: {(1, 1), (4, 3), (4, 6), (5, 1), (12, 25)},
    2027: {(1, 1), (3, 26), (3, 29)},
}
PARIS_EARLY_CLOSES = {
    2026: {(12, 24), (12, 31)},
    2027: {(12, 24), (12, 31)},
}
CALENDAR_VERSION = "curated_nyse_2026_2028_xpar_2026_2027_v1"


@dataclass(frozen=True)
class ResearchSession:
    asset_class: AssetClass
    start_utc: datetime
    end_utc: datetime
    local_date: date
    early_close: bool

    @property
    def key(self) -> str:
        return f"{self.asset_class.value}:{self.start_utc.isoformat()}:{self.end_utc.isoformat()}"


def session_for_shadow_bar(asset_class: AssetClass, bar_closed_at: datetime) -> ResearchSession | None:
    """Return exchange session for a completed M1 bar; allow the closing bar.

    The decision timestamp is the *end* of a one-minute candle. Subtract a
    microsecond to associate the 13:00/16:00 closing bar with its session.
    No pre/postmarket or holiday bars are admitted.
    """
    if bar_closed_at.tzinfo is None:
        raise ValueError("Shadow clock must be timezone aware")
    if asset_class == AssetClass.EQUITY_US:
        tz, holidays, short = ZoneInfo("America/New_York"), US_HOLIDAYS, US_EARLY_CLOSES
        opening, normal_end, early_end = time(9, 30), time(16), time(13)
    elif asset_class == AssetClass.EQUITY_EU:
        tz, holidays, short = ZoneInfo("Europe/Paris"), PARIS_HOLIDAYS, PARIS_EARLY_CLOSES
        opening, normal_end, early_end = time(9), time(17, 30), time(14, 5)
    else:
        return None
    local = (bar_closed_at - timedelta(microseconds=1)).astimezone(tz)
    day = local.date()
    if day.year not in holidays:
        return None  # Fail closed, rather than silently assume holidays are open.
    if day.weekday() >= 5 or (day.month, day.day) in holidays[day.year]:
        return None
    early = (day.month, day.day) in short[day.year]
    start = datetime.combine(day, opening, tzinfo=tz).astimezone(UTC)
    end = datetime.combine(day, early_end if early else normal_end, tzinfo=tz).astimezone(UTC)
    if start < bar_closed_at <= end:
        return ResearchSession(asset_class, start, end, day, early)
    return None


def completed_exchange_sessions_between(asset_class: AssetClass, previous: date, current: date) -> int:
    """Number of official sessions (previous, current], including any missed
    trading days. This is aging, never a new order permission.
    """
    if current < previous:
        raise ValueError("Noncausal shadow session sequence")
    count = 0
    day = previous + timedelta(days=1)
    while day <= current:
        if asset_class == AssetClass.EQUITY_US:
            closures = US_HOLIDAYS
        elif asset_class == AssetClass.EQUITY_EU:
            closures = PARIS_HOLIDAYS
        else:
            raise ValueError("Unsupported exchange in shadow session aging")
        if day.year not in closures:
            raise ValueError("Unverified exchange calendar year")
        if day.weekday() < 5 and (day.month, day.day) not in closures[day.year]:
            count += 1
        day += timedelta(days=1)
    return count
