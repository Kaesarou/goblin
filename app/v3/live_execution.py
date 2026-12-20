from __future__ import annotations

import math
import time
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime, timedelta

import requests

from app.brokers.base import (
    BrokerCloseExecution,
    BrokerPositionReconciliation,
    ClosePositionRejectedError,
    ClosePositionSubmissionUnknownError,
    OpenPositionRejectedError,
    OpenPositionResult,
)
from app.market.models import MarketSnapshot
from app.runtime.broker_task_runner import BrokerTaskCompletion, BrokerTaskLane
from app.v3.book import InventoryBook
from app.v3.broker_fee_evidence import broker_order_cost_evidence
from app.v3.close_rejection_guard import CloseRejectionGuard
from app.v3.close_recovery import (
    _CloseContext,
    _PendingCloseConfirmation,
    _ReconciledCloseQuantity,
    confirmed_economics_attributable,
    reconciled_reduction_attributable,
    replay_close_events,
)
from app.v3.entry_risk_authority import validate_entry_dispatch
from app.v3.execution import ProRataPartialCloseAllocator, assess_inventory_close
from app.v3.external_account_gate import gate_active, record_external_broker_activity
from app.v3.models import ExecutionStyle, IntentPurpose, OrderIntent
from app.v3.open_economics import (
    OPEN_ECONOMICS_HALT_REASONS,
    OPEN_PRICE_MAX_DEVIATION_BP,
    OpenEconomicsRecovery,
    positive_number,
    price_sanity,
)
from app.v3.open_recovery import (
    _OpenContext,
    _PendingOpenConfirmation,
    open_order_matches_request,
    partial_open_event_valid,
    restored_open_context,
    terminal_open_evidence_valid,
    terminal_partial_open_valid,
)
from app.v3.persistence import InventoryEvent, InventoryEventStore
from app.v3.state_store import CloseRetryState, OpenRetryState, V3RuntimeStateStore

POINT_M_DUST_NOTIONAL_USD = 10.0
CONFIRMATION_INITIAL_DELAY_SECONDS = 10.0
CONFIRMATION_BACKOFF_BASE_SECONDS = 15.0
CONFIRMATION_BACKOFF_MAX_SECONDS = 300.0
# Internal load shedding, not a claim about eToro close-order retention.
ECONOMICS_CONFIRMATION_BACKOFF_MAX_SECONDS = 3600.0
CONFIRMATION_429_MIN_SECONDS = 60.0
CONFIRMATION_STALE_HALT_SECONDS = 15.0 * 60.0
BROKER_RECONCILIATION_INTERVAL_SECONDS = 60.0
# eToro position/close quantities are observed at six decimal places. One broker
# quantum is strict enough to reject economically meaningful mismatches while not
# turning harmless broker rounding into an unattributed-reconciliation halt.
BROKER_UNIT_ABS_TOLERANCE = 1e-6
BROKER_UNIT_REL_TOLERANCE = 1e-6
BROKER_RECONCILIATION_ATTRIBUTION_REL_TOLERANCE = 0.01
BROKER_RECONCILIATION_ATTRIBUTION_ABS_TOLERANCE = 1e-4
_RECONCILIATION_RECOVERABLE_HALT_REASONS = frozenset(
    {
        "broker_leg_reconciliation_failed",
        "broker_reconciliation_unavailable",
    }
)
_RECONCILIATION_FAILURE_OVERRIDABLE_HALT_REASONS = (
    _RECONCILIATION_RECOVERABLE_HALT_REASONS
    | frozenset(
        {
            "broker_quantity_reduction_pending_economic_fill",
            "stale_close_confirmation",
        }
    )
)
_STALE_CONFIRMATION_OVERRIDABLE_HALT_REASONS = frozenset(
    {"broker_quantity_reduction_pending_economic_fill"}
)


_OPEN_RECOVERY_HALT_REASONS = frozenset({
    "open_order_confirmation_unknown", "open_submission_dispatch_unknown",
    "unresolved_open_submission_at_restart",
})


@dataclass(frozen=True)
class _BrokerLegExpectation:
    position_id: str
    symbol: str
    book_units: float
    inventory_id: str
    pending_requested_units: float
    active_action_id: str | None = None
    close_order_id: str | None = None


@dataclass(frozen=True)
class _BrokerReconciliationContext:
    expectations: tuple[_BrokerLegExpectation, ...]


@dataclass(frozen=True)
class _LocalOpenBlocked:
    # Produced only by our pre-call guard, never a broker response.
    reason: str


