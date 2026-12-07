"""Prove no repeat POST after eToro's explicit 400, even across a restart."""
from dataclasses import replace
from datetime import UTC, datetime

import pytest
import requests

from app.brokers.base import ClosePositionRejectedError, ClosePositionSubmissionUnknownError
from app.market.models import MarketSnapshot
from app.runtime.broker_task_runner import BrokerTaskCompletion
from app.v3.book import InventoryBook
from app.v3.close_rejection_guard import (
    CloseRejectionGuard, acknowledge_explicit_close_rejection,
)
from app.v3.live_execution import V3BrokerExecutor
from app.v3.models import OrderIntent
from app.v3.persistence import InventoryEvent, InventoryEventStore
from tests.v3.test_action_scoped_close_lifecycle import Broker, make_executor
from tests.v3.test_partial_close_restart_safety import _close_intent, _entry_event

NOW = datetime(2026, 12, 7, 10, tzinfo=UTC)


def quote(symbol="AAPL"):
    return MarketSnapshot(symbol, 1100, 1101, 1100, NOW, NOW)


def rejected_400(position_id):
    response = requests.Response()
    response.status_code = 400
    cause = requests.HTTPError("broker HTTP 400", response=response)
    return ClosePositionRejectedError(
        position_id=position_id,
        message=f"eToro explicitly rejected close submission: position_id={position_id}, status=400",
        cause=cause,
    )


def reject_one_close(executor, name):
    inventory = executor.book.active_for_symbol("AAPL")
    assert inventory is not None
    intent = _close_intent(inventory, name)
    assert executor.schedule(intent, snapshot=quote())
    kind, operation, context, task_id, lane = executor.task_runner.submissions[-1]
    error = rejected_400(context.position_id)
    executor._handle_close_submission(BrokerTaskCompletion(
        task_id, kind, lane, context, error=error,
    ))
    return context


def test_explicit_400_blocks_retries_across_new_intents_and_restart(tmp_path):
    broker = Broker()
    broker.permanent_close_rejection_guard = True
    executor = make_executor(tmp_path, broker=broker)
    context = reject_one_close(executor, "first")
    assert not executor.new_risk_allowed
    assert executor.confirmation_metrics()["explicit_close_rejection_quarantine"]["blocked_leg_count"] == 1
    assert executor.confirmation_metrics()["explicit_close_rejection_quarantine"]["blocked_legs"][0]["http_status"] == 400
    assert not executor.schedule(_close_intent(executor.book.active_for_symbol("AAPL"), "second"),
                                 snapshot=quote())
    assert len(executor.task_runner.submissions) == 1
    records = executor.event_store.events()
    assert sum(e.event_type == "CLOSE_SUBMISSION_FAILED" for e in records) == 1
    assert not any(e.event_type == "EXIT_FILLED" for e in records)
    assert not executor._active_close_mutations_by_position
    assert context.position_id == "p1"

    restored = make_executor(tmp_path, seed=False, broker=broker)
    assert restored.confirmation_metrics()["explicit_close_rejection_quarantine"]["blocked_leg_count"] == 1
    for attempt in range(20):
        intent = _close_intent(restored.book.active_for_symbol("AAPL"), f"after-restart-{attempt}")
        assert not restored.schedule(intent, snapshot=quote())
    assert not restored.task_runner.submissions
    assert len([e for e in restored.event_store.events()
                if e.event_type == "CLOSE_SUBMISSION_FAILED"]) == 1


