from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from app.instruments.models import AssetClass
from app.market.models import MarketSnapshot
from app.v3.models import MarketState
from app.v3.runtime import GoblinV3Runtime


def _runtime():
    rt = object.__new__(GoblinV3Runtime)
    rt.asset_class_by_symbol = {"AAPL": AssetClass.EQUITY_US}
    rt._transport_entry_allowed = lambda: True
    rt.coordinator = SimpleNamespace(entry_allowed=lambda symbol: True)
    calls = []
    rt.shadow_experiment = SimpleNamespace(step=lambda **kwargs: calls.append(kwargs))
    return rt, calls


def _batch(t):
    quote_at = t - timedelta(seconds=30)
    snapshot = MarketSnapshot("AAPL", 100, 100.1, 100.05, quote_at, quote_at)
    market = MarketState("AAPL", t, 100, 100.1, 100.05,
                         99, 101, .001, .01, quality_ok=True)
    return (SimpleNamespace(closed_at=t, expected_symbols=("AAPL",),
                            snapshots={"AAPL": snapshot}, features={"AAPL": object()}),
            {"AAPL": market})


def test_research_integrity_never_replays_thanksgiving_market_quotes():
    rt, calls = _runtime()
    rt._step_adaptive_shadow(*_batch(datetime(2026, 11, 26, 17, tzinfo=UTC)))
    assert not calls


def test_research_integrity_uses_shortened_close_and_entry_cutoff():
    rt, calls = _runtime()
    before = datetime(2026, 11, 27, 16, tzinfo=UTC)
    rt._step_adaptive_shadow(*_batch(before))
    assert len(calls) == 1
    assert calls[-1]["markets"]["AAPL"].entry_allowed is True
    close = datetime(2026, 11, 27, 18, tzinfo=UTC)
    rt._step_adaptive_shadow(*_batch(close))
    assert len(calls) == 2
    assert calls[-1]["markets"]["AAPL"].entry_allowed is False
    assert calls[-1]["session_start"] == datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
    rt._step_adaptive_shadow(*_batch(close + timedelta(minutes=1)))
    assert len(calls) == 2
