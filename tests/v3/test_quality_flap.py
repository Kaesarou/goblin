from datetime import UTC, datetime, timedelta

from app.v3.quality_flap import QualityFlapCoalescer


def test_flapping_reduces_log_volume_and_surfaces_counters():
    c = QualityFlapCoalescer()
    start = datetime(2026, 11, 24, 15, tzinfo=UTC)
    for n in range(500):
        at = start + timedelta(milliseconds=n * 100)
        event = c.invalid(symbol="AAPL", source="websocket",
                          status="rejected", reasons=("stale",), now=at)
        if n == 0:
            assert event[0] == "v3_market_data_quality_changed"
        assert c.recovery(symbol="AAPL", source="websocket", now=at+timedelta(milliseconds=40)) is None
    assert c.metrics()["semantic_transitions"] == 1000
    assert c.metrics()["coalesced_transitions"] == 999
    assert c.metrics()["journal_events"] == 1
    assert c.metrics()["invalid_symbols"] == 0


def test_sustained_failure_recovery_always_emits_with_duration():
    c = QualityFlapCoalescer()
    t = datetime(2026, 11, 24, 15, tzinfo=UTC)
    assert c.invalid(symbol="MU", source="rest", status="rejected",
                     reasons=("gap",), now=t)
    event = c.recovery(symbol="MU", source="rest", now=t+timedelta(seconds=80))
    assert event[0] == "v3_market_data_quality_recovered"
    assert event[1]["outage_seconds"] == 80
    assert c.metrics()["journal_events"] == 2


def test_repeated_bad_status_does_not_count_as_flapping():
    c = QualityFlapCoalescer()
    t = datetime(2026, 11, 24, 15, tzinfo=UTC)
    for i in range(1000):
        c.invalid(symbol="NOW", source="ws", status="rejected",
                  reasons=("stale",), now=t+timedelta(milliseconds=i))
    assert c.metrics()["semantic_transitions"] == 1
    assert c.metrics()["coalesced_transitions"] == 0


def test_outage_reason_counts_survive_flapping_coalescence():
    c = QualityFlapCoalescer()
    now = datetime(2026, 11, 24, 15, tzinfo=UTC)
    for i in range(10):
        c.invalid(symbol="AAPL", source="iex", status="rejected",
                  reasons=(f"reason_{i}",), now=now + timedelta(seconds=i))
    c.recovery(symbol="AAPL", source="iex", now=now+timedelta(seconds=80))
    observed = c.metrics()
    assert observed["coalesced_transitions"] == 9
    assert observed["completed_outages"] == 1
    assert observed["max_outage_seconds"] == 80
    assert sum(observed["transition_causes"].values()) == 10
