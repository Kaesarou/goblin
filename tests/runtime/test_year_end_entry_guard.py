from datetime import datetime
from zoneinfo import ZoneInfo
import unittest

from app.instruments.models import AssetClass
from app.runtime.trading_session_window import regular_market_session_service
from app.runtime.year_end_entry_guard import YEAR_END_NEW_RISK_BLACKOUT

US = AssetClass.EQUITY_US
EU = AssetClass.EQUITY_EU
CRYPTO = AssetClass.CRYPTO


class YearEndEntryGuardTests(unittest.TestCase):
    def setUp(self):
        self.guard = regular_market_session_service(year_end_entry_guard=True)
        self.old = regular_market_session_service()

    def compare(self, asset, stamp, blocked):
        tz = ZoneInfo({US: "America/New_York", EU: "Europe/Paris", CRYPTO: "UTC"}[asset])
        now = datetime.fromisoformat(stamp).replace(tzinfo=tz)
        old = self.old.evaluate(asset_class=asset, now=now)
        new = self.guard.evaluate(asset_class=asset, now=now)
        if blocked:
            self.assertTrue(old.session_active)
            self.assertFalse(new.new_entries_allowed)
            self.assertEqual(new.reason, YEAR_END_NEW_RISK_BLACKOUT)
            self.assertEqual(new._replace(new_entries_allowed=old.new_entries_allowed,
                                           reason=old.reason), old)
        else:
            self.assertEqual(new, old)

    def test_us_year_end_bounded_restriction(self):
        for day in ("2026-12-24", "2026-12-25", "2027-01-01"):
            for hour in ("09:30", "11:59", "12:00", "13:01", "15:45"):
                with self.subTest(day=day, hour=hour):
                    self.compare(US, f"{day}T{hour}", True)
        for day in ("2026-12-21", "2026-12-28", "2026-12-31", "2027-01-04", "2027-12-24"):
            for hour in ("10:00", "15:00", "16:00"):
                with self.subTest(day=day, hour=hour):
                    self.compare(US, f"{day}T{hour}", False)

    def test_eu_multiple_venues_conservative_restriction(self):
        for day in ("2026-12-24", "2026-12-25", "2026-12-28", "2026-12-31", "2027-01-01"):
            for hour in ("09:00", "12:30", "13:15", "15:00", "17:15"):
                with self.subTest(day=day, hour=hour):
                    self.compare(EU, f"{day}T{hour}", True)
        for day in ("2026-12-21", "2026-12-23", "2026-12-29", "2027-01-04"):
            self.compare(EU, f"{day}T12:00", False)

    def test_crypto_weekend_and_outside_session_remain_unchanged(self):
        for day in ("2026-12-24", "2026-12-25", "2026-12-26", "2027-01-01"):
            with self.subTest(day=day):
                self.compare(CRYPTO, f"{day}T12:00", False)
                self.compare(US, f"{day}T08:00", False)
                self.compare(EU, f"{day}T18:00", False)
        self.compare(US, "2026-12-26T12:00", False)
        self.compare(EU, "2026-12-26T12:00", False)

    def test_manifest_opt_in_and_explicit_dates(self):
        metadata = self.guard.calendar_metadata()
        self.assertEqual(metadata["EQUITY_US"]["new_risk_blackout_dates"],
                         ["2026-12-24", "2026-12-25", "2027-01-01"])
        self.assertEqual(metadata["EQUITY_EU"]["new_risk_blackout_dates"],
                         ["2026-12-24", "2026-12-25", "2026-12-28", "2026-12-31", "2027-01-01"])
        self.assertEqual(metadata["CRYPTO"]["new_risk_blackout_dates"], [])
        self.assertNotIn("new_risk_blackout_dates", self.old.calendar_metadata()["EQUITY_US"])
