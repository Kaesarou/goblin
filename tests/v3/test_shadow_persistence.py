from datetime import datetime, timedelta, timezone

from app.v3.adaptive_policy import AdaptiveConfig
from app.v3.adaptive_shadow import ShadowExperiment
from app.v3.config import etoro5_research_config
from app.v3.economics import BrokerCostSchedule
from app.v3.shadow_state import ShadowStateStore
from tests.v3.test_adaptive_shadow import Journal, FEATURE, market
from tests.v3.test_planner import _planner

NOW = datetime(2026, 11, 19, 14, 30, tzinfo=timezone.utc)


def build(tmp_path, *, broker="etoro_demo", watchlist=("AAPL",)):
    config = etoro5_research_config()
    fee = BrokerCostSchedule(fixed_fee_per_fill=1)
    policy = AdaptiveConfig()
    store = ShadowStateStore(root=tmp_path, broker=broker,
                             watchlist=watchlist, benchmark_symbols=("SPY",),
                             policy=policy, strategy_config=config, cost_schedule=fee)
    shadow = ShadowExperiment(planner=_planner(config), config=config,
                              cost_schedule=fee, journal=Journal(),
                              benchmark_symbols=("SPY",), policy=policy,
                              state_store=store)
    return shadow, store


def simulate(shadow, t, price=90, session="day1"):
    shadow.step(asof=t, session=session, session_start=t.replace(hour=14, minute=30),
                expected={"AAPL"}, markets={"AAPL": market(t, price)},
                features={"AAPL": FEATURE})


def test_restart_recovers_books_orders_and_independent_equity(tmp_path):
    shadow, store = build(tmp_path)
    simulate(shadow, NOW)
    simulate(shadow, NOW+timedelta(minutes=1), 89)
    assert store.path.exists()
    assert shadow.arms[0].book.active_for_symbol("AAPL") is not None
    before = shadow.metrics()
    recovered, _ = build(tmp_path)
    assert recovered.disabled_reason is None
    assert recovered.metrics()["arms"] == before["arms"]
    assert recovered.last_at == shadow.last_at
    assert recovered.arms[0].book.active_for_symbol("AAPL").total_units == shadow.arms[0].book.active_for_symbol("AAPL").total_units
    simulate(shadow, NOW+timedelta(minutes=2), 88)
    simulate(recovered, NOW+timedelta(minutes=2), 88)
    assert recovered.metrics()["arms"] == shadow.metrics()["arms"]


def test_foreign_broker_checkpoint_does_not_reset_or_mutate_state(tmp_path):
    original, store = build(tmp_path)
    simulate(original, NOW)
    old = store.path.read_bytes()
    other, _ = build(tmp_path, broker="alpaca_demo")
    assert other.disabled_reason.startswith("shadow_state_restore_failed")
    assert store.path.read_bytes() == old
    assert other.metrics()["status"] == "disabled"


def test_corrupt_state_fails_closed_instead_of_restarting(tmp_path):
    original, store = build(tmp_path)
    simulate(original, NOW)
    store.path.write_text('{"schema":"broken"}', encoding="utf-8")
    restarted, _ = build(tmp_path)
    assert restarted.disabled_reason.startswith("shadow_state_restore_failed")
    assert restarted.metrics()["status"] == "disabled"


def test_state_outside_logs_survives_log_cleanup(tmp_path):
    shadow, store = build(tmp_path)
    simulate(shadow, NOW)
    logs = tmp_path / "logs"
    logs.mkdir()
    (logs / "old.log").write_text("noise")
    (logs / "old.log").unlink()
    assert store.path.is_file()
    restarted, _ = build(tmp_path)
    assert restarted.disabled_reason is None
    assert restarted.last_at == NOW