class V3BrokerExecutor:
    """Translate V3 intents into restart-safe broker mutations.

    Profit exits are translated pro-rata across all broker legs. eToro's native
    ``UnitsToDeduct`` is used for partial legs so the remaining aggregate weighted
    entry price follows the Passivbot/Point-M geometry instead of choosing whole
    broker positions arbitrarily.
    """

    def __init__(
        self,
        *,
        broker,
        task_runner,
        event_store: InventoryEventStore,
        book: InventoryBook,
        strategy_version: str,
        model_version: str | None,
        runtime_state_store: V3RuntimeStateStore | None = None,
        risk_config=None,
        equity_reference=None,
        open_dispatch_block_reason: Callable[[str, datetime, datetime], str | None] | None = None,
    ) -> None:
        self.open_dispatch_block_reason = open_dispatch_block_reason
        self.risk_config = risk_config
        self.equity_reference = equity_reference
        self._open_reservations: dict[str, tuple[str, float]] = {}
        self.last_entry_risk_rejection: tuple[str, str] | None = None
        self._entry_risk_rejection_counts: dict[str, int] = {}
        self.broker = broker
        self.task_runner = task_runner
        self.event_store = event_store
        # Old CLOSE_SUBMISSION_FAILED events are sufficient to restore the
        # quarantine after an upgrade/restart, including VOW3.DE's 400s.
        # This is per broker position, not per generated strategy intent.
        self._close_rejection_guard_enabled = bool(
            getattr(broker, "permanent_close_rejection_guard", False)
        )
        self._close_rejection_guard = CloseRejectionGuard(
            event_store.events() if self._close_rejection_guard_enabled else ()
        )
        self.book = book
        self._close_rejection_guard.retain_active_legs(book.active_broker_position_ids())
        self.strategy_version = strategy_version
        self.model_version = model_version
        self.runtime_state_store = runtime_state_store or V3RuntimeStateStore(event_store.path)
        self.allocator = ProRataPartialCloseAllocator()
        self._pending_actions: set[str] = set()
        self._pending_close_confirmations: dict[str, _PendingCloseConfirmation] = {}
        self._confirmation_tasks: set[str] = set()
        self._active_close_mutations_by_position: dict[str, str] = {}
        self._active_close_context_by_action: dict[str, _CloseContext] = {}
        self._resolved_close_action_ids: set[str] = set()
        self._pending_economic_fill_action_ids: set[str] = set()
        self._reconciled_close_quantities: dict[str, _ReconciledCloseQuantity] = {}
        self._unattributed_reconciled_position_ids: set[str] = set()
        self.halted_reason: str | None = None
        self._unknown_close_action_ids: set[str] = set()
        self._confirmation_attempts = 0
        self._mutation_confirmation_attempts = 0
        self._economics_confirmation_attempts = 0
        self._confirmation_errors = 0
        self._confirmation_rejections = 0
        self._confirmation_429 = 0
        self._confirmation_timeouts = 0
        self._confirmation_5xx = 0
        self._confirmation_recovered = 0
        self._stale_confirmation_actions_logged: set[str] = set()
        self._broker_unit_reductions_observed = 0
        self._broker_units_unavailable = 0
        self._broker_reconciliation_in_flight = False
        self._last_broker_reconciliation_monotonic: float | None = None
        self._broker_reconciliation_attempts = 0
        self._broker_reconciliation_errors = 0
        self._broker_reconciliation_mismatches = 0
        self._broker_reconciliation_stale_results = 0
        self._broker_reconciliation_recovered = 0
        self._last_broker_reconciliation_status = "never"
        self._last_broker_reconciliation_issues: tuple[str, ...] = ()
        self._open_by_symbol: dict[str, str] = {}
        self._open_action_ids: set[str] = set()
        self._unresolved_open_actions: set[str] = set()
        self._unknown_open_action_ids: set[str] = set()
        self._resolved_open_action_ids: set[str] = set()
        self._pending_open_confirmations: dict[str, _PendingOpenConfirmation] = {}
        self._open_confirmation_tasks: set[str] = set()
        self._open_confirmation_attempts = 0
        self._notional_anomaly_action_ids: set[str] = set()
        self._account_observation_only = False
        if getattr(self.broker, "requires_external_activity_ack", False):
            # The P&L open-order arrays do not prove that manual CLOSE orders
            # have settled. Replacing SQLite never clears this durable gate.
            if gate_active(self.event_store.path):
                self._account_observation_only = True
                self.halted_reason = "external_broker_activity_ack_required"
        active_position_ids = {
            str(leg.position_id)
            for inventory in self.book.inventories
            for leg in inventory.broker_legs
            if leg.units > 0
        }
        started: dict[str, str] = {}
        started_amounts: dict[str, float] = {}
        resolved: set[str] = set()
        unknown: set[str] = set()
        recoverable: dict[str, tuple[_OpenContext, datetime]] = {}
        for event in self.event_store.events():
            action = str(event.payload.get("action_id", "")).strip()
            if not action:
                continue
            if event.event_type == "ORDER_SUBMISSION_STARTED":
                symbol = str(event.payload.get("symbol", "")).strip().upper()
                if not symbol:
                    symbol = event.inventory_id.split(":", 1)[0].strip().upper()
                started[action] = symbol
                amount = event.payload.get("notional")
                if isinstance(amount, (int, float)) and not isinstance(amount, bool) and math.isfinite(amount) and amount > 0:
                    started_amounts[action] = float(amount)
                self._open_action_ids.add(action)
                if event.payload.get("client_order_id"):
                    recoverable[action] = restored_open_context(event), event.occurred_at
            elif event.event_type == "ENTRY_FILLED":
                resolved.add(action)
                # Old ledgers have 1.0 as broker-confirmed account notional but
                # predate OPEN_ACCOUNT_NOTIONAL_MISMATCH. Never treat those
                # active legs as $1 risk just because no anomaly event exists.
                position_id = str(event.payload.get("position_id", ""))
                if (position_id in active_position_ids
                        and event.payload.get("notional_source") ==
                        "broker_confirmed_account_currency"
                        and not partial_open_event_valid(event.payload)):
                    try:
                        requested = float(event.payload["requested_notional"])
                        booked = float(event.payload["notional"])
                    except (KeyError, TypeError, ValueError):
                        requested, booked = math.nan, math.nan
                    if (not math.isfinite(requested) or requested <= 0
                            or not math.isfinite(booked) or booked <= 0
                            or booked < 0.8 * requested
                            or booked > 1.2 * requested):
                        self._notional_anomaly_action_ids.add(action)
            elif event.event_type == "ORDER_SUBMISSION_FAILED":
                resolved.add(action)
            elif event.event_type == "ORDER_SUBMISSION_UNKNOWN":
                unknown.add(action)
            elif event.event_type == "OPEN_ACCOUNT_NOTIONAL_MISMATCH":
                self._notional_anomaly_action_ids.add(action)
            elif event.event_type == "OPEN_ACCOUNT_NOTIONAL_RECONCILED":
                self._notional_anomaly_action_ids.discard(action)
        self._resolved_open_action_ids.update(resolved)
        self._unresolved_open_actions = (set(started) | unknown) - resolved
        self._open_reservations = {
            action: (started[action], started_amounts[action])
            for action in self._unresolved_open_actions
            if action in started and action in started_amounts
        }
        if any(action not in self._open_reservations
               for action in self._unresolved_open_actions):
            self.halted_reason = "unresolved_open_reservation_amount"
        self._unknown_open_action_ids.update(self._unresolved_open_actions)
        retries = self.runtime_state_store.load_open_retries()
        now, mono = _utc_now(), time.monotonic()
        for action in self._unresolved_open_actions & recoverable.keys():
            context, submitted_at = recoverable[action]
            pending = _PendingOpenConfirmation(context, submitted_at)
            retry = retries.get(action)
            if retry is not None:
                pending.attempt_count = retry.attempt_count
                pending.next_attempt_at = retry.next_attempt_at
                pending.next_attempt_monotonic = mono + max(0.0, (retry.next_attempt_at - now).total_seconds())
                pending.last_error_type = retry.last_error_type
                pending.last_http_status = retry.last_http_status
                pending.last_result_state = retry.last_result_state
            self._pending_open_confirmations[action] = pending
        for action in retries.keys() - self._pending_open_confirmations.keys():
            self.runtime_state_store.delete_open_retry(action)
        for action in sorted(self._unresolved_open_actions):
            symbol = started.get(action)
            if symbol:
                previous = self._open_by_symbol.setdefault(symbol, action)
                if previous != action:
                    self.halted_reason = "multiple_unresolved_open_submissions"
        if self._unresolved_open_actions and self.halted_reason is None:
            self.halted_reason = "unresolved_open_submission_at_restart"
        if self._notional_anomaly_action_ids and self.halted_reason is None:
            self.halted_reason = "open_account_notional_mismatch_at_restart"
        self._open_economics = OpenEconomicsRecovery(self.event_store.events())
        if self._open_economics.price_anomalies and self.halted_reason is None:
            self.halted_reason = "open_fill_economics_unresolved_at_restart"

    @property
    def new_risk_allowed(self) -> bool:
        self._close_rejection_guard.retain_active_legs(self.book.active_broker_position_ids())
        # If the broker explicitly cannot close an existing leg, do not add
        # fresh exposure elsewhere while the failed exit remains unresolved.
        # Reduce-only on other positions remains available.
        return (self.halted_reason is None and not self._notional_anomaly_action_ids
                and not self._open_economics.price_anomalies
                and not self._close_rejection_guard.blocked)

    def schedule(self, intent: OrderIntent, *, snapshot: MarketSnapshot) -> bool:
        if intent.side.upper() != "BUY":
            # SELL reduce-only stays independent of the pending BUY lock.
            return self._schedule_intent(intent, snapshot=snapshot)
        symbol = intent.symbol.strip().upper()
        action = str(intent.intent_id)
        if (not self.new_risk_allowed or symbol in self._open_by_symbol
                or action in self._open_action_ids):
            return False
        if self._open_block_reason(intent, snapshot.timestamp) is not None:
            return False
        if self.risk_config is not None:
            equity, observed_at = (self.equity_reference()
                                   if callable(self.equity_reference) else (None, None))
            verdict = validate_entry_dispatch(
                intent=intent, book=self.book, equity=equity,
                observed_at=observed_at, now=_utc_now(),
                config=self.risk_config, reservations=self._open_reservations,
            )
            if not verdict.allowed:
                self.last_entry_risk_rejection = (action, verdict.reason)
                self._entry_risk_rejection_counts[verdict.reason] = (
                    self._entry_risk_rejection_counts.get(verdict.reason, 0) + 1
                )
                self._append(
                    event_type="ENTRY_RISK_REJECTED",
                    inventory_id=(intent.inventory_id or f"{symbol}:{action}"),
                    event_id=f"{action}:risk-rejected:{verdict.reason}",
                    payload={
                        "action_id": action, "symbol": symbol,
                        "reason": verdict.reason,
                        "requested_notional": (
                            intent.notional if isinstance(intent.notional, (int, float))
                            and not isinstance(intent.notional, bool)
                            and math.isfinite(intent.notional) else None
                        ),
                        "committed_notional": verdict.committed_notional,
                        "reserved_notional": verdict.reserved_notional,
                        "equity": (
                            equity if isinstance(equity, (int, float))
                            and not isinstance(equity, bool)
                            and math.isfinite(equity) else None
                        ),
                    },
                )
                return False
        self.last_entry_risk_rejection = None
        # Reserve before the durable START and before task_runner.submit() can
        # dispatch a broker request. No second intent can use the same symbol.
        self._open_by_symbol[symbol] = action
        self._open_reservations[action] = (symbol, float(intent.notional))
        self._unresolved_open_actions.add(action)
        self._open_action_ids.add(action)
        try:
            scheduled = self._schedule_intent(intent, snapshot=snapshot)
        except Exception:
            # submit() may have reached eToro even when it raises locally.
            self.halted_reason = "open_submission_dispatch_unknown"
            self._unknown_open_action_ids.add(action)
            raise
        if not scheduled:
            self._release_open(symbol, action)
            self._open_action_ids.discard(action)
        return scheduled

    def _open_block_reason(self, intent: OrderIntent, quote_at: datetime) -> str | None:
        if self.open_dispatch_block_reason is None:
            return None
        try:
            return self.open_dispatch_block_reason(
                intent.symbol.strip().upper(), quote_at, _utc_now(),
            )
        except Exception:
            # Unknown local authority must never cause a new BUY.
            return "entry_session_authority_unavailable"

    def _submit_guarded_open(self, intent, quote_at, stop_loss, take_profit, identity):
        reason = self._open_block_reason(intent, quote_at)
        if reason is not None:
            return _LocalOpenBlocked(reason)
        return self.broker.open_position(
            intent.symbol, "BUY", float(intent.notional), stop_loss, take_profit,
            **identity,
        )

    def _release_open(self, symbol: str, action: str) -> None:
        if self._open_by_symbol.get(symbol) == action:
            self._open_by_symbol.pop(symbol, None)
        self._unresolved_open_actions.discard(action)
        self._open_reservations.pop(action, None)

    def schedule_exceptional_close(self, *, snapshot: MarketSnapshot) -> bool:
        """Close only an independently confirmed favorable outlier broker leg.

        The durable open-action identity is reused across restarts. A rejected
        or uncertain close never creates a second broker mutation blindly.
        Callers must supply a fresh, session-valid accepted WebSocket quote.
        """
        if self.halted_reason not in {
            "open_fill_economics_unresolved",
            "open_fill_economics_unresolved_at_restart",
            "open_account_notional_mismatch",
            "open_account_notional_mismatch_at_restart",
        }:
            return False
        for action, proof in sorted(self._open_economics.confirmed_outliers.items()):
            if action not in self._open_economics.price_anomalies:
                continue
            if proof.get("symbol") != snapshot.symbol:
                continue
            pid = str(proof["position_id"])
            inventory = self.book.active_for_symbol(snapshot.symbol)
            if inventory is None:
                continue
            leg = next((item for item in inventory.broker_legs
                        if item.position_id == pid and item.units > 0), None)
            if leg is None:
                continue
            # Every *confirmed* partial close advances the durable action
            # identity. Pending/unknown outcomes retain their original ID,
            # preventing blind resubmission after crash or timeout.
            confirmed_steps = sum(
                1 for event in self.event_store.events()
                if event.event_type in {"EXIT_FILLED", "EXIT_ECONOMICS_CONFIRMED"}
                and str(event.payload.get("position_id")) == pid
                and str(event.payload.get("action_id", "")).startswith(
                    f"exceptional-close:{action}:"
                )
            )
            intent = OrderIntent(
                intent_id=f"exceptional-close:{action}:{confirmed_steps}",
                purpose=IntentPurpose.RISK_REDUCTION,
                symbol=snapshot.symbol,
                side="SELL",
                notional=float(leg.units) * float(snapshot.bid),
                created_at=_utc_now(),
                execution_style=ExecutionStyle.MARKET,
                inventory_id=inventory.inventory_id,
                reduce_only=True,
                metadata={"close_fraction_of_units": 1.0,
                          "exceptional_position_id": pid},
            )
            if self._schedule_inventory_close(intent, snapshot=snapshot):
                return True
        return False

    def _schedule_intent(self, intent: OrderIntent, *, snapshot: MarketSnapshot) -> bool:
        if intent.intent_id in self._pending_actions:
            return False
        if intent.purpose in {
            IntentPurpose.HEDGE_OPEN,
            IntentPurpose.HEDGE_ADJUST,
            IntentPurpose.HEDGE_CLOSE,
        }:
            raise RuntimeError(
                "Portfolio hedge execution is not enabled until hedge beta/cost validation is wired"
            )
        if intent.side.upper() == "BUY":
            if not self.new_risk_allowed:
                return False
            return self._schedule_open(intent, snapshot=snapshot)
        if intent.side.upper() == "SELL" and intent.reduce_only:
            return self._schedule_inventory_close(intent, snapshot=snapshot)
        raise RuntimeError(
            f"Unsupported V3 broker intent: {intent.purpose}/{intent.side}"
        )

    def _schedule_open(self, intent: OrderIntent, *, snapshot: MarketSnapshot) -> bool:
        inventory = self.book.active_for_symbol(intent.symbol)
        inventory_id = (
            inventory.inventory_id
            if inventory is not None
            else f"{intent.symbol}:{intent.intent_id}"
        )
        action_id = intent.intent_id
        trigger_price = float(snapshot.ask)
        prepare_identity = getattr(self.broker, "prepare_open_order_id", None)
        client_order_id = prepare_identity(action_id) if prepare_identity else None
        if not self._append(
            event_type="ORDER_SUBMISSION_STARTED",
            inventory_id=inventory_id,
            event_id=f"{action_id}:open-start",
            payload={
                "action_id": action_id,
                "intent_id": intent.intent_id,
                "client_order_id": client_order_id,
                "symbol": intent.symbol,
                "purpose": intent.purpose.value,
                "notional": intent.notional,
                "risk_reservation_notional": intent.notional,
                "inventory_entry_fill_count_at_dispatch": (
                    inventory.entry_fill_count if inventory is not None else 0
                ),
                "trigger_price": trigger_price,
                "cost_estimate": asdict(intent.cost_estimate) if intent.cost_estimate else None,
                "causal_quote": {
                    "bid": snapshot.bid, "ask": snapshot.ask, "last": snapshot.last,
                    "timestamp": snapshot.timestamp.isoformat(),
                    "received_at": snapshot.received_at.isoformat(),
                },
            },
        ):
            raise RuntimeError("Durable BUY risk reservation could not be persisted")
        context = _OpenContext(action_id, intent, inventory_id, trigger_price, client_order_id=client_order_id, causal_quote={
            "bid": snapshot.bid, "ask": snapshot.ask, "last": snapshot.last,
            "timestamp": snapshot.timestamp.isoformat(),
            "received_at": snapshot.received_at.isoformat(),
        })
        stop_loss = max(1e-8, trigger_price * 0.5)
        take_profit = trigger_price * 10.0
        self._pending_actions.add(action_id)
        identity = {"client_order_id": client_order_id} if client_order_id is not None else {}
        try:
            self.task_runner.submit(
                kind="v3_open_position",
                task_id=f"v3-open:{action_id}",
                context=context,
                operation=lambda: self._submit_guarded_open(
                    intent, snapshot.timestamp, stop_loss, take_profit, identity,
                ),
                lane=BrokerTaskLane.STANDARD,
            )
        except Exception:
            self._track_open_confirmation(context)
            raise
        return True

    def _schedule_inventory_close(
        self,
        intent: OrderIntent,
        *,
        snapshot: MarketSnapshot,
    ) -> bool:
        inventory = self.book.active_for_symbol(intent.symbol)
        if inventory is None:
            return False
        if intent.purpose == IntentPurpose.PROFIT_EXIT and (
            not inventory.economics_resolved
            or any(proof.get("symbol") == inventory.symbol
                   for proof in self._open_economics.confirmed_outliers.values())
        ):
            return False
        assessment = assess_inventory_close(
            inventory=inventory,
            intent=intent,
            bid=snapshot.bid,
            allocator=self.allocator,
            dust_threshold_usd=POINT_M_DUST_NOTIONAL_USD,
            unit_tolerance=BROKER_UNIT_ABS_TOLERANCE,
        )
        if assessment is None:
            return False
        plan = assessment.plan
        exceptional_pid = intent.metadata.get("exceptional_position_id")
        if exceptional_pid is not None:
            if intent.purpose != IntentPurpose.RISK_REDUCTION:
                return False
            selected = tuple(request for request in plan.requests
                             if request.position_id == str(exceptional_pid)
                             and request.full_close)
            if len(selected) != 1:
                return False
            plan = replace(plan, requests=selected,
                           target_units=selected[0].units,
                           planned_units=selected[0].units,
                           absolute_error_units=0.0)
        # A plan is pro-rata across its legs. Wait for an active mutation instead
        # of silently submitting only the currently unlocked subset of the plan.
        if any(request.position_id in self._active_close_mutations_by_position
               for request in plan.requests):
            return False
        self._close_rejection_guard.retain_active_legs(self.book.active_broker_position_ids())
        if self._close_rejection_guard.blocks_plan(plan.requests):
            # Do not submit a partial pro-rata plan with a blocked leg. This
            # never erases reduce-only authority for *other* broker positions.
            return False
        scheduled = False
        for request in plan.requests:
            action_id = f"{intent.intent_id}:{request.position_id}"
            if (action_id in self._pending_actions
                    or action_id in self._pending_close_confirmations
                    or action_id in self._resolved_close_action_ids):
                continue
            prepare_identity = getattr(self.broker, "prepare_close_order_id", None)
            client_order_id = prepare_identity(action_id) if prepare_identity else None
            self._append(
                event_type="CLOSE_SUBMISSION_STARTED",
                inventory_id=inventory.inventory_id,
                event_id=f"{action_id}:close-start",
                payload={
                    "action_id": action_id,
                    "client_order_id": client_order_id,
                    "intent_id": intent.intent_id,
                    "position_id": request.position_id,
                    "symbol": intent.symbol,
                    "purpose": intent.purpose.value,
                    "target_units": plan.target_units,
                    "planned_units": plan.planned_units,
                    "allocation_error_units": plan.absolute_error_units,
                    "requested_units": request.units,
                    "pre_close_units": self._current_leg_units(request.position_id),
                    "full_close": request.full_close,
                    "trigger_price": float(snapshot.bid),
                    "strategy_close_fraction": assessment.strategy_fraction,
                    "execution_close_fraction": assessment.execution_fraction,
                    "projected_remaining_notional_usd": assessment.projected_remaining_notional,
                    "projected_broker_leg_remaining_notional_usd": (
                        assessment.projected_leg_remaining.get(request.position_id)
                    ),
                    "broker_leg_dust_positions": assessment.broker_leg_dust_positions,
                    "dust_threshold_usd": POINT_M_DUST_NOTIONAL_USD,
                    "dust_collapse": assessment.dust_collapse,
                    "dust_collapse_reason": assessment.dust_collapse_reason,
                },
            )
            context = _CloseContext(
                action_id=action_id,
                intent=intent,
                inventory_id=inventory.inventory_id,
                position_id=request.position_id,
                trigger_price=float(snapshot.bid),
                requested_units=request.units,
                full_close=request.full_close,
                pre_close_units=self._current_leg_units(request.position_id),
                client_order_id=client_order_id,
            )
            self._pending_actions.add(action_id)
            self._active_close_mutations_by_position[request.position_id] = action_id
            self._active_close_context_by_action[action_id] = context
            try:
                self.task_runner.submit(
                    kind="close_position",
                    task_id=f"v3-close:{action_id}",
                    context=context,
                    operation=lambda current=context: self._submit_broker_close(current),
                    lane=BrokerTaskLane.CLOSE,
                )
            except Exception as exc:
                # Dispatch can raise after enqueueing the mutation. Preserve the
                # reservation and recover by reads, just as for a lost response.
                self._handle_close_submission(BrokerTaskCompletion(
                    task_id=f"v3-close:{action_id}", kind="close_position",
                    lane=BrokerTaskLane.CLOSE, context=context,
                    error=ClosePositionSubmissionUnknownError(
                        position_id=context.position_id, submitted_at=_utc_now(),
                        cause=exc, close_order_id=client_order_id,
                    ),
                ))
            scheduled = True
        return scheduled

    def _submit_broker_close(self, context: _CloseContext):
        if context.client_order_id is not None:
            return self.broker.close_position(
                context.position_id,
                units_to_deduct=None if context.full_close else context.requested_units,
                client_order_id=context.client_order_id,
            )
        if context.full_close:
            return self.broker.close_position(context.position_id)
        return self.broker.close_position(
            context.position_id,
            units_to_deduct=context.requested_units,
        )

    def drain(self) -> tuple[str, ...]:
        applied: list[str] = []
        for completion in self.task_runner.drain():
            if completion.kind == "v3_open_position":
                applied.extend(self._handle_open_completion(completion))
            elif completion.kind == "v3_open_execution_lookup":
                applied.extend(self._handle_open_lookup(completion))
            elif completion.kind == "close_position" and isinstance(
                completion.context,
                _CloseContext,
            ):
                applied.extend(self._handle_close_submission(completion))
            elif completion.kind == "v3_close_execution_lookup":
                applied.extend(self._handle_close_lookup(completion))
            elif completion.kind == "v3_broker_reconciliation":
                self._handle_broker_reconciliation(completion)
            elif completion.kind == "v3_open_economics_revalidation":
                self._handle_open_economics_revalidation(completion)
        return tuple(applied)

    def schedule_close_confirmation_checks(
        self,
        *,
        monotonic_now: float | None = None,
        utc_now: datetime | None = None,
    ) -> int:
        now = time.monotonic() if monotonic_now is None else float(monotonic_now)
        self._refresh_stale_confirmation_halt(utc_now or _utc_now())
        if (self._confirmation_tasks or self._open_confirmation_tasks
                or self._broker_reconciliation_in_flight or self._open_economics.in_flight):
            return 0
        due = [
            (pending.next_attempt_monotonic, pending.accepted_at, action_id, pending)
            for action_id, pending in self._pending_close_confirmations.items()
            if pending.next_attempt_monotonic <= now
        ]
        # The single QUERY lane serves current exposure truth before historical
        # economics: active mutation lookup, due reconciliation, then economics.
        active_due = [item for item in due if item[3].mutation_active]
        if active_due:
            due = active_due
        elif self._schedule_open_confirmation(now, utc_now=utc_now):
            return 1
        elif self._schedule_broker_reconciliation(now):
            return 1
        elif self._schedule_open_economics_revalidation(utc_now or _utc_now()):
            return 1
        if due:
            _, _, action_id, pending = min(due, key=lambda item: item[:3])
            pending.attempt_count += 1
            self._confirmation_attempts += 1
            if pending.mutation_active:
                self._mutation_confirmation_attempts += 1
            else:
                self._economics_confirmation_attempts += 1
            # Reserve a UTC retry deadline before dispatch, including crash during GET.
            self._defer_confirmation(pending, monotonic_now=now, utc_now=utc_now,
                                     result_state="lookup_in_flight")
            self._confirmation_tasks.add(action_id)
            self.task_runner.submit(
                kind="v3_close_execution_lookup",
                task_id=f"v3-close-confirm:{action_id}",
                context=pending,
                operation=lambda current=pending: self.broker.get_close_execution(
                    current.close_order_id,
                    current.context.position_id,
                ),
                lane=BrokerTaskLane.QUERY,
            )
            return 1
        return 0

    @property
    def recovering_open_symbols(self) -> tuple[str, ...]:
        return tuple(sorted({pending.context.intent.symbol
                             for pending in self._pending_open_confirmations.values()}))

    def _track_open_confirmation(self, context: _OpenContext) -> None:
        self._unknown_open_action_ids.add(context.action_id)
        if context.client_order_id and context.action_id not in self._pending_open_confirmations:
            pending = _PendingOpenConfirmation(context, _utc_now())
            self._pending_open_confirmations[context.action_id] = pending
            self._defer_open_confirmation(pending, delay=CONFIRMATION_INITIAL_DELAY_SECONDS,
                                          result_state="submission_unknown")
        self._refresh_open_recovery_halt()

    def _refresh_open_recovery_halt(self, *, clear_resolved: bool = False) -> None:
        if (clear_resolved and not self._unknown_open_action_ids
                and self.halted_reason in _OPEN_RECOVERY_HALT_REASONS):
            self.halted_reason = (
                "open_account_notional_mismatch_at_restart" if self._notional_anomaly_action_ids
                else "broker_quantity_reduction_unattributed" if self._unattributed_reconciled_position_ids
                else "close_submission_outcome_unknown" if self._unknown_close_action_ids
                else None
            )
        if self._unknown_open_action_ids and self.halted_reason is None:
            self.halted_reason = "open_order_confirmation_unknown"

    def _finalize_open_action(self, context: _OpenContext) -> None:
        was_unknown = context.action_id in self._unknown_open_action_ids
        self._release_open(context.intent.symbol.strip().upper(), context.action_id)
        self._pending_open_confirmations.pop(context.action_id, None)
        self._unknown_open_action_ids.discard(context.action_id)
        self._resolved_open_action_ids.add(context.action_id)
        self.runtime_state_store.delete_open_retry(context.action_id)
        self._refresh_open_recovery_halt(clear_resolved=was_unknown)
        self._refresh_stale_confirmation_halt(_utc_now())

    def _defer_open_confirmation(
        self, pending: _PendingOpenConfirmation, *, delay: float | None = None,
        error: Exception | None = None, result_state: str = "pending",
        monotonic_now: float | None = None, utc_now: datetime | None = None,
    ) -> None:
        status = _http_status(error) if error is not None else None
        if delay is None:
            delay = _confirmation_backoff_seconds(pending.attempt_count, status=status, error=error)
        mono = time.monotonic() if monotonic_now is None else monotonic_now
        pending.next_attempt_monotonic = mono + delay
        pending.next_attempt_at = _as_utc(utc_now or _utc_now()) + timedelta(seconds=delay)
        pending.last_error_type = type(error).__name__ if error is not None else None
        pending.last_http_status = status
        pending.last_result_state = result_state
        self.runtime_state_store.save_open_retry(OpenRetryState(
            pending.context.action_id, pending.attempt_count, pending.next_attempt_at,
            pending.last_error_type, status, result_state,
        ))

    def _schedule_open_confirmation(self, now: float, *, utc_now: datetime | None) -> int:
        due = [(pending.next_attempt_monotonic, pending.submitted_at, action, pending)
               for action, pending in self._pending_open_confirmations.items()
               if pending.next_attempt_monotonic <= now]
        if not due:
            return 0
        _, _, action, pending = min(due, key=lambda item: item[:3])
        pending.attempt_count += 1
        self._open_confirmation_attempts += 1
        self._defer_open_confirmation(pending, monotonic_now=now, utc_now=utc_now,
                                      result_state="lookup_in_flight")
        self._open_confirmation_tasks.add(action)
        self.task_runner.submit(
            kind="v3_open_execution_lookup", task_id=f"v3-open-confirm:{action}",
            context=pending, lane=BrokerTaskLane.QUERY,
            operation=lambda: self.broker.get_open_execution(
                pending.context.client_order_id, pending.context.intent.symbol,
                pending.context.intent.notional,
            ),
        )
        return 1

    def _handle_open_lookup(self, completion: BrokerTaskCompletion) -> list[str]:
        pending = completion.context
        if not isinstance(pending, _PendingOpenConfirmation):
            return []
        action = pending.context.action_id
        self._open_confirmation_tasks.discard(action)
        if action in self._resolved_open_action_ids:
            return []
        if completion.error is not None and not isinstance(completion.error, OpenPositionRejectedError):
            self._defer_open_confirmation(pending, error=completion.error, result_state="error")
            return []
        if completion.error is None and completion.value is None:
            self._defer_open_confirmation(pending, result_state="execution_unavailable")
            return []
        applied = self._handle_open_completion(replace(
            completion, kind="v3_open_position", context=pending.context,
        ))
        if action in self._pending_open_confirmations:
            self._defer_open_confirmation(pending, result_state="invalid_execution")
        return applied

    def _schedule_broker_reconciliation(self, monotonic_now: float) -> int:
        previous = self._last_broker_reconciliation_monotonic
        if previous is None:
            self._last_broker_reconciliation_monotonic = monotonic_now
            return 0
        if monotonic_now - previous < BROKER_RECONCILIATION_INTERVAL_SECONDS:
            return 0
        context = self._broker_reconciliation_context()
        self._last_broker_reconciliation_monotonic = monotonic_now
        if not context.expectations:
            return 0
        self._broker_reconciliation_in_flight = True
        self._broker_reconciliation_attempts += 1
        self.task_runner.submit(
            kind="v3_broker_reconciliation",
            task_id="v3-broker-reconciliation",
            context=context,
            operation=lambda: self._read_broker_reconciliation(context),
            lane=BrokerTaskLane.QUERY,
        )
        return 1

    def _schedule_open_economics_revalidation(self, now: datetime) -> bool:
        lookup = getattr(self.broker, "get_open_position_economics", None)
        if lookup is None:
            return False
        checks = self._open_economics.due_checks(
            self.book, self._notional_anomaly_action_ids, _as_utc(now),
        )
        # A close can race a P&L GET. Wait for its quantity to become authoritative.
        checks = tuple(check for check in checks
                       if check.position_id not in self._active_close_mutations_by_position)
        if not checks:
            return False
        for check in checks:
            payload = self._open_economics.reserve(check, _as_utc(now))
            self._append(event_type="OPEN_ECONOMICS_REVALIDATION_STARTED",
                         inventory_id=check.inventory_id,
                         event_id=f"{check.action_id}:economics-check:{payload['attempt_count']}",
                         payload=payload)
            if check.current_units > 0:
                self.broker.remember_position_instrument(check.position_id, check.fill["symbol"])
        self._open_economics.in_flight = True
        self._open_economics.attempts += 1

        def operation():
            active_checks = tuple(
                check for check in checks if check.current_units > 0
            )
            closed = tuple(
                check.position_id for check in checks if check.current_units == 0
            )
            recover = getattr(
                self.broker,
                "recover_open_position_economics_from_fill",
                None,
            )
            local_evidence = {}
            if callable(recover):
                for check in active_checks:
                    evidence = recover(check.fill)
                    if evidence is not None:
                        local_evidence[check.position_id] = evidence
            remote_ids = tuple(
                check.position_id
                for check in active_checks
                if check.position_id not in local_evidence
            )
            remote_evidence = lookup(remote_ids) if remote_ids else {}
            # Persisted eToro order evidence alone cannot prove the position
            # is still open at the broker. A fresh portfolio units read is
            # mandatory for exceptional-price confirmation from that source.
            verify_ids = tuple(check.position_id for check in active_checks
                               if check.position_id in local_evidence
                               and check.action_id in self._open_economics.price_anomalies
                               and local_evidence[check.position_id].source
                               == "etoro_order_convergent_account_exposure")
            observed_ids = tuple(sorted(set(closed + verify_ids)))
            return (
                {**remote_evidence, **local_evidence},
                self.broker.get_open_position_units(observed_ids)
                if observed_ids else {},
            )

        self.task_runner.submit(kind="v3_open_economics_revalidation",
                                task_id="v3-open-economics-revalidation", context=checks,
                                operation=operation, lane=BrokerTaskLane.QUERY)
        return True

    def _handle_open_economics_revalidation(self, completion) -> None:
        self._open_economics.in_flight = False
        if completion.error is not None:
            for check in completion.context:
                self._record_open_economics_failure(check, "broker_read_unavailable",
                                                    error=completion.error)
            return
        if (not isinstance(completion.value, tuple) or len(completion.value) != 2
                or not all(isinstance(value, dict) for value in completion.value)):
            for check in completion.context:
                self._record_open_economics_failure(check, "invalid_broker_response")
            return
        evidence_by_id, closed_units = completion.value
        for check in completion.context:
            if (not _units_close(check.current_units, self._current_leg_units(check.position_id))
                    or check.position_id in self._active_close_mutations_by_position):
                self._record_open_economics_failure(check, "position_changed_during_lookup")
                continue
            price_unresolved = check.action_id in self._open_economics.price_anomalies
            if check.current_units == 0:
                # Retire only the risk anomaly, never fabricate original economics.
                # Mere absence from P&L is insufficient: require a quantified flat
                # portfolio and a complete, confirmed close ledger for this leg.
                closed = closed_units.get(check.position_id)
                exits = sum(float(event.payload["units"]) for event in self.event_store.events()
                            if event.event_type in {"EXIT_FILLED", "EXIT_ECONOMICS_CONFIRMED"}
                            and str(event.payload.get("position_id")) == check.position_id)
                if ((price_unresolved
                     and check.action_id not in self._open_economics.confirmed_outliers)
                        or isinstance(closed, bool) or closed != 0.0
                        or not _units_close(exits, float(check.fill["units"]))):
                    self._record_open_economics_failure(check, "closed_exposure_not_proven")
                    continue
                payload = {"action_id": check.action_id, "position_id": check.position_id,
                           "resolution": "confirmed_closed_exposure",
                           "source": "exact_portfolio_units_and_confirmed_close_ledger",
                           "original_account_notional_resolved": False}
            else:
                evidence = evidence_by_id.get(check.position_id)
                if (price_unresolved
                        and self._open_economics.validate(
                            check, evidence, units_close=_units_close,
                            allow_favorable_outlier=True,
                            verified_live_units=(
                                not isinstance(closed_units.get(check.position_id), bool)
                                and positive_number(closed_units.get(check.position_id))
                                and _units_close(
                                    closed_units[check.position_id],
                                    check.current_units,
                                )
                            ),
                        )
                        and not price_sanity(evidence.entry_price,
                                             check.fill.get("causal_quote") or {})):
                    # Validated independently by the broker, but do not lift
                    # the risk halt until an exact full close is confirmed.
                    proof = {
                        "action_id": check.action_id,
                        "position_id": check.position_id,
                        "symbol": check.fill["symbol"],
                        "resolution": "broker_confirmed_favorable_outlier",
                        "price": evidence.entry_price,
                        "notional": evidence.account_notional,
                        "units": evidence.units,
                        "source": evidence.source,
                        "broker_response": evidence.broker_response,
                    }
                    inserted = self._append(
                        event_type="OPEN_EXCEPTIONAL_PRICE_CONFIRMED",
                        inventory_id=check.inventory_id,
                        event_id=f"{check.action_id}:exceptional-price-confirmed",
                        payload=proof,
                    )
                    if inserted:
                        self.book.reconcile_entry_economics(
                            position_id=check.position_id, price=proof["price"],
                            account_notional=proof["notional"],
                            observed_at=_utc_now(), resolve_price=True,
                        )
                        self._open_economics.confirmed_outliers[check.action_id] = proof
                    continue
                if not self._open_economics.validate(check, evidence, units_close=_units_close):
                    self._record_open_economics_failure(check, "exact_economics_not_proven",
                                                        evidence=evidence)
                    continue
                payload = {"action_id": check.action_id, "position_id": check.position_id,
                           "resolution": "exact_broker_position", "price": evidence.entry_price,
                           "notional": evidence.account_notional, "units": evidence.units,
                           "source": evidence.source, "broker_response": evidence.broker_response}
            event_types = []
            if check.action_id in self._notional_anomaly_action_ids:
                event_types.append("OPEN_ACCOUNT_NOTIONAL_RECONCILED")
            if price_unresolved:
                event_types.append("OPEN_FILL_ECONOMICS_RECONCILED")
            for event_type in event_types:
                self._append(event_type=event_type, inventory_id=check.inventory_id,
                             event_id=f"{check.action_id}:{event_type}", payload=payload)
                if check.current_units > 0:
                    self.book.reconcile_entry_economics(
                        position_id=check.position_id, price=payload["price"],
                        account_notional=payload["notional"], observed_at=_utc_now(),
                        resolve_price=event_type == "OPEN_FILL_ECONOMICS_RECONCILED")
            self._notional_anomaly_action_ids.discard(check.action_id)
            self._open_economics.price_anomalies.discard(check.action_id)
            self._open_economics.confirmed_outliers.pop(check.action_id, None)
            self._open_economics.reconciled += 1
        if (not self._notional_anomaly_action_ids and not self._open_economics.price_anomalies
                and self.halted_reason in OPEN_ECONOMICS_HALT_REASONS):
            self.halted_reason = None
            self._refresh_stale_confirmation_halt(_utc_now())

    def _record_open_economics_failure(self, check, reason, *, error=None, evidence=None):
        self._open_economics.failures += 1
        count, deadline = self._open_economics.retries[check.action_id]
        self._append(event_type="OPEN_ECONOMICS_REVALIDATION_FAILED",
                     inventory_id=check.inventory_id,
                     event_id=f"{check.action_id}:economics-check-failed:{count}",
                     payload={"action_id": check.action_id, "position_id": check.position_id,
                              "reason": reason, "attempt_count": count,
                              "next_attempt_at": deadline.isoformat(),
                              "error_type": type(error).__name__ if error else None,
                              "broker_response": getattr(evidence, "broker_response", None)})

    def restore_pending_close_confirmations(
        self, events: Iterable[InventoryEvent], *,
        utc_now: datetime | None = None, monotonic_now: float | None = None,
    ) -> None:
        replay = replay_close_events(
            events,
            current_leg_units=self._current_leg_units,
            units_close=_units_close,
            unattributed_position_ids=self._unattributed_reconciled_position_ids,
        )
        self._unattributed_reconciled_position_ids.clear()
        self._unattributed_reconciled_position_ids.update(replay.unattributed_position_ids)
        self._resolved_close_action_ids.update(replay.resolved)
        self._unknown_close_action_ids.update(replay.unknown_action_ids)
        saved_retries = self.runtime_state_store.load_close_retries()
        now = _as_utc(utc_now or _utc_now())
        mono = time.monotonic() if monotonic_now is None else monotonic_now
        for action_id, context in replay.contexts.items():
            if action_id in replay.resolved:
                continue
            pending = replay.accepted.get(action_id)
            quantity = replay.quantities.get(action_id)
            if pending is not None:
                if quantity is not None:
                    self._reconciled_close_quantities[action_id] = quantity
                    self._pending_economic_fill_action_ids.add(action_id)
                    pending.quantity_resolved = True
                    pending.attribution_confident = quantity.attribution_confident
                    pending.mutation_active = not quantity.attribution_confident
                retry = saved_retries.get(action_id)
                if retry is not None:
                    pending.attempt_count = retry.attempt_count
                    pending.next_attempt_at = retry.next_attempt_at
                    pending.next_attempt_monotonic = mono + max(0.0, (retry.next_attempt_at - now).total_seconds())
                    pending.last_error_type = retry.last_error_type
                    pending.last_http_status = retry.last_http_status
                    pending.last_result_state = retry.last_result_state
                    pending.error_active = retry.last_result_state == "error"
                self._pending_close_confirmations[action_id] = pending
            if pending is None or pending.mutation_active:
                old = self._active_close_mutations_by_position.get(context.position_id)
                if old is not None and old != action_id:
                    raise RuntimeError("Multiple unresolved close mutations on one broker leg")
                self._active_close_mutations_by_position[context.position_id] = action_id
                self._active_close_context_by_action[action_id] = context
                self._pending_actions.add(action_id)
        for action_id in saved_retries.keys() - self._pending_close_confirmations.keys():
            self.runtime_state_store.delete_close_retry(action_id)
        if self._unattributed_reconciled_position_ids:
            self.halted_reason = "broker_quantity_reduction_unattributed"
        elif self._unknown_close_action_ids and self.halted_reason is None:
            self.halted_reason = "close_submission_outcome_unknown"

    def _current_leg_units(self, position_id: str) -> float:
        for inventory in self.book.inventories:
            for leg in inventory.broker_legs:
                if leg.position_id == position_id:
                    return float(leg.units)
        return 0.0

    def _broker_reconciliation_context(
        self,
        *,
        remember_positions: bool = False,
    ) -> _BrokerReconciliationContext:
        expectations: list[_BrokerLegExpectation] = []
        for inventory in self.book.inventories:
            for leg in inventory.broker_legs:
                if leg.units <= 0:
                    continue
                if remember_positions:
                    self.broker.remember_position_instrument(
                        leg.position_id,
                        inventory.symbol,
                    )
                active_id = self._active_close_mutations_by_position.get(leg.position_id)
                active = self._active_close_context_by_action.get(active_id)
                pending = self._pending_close_confirmations.get(active_id)
                pending_units = active.requested_units if active else 0.0
                expectations.append(
                    _BrokerLegExpectation(
                        position_id=leg.position_id,
                        symbol=inventory.symbol,
                        book_units=float(leg.units),
                        inventory_id=inventory.inventory_id,
                        pending_requested_units=float(pending_units),
                        active_action_id=active_id,
                        close_order_id=(pending.close_order_id if pending else
                                        active.client_order_id if active else None),
                    )
                )
        return _BrokerReconciliationContext(
            expectations=tuple(sorted(expectations, key=lambda item: item.position_id))
        )

    def verify_known_broker_legs(self) -> tuple[str, ...]:
        # A fresh SQLite knows no broker legs. After manually queuing closes
        # outside market hours, positions may remain visible until execution.
        # Start market/research services, but never trade untracked positions.
        preflight = None
        get_preflight = getattr(self.broker, "get_account_preflight", None)
        if get_preflight is not None:
            try:
                preflight = get_preflight()
            except Exception:
                self.halted_reason = "broker_account_preflight_unavailable"
                raise
        if preflight is not None:
            known_ids = {
                str(leg.position_id)
                for inventory in self.book.inventories
                for leg in inventory.broker_legs
                if leg.units > 0
            }
            recovering_orders = {
                pending.context.client_order_id: preflight.open_orders[pending.context.client_order_id]
                for pending in self._pending_open_confirmations.values()
                if pending.context.client_order_id in preflight.open_orders
                and open_order_matches_request(
                    preflight.open_orders[pending.context.client_order_id], pending.context,
                )
            }
            known_ids.update(order.position_id for order in recovering_orders.values())
            unexpected = tuple(
                f"untracked_broker_position:{position_id}:units={units:.12g}"
                for position_id, units in sorted(preflight.position_units.items())
                if units is not None and units > 0 and position_id not in known_ids
            )
            pending_issues = tuple(
                f"pending_broker_open:{description}"
                for description in preflight.pending_open_orders
                if description not in recovering_orders
            )
            known_closes = {
                item.close_order_id: item.position_id
                for item in self._broker_reconciliation_context().expectations
                if item.close_order_id
            }
            unknown_closes = tuple(
                f"untracked_broker_close:{order_id}:position={position_id}"
                for order_id, position_id in sorted(preflight.pending_close_orders.items())
                if known_closes.get(order_id) != position_id
            )
            issues = unexpected + pending_issues + unknown_closes
            if issues:
                self._last_broker_reconciliation_issues = issues
                # Only a genuinely empty ledger may opt into observation-only
                # startup. Never conceal divergences in an existing ledger.
                if not self.event_store.events() and not known_ids:
                    record_external_broker_activity(self.event_store.path, issues=issues)
                    self._account_observation_only = True
                    self.halted_reason = "external_broker_activity_observation_only"
                    return ()
                self.halted_reason = (
                    "pending_broker_open_orders" if pending_issues
                    else "untracked_broker_close_orders" if unknown_closes
                    else "untracked_broker_positions"
                )
                return issues
        # A previously observed close cannot silently re-arm on a later restart
        # merely because current positions disappeared from the portfolio.
        context = self._broker_reconciliation_context(remember_positions=True)
        if not context.expectations:
            self._last_broker_reconciliation_monotonic = time.monotonic()
            self._last_broker_reconciliation_status = "ok"
            return ()

        self._broker_reconciliation_attempts += 1
        try:
            units_by_position = self._read_broker_reconciliation(context)
        except Exception:
            self._broker_reconciliation_errors += 1
            self._last_broker_reconciliation_status = "unavailable"
            raise
        finally:
            self._last_broker_reconciliation_monotonic = time.monotonic()

        issues, reductions_observed = self._compare_broker_units(context, units_by_position)
        if issues:
            self._broker_reconciliation_mismatches += 1
            self._last_broker_reconciliation_status = "mismatch"
            self._last_broker_reconciliation_issues = issues
            self.halted_reason = "broker_leg_reconciliation_failed"
        elif reductions_observed:
            self._last_broker_reconciliation_status = "pending_economic_fill"
            self._last_broker_reconciliation_issues = ()
            if self._unattributed_reconciled_position_ids:
                self.halted_reason = "broker_quantity_reduction_unattributed"

        else:
            self._last_broker_reconciliation_status = "ok"
            self._last_broker_reconciliation_issues = ()
        self._refresh_stale_confirmation_halt(_utc_now())
        return issues

    def _handle_broker_reconciliation(
        self,
        completion: BrokerTaskCompletion,
    ) -> None:
        self._broker_reconciliation_in_flight = False
        context = completion.context
        if not isinstance(context, _BrokerReconciliationContext):
            self._record_reconciliation_unavailable("invalid_context")
            return

        current_context = self._broker_reconciliation_context()
        if current_context != context:
            self._broker_reconciliation_stale_results += 1
            self._last_broker_reconciliation_status = "stale"
            self._last_broker_reconciliation_issues = ()
            self._last_broker_reconciliation_monotonic = (
                time.monotonic() - BROKER_RECONCILIATION_INTERVAL_SECONDS
            )
            self._refresh_stale_confirmation_halt(_utc_now())
            return

        previous_status = self._last_broker_reconciliation_status
        if completion.error is not None:
            self._record_reconciliation_unavailable(
                "unavailable",
                (f"{type(completion.error).__name__}:{completion.error}",),
            )
            return

        units_by_position = completion.value
        if not isinstance(units_by_position, (dict, BrokerPositionReconciliation)):
            self._record_reconciliation_unavailable(
                "invalid_response", ("broker_units_response_not_mapping",),
            )
            return

        issues, reductions_observed = self._compare_broker_units(context, units_by_position)
        if issues:
            self._broker_reconciliation_mismatches += 1
            self._last_broker_reconciliation_status = "mismatch"
            self._last_broker_reconciliation_issues = issues
            if (
                self.halted_reason is None
                or self.halted_reason
                in _RECONCILIATION_FAILURE_OVERRIDABLE_HALT_REASONS
            ):
                self.halted_reason = "broker_leg_reconciliation_failed"
            return

        self._last_broker_reconciliation_issues = ()
        if reductions_observed:
            self._last_broker_reconciliation_status = "pending_economic_fill"
            if self._unattributed_reconciled_position_ids:
                self.halted_reason = "broker_quantity_reduction_unattributed"
            elif self.halted_reason in _RECONCILIATION_RECOVERABLE_HALT_REASONS:
                self.halted_reason = None
            self._refresh_stale_confirmation_halt(_utc_now())
            return

        self._last_broker_reconciliation_status = "ok"
        if previous_status in {"mismatch", "unavailable", "invalid_response"}:
            self._broker_reconciliation_recovered += 1
        if self.halted_reason in _RECONCILIATION_RECOVERABLE_HALT_REASONS:
            self.halted_reason = None
        self._refresh_stale_confirmation_halt(_utc_now())

    def _record_reconciliation_unavailable(
        self, status: str, issues: tuple[str, ...] | None = None,
    ) -> None:
        self._broker_reconciliation_errors += 1
        self._last_broker_reconciliation_status = status
        if issues is not None:
            self._last_broker_reconciliation_issues = issues
        if (
            self.halted_reason is None
            or self.halted_reason in _RECONCILIATION_FAILURE_OVERRIDABLE_HALT_REASONS
        ):
            self.halted_reason = "broker_reconciliation_unavailable"

    def _read_broker_reconciliation(self, context: _BrokerReconciliationContext):
        position_ids = tuple(item.position_id for item in context.expectations)
        reader = getattr(self.broker, "get_position_reconciliation", None)
        if reader is None:
            return self.broker.get_open_position_units(position_ids)
        return reader(position_ids, close_order_ids={
            item.close_order_id: item.position_id
            for item in context.expectations if item.close_order_id
        })

    def _compare_broker_units(
        self, context: _BrokerReconciliationContext,
        observation: dict[str, float | None] | BrokerPositionReconciliation,
    ) -> tuple[tuple[str, ...], bool]:
        if isinstance(observation, BrokerPositionReconciliation):
            units_by_position = observation.position_units
            close_fills = observation.close_filled_units
        else:
            units_by_position, close_fills = observation, {}
        issues: list[str] = []
        reductions_observed = False
        for expectation in context.expectations:
            value = units_by_position.get(expectation.position_id)
            if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value) or value < 0:
                self._broker_units_unavailable += 1
                issues.append(f"{expectation.position_id}:broker_units_unavailable_or_invalid")
                continue
            broker_units = float(value)
            if expectation.close_order_id in close_fills:
                # Cumulative evidence explains actual units, even before the
                # first fill. Keep the book and mutation until terminal lookup.
                if not self._close_quantity_explained(
                    expectation, broker_units, close_fills[expectation.close_order_id],
                ):
                    issues.append(f"{expectation.position_id}:close_fill_quantity_mismatch")
                continue
            if _units_close(broker_units, expectation.book_units):
                continue
            if broker_units < expectation.book_units:
                reductions_observed = True
                self._reconcile_broker_quantity_reduction(
                    expectation=expectation, broker_units=broker_units,
                    allow_action_attribution=True,
                )
                continue
            issues.append(f"{expectation.position_id}:book={expectation.book_units:.12g}:broker={broker_units:.12g}")
        return tuple(sorted(issues)), reductions_observed

    def _close_quantity_explained(
        self, expectation: _BrokerLegExpectation, broker_units: float, filled: float,
    ) -> bool:
        active = self._active_close_context_by_action.get(expectation.active_action_id)
        return (
            isinstance(filled, (int, float)) and not isinstance(filled, bool)
            and math.isfinite(filled) and filled >= 0
            and active is not None and active.pre_close_units is not None
            and _units_close(expectation.book_units, active.pre_close_units)
            and (filled <= active.requested_units or _units_close(filled, active.requested_units))
            and _units_close(expectation.book_units - broker_units, filled)
        )

    def _reconcile_broker_quantity_reduction(
        self,
        *,
        expectation: _BrokerLegExpectation,
        broker_units: float,
        allow_action_attribution: bool,
    ) -> None:
        inventory = next(
            item
            for item in self.book.inventories
            if item.inventory_id == expectation.inventory_id
        )
        leg = next(
            item
            for item in inventory.broker_legs
            if item.position_id == expectation.position_id
        )
        previous_units = float(leg.units)
        actual_broker_units = max(0.0, float(broker_units))
        reconciled_book_units = previous_units - actual_broker_units
        if reconciled_book_units <= BROKER_UNIT_ABS_TOLERANCE:
            return

        active_id = self._active_close_mutations_by_position.get(expectation.position_id)
        matching_action_ids = [active_id] if active_id else []
        pending = self._pending_close_confirmations.get(active_id)
        attribution_confident = False
        if allow_action_attribution and pending is not None and pending.mutation_active:
            attribution_confident = reconciled_reduction_attributable(
                pending.context,
                previous_units=previous_units,
                reconciled_book_units=reconciled_book_units,
                units_close=_units_close,
                migration_units_close=_migration_units_close,
            )

        previous_account_notional = (
            float(leg.account_notional)
            if leg.account_notional is not None
            else previous_units * float(leg.entry_price)
        )
        remaining_account_notional = (
            0.0
            if previous_units <= 0
            else previous_account_notional * actual_broker_units / previous_units
        )
        observed_at = _utc_now()
        inserted = self._append(
            event_type="BROKER_QUANTITY_RECONCILED",
            inventory_id=expectation.inventory_id,
            event_id=(
                f"{expectation.position_id}:broker-quantity-reconciled:"
                f"{actual_broker_units:.12g}"
            ),
            payload={
                "position_id": expectation.position_id,
                "symbol": expectation.symbol,
                "previous_book_units": previous_units,
                "broker_units": actual_broker_units,
                "reconciled_book_units": reconciled_book_units,
                "entry_price_basis": float(leg.entry_price),
                "entry_economics_resolved": leg.economics_resolved,
                "previous_account_notional": previous_account_notional,
                "remaining_account_notional": remaining_account_notional,
                "pending_requested_units": expectation.pending_requested_units,
                "economic_fill_pending": True,
                "action_ids": matching_action_ids,
                "attribution_confident": attribution_confident,
                "source": "broker_portfolio",
            },
            occurred_at=observed_at,
        )
        if inserted or not _units_close(
            self._current_leg_units(expectation.position_id),
            actual_broker_units,
        ):
            self.book.reconcile_broker_leg_units(
                position_id=expectation.position_id,
                broker_units=actual_broker_units,
                observed_at=observed_at,
            )

        if inserted:
            self._broker_unit_reductions_observed += 1

        if allow_action_attribution and len(matching_action_ids) == 1:
            action_id = matching_action_ids[0]
            self._pending_economic_fill_action_ids.add(action_id)
            self._reconciled_close_quantities.setdefault(action_id, _ReconciledCloseQuantity(
                action_id=action_id,
                inventory_id=expectation.inventory_id,
                position_id=expectation.position_id,
                reconciled_book_units=reconciled_book_units,
                broker_units=actual_broker_units,
                entry_price_basis=float(leg.entry_price),
                attribution_confident=attribution_confident,
                entry_economics_resolved=leg.economics_resolved,
            ))
            if pending is not None:
                pending.quantity_resolved = True
                pending.attribution_confident = attribution_confident
                if attribution_confident:
                    pending.mutation_active = False
                    self._release_close_mutation(pending.context)
                    self._defer_confirmation(pending, result_state="economics_pending")
            if not attribution_confident:
                self._unattributed_reconciled_position_ids.add(expectation.position_id)
        else:
            self._unattributed_reconciled_position_ids.add(expectation.position_id)

        if self._unattributed_reconciled_position_ids:
            self.halted_reason = "broker_quantity_reduction_unattributed"
        elif self.halted_reason in {"broker_quantity_reduction_pending_economic_fill", "stale_close_confirmation"}:
            self.halted_reason = None

    def _refresh_stale_confirmation_halt(self, now: datetime) -> None:
        actual_now = _as_utc(now)
        stale: list[tuple[str, _PendingCloseConfirmation, float]] = []
        for action_id, pending in self._pending_close_confirmations.items():
            age = max(
                0.0,
                (actual_now - _as_utc(pending.accepted_at)).total_seconds(),
            )
            if pending.mutation_active and age >= CONFIRMATION_STALE_HALT_SECONDS:
                stale.append((action_id, pending, age))

        if stale:
            if self._unattributed_reconciled_position_ids:
                self.halted_reason = "broker_quantity_reduction_unattributed"
            elif (
                self.halted_reason is None
                or self.halted_reason in _STALE_CONFIRMATION_OVERRIDABLE_HALT_REASONS
            ):
                self.halted_reason = "stale_close_confirmation"
            for action_id, pending, age in stale:
                if action_id in self._stale_confirmation_actions_logged:
                    continue
                self._stale_confirmation_actions_logged.add(action_id)
                self._append(
                    event_type="CLOSE_CONFIRMATION_STALE",
                    inventory_id=pending.context.inventory_id,
                    event_id=f"{action_id}:close-confirmation-stale",
                    payload={
                        "action_id": action_id,
                        "position_id": pending.context.position_id,
                        "close_order_id": pending.close_order_id,
                        "accepted_at": pending.accepted_at,
                        "age_seconds": age,
                        "stale_halt_seconds": CONFIRMATION_STALE_HALT_SECONDS,
                    },
                )
            return

        if self.halted_reason == "stale_close_confirmation":
            if self._unattributed_reconciled_position_ids:
                self.halted_reason = "broker_quantity_reduction_unattributed"

            else:
                self.halted_reason = None
        elif self.halted_reason is None:
            if self._unattributed_reconciled_position_ids:
                self.halted_reason = "broker_quantity_reduction_unattributed"

        # Clearing a recovered reconciliation/close halt must not unlock an
        # independent BUY whose broker outcome is still being confirmed.
        self._refresh_open_recovery_halt()

    def confirmation_metrics(self) -> dict[str, object]:
        now = _utc_now()
        oldest_seconds = 0.0
        stale_count = 0
        if self._pending_close_confirmations:
            oldest = min(
                pending.accepted_at
                for pending in self._pending_close_confirmations.values()
            )
            oldest_seconds = max(0.0, (now - _as_utc(oldest)).total_seconds())
            stale_count = sum(
                1
                for pending in self._pending_close_confirmations.values()
                if (now - _as_utc(pending.accepted_at)).total_seconds()
                >= CONFIRMATION_STALE_HALT_SECONDS
            )
        broker_rate_limit = {}
        getter = getattr(self.broker, "get_rate_limit_metrics", None)
        if callable(getter):
            try:
                broker_rate_limit = dict(getter())
            except Exception:
                broker_rate_limit = {"status": "unavailable"}
        return {
            **self._open_economics.metrics(),
            "pending_open_symbols": dict(sorted(self._open_by_symbol.items())),
            "open_confirmation_attempts": self._open_confirmation_attempts,
            "open_confirmation_in_flight": len(self._open_confirmation_tasks),
            "open_confirmations": [
                {"action_id": action, "order_id": pending.context.client_order_id,
                 "symbol": pending.context.intent.symbol,
                 "requested_notional": pending.context.intent.notional,
                 "submitted_at": pending.submitted_at, "attempt_count": pending.attempt_count,
                 "next_attempt_at": pending.next_attempt_at,
                 "last_result_state": pending.last_result_state,
                 "last_error_type": pending.last_error_type,
                 "last_http_status": pending.last_http_status}
                for action, pending in sorted(self._pending_open_confirmations.items())
            ],
            "unresolved_open_action_ids": sorted(self._unresolved_open_actions),
            "account_notional_anomaly_action_ids": sorted(self._notional_anomaly_action_ids),
            "account_observation_only": self._account_observation_only,
            "pending": len(self._pending_close_confirmations),
            "in_flight": len(self._confirmation_tasks),
            "attempts": self._confirmation_attempts,
            "mutation_confirmation_attempts": self._mutation_confirmation_attempts,
            "economics_only_confirmation_attempts": self._economics_confirmation_attempts,
            "active_close_mutation_count": len(self._active_close_mutations_by_position),
            "explicit_close_rejection_quarantine": self._close_rejection_guard.metrics(),
            "new_risk_blocked_by_close_rejection": bool(self._close_rejection_guard.blocked),
            "active_close_mutations": [
                {"action_id": c.action_id, "position_id": c.position_id,
                 "requested_units": c.requested_units, "pre_close_units": c.pre_close_units,
                 "confirmation_order_known": c.action_id in self._pending_close_confirmations}
                for c in self._active_close_context_by_action.values()
            ],
            "pending_economic_confirmation_count": sum(not p.mutation_active for p in self._pending_close_confirmations.values()),
            "unattributed_reconciliation_count": len(self._unattributed_reconciled_position_ids),
            "stale_mutation_count": sum(p.mutation_active and (now - _as_utc(p.accepted_at)).total_seconds() >= CONFIRMATION_STALE_HALT_SECONDS for p in self._pending_close_confirmations.values()),
            "stale_economics_only_count": sum(not p.mutation_active and (now - _as_utc(p.accepted_at)).total_seconds() >= CONFIRMATION_STALE_HALT_SECONDS for p in self._pending_close_confirmations.values()),
            "errors": self._confirmation_errors,
            "terminal_rejections": self._confirmation_rejections,
            "http_429": self._confirmation_429,
            "timeouts": self._confirmation_timeouts,
            "http_5xx": self._confirmation_5xx,
            "recovered": self._confirmation_recovered,
            "oldest_pending_seconds": oldest_seconds,
            "stale_halt_seconds": CONFIRMATION_STALE_HALT_SECONDS,
            "stale_pending_count": stale_count,
            "pending_economic_fill_count": len(self._pending_economic_fill_action_ids),
            "pending_economic_fill_action_ids": sorted(
                self._pending_economic_fill_action_ids
            ),
            "unattributed_reconciled_position_ids": sorted(
                self._unattributed_reconciled_position_ids
            ),
            "broker_quantity_reductions_observed": self._broker_unit_reductions_observed,
            "broker_units_unavailable": self._broker_units_unavailable,
            "broker_get_rate_limit": broker_rate_limit,
            "broker_reconciliation": {
                "interval_seconds": BROKER_RECONCILIATION_INTERVAL_SECONDS,
                "in_flight": self._broker_reconciliation_in_flight,
                "attempts": self._broker_reconciliation_attempts,
                "errors": self._broker_reconciliation_errors,
                "mismatches": self._broker_reconciliation_mismatches,
                "stale_results": self._broker_reconciliation_stale_results,
                "recovered": self._broker_reconciliation_recovered,
                "last_status": self._last_broker_reconciliation_status,
                "last_issues": list(self._last_broker_reconciliation_issues),
            },
        }

    def pending_close_confirmation_snapshot(self) -> list[dict[str, object]]:
        return [
            {
                "action_id": action_id,
                "intent_id": pending.context.intent.intent_id,
                "inventory_id": pending.context.inventory_id,
                "symbol": pending.context.intent.symbol,
                "position_id": pending.context.position_id,
                "requested_units": pending.context.requested_units,
                "full_close": pending.context.full_close,
                "trigger_price": pending.context.trigger_price,
                "close_order_id": pending.close_order_id,
                "accepted_at": pending.accepted_at,
                "attempt_count": pending.attempt_count,
                "next_attempt_at": pending.next_attempt_at,
                "mutation_active": pending.mutation_active,
                "quantity_resolved": pending.quantity_resolved,
                "attribution_confident": pending.attribution_confident,
                "economics_pending": pending.economics_pending,
                "pre_close_units": pending.context.pre_close_units,
                "last_result_state": pending.last_result_state,
                "last_error_type": pending.last_error_type,
                "last_http_status": pending.last_http_status,
                "broker_quantity_reduction_observed": (
                    action_id in self._pending_economic_fill_action_ids
                ),
                "reconciled_book_units": (
                    None
                    if action_id not in self._reconciled_close_quantities
                    else self._reconciled_close_quantities[action_id].reconciled_book_units
                ),
            }
            for action_id, pending in sorted(self._pending_close_confirmations.items())
        ]

    def _handle_open_completion(self, completion: BrokerTaskCompletion) -> list[str]:
        context = completion.context
        if not isinstance(context, _OpenContext):
            return self._apply_open_completion(completion)
        action = context.action_id
        if action in self._resolved_open_action_ids:
            return []
        symbol = context.intent.symbol.strip().upper()
        error = completion.error
        if error is None and isinstance(completion.value, _LocalOpenBlocked):
            # The worker proved no broker call was made. Persist terminal
            # non-dispatch before releasing the reservation or resting intent.
            # Do not classify it as a rejection received from the broker.
            stored = self._append(
                event_type="ORDER_SUBMISSION_FAILED",
                inventory_id=context.inventory_id,
                event_id=f"{action}:local-open-blocked",
                payload={
                    "action_id": action, "symbol": symbol,
                    "client_order_id": context.client_order_id,
                    "reason": completion.value.reason,
                    "source": "local_pre_broker_dispatch_guard",
                    "broker_call_attempted": False,
                },
            )
            if not stored:
                self.halted_reason = "local_open_block_not_persisted"
                raise RuntimeError("Durable local BUY block could not be persisted")
            self._pending_actions.discard(action)
            self._finalize_open_action(context)
            return [context.intent.intent_id]
        # Only a structured broker terminal status creates OpenPositionRejectedError.
        # Error text, even a literal "eToro order rejected:", is never proof.
        if error is not None and not isinstance(error, OpenPositionRejectedError):
            self._pending_actions.discard(action)
            self._append(
                event_type="ORDER_SUBMISSION_UNKNOWN",
                inventory_id=context.inventory_id,
                event_id=f"{action}:open-error-uncertain",
                payload={
                    "action_id": action,
                    "intent_id": context.intent.intent_id,
                    "symbol": symbol,
                    "client_order_id": context.client_order_id,
                    "reason": "open_broker_outcome_not_proven_rejected",
                    "error_type": type(error).__name__,
                    "error": str(error),
                },
            )
            self._track_open_confirmation(context)
            return []

        result = completion.value
        if (error is None and context.client_order_id is not None
                and not terminal_open_evidence_valid(result, context)):
            self._pending_actions.discard(action)
            self._append(
                event_type="ORDER_SUBMISSION_UNKNOWN", inventory_id=context.inventory_id,
                event_id=f"{action}:open-evidence-invalid",
                payload={"action_id": action, "client_order_id": context.client_order_id,
                         "symbol": symbol, "reason": "open_execution_evidence_invalid"},
            )
            self._track_open_confirmation(context)
            return []
        if error is None and isinstance(result, OpenPositionResult):
            requested = float(context.intent.notional)
            reported_raw = result.executed_notional
            # Paper fills have no authoritative execution price/quantity and
            # legitimately derive both locally. A broker-confirmed price/units
            # without account notional is NOT a certified cost basis.
            needs_broker_notional = result.executed_entry_price is not None
            if math.isfinite(requested) and requested > 0 and (
                reported_raw is not None or needs_broker_notional
            ):
                try:
                    reported = (math.nan if reported_raw is None
                                else float(reported_raw))
                except (TypeError, ValueError):
                    reported = math.nan
                inconsistent = (
                    reported_raw is None
                    or isinstance(reported_raw, bool)
                    or not math.isfinite(reported)
                    or reported <= 0
                    or (reported < 0.8 * requested and not terminal_partial_open_valid(result, context))
                    or reported > 1.2 * requested
                    or (result.order is not None
                        and result.order.status in {"canceled", "expired", "rejected"}
                        and not terminal_partial_open_valid(result, context))
                )
                if inconsistent:
                    # Requested account currency is provisional, not certified;
                    # never turn a missing broker amount into an undetected fill.
                    use_requested = not math.isfinite(reported) or reported < requested
                    booked = requested if use_requested else reported
                    self._append(
                        event_type="OPEN_ACCOUNT_NOTIONAL_MISMATCH",
                        inventory_id=context.inventory_id,
                        event_id=f"{action}:account-notional-mismatch",
                        payload={
                            "action_id": action,
                            "intent_id": context.intent.intent_id,
                            "symbol": symbol,
                            "position_id": result.position_id,
                            "requested_account_notional": requested,
                            "reported_account_notional": (
                                reported if math.isfinite(reported) else None
                            ),
                            "reported_raw": repr(reported_raw),
                            "booked_account_notional": booked,
                            "reason": (
                                "broker_account_notional_missing"
                                if reported_raw is None
                                else "broker_account_notional_inconsistent_with_request"
                            ),
                        },
                    )
                    self._notional_anomaly_action_ids.add(action)
                    if self.halted_reason is None or self.halted_reason in OPEN_ECONOMICS_HALT_REASONS:
                        self.halted_reason = "open_account_notional_mismatch"
                    if use_requested:
                        completion = replace(
                            completion, value=replace(result, executed_notional=None)
                        )
        try:
            applied = self._apply_open_completion(completion)
        except Exception:
            # The confirmed fill may already be durable in the append-only
            # ledger. Never submit another BUY; replay and reconcile on restart.
            self.halted_reason = "open_ledger_projection_failed"
            raise
        if applied:
            self._finalize_open_action(context)
        elif isinstance(error, OpenPositionRejectedError):
            self._finalize_open_action(context)
        else:
            if self.halted_reason is None:
                self.halted_reason = "invalid_open_completion"
            self._append(
                event_type="ORDER_SUBMISSION_UNKNOWN",
                inventory_id=context.inventory_id,
                event_id=f"{action}:open-incomplete-unknown",
                payload={
                    "action_id": action,
                    "intent_id": context.intent.intent_id,
                    "symbol": symbol,
                    "position_id": getattr(completion.value, "position_id", None),
                    "reason": "open_completion_not_projected",
                },
            )
            self._track_open_confirmation(context)
        return applied

    def _apply_open_completion(self, completion: BrokerTaskCompletion) -> list[str]:
        context = completion.context
        if not isinstance(context, _OpenContext):
            return []
        self._pending_actions.discard(context.action_id)
        if completion.error is not None:
            # Uncertain errors are intercepted before projection; only a
            # structured terminal rejection reaches this branch.
            self._append(
                event_type="ORDER_SUBMISSION_FAILED",
                inventory_id=context.inventory_id,
                event_id=f"{context.action_id}:open-error",
                payload={
                    "action_id": context.action_id,
                    "symbol": context.intent.symbol,
                    "error": str(completion.error),
                    "error_type": type(completion.error).__name__,
                },
            )
            return []
        result = completion.value
        if not isinstance(result, OpenPositionResult):
            self.halted_reason = "invalid_open_completion"
            return []

        causal_quote = context.causal_quote or {"ask": context.trigger_price}
        quarantine_price = (
            getattr(self.broker, "open_price_sanity_required", False)
            and not price_sanity(result.executed_entry_price, causal_quote)
        )
        # A placeholder preserves confirmed units/exposure in the projection.
        # Its explicit unresolved flag forbids cost-basis/trailing/P&L authority.
        price = (context.trigger_price if quarantine_price
                 else float(result.executed_entry_price or context.trigger_price))
        if not math.isfinite(price) or price <= 0:
            self.halted_reason = "invalid_open_execution_price"
            return []

        if result.executed_units is not None:
            units = float(result.executed_units)
            units_source = "broker_confirmed"
        elif result.executed_entry_price is None:
            units = context.intent.notional / price
            units_source = "paper_derived"
        else:
            self.halted_reason = "open_execution_units_missing"
            self._append(
                event_type="ORDER_SUBMISSION_UNKNOWN",
                inventory_id=context.inventory_id,
                event_id=f"{context.action_id}:open-units-unknown",
                payload={
                    "action_id": context.action_id,
                    "intent_id": context.intent.intent_id,
                    "symbol": context.intent.symbol,
                    "position_id": result.position_id,
                    "executed_entry_price": result.executed_entry_price,
                    "reason": "confirmed_position_units_missing",
                },
            )
            return []

        if not math.isfinite(units) or units <= 0:
            self.halted_reason = "invalid_open_execution_units"
            self._append(
                event_type="ORDER_SUBMISSION_UNKNOWN",
                inventory_id=context.inventory_id,
                event_id=f"{context.action_id}:open-units-invalid",
                payload={
                    "action_id": context.action_id,
                    "intent_id": context.intent.intent_id,
                    "symbol": context.intent.symbol,
                    "position_id": result.position_id,
                    "executed_units": result.executed_units,
                    "reason": "invalid_confirmed_position_units",
                },
            )
            return []

        if result.executed_notional is not None:
            account_notional = float(result.executed_notional)
            notional_source = "broker_confirmed_account_currency"
        else:
            account_notional = float(context.intent.notional)
            notional_source = "requested_account_currency"
        if not math.isfinite(account_notional) or account_notional <= 0:
            self.halted_reason = "invalid_open_account_notional"
            return []

        inventory_id = context.inventory_id
        previous = next((item for item in self.book.inventories
                         if item.inventory_id == inventory_id), None)
        if previous is not None and previous.total_units <= 0:
            # A reduce-only exit may finish while this BUY is still uncertain.
            # Preserve that closed lifecycle and start a new one for the late fill.
            inventory_id = f"{context.intent.symbol}:{context.action_id}"
            if inventory_id == context.inventory_id:
                self.halted_reason = "open_fill_for_closed_action"
                return []

        payload = {
            "action_id": context.action_id,
            "intent_id": context.intent.intent_id,
            "client_order_id": context.client_order_id,
            "open_order": asdict(result.order) if result.order is not None else None,
            "submitted_inventory_id": context.inventory_id,
            "symbol": context.intent.symbol,
            "position_id": result.position_id,
            "units": units,
            "units_source": units_source,
            "price": price,
            "requested_notional": context.intent.notional,
            "notional": account_notional,
            "notional_source": notional_source,
            "asset_notional_at_entry": units * price,
            "fee": 0.0,
            "estimated_cost": (
                None
                if context.intent.cost_estimate is None
                else context.intent.cost_estimate.total
            ),
            "purpose": context.intent.purpose.value,
            "broker_raw_price": result.executed_entry_price,
            "broker_response": result.broker_response,
            "broker_cost_evidence": broker_order_cost_evidence(result.broker_response),
            "causal_quote": causal_quote,
            "entry_price_deviation_bp": (
                (float(result.executed_entry_price) / context.trigger_price - 1) * 10_000
                if positive_number(result.executed_entry_price) else None
            ),
            "price_sanity_max_deviation_bp": OPEN_PRICE_MAX_DEVIATION_BP,
            "price_source": "causal_quote_provisional" if quarantine_price else (
                "paper_derived" if result.executed_entry_price is None else "broker_confirmed"
            ),
            "economics_status": "ECONOMICS_UNRESOLVED" if quarantine_price else "RESOLVED",
        }
        inserted = self._append(
            event_type="ENTRY_FILLED",
            inventory_id=inventory_id,
            event_id=f"{context.action_id}:entry-fill:{result.position_id}",
            payload=payload,
        )
        if not inserted:
            # A durable fill whose in-memory projection is uncertain needs replay,
            # never a second application or another broker submission.
            self.halted_reason = "open_ledger_projection_failed"
            return []
        self.book.apply_entry_fill(
            inventory_id=inventory_id,
            symbol=context.intent.symbol,
            position_id=result.position_id,
            units=units,
            price=price,
            account_notional=account_notional,
            fee=0.0,
            filled_at=_utc_now(),
            economics_resolved=not quarantine_price,
        )
        self._open_economics.fills[context.action_id] = (inventory_id, payload)
        if quarantine_price:
            self._open_economics.price_anomalies.add(context.action_id)
            if self.halted_reason is None:
                self.halted_reason = "open_fill_economics_unresolved"
        return [context.intent.intent_id]

    def _handle_close_submission(self, completion: BrokerTaskCompletion) -> list[str]:
        context = completion.context
        assert isinstance(context, _CloseContext)
        if context.action_id in self._resolved_close_action_ids:
            return []
        payload = {
            "action_id": context.action_id,
            "intent_id": context.intent.intent_id,
            "position_id": context.position_id,
            "symbol": context.intent.symbol,
            "purpose": context.intent.purpose.value,
            "trigger_price": context.trigger_price,
            "requested_units": context.requested_units,
            "pre_close_units": context.pre_close_units,
            "full_close": context.full_close,
            "client_order_id": context.client_order_id,
        }
        if completion.error is not None:
            unknown = isinstance(completion.error, ClosePositionSubmissionUnknownError)
            close_order_id = (
                completion.error.close_order_id or context.client_order_id
                if unknown else None
            )
            failed_at = _utc_now()
            event_type = ("CLOSE_SUBMISSION_UNKNOWN" if unknown else "CLOSE_SUBMISSION_FAILED")
            event_id = f"{context.action_id}:close-error"
            status = _http_status(completion.error)
            terminal_http = (
                status is not None and 400 <= status < 500
                and status not in {408, 409, 425, 429}
            )
            explicit_rejection = (
                self._close_rejection_guard_enabled
                and isinstance(completion.error, ClosePositionRejectedError)
                and (terminal_http or completion.error.broker_response is not None)
            )
            failure_payload = {
                **payload,
                "close_order_id": close_order_id,
                "error": str(completion.error),
                "error_type": type(completion.error).__name__,
                "http_status": status,
                "broker_explicit_rejection": explicit_rejection,
            }
            recorded = self._append(
                event_type=event_type, inventory_id=context.inventory_id,
                event_id=event_id, payload=failure_payload, occurred_at=failed_at,
            )
            if explicit_rejection:
                # Explicit eToro broker refusal -> block this *leg*, across every
                # subsequent new intent and across process restarts. A price,
                # quantity or strategy intent change is NOT proof of recovery.
                self._close_rejection_guard.observe(InventoryEvent(
                    event_id=event_id, inventory_id=context.inventory_id,
                    event_type=event_type, occurred_at=failed_at,
                    payload=failure_payload, strategy_version=self.strategy_version,
                    model_version=self.model_version,
                ))
                if not recorded:
                    # In-memory block is active, but the durable gate cannot
                    # be trusted across restarts. Fail closed for all entries.
                    self.halted_reason = "close_rejection_ledger_persistence_failed"
                    raise RuntimeError("Permanent broker close rejection could not be persisted")
            if unknown:
                self._unknown_close_action_ids.add(context.action_id)
                if self.halted_reason is None:
                    self.halted_reason = "close_submission_outcome_unknown"
                if close_order_id:
                    self._track_close_confirmation(
                        context, str(close_order_id), completion.error.submitted_at,
                        result_state="submission_unknown",
                    )
            else:
                self._retire_close_action(context)
            return []

        submission = completion.value
        broker_payload = getattr(submission, "broker_response", {}) or {}
        if broker_payload.get("mode") == "paper":
            self._confirm_close(
                context=context,
                exit_price=context.trigger_price,
                filled_at=_utc_now(),
                close_order_id=str(getattr(submission, "close_order_id", "paper")),
                executed_units=context.requested_units,
            )
            return [context.intent.intent_id]

        close_order_id = getattr(submission, "close_order_id", None)
        if not close_order_id:
            self.halted_reason = "close_accepted_without_order_id"
            self._unknown_close_action_ids.add(context.action_id)
            self._append(
                event_type="CLOSE_SUBMISSION_UNKNOWN",
                inventory_id=context.inventory_id,
                event_id=f"{context.action_id}:close-unknown",
                payload=payload,
            )
            if context.client_order_id:
                self._track_close_confirmation(context, context.client_order_id, _utc_now(),
                                               result_state="submission_unknown")
            return []

        accepted_at = getattr(submission, "accepted_at", None) or _utc_now()
        self._append(
            event_type="CLOSE_SUBMISSION_ACCEPTED",
            inventory_id=context.inventory_id,
            event_id=f"{context.action_id}:close-accepted",
            payload={
                **payload,
                "close_order_id": str(close_order_id),
            },
        )
        self._track_close_confirmation(context, str(close_order_id), accepted_at)
        return []

    def _track_close_confirmation(
        self, context: _CloseContext, close_order_id: str, accepted_at: datetime,
        *, result_state: str = "submitted",
    ) -> None:
        pending = _PendingCloseConfirmation(context, close_order_id, accepted_at)
        self._pending_close_confirmations[context.action_id] = pending
        self._defer_confirmation(pending, delay=CONFIRMATION_INITIAL_DELAY_SECONDS,
                                 result_state=result_state)

    def _handle_close_lookup(self, completion: BrokerTaskCompletion) -> list[str]:
        pending = completion.context
        if not isinstance(pending, _PendingCloseConfirmation):
            return []
        action_id = pending.context.action_id
        self._confirmation_tasks.discard(action_id)
        if action_id in self._resolved_close_action_ids:
            return []
        if completion.error is not None:
            if isinstance(completion.error, ClosePositionRejectedError):
                self._confirmation_rejections += 1
                broker_response = completion.error.broker_response or {}
                self._append(
                    event_type="CLOSE_EXECUTION_REJECTED",
                    inventory_id=pending.context.inventory_id,
                    event_id=f"{action_id}:close-execution-rejected:{pending.close_order_id}",
                    payload={
                        "action_id": action_id,
                        "intent_id": pending.context.intent.intent_id,
                        "position_id": pending.context.position_id,
                        "close_order_id": pending.close_order_id,
                        "requested_units": pending.context.requested_units,
                        "pre_close_units": pending.context.pre_close_units,
                        "full_close": pending.context.full_close,
                        "error": str(completion.error),
                        "error_type": type(completion.error).__name__,
                        "broker_status_id": broker_response.get("statusID"),
                        "broker_error_code": broker_response.get("errorCode"),
                        "broker_error_message": broker_response.get("errorMessage"),
                    },
                )
                self._finalize_rejected_close_action(pending.context)
                return [pending.context.intent.intent_id]

            self._confirmation_errors += 1
            status = _http_status(completion.error)
            pending.last_error_type = type(completion.error).__name__
            pending.last_http_status = status
            if status == 429:
                self._confirmation_429 += 1
            if isinstance(completion.error, requests.Timeout):
                self._confirmation_timeouts += 1
            if status is not None and 500 <= status < 600:
                self._confirmation_5xx += 1
            self._defer_confirmation(pending, status=status, error=completion.error,
                                     result_state="error")
            if not pending.error_active:
                pending.error_active = True
                self._append(
                    event_type="CLOSE_CONFIRMATION_ERROR",
                    inventory_id=pending.context.inventory_id,
                    event_id=f"{action_id}:close-confirmation-error",
                    payload={
                        "action_id": action_id,
                        "position_id": pending.context.position_id,
                        "close_order_id": pending.close_order_id,
                        "error": str(completion.error),
                        "error_type": pending.last_error_type,
                        "http_status": status,
                        "attempt_count": pending.attempt_count,
                    },
                )
            self._refresh_stale_confirmation_halt(_utc_now())
            return []
        execution = completion.value
        if execution is None:
            pending.last_error_type = None
            pending.last_http_status = None
            self._defer_confirmation(pending, result_state="execution_unavailable")
            self._refresh_stale_confirmation_halt(_utc_now())
            return []
        if not isinstance(execution, BrokerCloseExecution):
            self._defer_confirmation(pending, result_state="invalid_close_execution")
            return []
        if execution.units is None:
            self._defer_confirmation(pending, result_state="close_execution_units_missing")
            self._append(
                event_type="CLOSE_EXECUTION_INVALID",
                inventory_id=pending.context.inventory_id,
                event_id=f"{action_id}:missing-units",
                payload={
                    "action_id": action_id,
                    "position_id": pending.context.position_id,
                    "requested_units": pending.context.requested_units,
                },
            )
            return []
        executed_units = float(execution.units)
        if str(execution.position_id) != pending.context.position_id or str(execution.close_order_id) != pending.close_order_id:
            self._defer_confirmation(pending, result_state="close_execution_identity_mismatch")
            return []
        if pending.error_active:
            self._confirmation_recovered += 1
            self._append(
                event_type="CLOSE_CONFIRMATION_RECOVERED",
                inventory_id=pending.context.inventory_id,
                event_id=f"{action_id}:close-confirmation-recovered",
                payload={
                    "action_id": action_id,
                    "position_id": pending.context.position_id,
                    "close_order_id": pending.close_order_id,
                    "attempt_count": pending.attempt_count,
                },
            )
        confirmed = self._confirm_close(
            context=pending.context,
            exit_price=float(execution.executed_exit_price),
            filled_at=execution.executed_at or _utc_now(),
            close_order_id=pending.close_order_id,
            executed_units=executed_units,
            broker_execution_position_id=execution.broker_execution_position_id,
            broker_response=execution.broker_response,
        )
        if not confirmed:
            self._defer_confirmation(pending, result_state="invalid_execution")
        return [pending.context.intent.intent_id] if confirmed else []

    def _confirm_close(
        self,
        *,
        context: _CloseContext,
        exit_price: float,
        filled_at: datetime,
        close_order_id: str,
        executed_units: float,
        broker_execution_position_id: str | None = None,
        broker_response: dict | None = None,
    ) -> bool:
        if context.action_id in self._resolved_close_action_ids:
            return False
        if not math.isfinite(exit_price) or exit_price <= 0 or not math.isfinite(executed_units) or executed_units <= 0:
            self.halted_reason = "close_execution_invalid"
            return False
        reconciled = self._reconciled_close_quantities.get(context.action_id)
        if reconciled is not None:
            attribution_confident = confirmed_economics_attributable(
                context,
                reconciled,
                executed_units=executed_units,
                units_close=_units_close,
                migration_units_close=_migration_units_close,
            )
            if not attribution_confident:
                self._unattributed_reconciled_position_ids.add(context.position_id)
                if self.halted_reason in {
                    None,
                    "broker_quantity_reduction_pending_economic_fill",
                    "stale_close_confirmation",
                }:
                    self.halted_reason = "broker_quantity_reduction_unattributed"
            elif (
                not reconciled.attribution_confident
                and _units_close(
                    self._current_leg_units(context.position_id),
                    reconciled.broker_units,
                )
            ):
                # Clear only the historical false attribution represented by this
                # exact reconciled quantity. If broker exposure has moved again
                # since that reconciliation, an independent unexplained reduction
                # still owns the fail-closed halt and must survive this fill.
                self._unattributed_reconciled_position_ids.discard(context.position_id)
            confirmed_at = _utc_now()
            inserted = self._append(
                event_type="EXIT_ECONOMICS_CONFIRMED",
                inventory_id=reconciled.inventory_id,
                event_id=f"{context.action_id}:exit-economics:{close_order_id}",
                payload={
                    "action_id": context.action_id,
                    "intent_id": context.intent.intent_id,
                    "symbol": context.intent.symbol,
                    "position_id": context.position_id,
                    "broker_execution_position_id": broker_execution_position_id,
                    "units": executed_units,
                    "requested_units": context.requested_units,
                    "pre_close_units": context.pre_close_units,
                    "reconciled_book_units": reconciled.reconciled_book_units,
                    "migration_unit_delta": (
                        executed_units - reconciled.reconciled_book_units
                    ),
                    "broker_remaining_units": reconciled.broker_units,
                    "entry_price_basis": reconciled.entry_price_basis,
                    "entry_economics_resolved": reconciled.entry_economics_resolved,
                    "price": exit_price,
                    "fee": 0.0,
                    "broker_cost_evidence": broker_order_cost_evidence(broker_response),
                    "close_order_id": close_order_id,
                    "purpose": context.intent.purpose.value,
                    "executed_at": filled_at,
                    "quantity_already_reconciled": True,
                    "attribution_confident": attribution_confident,
                },
                occurred_at=confirmed_at,
            )
            if not inserted:
                return False
            self.book.apply_exit_economics(
                inventory_id=reconciled.inventory_id,
                position_id=context.position_id,
                exit_price=exit_price,
                units=executed_units,
                entry_price_basis=reconciled.entry_price_basis,
                fee=0.0,
                entry_economics_resolved=reconciled.entry_economics_resolved,
            )
            if reconciled.broker_units <= BROKER_UNIT_ABS_TOLERANCE:
                self.broker.forget_position_instrument(context.position_id)
            self._finalize_confirmed_close_action(context)
            return True

        return self._confirm_direct_close(
            context=context,
            exit_price=exit_price,
            filled_at=filled_at,
            close_order_id=close_order_id,
            executed_units=executed_units,
            broker_execution_position_id=broker_execution_position_id,
            broker_response=broker_response,
        )

    def _confirm_direct_close(
        self,
        *,
        context: _CloseContext,
        exit_price: float,
        filled_at: datetime,
        close_order_id: str,
        executed_units: float,
        broker_execution_position_id: str | None,
        broker_response: dict | None = None,
    ) -> bool:
        inventory = self.book.active_for_symbol(context.intent.symbol)
        if inventory is None:
            self.halted_reason = "close_fill_without_inventory"
            return False
        leg = next(
            (
                item
                for item in inventory.broker_legs
                if item.position_id == context.position_id
            ),
            None,
        )
        if leg is None:
            self.halted_reason = "close_fill_without_broker_leg"
            return False
        if executed_units <= 0 or (
            executed_units > leg.units
            and not _units_close(executed_units, leg.units)
        ):
            self.halted_reason = "close_execution_units_invalid"
            self._append(
                event_type="CLOSE_EXECUTION_INVALID",
                inventory_id=context.inventory_id,
                event_id=f"{context.action_id}:invalid-units",
                payload={
                    "action_id": context.action_id,
                    "position_id": context.position_id,
                    "requested_units": context.requested_units,
                    "pre_close_units": context.pre_close_units,
                    "executed_units": executed_units,
                    "leg_units": leg.units,
                },
            )
            return False

        units_to_apply = min(executed_units, float(leg.units))
        confirmed_at = _utc_now()
        inserted = self._append(
            event_type="EXIT_FILLED",
            inventory_id=context.inventory_id,
            event_id=f"{context.action_id}:exit-fill:{close_order_id}",
            payload={
                "action_id": context.action_id,
                "intent_id": context.intent.intent_id,
                "symbol": context.intent.symbol,
                "position_id": context.position_id,
                "broker_execution_position_id": broker_execution_position_id,
                "units": executed_units,
                "book_units_applied": units_to_apply,
                "entry_economics_resolved": leg.economics_resolved,
                "requested_units": context.requested_units,
                "pre_close_units": context.pre_close_units,
                "price": exit_price,
                "executed_at": filled_at,
                "fee": 0.0,
                "broker_cost_evidence": broker_order_cost_evidence(broker_response),
                "close_order_id": close_order_id,
                "purpose": context.intent.purpose.value,
            },
            occurred_at=confirmed_at,
        )
        if not inserted:
            return False
        updated = self.book.apply_exit_fill(
            position_id=context.position_id,
            exit_price=exit_price,
            units=units_to_apply,
            fee=0.0,
            filled_at=confirmed_at,
        )
        if not any(
            item.position_id == context.position_id for item in updated.broker_legs
        ):
            self.broker.forget_position_instrument(context.position_id)
        self._finalize_confirmed_close_action(context)
        return True

    def _release_close_mutation(self, context: _CloseContext) -> None:
        if self._active_close_mutations_by_position.get(context.position_id) == context.action_id:
            self._active_close_mutations_by_position.pop(context.position_id)
        self._active_close_context_by_action.pop(context.action_id, None)
        self._pending_actions.discard(context.action_id)

    def _defer_confirmation(
        self, pending: _PendingCloseConfirmation, *, delay: float | None = None,
        status: int | None = None, error: Exception | None = None,
        result_state: str = "pending", monotonic_now: float | None = None,
        utc_now: datetime | None = None,
    ) -> None:
        if delay is None:
            delay = _confirmation_backoff_seconds(
                pending.attempt_count, status=status, error=error,
                economics_only=not pending.mutation_active,
            )
        mono = time.monotonic() if monotonic_now is None else monotonic_now
        pending.next_attempt_monotonic = mono + delay
        pending.next_attempt_at = _as_utc(utc_now or _utc_now()) + timedelta(seconds=delay)
        pending.last_result_state = result_state
        self.runtime_state_store.save_close_retry(CloseRetryState(
            action_id=pending.context.action_id, attempt_count=pending.attempt_count,
            next_attempt_at=pending.next_attempt_at, last_error_type=pending.last_error_type,
            last_http_status=pending.last_http_status, last_result_state=result_state,
        ))

    def _finalize_rejected_close_action(self, context: _CloseContext) -> None:
        self._retire_close_action(context)
        self._refresh_stale_confirmation_halt(_utc_now())

    def _retire_close_action(self, context: _CloseContext) -> None:
        self._pending_close_confirmations.pop(context.action_id, None)
        self._release_close_mutation(context)
        self._resolved_close_action_ids.add(context.action_id)
        self.runtime_state_store.delete_close_retry(context.action_id)
        self._pending_economic_fill_action_ids.discard(context.action_id)
        self._reconciled_close_quantities.pop(context.action_id, None)
        self._unknown_close_action_ids.discard(context.action_id)
        if not self._unknown_close_action_ids and self.halted_reason in {
            "close_submission_outcome_unknown", "close_accepted_without_order_id",
        }:
            self.halted_reason = None
        self._refresh_open_recovery_halt()

    def _finalize_confirmed_close_action(self, context: _CloseContext) -> None:
        self._retire_close_action(context)
        if self._unattributed_reconciled_position_ids:
            if self.halted_reason in {
                None,
                "broker_quantity_reduction_pending_economic_fill",
                "stale_close_confirmation",
            }:
                self.halted_reason = "broker_quantity_reduction_unattributed"
        elif self.halted_reason == "broker_quantity_reduction_unattributed":
            # A modern quantity reduction can be re-attributed later from a
            # definitive close execution (for example after correcting broker
            # precision or fill-identity handling). Once the authoritative set is
            # empty, clear only this obsolete halt; the stale-refresh below will
            # immediately reinstate any independent unresolved mutation halt.
            self.halted_reason = None
        elif (
            self.halted_reason == "broker_quantity_reduction_pending_economic_fill"
            and not self._pending_economic_fill_action_ids
        ):
            self.halted_reason = None
        self._refresh_stale_confirmation_halt(_utc_now())

    def _append(
        self,
        *,
        event_type: str,
        inventory_id: str,
        event_id: str,
        payload: dict,
        occurred_at: datetime | None = None,
    ) -> bool:
        return self.event_store.append(
            InventoryEvent(
                event_id=event_id,
                inventory_id=inventory_id,
                event_type=event_type,
                occurred_at=occurred_at or _utc_now(),
                payload=payload,
                strategy_version=self.strategy_version,
                model_version=self.model_version,
            )
        )