def test_legacy_rejection_is_replayed_without_new_broker_post(tmp_path):
    broker = Broker()
    broker.permanent_close_rejection_guard = True
    executor = make_executor(tmp_path, broker=broker)
    event = InventoryEvent(
        event_id="legacy-close-error", inventory_id="inv",
        event_type="CLOSE_SUBMISSION_FAILED", occurred_at=NOW,
        payload={
            "action_id": "legacy:p1", "position_id": "p1", "symbol": "AAPL",
            "requested_units": 0.84, "pre_close_units": 1.0, "full_close": False,
            "error_type": "ClosePositionRejectedError",
            "error": "eToro explicitly rejected close submission: position_id=p1, status=400",
        },
        strategy_version="INVENTORY_RR5_ETORO5_V1",
    )
    assert executor.event_store.append(event)
    restarted = make_executor(tmp_path, seed=False, broker=broker)
    hold = restarted._close_rejection_guard.blocked["p1"]
    assert hold.http_status == 400
    assert not restarted.schedule(_close_intent(restarted.book.active_for_symbol("AAPL"), "new"),
                                  snapshot=quote())


def test_other_leg_can_reduce_only_but_buy_is_halted(tmp_path):
    broker = Broker()
    broker.permanent_close_rejection_guard = True
    executor = make_executor(tmp_path, broker=broker)
    reject_one_close(executor, "blocked")
    store = executor.event_store
    store.append(InventoryEvent(
        event_id="msft-entry", inventory_id="msft-inventory",
        event_type="ENTRY_FILLED", occurred_at=NOW,
        payload={"symbol": "MSFT", "position_id": "p2", "units": 1.0,
                 "price": 1000.0, "fee": 0.0},
        strategy_version="INVENTORY_RR5_ETORO5_V1",
    ))
    broker = Broker()
    broker.permanent_close_rejection_guard = True
    restarted = V3BrokerExecutor(
        broker=broker, task_runner=executor.task_runner,
        event_store=store, book=InventoryBook.from_events(store.events()),
        strategy_version="INVENTORY_RR5_ETORO5_V1", model_version=None,
    )
    assert not restarted.new_risk_allowed
    msft = restarted.book.active_for_symbol("MSFT")
    assert msft is not None
    assert restarted.schedule(_close_intent(msft, "safe-other-leg"),
                              snapshot=quote("MSFT"))
    assert not restarted.schedule(_close_intent(
        restarted.book.active_for_symbol("AAPL"), "blocked-again"), snapshot=quote())


def test_manual_ack_is_read_only_verified_dryrun_and_restart_safe(tmp_path):
    broker = Broker()
    broker.permanent_close_rejection_guard = True
    executor = make_executor(tmp_path, broker=broker)
    reject_one_close(executor, "blocked")
    args = dict(
        event_store=executor.event_store, broker=broker, position_id="p1",
        expected_broker_units=1.0,
        reason="Broker rejection cause verified and remedied",
    )
    old_count = len(executor.event_store.events())
    dry = acknowledge_explicit_close_rejection(**args)
    assert not dry["applied"]
    assert len(executor.event_store.events()) == old_count
    with pytest.raises(ValueError, match="Current broker"):
        broker.units = .9
        acknowledge_explicit_close_rejection(**args, apply=True)
    broker.units = 1.0
    assert acknowledge_explicit_close_rejection(**args, apply=True)["applied"]
    assert len(executor.event_store.events()) == old_count + 1
    restarted = make_executor(tmp_path, seed=False, broker=broker)
    assert restarted.new_risk_allowed
    assert restarted.schedule(_close_intent(
        restarted.book.active_for_symbol("AAPL"), "after-ack"), snapshot=quote())


def test_unknown_submission_remains_on_existing_confirmation_path(tmp_path):
    broker = Broker()
    broker.permanent_close_rejection_guard = True
    executor = make_executor(tmp_path, broker=broker)
    inventory = executor.book.active_for_symbol("AAPL")
    assert executor.schedule(_close_intent(inventory, "unknown"), snapshot=quote())
    kind, operation, context, task_id, lane = executor.task_runner.submissions[-1]
    executor._handle_close_submission(BrokerTaskCompletion(
        task_id, kind, lane, context, error=ClosePositionSubmissionUnknownError(
            position_id="p1", submitted_at=NOW, cause=requests.Timeout("ambiguous"),
        ),
    ))
    assert not executor._close_rejection_guard.blocked
    assert executor._unknown_close_action_ids
