"""Atomic broker-scoped research-only shadow checkpoint and strict restore.

Never shares broker execution SQLite tables and never authorizes a real order.
The containing broker-scoped RuntimeStorageScope holds the process lease.
"""
from __future__ import annotations

import hashlib
import json
import math
import os
import tempfile
from collections import Counter, deque
from dataclasses import asdict, is_dataclass
from datetime import date, datetime
from pathlib import Path

from app.journal.serialization import serialize_value
from app.market.models import MarketSnapshot, PriceSource, TimestampSource
from app.v3.adaptive_policy import Lifecycle, MarketRegime, Regime
from app.v3.book import InventoryBook
from app.v3.models import (
    BrokerLeg, CostEstimate, ExecutionStyle, IntentPurpose, InventoryState,
    InventoryStatus, OrderIntent,
)
from app.v3.shadow_exchange_calendar import CALENDAR_VERSION

STATE_SCHEMA = "adaptive_shadow_checkpoint_v2"
ARM_FIELDS = (
    "balance", "gross", "fees", "peak", "drawdown",
    "capital_minutes", "last_session", "session_index",
)


def _json(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False)


def _time(value):
    if value is None:
        return None
    d = datetime.fromisoformat(value)
    if d.tzinfo is None:
        raise ValueError("Naive timestamp in shadow state")
    return d


def _inventory(data):
    item = dict(data)
    for field in ("opened_at", "last_entry_at", "last_fill_at"):
        item[field] = _time(item.get(field))
    if item.get("recoverability") is not None:
        raise ValueError("Unexpected recoverability model in shadow inventory")
    item["status"] = InventoryStatus(item["status"])
    item["broker_legs"] = tuple(
        BrokerLeg(**{**leg, "opened_at": _time(leg["opened_at"])})
        for leg in item["broker_legs"]
    )
    inv = InventoryState(**item)
    if inv.total_units < 0 or inv.total_notional < 0:
        raise ValueError("Negative shadow inventory")
    if abs(sum(leg.units for leg in inv.broker_legs) - inv.total_units) > 1e-7:
        raise ValueError("Shadow inventory leg quantity mismatch")
    if inv.status != InventoryStatus.CLOSED and not inv.broker_legs:
        raise ValueError("Active shadow inventory without legs")
    return inv


def _book(data):
    book = InventoryBook()
    for raw in data:
        inv = _inventory(raw)
        if inv.inventory_id in book._inventories:
            raise ValueError("Duplicate shadow inventory")
        book._inventories[inv.inventory_id] = inv
        for leg in inv.broker_legs:
            if leg.position_id in book._inventory_by_position_id:
                raise ValueError("Duplicate shadow broker leg")
            book._inventory_by_position_id[leg.position_id] = inv.inventory_id
    return book


def _intent(data):
    item = dict(data)
    item["created_at"] = _time(item["created_at"])
    item["purpose"] = IntentPurpose(item["purpose"])
    item["execution_style"] = ExecutionStyle(item["execution_style"])
    if item.get("cost_estimate") is not None:
        item["cost_estimate"] = CostEstimate(**item["cost_estimate"])
    return OrderIntent(**item)


def _snapshot(data):
    item = dict(data)
    item["timestamp"] = _time(item["timestamp"])
    item["received_at"] = _time(item.get("received_at"))
    item["price_source"] = PriceSource(item["price_source"])
    item["timestamp_source"] = TimestampSource(item["timestamp_source"])
    return MarketSnapshot(**item)


def _arm_snapshot(arm):
    return {
        "name": arm.name,
        "book": [serialize_value(i) for i in arm.book.inventories],
        "pending": [serialize_value(i) for i in arm.pending],
        "marks": arm.marks,
        "mark_times": serialize_value(arm.mark_times),
        "opened_session": arm.opened_session,
        "last_exit_session": arm.last_exit_session,
        "partial_done": sorted(arm.partial_done),
        "closed_by_risk": arm.closed_by_risk,
        "lifecycle_by_id": serialize_value(arm.lifecycle_by_id),
        "counts": dict(arm.counts),
        "last_at": serialize_value(arm.last_at),
        **{field: serialize_value(getattr(arm, field)) for field in ARM_FIELDS},
    }


def _restore_arm(data, expected):
    if data["name"] != expected.name:
        raise ValueError("Shadow portfolio identity mismatch")
    b = _book(data["book"])
    staged = {
        "book": b,
        "pending": tuple(_intent(x) for x in data["pending"]),
        "marks": {s: float(v) for s, v in data["marks"].items()},
        "mark_times": {s: _time(v) for s, v in data["mark_times"].items()},
        "opened_session": {s: int(v) for s, v in data["opened_session"].items()},
        "last_exit_session": {s: int(v) for s, v in data["last_exit_session"].items()},
        "partial_done": set(data["partial_done"]),
        "closed_by_risk": {s: int(v) for s, v in data["closed_by_risk"].items()},
        "lifecycle_by_id": {s: Lifecycle(v) for s, v in data["lifecycle_by_id"].items()},
        "counts": Counter({s: int(v) for s, v in data["counts"].items()}),
        "last_at": _time(data["last_at"]),
    }
    for field in ARM_FIELDS:
        staged[field] = data[field]
    if not math.isfinite(float(staged["balance"])) or float(staged["balance"]) <= 0:
        raise ValueError("Nonpositive shadow balance")
    if staged["session_index"] < 0 or staged["capital_minutes"] < 0:
        raise ValueError("Invalid shadow session/capital counters")
    for inventory in b.portfolio(equity=1.).inventories:
        if inventory.inventory_id not in staged["opened_session"]:
            raise ValueError("Shadow inventory missing original session age")
    for intent in staged["pending"]:
        if intent.side == "SELL":
            existing = b.active_for_symbol(intent.symbol)
            if existing is None or existing.inventory_id != intent.inventory_id or not intent.reduce_only:
                raise ValueError("Shadow close intent without inventory")
    return staged


