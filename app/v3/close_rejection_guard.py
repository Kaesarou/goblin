"""Durable per-position guard against repeated *explicit* broker CLOSE rejections.

An explicit rejection proves this particular submission did not execute, but
not why it failed. No automatic retry of the same leg (including a changed
fraction) is safe until an operator verifies broker/ledger units and explicitly
acknowledges the incident. Unknown outcomes are never quarantined here; they
retain the existing read-only reconciliation/confirmation path.

No broker requests are issued by this module.
"""
from __future__ import annotations

import hashlib
import math
import re
from dataclasses import dataclass
from datetime import UTC, datetime

from app.v3.persistence import InventoryEvent

TERMINAL_CLOSE_REJECTION = "CLOSE_SUBMISSION_FAILED"
ACKNOWLEDGED_CLOSE_REJECTION = "CLOSE_REJECTION_OPERATOR_ACKNOWLEDGED"


@dataclass(frozen=True)
class BlockedCloseLeg:
    position_id: str
    inventory_id: str
    symbol: str
    action_id: str
    event_id: str
    occurred_at: datetime
    http_status: int | None
    requested_units: float | None
    pre_close_units: float | None
    full_close: bool

    def diagnostic(self) -> dict:
        return {
            "position_id": self.position_id, "symbol": self.symbol,
            "action_id": self.action_id, "rejected_at": self.occurred_at.isoformat(),
            "http_status": self.http_status,
            "requested_units": self.requested_units,
            "pre_close_units": self.pre_close_units,
            "full_close": self.full_close,
            "resolution": "operator_ack_after_broker_units_read",
        }


class CloseRejectionGuard:
    def __init__(self, events=()):
        self.blocked: dict[str, BlockedCloseLeg] = {}
        self.suppressed_plans = 0
        for event in events:
            self.observe(event)

    def observe(self, event: InventoryEvent):
        payload = event.payload
        position_id = str(payload.get("position_id") or "").strip()
        if not position_id:
            return
        if event.event_type == ACKNOWLEDGED_CLOSE_REJECTION:
            self.blocked.pop(position_id, None)
            return
        if (event.event_type != TERMINAL_CLOSE_REJECTION
                or payload.get("error_type") != "ClosePositionRejectedError"):
            return
        status = payload.get("http_status")
        if not isinstance(status, int) or isinstance(status, bool):
            # Forensic compatibility with pre-fix eToro failures that only
            # included "...status=400" in their sanitized exception text.
            match = re.search(r"\bstatus=(4\d\d)\b", str(payload.get("error", "")))
            status = int(match.group(1)) if match else None
        if "broker_explicit_rejection" in payload:
            if payload["broker_explicit_rejection"] is not True:
                return
        elif status is None or status in {408, 409, 425, 429}:
            # Legacy evidence without authoritative eToro HTTP 4xx status
            # cannot quarantine a leg; local/pre-submit rejects are retryable.
            return
        self.blocked[position_id] = BlockedCloseLeg(
            position_id=position_id,
            inventory_id=event.inventory_id,
            symbol=str(payload.get("symbol") or ""),
            action_id=str(payload.get("action_id") or ""),
            event_id=event.event_id,
            occurred_at=event.occurred_at,
            http_status=status,
            requested_units=_finite_optional(payload.get("requested_units")),
            pre_close_units=_finite_optional(payload.get("pre_close_units")),
            full_close=bool(payload.get("full_close", False)),
        )

    def retain_active_legs(self, active_position_ids) -> None:
        # A terminally closed position must not quarantine unrelated trading
        # forever. Ledger-backed active positions, not expired timeouts, decide.
        active = {str(pid) for pid in active_position_ids}
        for position_id in tuple(self.blocked):
            if position_id not in active:
                self.blocked.pop(position_id, None)

    def blocks_plan(self, requests) -> bool:
        if any(str(request.position_id) in self.blocked for request in requests):
            # Pro-rata close is atomic: never silently execute only unblocked legs.
            self.suppressed_plans += 1
            return True
        return False

    def metrics(self):
        return {
            "blocked_leg_count": len(self.blocked),
            "suppressed_plans": self.suppressed_plans,
            "blocked_legs": [
                x.diagnostic() for _, x in sorted(self.blocked.items())
            ],
        }


