from datetime import UTC, datetime

from app.runtime.trading_session_window import regular_market_session_service
from app.runtime.year_end_entry_guard import YEAR_END_NEW_RISK_BLACKOUT
from app.v3.models import OrderIntent, IntentPurpose, ExecutionStyle
from tests.v3.test_runtime_equity_authority import runtime_for_test


def test_runtime_blocks_new_risk_keeps_observation_and_exit_intent(tmp_path):
    runtime = runtime_for_test(tmp_path)
    runtime.trading_session_service = regular_market_session_service(year_end_entry_guard=True)
    monday = datetime(2026, 12, 21, 16, tzinfo=UTC)
    holiday = datetime(2026, 12, 24, 16, tzinfo=UTC)
    runtime._refresh_sessions(monday)
    runtime._current_run_equity = 100_000
    buy = OrderIntent("old-buy", IntentPurpose.INITIAL_ENTRY, "AAPL", "BUY",
                      100.0, monday, ExecutionStyle.MARKET)
    sell = OrderIntent("exit", IntentPurpose.PROFIT_EXIT, "AAPL", "SELL",
                       100.0, monday, ExecutionStyle.MARKET,
                       inventory_id="i", reduce_only=True)
    runtime.intent_book.replace_symbol("AAPL", (buy, sell))
    assert runtime._operational_entry_allowed("AAPL")
    runtime._refresh_sessions(holiday)
    assert runtime.session_decisions["AAPL"].collect_snapshots
    assert runtime.session_decisions["AAPL"].session_active
    assert not runtime._operational_entry_allowed("AAPL")
    assert runtime.intent_book.snapshot() == (sell,)
    assert runtime._expected_symbols_at(holiday) == {"AAPL"}
    assert runtime._symbol_risk_authority("AAPL")["v3_new_risk_allowed"] is False
    assert runtime._open_dispatch_block_reason("AAPL", holiday, holiday) == YEAR_END_NEW_RISK_BLACKOUT
    assert runtime._open_dispatch_block_reason("AAPL", monday, monday) is None
    assert runtime._open_dispatch_block_reason("AAPL", monday, datetime(2026, 12, 22, 16, tzinfo=UTC)) == "entry_session_quote_not_current"
    assert runtime._open_dispatch_block_reason("AAPL", monday, monday.replace(hour=21)) == "too_close_to_session_end"
    assert runtime._open_dispatch_block_reason("UNKNOWN", monday, monday) == "entry_session_unknown_symbol"
    runtime.mutation_runner.close(wait=True)
    runtime.maintenance_runner.close(wait=True)
