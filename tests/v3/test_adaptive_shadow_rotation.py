"""Causal integration of age-driven rotation in a saturated virtual portfolio."""
from datetime import UTC, datetime, timedelta

from app.v3.adaptive_policy import AdaptiveConfig, Regime
from app.v3.models import CostEstimate, DecisionBatch, ExecutionStyle, IntentPurpose, OrderIntent
from tests.v3.test_adaptive_shadow import arm, market, step


class RotationPlanner:
    def plan_existing_inventory(self, **kwargs):
        return DecisionBatch()

    def plan_symbol(self, *, market, portfolio):
        if market.symbol != "TSLA":
            return DecisionBatch()
        return DecisionBatch(intents=(
            OrderIntent(
                f"rotation-candidate:{market.asof.isoformat()}",
                IntentPurpose.INITIAL_ENTRY, "TSLA", "BUY", 1000.,
                market.asof, ExecutionStyle.PASSIVE_LIMIT,
                limit_price=market.ask, cost_estimate=CostEstimate(fixed_fee=1.),
                expected_gross_capture=30.,
            ),
        ))


def test_saturated_stale_inventory_rotates_only_after_causal_sell_fill():
    policy = AdaptiveConfig(stale_after_sessions=1, exit_after_sessions=5)
    portfolio, journal = arm(policy=policy, planner=RotationPlanner())
    held = ("AAPL", "MSFT", "GOOGL", "META", "AMZN")
    universe = held + ("TSLA",)
    opening = datetime(2026, 11, 20, 14, 31, tzinfo=UTC)
    step(portfolio, opening, session="US:2026-11-20", price=100., symbols=universe)
    for symbol in held:
        quote = market(opening, price=100., symbol=symbol)
        assert portfolio._buy(OrderIntent(
            f"initial-{symbol}", IntentPurpose.INITIAL_ENTRY, symbol,
            "BUY", 1000., opening, ExecutionStyle.PASSIVE_LIMIT,
        ), quote)
    assert portfolio.portfolio().active_inventory_count == 5
    assert portfolio.session_index == 1

    next_session = datetime(2026, 11, 23, 14, 31, tzinfo=UTC)
    step(portfolio, next_session, session="US:2026-11-23",
         price=90., symbols=universe)
    risk = [intent for intent in portfolio.pending
            if intent.metadata.get("adaptive_reason") == "rotation"]
    assert len(risk) == 1
    assert risk[0].reduce_only
    assert portfolio.book.active_for_symbol("AAPL") is not None
    assert portfolio.book.active_for_symbol("TSLA") is None

    # The sell is filled only at the subsequent accepted decision quote.
    step(portfolio, next_session+timedelta(minutes=1), session="US:2026-11-23",
         price=89., symbols=universe)
    assert portfolio.counts["rotation"] == 1
    assert portfolio.book.active_for_symbol("AAPL") is None
    assert portfolio.book.active_for_symbol("TSLA") is None
    # Allocation into TSLA cannot be filled on the same M1 decision as sell.
    step(portfolio, next_session+timedelta(minutes=2), session="US:2026-11-23",
         price=88., symbols=universe)
    assert portfolio.book.active_for_symbol("TSLA") is not None
    assert portfolio.portfolio().active_inventory_count == 5
    assert any(event == "adaptive_shadow_rotation" for event, _ in journal.events)
