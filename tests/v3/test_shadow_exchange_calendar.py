from datetime import UTC, datetime

from app.instruments.models import AssetClass
from app.v3.shadow_exchange_calendar import session_for_shadow_bar as session


def test_us_thanksgiving_and_black_friday_2026():
    us = AssetClass.EQUITY_US
    assert session(us, datetime(2026, 11, 26, 16, tzinfo=UTC)) is None
    early = session(us, datetime(2026, 11, 27, 17, 59, tzinfo=UTC))
    assert early is not None and early.early_close
    assert early.end_utc == datetime(2026, 11, 27, 18, tzinfo=UTC)
    assert session(us, datetime(2026, 11, 27, 18, tzinfo=UTC)) is not None
    assert session(us, datetime(2026, 11, 27, 18, 1, tzinfo=UTC)) is None


def test_us_dst_and_observed_holidays():
    us = AssetClass.EQUITY_US
    assert session(us, datetime(2026, 7, 3, 15, tzinfo=UTC)) is None
    summer = session(us, datetime(2026, 7, 6, 13, 31, tzinfo=UTC))
    winter = session(us, datetime(2026, 11, 30, 14, 31, tzinfo=UTC))
    assert summer.start_utc.hour == 13
    assert winter.start_utc.hour == 14
    assert summer.end_utc.hour == 20
    assert winter.end_utc.hour == 21
    assert session(us, datetime(2029, 1, 2, 15, tzinfo=UTC)) is None


def test_euronext_paris_2026_holidays_and_half_days():
    eu = AssetClass.EQUITY_EU
    assert session(eu, datetime(2026, 4, 6, 12, tzinfo=UTC)) is None
    assert session(eu, datetime(2026, 5, 1, 12, tzinfo=UTC)) is None
    half = session(eu, datetime(2026, 12, 24, 13, 5, tzinfo=UTC))
    assert half is not None and half.early_close
    assert session(eu, datetime(2026, 12, 24, 13, 6, tzinfo=UTC)) is None
    assert session(eu, datetime(2026, 12, 28, 12, tzinfo=UTC)) is not None
