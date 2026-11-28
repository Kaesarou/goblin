"""Coalesce quote-quality flapping without changing quote acceptance or risk.

Only journal writes are throttled. Every semantic transition is counted; a
sustained outage always emits recovery evidence. Broker safety decisions never
consult this observer.
"""
from __future__ import annotations

from dataclasses import dataclass
from collections import Counter
from datetime import UTC, datetime, timedelta

QUALITY_JOURNAL_COOLDOWN = timedelta(minutes=5)
SUSTAINED_OUTAGE = timedelta(seconds=60)


@dataclass
class _SymbolQuality:
    current: tuple | None = None
    invalid_since: datetime | None = None
    last_emitted: datetime | None = None
    suppressed_since_last: int = 0


class QualityFlapCoalescer:
    def __init__(self):
        self.by_symbol: dict[str, _SymbolQuality] = {}
        self.transitions = 0
        self.suppressed = 0
        self.written = 0
        self.reason_counts = Counter()
        self.completed_outages = 0
        self.max_outage_seconds = 0.0

    def _state(self, symbol):
        return self.by_symbol.setdefault(symbol, _SymbolQuality())

    def invalid(self, *, symbol, source, status, reasons, now=None):
        at = now or datetime.now(UTC)
        state = self._state(symbol)
        signature = (source, status, tuple(reasons))
        if state.current == signature:
            return None
        self.transitions += 1
        label = f"{status}:{','.join(sorted(str(reason) for reason in reasons))}"
        if len(self.reason_counts) < 64 or label in self.reason_counts:
            self.reason_counts[label] += 1
        else:
            self.reason_counts["other"] += 1
        if state.current is None:
            state.invalid_since = at
        state.current = signature
        if state.last_emitted is not None and at - state.last_emitted < QUALITY_JOURNAL_COOLDOWN:
            self.suppressed += 1
            state.suppressed_since_last += 1
            return None
        payload = {
            "symbol": symbol, "source": source, "status": status,
            "reasons": list(reasons),
            "coalesced_flap_transitions": state.suppressed_since_last,
        }
        state.last_emitted = at
        state.suppressed_since_last = 0
        self.written += 1
        return "v3_market_data_quality_changed", payload

    def recovery(self, *, symbol, source, now=None):
        at = now or datetime.now(UTC)
        state = self.by_symbol.get(symbol)
        if state is None or state.current is None:
            return None
        self.transitions += 1
        previous = state.current
        duration = max(0., (at - state.invalid_since).total_seconds()) if state.invalid_since else None
        state.current = None
        state.invalid_since = None
        self.completed_outages += 1
        self.max_outage_seconds = max(self.max_outage_seconds, duration or 0.)
        if (state.last_emitted is not None
                and at - state.last_emitted < QUALITY_JOURNAL_COOLDOWN
                and (duration is None or duration < SUSTAINED_OUTAGE.total_seconds())):
            self.suppressed += 1
            state.suppressed_since_last += 1
            return None
        payload = {
            "symbol": symbol, "source": source, "previous_status": previous[1],
            "previous_reasons": list(previous[2]), "outage_seconds": duration,
            "coalesced_flap_transitions": state.suppressed_since_last,
        }
        state.last_emitted = at
        state.suppressed_since_last = 0
        self.written += 1
        return "v3_market_data_quality_recovered", payload

    def metrics(self):
        return {
            "semantic_transitions": self.transitions, "journal_events": self.written,
            "coalesced_transitions": self.suppressed,
            "invalid_symbols": sum(s.current is not None for s in self.by_symbol.values()),
            "completed_outages": self.completed_outages,
            "max_outage_seconds": round(self.max_outage_seconds, 3),
            "transition_causes": dict(self.reason_counts.most_common(12)),
            "symbols_with_pending_flaps": sum(
                s.suppressed_since_last > 0 for s in self.by_symbol.values()),
        }