def _finite_optional(value):
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    v = float(value)
    return v if math.isfinite(v) else None


def acknowledge_explicit_close_rejection(
    *, event_store, broker, position_id: str, expected_broker_units: float,
    reason: str, apply: bool = False, observed_at: datetime | None = None,
) -> dict:
    """Operator-only, optimistic-concurrency acknowledgment; broker READ only.

    The caller MUST hold the exclusive runtime storage lease: the running
    trading container must be stopped before this function can mutate ledger
    state. The user must separately have resolved the actual rejection cause.
    """
    from app.v3.book import InventoryBook

    position_id, reason = str(position_id).strip(), str(reason).strip()
    if not position_id or len(reason) < 12:
        raise ValueError("Position id and meaningful operator reason required")
    if (isinstance(expected_broker_units, bool)
            or not isinstance(expected_broker_units, (int, float))
            or not math.isfinite(expected_broker_units) or expected_broker_units <= 0):
        raise ValueError("Expected broker units must be finite and positive")

    events = event_store.events()
    hold = CloseRejectionGuard(events).blocked.get(position_id)
    if hold is None:
        raise ValueError("No outstanding explicit close rejection for this position")
    book = InventoryBook.from_events(events)
    units = sum(
        leg.units for inventory in book.inventories
        for leg in inventory.broker_legs
        if leg.position_id == position_id and leg.units > 0
    )
    def same(a, b):
        return math.isclose(a, b, rel_tol=1e-6, abs_tol=1e-6)
    if not same(units, expected_broker_units):
        raise ValueError("Broker units requested for acknowledgment mismatch ledger")

    # A pending accepted/unknown close cannot be cleared with this operator
    # acknowledgment: the original mutation needs a terminal reconciliation.
    from app.v3.close_recovery import replay_close_events
    replay = replay_close_events(
        events,
        current_leg_units=lambda pid: sum(
            leg.units for i in book.inventories for leg in i.broker_legs
            if leg.position_id == pid and leg.units > 0
        ),
        units_close=same,
    )
    if any(ctx.position_id == position_id and action not in replay.resolved
           for action, ctx in replay.contexts.items()):
        raise ValueError("Unresolved broker CLOSE mutation prevents acknowledgment")

    fresh = broker.get_open_position_units((position_id,)).get(position_id)
    if (isinstance(fresh, bool) or not isinstance(fresh, (int, float))
            or not math.isfinite(fresh) or not same(fresh, expected_broker_units)):
        raise ValueError("Current broker position units not verified by read-only GET")

    now = observed_at or datetime.now(UTC)
    if now.tzinfo is None or any(item.occurred_at > now for item in events):
        raise ValueError("Acknowledgment timestamp must follow ledger")
    payload = {
        "position_id": position_id,
        "symbol": hold.symbol,
        "broker_units": float(fresh),
        "rejection_event_id": hold.event_id,
        "reason": reason,
        "broker_operation": "read_only",
        "authority": "manual_ack_after_explicit_broker_rejection_v1",
    }
    digest = hashlib.sha256(
        f"{hold.event_id}|{position_id}".encode()
    ).hexdigest()[:24]
    event = InventoryEvent(
        event_id=f"close-rejection-ack:{digest}",
        inventory_id=hold.inventory_id,
        event_type=ACKNOWLEDGED_CLOSE_REJECTION,
        occurred_at=now,
        payload=payload,
        strategy_version=next(x.strategy_version for x in events if x.event_id == hold.event_id),
        model_version=next(x.model_version for x in events if x.event_id == hold.event_id),
    )
    if apply:
        if not event_store.append(event, expected_event_ids={e.event_id for e in events}):
            raise RuntimeError("Acknowledgment event was already recorded")
    return {"applied": apply, "ack_event_id": event.event_id, **payload}
