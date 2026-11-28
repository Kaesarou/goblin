from datetime import date

from app.instruments.models import AssetClass
from app.v3.shadow_exchange_calendar import completed_exchange_sessions_between


def test_age_counts_only_actual_us_exchange_sessions():
    us = AssetClass.EQUITY_US
    # Thanksgiving closed, Friday abbreviated but counts as one session.
    assert completed_exchange_sessions_between(
        us, date(2026, 11, 25), date(2026, 11, 30)) == 2
    assert completed_exchange_sessions_between(
        us, date(2026, 11, 25), date(2026, 11, 27)) == 1
    assert completed_exchange_sessions_between(
        us, date(2026, 11, 27), date(2026, 11, 27)) == 0