def _experiment_snapshot(experiment):
    context = experiment.current_context
    return {
        "arms": [_arm_snapshot(x) for x in experiment.arms],
        "last_at": serialize_value(experiment.last_at),
        "session": experiment.session,
        "last_session_date": serialize_value(experiment.last_session_date),
        "last_regime": serialize_value(experiment.last_regime),
        "last_report_at": serialize_value(experiment.last_report_at),
        "benchmark_reference": experiment.benchmark_reference,
        "symbol_reference": experiment.symbol_reference,
        "benchmarks": {
            name: [serialize_value(q) for q in quotes]
            for name, quotes in experiment.benchmarks.items()
        },
        "regime": {
            "current": experiment.regime.current.value,
            "pending": experiment.regime.pending.value,
            "count": experiment.regime.count,
        },
        "current_context": serialize_value(context),
    }


class ShadowStateStore:
    def __init__(self, *, root, broker, watchlist, benchmark_symbols,
                 policy, strategy_config, cost_schedule):
        # Keep the faulty v1 age history intact for forensic comparison; v2
        # starts an explicitly distinct research cohort, never silently
        # merges observations measured with the old session counter.
        self.path = Path(root).resolve() / "shadow" / "adaptive_rr5_v2" / "state.json"
        if not broker.endswith("_demo"):
            raise ValueError("Shadow checkpoint is restricted to DEMO brokers")
        self.identity = {
            "broker": broker,
            "watchlist": sorted(watchlist),
            "benchmark_symbols": list(benchmark_symbols),
            "policy": serialize_value(policy),
            "strategy_config": serialize_value(strategy_config),
            "cost_schedule": serialize_value(cost_schedule),
            "calendar": CALENDAR_VERSION,
        }

    def _check_path(self):
        for path in (self.path.parent.parent, self.path.parent, self.path):
            if path.is_symlink():
                raise RuntimeError("Shadow checkpoint path contains symlink")

    def restore(self, experiment):
        self._check_path()
        if not self.path.exists():
            return False
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if data.get("schema") != STATE_SCHEMA or data.get("identity") != self.identity:
            raise ValueError("Shadow state schema, broker, universe or config mismatch")
        payload = data["payload"]
        if hashlib.sha256(_json(payload).encode()).hexdigest() != data["sha256"]:
            raise ValueError("Shadow checkpoint checksum mismatch")
        states = payload["arms"]
        if len(states) != len(experiment.arms):
            raise ValueError("Unexpected shadow portfolio count")
        staged_arms = [
            _restore_arm(state, arm) for state, arm in zip(states, experiment.arms, strict=True)
        ]
        if set(payload["benchmarks"]) != set(experiment.benchmarks):
            raise ValueError("Benchmark universe mismatch")
        staged_benchmarks = {
            s: deque((_snapshot(q) for q in quotes), maxlen=512)
            for s, quotes in payload["benchmarks"].items()
        }
        regime_data = payload["regime"]
        context_data = payload["current_context"]
        context = (None if context_data is None else MarketRegime(
            regime=Regime(context_data["regime"]),
            benchmark_return=context_data["benchmark_return"],
            benchmark_momentum=context_data["benchmark_momentum"],
            breadth=context_data["breadth"],
            coverage=context_data["coverage"],
            valid_symbols=context_data["valid_symbols"],
        ))
        globals_staged = {
            "last_at": _time(payload["last_at"]),
            "session": payload["session"],
            "last_session_date": (
                date.fromisoformat(payload["last_session_date"])
                if payload["last_session_date"] is not None else None
            ),
            "last_regime": (Regime(payload["last_regime"]) if payload["last_regime"] else None),
            "last_report_at": _time(payload["last_report_at"]),
            "benchmark_reference": {
                k: float(v) for k, v in payload["benchmark_reference"].items()
            },
            "symbol_reference": {k: float(v) for k, v in payload["symbol_reference"].items()},
            "benchmarks": staged_benchmarks,
            "current_context": context,
        }
        # All parses and invariants above complete before modifying live shadow.
        for arm, staged in zip(experiment.arms, staged_arms, strict=True):
            for key, value in staged.items():
                setattr(arm, key, value)
        for key, value in globals_staged.items():
            setattr(experiment, key, value)
        experiment.regime.current = Regime(regime_data["current"])
        experiment.regime.pending = Regime(regime_data["pending"])
        experiment.regime.count = int(regime_data["count"])
        return True

    def save(self, experiment):
        self._check_path()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = _experiment_snapshot(experiment)
        data = {
            "schema": STATE_SCHEMA, "identity": self.identity, "payload": payload,
            "sha256": hashlib.sha256(_json(payload).encode()).hexdigest(),
        }
        # Same-directory replacement, never truncate the last valid checkpoint.
        temp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=self.path.parent,
                prefix=".state-", suffix=".tmp", delete=False,
            ) as handle:
                temp_path = Path(handle.name)
                os.chmod(temp_path, 0o600)
                handle.write(_json(data))
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
            dir_fd = os.open(self.path.parent, os.O_RDONLY)
            try:
                os.fsync(dir_fd)
            finally:
                os.close(dir_fd)
        finally:
            if temp_path is not None:
                temp_path.unlink(missing_ok=True)
