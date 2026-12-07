from datetime import UTC, date, datetime, timedelta

import pytest

from app.v3.adaptive_policy import Regime
from app.v3.models import DecisionBatch, ExecutionStyle, IntentPurpose, OrderIntent
from tests.v3.test_adaptive_shadow import market
from tests.v3.test_shadow_persistence import build


class QuietPlanner:
    def plan_symbol(self, **kwargs):
        return DecisionBatch()

    def plan_existing_inventory(self, **kwargs):
        return DecisionBatch()


def window(shadow, day, *, minute=31, price=100):
    t = datetime(day.year, day.month, day.day, 14, minute, tzinfo=UTC)
    shadow.step(
        asof=t, session=f"US:{day.isoformat()}",
        session_start=t.replace(minute=30),
        expected={"AAPL"},
        markets={"AAPL": market(t, price=price)},
        features={"AAPL": type("F", (), {"forager_volatility": .02, "ema_readiness": -.02})()},
    )
    return t


def test_session_age_survives_weekends_holiday_and_restart_then_time_exits(tmp_path):
    shadow, store = build(tmp_path)
    for arm in shadow.arms:
        arm.planner = QuietPlanner()
    start = date(2026, 11, 20)
    at = window(shadow, start)
    arm = shadow.arms[1]
    quote = market(at, price=100)
    assert arm._buy(OrderIntent(
        "manual-seed", IntentPurpose.INITIAL_ENTRY, "AAPL", "BUY", 1000.,
        at, ExecutionStyle.PASSIVE_LIMIT,
    ), quote)
    inventory_id = arm.book.active_for_symbol("AAPL").inventory_id
    assert arm._age(arm.book.active_for_symbol("AAPL")) == 0
    store.save(shadow)

    # Thursday 26 Nov is Thanksgiving; Friday 27 Nov is a shortened session.
    # From Fri 20 to Mon 30 exactly five tradable sessions elapsed.
    for day, expected in [
        (date(2026, 11, 23), 1), (date(2026, 11, 24), 2),
        (date(2026, 11, 25), 3), (date(2026, 11, 27), 4),
        (date(2026, 11, 30), 5),
    ]:
        window(shadow, day, price=90)
        inv = arm.book.active_for_symbol("AAPL")
        assert inv is not None and inv.inventory_id == inventory_id
        assert arm._age(inv) == expected
        if expected == 5:
            assert arm.lifecycle_by_id[inventory_id].value == "stale"
    assert arm.opened_session[inventory_id] == 1

    restarted, _ = build(tmp_path)
    assert restarted.disabled_reason is None
    for new_arm in restarted.arms:
        new_arm.planner = QuietPlanner()
    arm = restarted.arms[1]
    assert arm._age(arm.book.active_for_symbol("AAPL")) == 5

    for day, expected in [
        (date(2026, 12, 1), 6), (date(2026, 12, 2), 7),
        (date(2026, 12, 3), 8), (date(2026, 12, 4), 9),
        (date(2026, 12, 7), 10),
    ]:
        window(restarted, day, price=80)
        inv = arm.book.active_for_symbol("AAPL")
        assert inv is not None and arm._age(inv) == expected
    assert arm.pending and arm.pending[0].metadata["adaptive_reason"] == "time_exit"
    assert arm.book.active_for_symbol("AAPL") is not None
    window(restarted, date(2026, 12, 7), minute=32, price=79)
    assert arm.book.active_for_symbol("AAPL") is None
    assert arm.counts["time_exit"] == 1
    assert arm.opened_session[inventory_id] == 1


def test_noncausal_new_session_does_not_mutate_state(tmp_path):
    shadow, _ = build(tmp_path)
    window(shadow, date(2026, 11, 30))
    previous = (shadow.session, shadow.last_at, shadow.last_session_date,
                tuple(a.session_index for a in shadow.arms))
    # A stale M1 window is ignored, not reprocessed or used to age the book.
    window(shadow, date(2026, 11, 27))
    assert (shadow.session, shadow.last_at, shadow.last_session_date,
            tuple(a.session_index for a in shadow.arms)) == previous

    # A forward clock associated with a regressing exchange-session key is
    # a causal integrity error. It must not mutate saved session age.
    future = datetime(2026, 12, 1, 14, 31, tzinfo=UTC)
    stale_session_start = datetime(2026, 11, 27, 14, 30, tzinfo=UTC)
    with pytest.raises(ValueError, match="Noncausal"):
        shadow.step(
            asof=future, session="US:2026-11-27",
            session_start=stale_session_start,
            expected={"AAPL"}, markets={"AAPL": market(future, price=95)},
            features={},
        )
    assert (shadow.session, shadow.last_at, shadow.last_session_date,
            tuple(a.session_index for a in shadow.arms)) == previous


def test_shadow_v2_does_not_restore_v1_broken_cohort(tmp_path):
    shadow, store = build(tmp_path)
    assert "adaptive_rr5_v2" in str(store.path)
    window(shadow, date(2026, 11, 30))
    older = store.path.parent.parent / "adaptive_rr5_v1" / "state.json"
    older.parent.mkdir(parents=True, exist_ok=True)
    older.write_bytes(store.path.read_bytes())
    store.path.unlink()
    new_run, _ = build(tmp_path)
    assert new_run.disabled_reason is None
    assert new_run.last_at is None
    assert older.is_file()
