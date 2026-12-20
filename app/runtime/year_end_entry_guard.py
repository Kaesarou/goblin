"""Bounded conservative equities BUY restriction for the 2026 year-end.

Not an exchange calendar or proof of broker tradability. Euronext venues
differ and broker-specific CFD sessions are not attested. Deliberately skip
all new exposure on the dates below, keeping observation and exits separate.
All dates are market-local; no recurring rules or assumptions for later years.
"""
from datetime import date

from app.instruments.models import AssetClass

YEAR_END_NEW_RISK_BLACKOUT = "year_end_new_risk_blackout"

# NYSE/Nasdaq Christmas shortened session / holiday / New Year.
US_DATES = frozenset((date(2026, 12, 24), date(2026, 12, 25), date(2027, 1, 1)))
# Paris early close; Milan/Oslo closed; Dublin closed Dec 28.
EU_DATES = US_DATES | frozenset((date(2026, 12, 28), date(2026, 12, 31)))


def blackout_dates(asset_class: AssetClass) -> frozenset[date]:
    if asset_class == AssetClass.EQUITY_US:
        return US_DATES
    if asset_class == AssetClass.EQUITY_EU:
        return EU_DATES
    return frozenset()