def _units_close(left: float, right: float) -> bool:
    return math.isclose(
        float(left),
        float(right),
        rel_tol=BROKER_UNIT_REL_TOLERANCE,
        abs_tol=BROKER_UNIT_ABS_TOLERANCE,
    )


def _migration_units_close(left: float, right: float) -> bool:
    return math.isclose(
        float(left),
        float(right),
        rel_tol=BROKER_RECONCILIATION_ATTRIBUTION_REL_TOLERANCE,
        abs_tol=BROKER_RECONCILIATION_ATTRIBUTION_ABS_TOLERANCE,
    )


def _http_status(error: Exception) -> int | None:
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    return None if status is None else int(status)


def _confirmation_backoff_seconds(
    attempt_count: int,
    *,
    status: int | None = None,
    error: Exception | None = None,
    economics_only: bool = False,
) -> float:
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", {}) or {}
    retry_after = headers.get("Retry-After") if hasattr(headers, "get") else None
    try:
        retry_after_seconds = float(retry_after) if retry_after not in (None, "") else 0.0
    except (TypeError, ValueError):
        retry_after_seconds = 0.0
    exponent = max(0, min(int(attempt_count) - 1, 12))
    calculated = min(
        ECONOMICS_CONFIRMATION_BACKOFF_MAX_SECONDS if economics_only else CONFIRMATION_BACKOFF_MAX_SECONDS,
        CONFIRMATION_BACKOFF_BASE_SECONDS * (2**exponent),
    )
    if status == 429:
        calculated = max(calculated, CONFIRMATION_429_MIN_SECONDS)
    return max(calculated, retry_after_seconds if math.isfinite(retry_after_seconds) else 0.0)


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _as_utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
