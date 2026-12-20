from __future__ import annotations

import logging
import math
import time
from collections import Counter
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta

from app.instruments.models import AssetClass
from app.market.data_quality import MarketDataStatus, MarketDataValidator
from app.market.models import Candle, MarketSnapshot
from app.market_data.coordinator import MarketDataCoordinator
from app.market_data.models import MarketDataEvent, MarketDataSource
from app.runtime.broker_task_runner import BrokerTaskLane, BrokerTaskRunner
from app.runtime.runtime_policy import (
    CANDLE_CLOCK_GRACE_SECONDS,
    CANDLE_MAX_CARRY_FORWARD_AGE_SECONDS,
    POSITION_FALLBACK_INTERVAL_SECONDS,
    WS_POSITION_SILENCE_SECONDS,
)
from app.runtime.session_runtime import session_timestamp_rejection_reason
from app.runtime.trading_session_window import TradingSessionDecision
from app.runtime.year_end_entry_guard import YEAR_END_NEW_RISK_BLACKOUT
from app.v3.book import InventoryBook
from app.v3.decision_window import (
    V3DecisionWindowBatch as _DecisionWindowBatch,
)
from app.v3.decision_window import (
    V3DecisionWindowCoordinator as _DecisionWindowCoordinator,
)
from app.v3.decision_window import decision_quote_for_candle as _decision_quote
from app.v3.features import OnlineFeatureEngine, OnlineFeatureSnapshot
from app.v3.forager import ForagerCandidate, NoVolumeForager
from app.v3.intents import RestingIntentBook, RestingIntentObservation
from app.v3.live_execution import V3BrokerExecutor
from app.v3.models import DecisionBatch, DecisionReason, MarketState, OrderIntent
from app.v3.persistence import InventoryEventStore
from app.v3.recovery import evaluate_restart_safety
from app.v3.quality_flap import QualityFlapCoalescer
from app.v3.state_store import V3RuntimeStateStore
from app.v3.shadow_exchange_calendar import session_for_shadow_bar

logger = logging.getLogger(__name__)

V3_RUNTIME_CONTRACT_VERSION = "inventory_runtime_v3_9"

_MATERIAL_DECISION_REASONS = frozenset(
    {
        DecisionReason.RECOVERABILITY_ACCEPTED,
        DecisionReason.RECOVERABILITY_REJECTED,
        DecisionReason.MAX_ENTRY_FILLS,
        DecisionReason.SYMBOL_EXPOSURE_CAP,
        DecisionReason.PORTFOLIO_EXPOSURE_CAP,
        DecisionReason.ECONOMICS_REJECTED,
        DecisionReason.TRAILING_EXIT,
        DecisionReason.UNSTUCK,
    }
)


class GoblinV3Runtime:
    """Event-driven V3 runtime around the same pure planner used by replay.

    Raw market/candle streams stay reconstructible and comparable with the frozen
    research corpus. High-volume V3 diagnostics are aggregated into heartbeats;
    detailed trade journal events are emitted only on material state changes,
    intents and anomalies.
    """

    def __init__(
        self,
        *,
        settings,
        symbols: list[str],
        run_id: str,
        instrument_registry,
        execution_broker,
        rest_market_data,
        live_market_data,
        candle_builders: Mapping[str, object],
        trading_session_service,
        market_context_service,
        multi_timeframe_service,
        market_data_validator: MarketDataValidator,
        planner,
        config,
        feature_engine: OnlineFeatureEngine,
        event_store: InventoryEventStore,
        runtime_state_store: V3RuntimeStateStore,
        trade_journal,
        market_journal,
        candle_journal,
        heartbeat,
        research_pipeline=None,
        shadow_experiment=None,
    ) -> None:
        self.settings = settings
        self.symbols = [symbol.strip().upper() for symbol in symbols]
        self.run_id = run_id
        self.instrument_registry = instrument_registry
        self.execution_broker = execution_broker
        self.rest_market_data = rest_market_data
        self.live_market_data = live_market_data
        self.candle_builders = dict(candle_builders)
        self.trading_session_service = trading_session_service
        self.market_context_service = market_context_service
        self.multi_timeframe_service = multi_timeframe_service
        self.market_data_validator = market_data_validator
        self.fallback_validator = MarketDataValidator()
        self.planner = planner
        self.config = config
        self.feature_engine = feature_engine
        self.event_store = event_store
        self.runtime_state_store = runtime_state_store
        self.trade_journal = trade_journal
        self.market_journal = market_journal
        self.candle_journal = candle_journal
        self.heartbeat = heartbeat
        self.research_pipeline = research_pipeline
        self.shadow_experiment = shadow_experiment

        self.asset_class_by_symbol = {
            symbol: instrument_registry.resolve(symbol).asset_class
            for symbol in self.symbols
        }
        self.context_asset_classes: dict[str, object] = {}
        active_asset_classes = set(self.asset_class_by_symbol.values())
        for asset_class, benchmarks in settings.benchmark_symbols_by_asset_class().items():
            if asset_class not in active_asset_classes:
                continue
            for benchmark in benchmarks:
                self.context_asset_classes[benchmark.strip().upper()] = asset_class
        self.monitored_symbols = list(
            dict.fromkeys([*self.symbols, *self.context_asset_classes.keys()])
        )

        self.coordinator = MarketDataCoordinator(
            websocket_required=live_market_data.requires_websocket_health,
            symbol_silence_seconds=WS_POSITION_SILENCE_SECONDS,
        )
        self.windows = _DecisionWindowCoordinator()
        self.forager = NoVolumeForager()
        self.intent_book = RestingIntentBook()
        self.book = InventoryBook.from_events(event_store.events())
        self.mutation_runner = BrokerTaskRunner()
        self.maintenance_runner = BrokerTaskRunner()
        self.executor = V3BrokerExecutor(
            broker=execution_broker,
            task_runner=self.mutation_runner,
            event_store=event_store,
            book=self.book,
            runtime_state_store=runtime_state_store,
            risk_config=config.risk,
            equity_reference=lambda: (self._current_run_equity, self._equity_observed_at),
            open_dispatch_block_reason=self._open_dispatch_block_reason,
            strategy_version=config.strategy.name,
            model_version=(
                planner.recoverability_scorer.artifact.model_version
                if getattr(planner, "recoverability_scorer", None) is not None
                else None
            ),
        )

        self.latest_snapshots: dict[str, MarketSnapshot] = {}
        self._last_live_connection_by_symbol: dict[str, str] = {}
        self._last_session_snapshots: dict[str, MarketSnapshot] = {}
        self.latest_features: dict[str, OnlineFeatureSnapshot] = {}
        self.session_decisions: dict[str, object] = {}

        self.loop_id = 0
        self._current_run_equity: float | None = None
        self._exit_planning_equity: float | None = None
        self._equity_observed_at: datetime | None = None
        self._equity_source: str | None = None
        self._started = False
        self._stop_requested = False
        self._stopped = False
        self.stop_reason: str | None = None
        self._last_fallback_monotonic = 0.0
        self._last_close_confirmation_monotonic = 0.0
        self._last_equity_monotonic = 0.0
        self._last_research_boundary: datetime | None = None
        self._last_economic_checkpoint_bucket: str | None = None
        self._last_failed_economic_checkpoint_bucket: str | None = None
        self._last_risk_breach_signature: tuple[str, ...] = ()

        self._market_quality_signature: dict[str, tuple[str, str, tuple[str, ...]]] = {}
        self._quality_coalescer = QualityFlapCoalescer()
        self._maintenance_errors: set[str] = set()
        self._last_logged_decision_signature: dict[str, tuple[object, ...]] = {}
        self._decision_reason_counts: Counter[str] = Counter()

        self.metrics = {
            "market_snapshots": 0,
            "candles_closed": 0,
            "candle_replay_skips": 0,
            "decision_windows": 0,
            "decision_windows_incomplete": 0,
            "decision_quotes_outside_bucket": 0,
            "intents_planned": 0,
            "orders_submitted": 0,
            "entry_risk_rejections": 0,
            "economic_checkpoint_write_failures": 0,
            "risk_limit_breach_transitions": 0,
            "market_data_rejected": 0,
            "market_data_epoch_intent_invalidations": 0,
            "market_data_batch_cycles": 0,
            "market_data_batch_events": 0,
            "market_data_batch_max": 0,
            "market_data_batch_time_limited": 0,
            "errors": 0,
            "equity_refresh_attempts": 0,
            "equity_refresh_failures": 0,
            "equity_consecutive_failures": 0,
            "equity_refresh_recoveries": 0,
            "equity_last_success_at": None,
            "equity_last_error_type": None,
            "equity_last_error_http_status": None,
            "equity_independent_exit_windows": 0,
            "candle_session_rejections": 0,
            "session_transitions": 0,
        }

    def startup(self, *, now: datetime | None = None) -> None:
        if self._started:
            return

        actual_now = _utc(now or datetime.now(UTC))
        events = self.event_store.events()
        self.book = InventoryBook.from_events(events)
        restored_inventories = self.runtime_state_store.restore_inventory_book(self.book)
        restored_features = self.runtime_state_store.restore_feature_engine(
            self.feature_engine
        )
        self._restore_exit_planning_equity_reference()
        self.executor.book = self.book
        self.executor.restore_pending_close_confirmations(events)

        restart_safety = evaluate_restart_safety(events)
        if not restart_safety.safe:
            self.executor.halted_reason = (
                restart_safety.reason or "unresolved_broker_mutation_at_restart"
            )

        active_inventories = self._active_inventories()
        recovery_symbols = set(self.executor.recovering_open_symbols)
        if active_inventories or recovery_symbols:
            restored_feature_set = set(restored_features)
            missing_feature_symbols = (
                {inventory.symbol for inventory in active_inventories} | recovery_symbols
            ) - restored_feature_set
            if missing_feature_symbols:
                self.executor.halted_reason = (
                    "missing_causal_feature_state_for_open_inventory:"
                    + ",".join(sorted(missing_feature_symbols))
                )

        try:
            broker_reconciliation_issues = self.executor.verify_known_broker_legs()
        except Exception as exc:
            self.trade_journal.write(
                "v3_startup_rejected",
                {
                    "reason": "broker_leg_verification_failed",
                    "error_type": type(exc).__name__,
                    "message": str(exc),
                },
            )
            raise RuntimeError("V3 broker-leg verification failed at startup") from exc
        if broker_reconciliation_issues:
            self.trade_journal.write(
                "v3_startup_rejected",
                {
                    "reason": "broker_leg_reconciliation_failed",
                    "issues": list(broker_reconciliation_issues),
                },
            )
            raise RuntimeError(
                "V3 persisted inventory does not match broker units; manual "
                "reconciliation is required."
            )

        self.coordinator.initialize_symbols(self.monitored_symbols, now=actual_now)
        self._refresh_sessions(actual_now)
        self._maybe_schedule_equity_refresh(0.0, force=True)
        self.live_market_data.start(self.monitored_symbols)
        self._started = True

        self.trade_journal.write(
            "v3_runtime_started",
            {
                "runtime_contract_version": V3_RUNTIME_CONTRACT_VERSION,
                "strategy": self.config.strategy.name,
                "recoverability_authority_enabled": bool(
                    self.config.recoverability.enabled
                ),
                "hedge_execution_enabled": False,
                "restored_inventory_state_count": len(restored_inventories),
                "restored_feature_state_count": len(restored_features),
                "active_inventory_count": len(active_inventories),
                **self._risk_authority_snapshot(),
                "restart_safety": restart_safety.safe,
                "restart_reason": restart_safety.reason,
                "unresolved_restart_action_ids": list(
                    restart_safety.unresolved_action_ids
                ),
                "decision_quote_provenance": "last_complete_quote_in_closed_bucket",
                "log_policy": {
                    "raw_market": "sampled_10s_per_symbol",
                    "raw_candles": "one_event_per_finalized_candle",
                    "silent_decisions": "heartbeat_aggregates_only",
                    "decision_details": "material_state_changes_only",
                    "market_quality": "transition_only",
                    "causal_state": "run_checkpoints_plus_sqlite_restart_cache",
                },
            },
        )

    def request_stop(self, *, reason: str = "requested") -> None:
        # Signal-safe: the main loop owns cleanup, persistence and worker joins.
        self._stop_requested = True
        if self.stop_reason != "error":
            self.stop_reason = reason

    def _consume_market_data_cycle(
        self, first_event: MarketDataEvent, *, now: datetime,
    ) -> None:
        """Drain Alpaca's FIFO in bounded microbatches, without coalescing ticks.

        Every event still passes the normal V3 validation, candle builder and
        resting-intent crossing checks, in arrival order. The 25 ms budget and
        max 128 events bound how long broker reconciliation, exits, equity
        maintenance and heartbeats can be deferred by a busy market stream.
        Feeds without explicit opt-in (including eToro) keep one-event cycles.
        """
        limit = max(1, min(
            int(getattr(self.live_market_data, "runtime_drain_max_events", 1)),
            256,
        ))
        if limit == 1:
            self._handle_event(first_event, now)
            return

        budget = max(0.001, min(
            float(getattr(self.live_market_data, "runtime_drain_max_seconds", 0.025)),
            0.05,
        ))
        deadline = time.monotonic() + budget
        handled = 1
        self._handle_event(first_event, now)
        while handled < limit and not self._stop_requested:
            if time.monotonic() >= deadline:
                self.metrics["market_data_batch_time_limited"] += 1
                break
            event = self.live_market_data.next_event(0.0)
            if event is None:
                break
            # Use the actual processing wall clock for each subsequent quote,
            # not the timestamp of the first item in the batch.
            self._handle_event(event, datetime.now(UTC))
            handled += 1

        self.metrics["market_data_batch_cycles"] += 1
        self.metrics["market_data_batch_events"] += handled
        self.metrics["market_data_batch_max"] = max(
            self.metrics["market_data_batch_max"], handled,
        )

    def run(self, *, timeout_seconds: float = 1.0) -> None:
        if not self._stop_requested:
            self.stop_reason = None
        try:
            if not self._started:
                self.startup()
            while not self._stop_requested:
                self.loop_id += 1
                now = datetime.now(UTC)
                monotonic_now = time.monotonic()

                self._refresh_sessions(now)
                self._drain_broker_tasks()
                self._maybe_schedule_equity_refresh(monotonic_now)
                self._run_position_fallback_if_due(now, monotonic_now)
                self._schedule_close_confirmation_checks(monotonic_now)

                event = self.live_market_data.next_event(timeout_seconds)
                if self._stop_requested:
                    break
                if event is not None:
                    self._consume_market_data_cycle(event, now=now)
                    if getattr(self.live_market_data, "runtime_drain_max_events", 1) > 1:
                        now = datetime.now(UTC)

                self._finalize_clocked_candles(now)
                self._flush_decision_windows(now)
                self._emit_due_research_state(now)
                self.heartbeat.maybe_emit(
                    journal=self.trade_journal,
                    logger=logger,
                    metrics=self._heartbeat_metrics(),
                    open_positions=len(self._active_inventories()),
                    active_symbols=len(self._expected_symbols_at(now)),
                    now=now,
                )
        except KeyboardInterrupt:
            self.stop_reason = "interrupted"
            self.trade_journal.write("v3_runtime_interrupted", {})
        except Exception:
            self.stop_reason = "error"
            raise
        finally:
            if self.stop_reason is None:
                self.stop_reason = "requested"
            try:
                self.stop()
            except Exception:
                self.stop_reason = "error"
                raise

    def stop(self) -> None:
        if self._stopped:
            return
        self._stop_requested = True
        try:
            self.live_market_data.stop()
        finally:
            # Keep the storage lease until dispatched broker calls finish and
            # their completions are projected. A second process must not race
            # a still-running worker after the main loop has stopped.
            self.mutation_runner.close(wait=True)
            self.maintenance_runner.close(wait=True)

        self._drain_broker_tasks()

        self.runtime_state_store.save_feature_engine(self.feature_engine)
        self.runtime_state_store.save_inventory_book(
            self.book, asof=datetime.now(UTC)
        )
        if self.research_pipeline is not None:
            try:
                self.research_pipeline.flush()
            except Exception:
                self.metrics["errors"] += 1
                logger.exception("V3 research flush failed")

        self.trade_journal.write(
            "v3_runtime_stopped",
            self._heartbeat_metrics(),
        )
        self._started = False
        self._stopped = True

    def _handle_event(self, event: MarketDataEvent, now: datetime) -> None:
        if self._stop_requested:
            return
        symbol = event.symbol.strip().upper()
        precheck = self.coordinator.precheck(event)
        if not precheck.accepted:
            return

        snapshot = event.snapshot
        if snapshot is None:
            return

        validation = self.market_data_validator.validate(
            snapshot,
            self._market_data_quality_config(symbol),
            now=now,
        )
        if validation.status != MarketDataStatus.ACCEPTED:
            self.metrics["market_data_rejected"] += 1
            self._record_market_quality_transition(
                symbol=symbol,
                source=event.source,
                status=validation.status,
                reasons=tuple(validation.reasons),
            )
            return

        self._record_market_quality_recovery(symbol=symbol, source=event.source)
        self.coordinator.mark_accepted(event)
        if (self.live_market_data.requires_websocket_health
                and event.source == MarketDataSource.WEBSOCKET
                and event.connection_id is not None):
            # An old resting limit is not allowed to cross on the replacement
            # socket's first fresh quote after an unobserved price gap.
            previous_epoch = self._last_live_connection_by_symbol.get(symbol)
            if previous_epoch is not None and previous_epoch != event.connection_id:
                self._replace_resting_intents(
                    symbol, (), reason="market_data_epoch_changed",
                )
                self.metrics["market_data_epoch_intent_invalidations"] += 1
            self._last_live_connection_by_symbol[symbol] = event.connection_id
        self.latest_snapshots[symbol] = snapshot
        self.market_context_service.observe_accepted_snapshot(snapshot)
        self.fallback_validator.observe_accepted(snapshot)
        if self.shadow_experiment is not None and symbol in self.context_asset_classes:
            try:
                self.shadow_experiment.observe_benchmark(snapshot)
            except Exception:
                self._disable_adaptive_shadow()

        if event.price_changed:
            self.metrics["market_snapshots"] += 1
            self.market_journal.write(
                "market_price_changed",
                {
                    "symbol": symbol,
                    "snapshot": snapshot,
                    "source": event.source.value,
                    "message_id": event.message_id,
                    "connection_id": event.connection_id,
                    "loop_id": self.loop_id,
                },
            )

        if self.research_pipeline is not None:
            self.research_pipeline.observe_accepted_snapshot(
                snapshot,
                source=event.source,
            )

        if symbol not in self.asset_class_by_symbol:
            return

        session = self.session_decisions.get(symbol)
        session_allows_new_risk = (
            session is not None
            and session_timestamp_rejection_reason(
                decision=session,
                timestamp=snapshot.timestamp,
            )
            is None
        )

        fresh_for_entry = self._entry_quote_fresh(snapshot, now=now)
        # Exceptional eToro broker fills are an execution recovery operation,
        # not Point-M trading. Use only accepted, fresh, session-valid quotes.
        if (session is not None and session.session_active
                and session_allows_new_risk and fresh_for_entry
                and self.coordinator.entry_allowed(symbol)
                and self.executor.schedule_exceptional_close(snapshot=snapshot)):
            self.metrics["orders_submitted"] += 1
            self.trade_journal.write("v3_exceptional_broker_close_submitted", {
                "symbol": symbol, "timestamp": snapshot.timestamp,
                "bid": snapshot.bid, "source": event.source.value,
            })
        for intent in self.intent_book.triggered(snapshot):
            if self._stop_requested:
                break
            crossing = self.intent_book.take_first_crossing(intent.intent_id)
            if crossing is not None and intent.limit_price is not None:
                self.trade_journal.write(
                    "v3_resting_intent_crossed",
                    {
                        **self._resting_intent_payload(intent),
                        **self._resting_observation_payload(crossing),
                        "crossing_bid": snapshot.bid,
                        "crossing_ask": snapshot.ask,
                        "crossing_timestamp": snapshot.timestamp,
                        "crossing_received_at": snapshot.received_at,
                        "source": "fresh_quote",
                    },
                )
            if not intent.reduce_only and not (
                session_allows_new_risk
                and fresh_for_entry
                and self._operational_entry_allowed(symbol)
            ):
                continue
            if self.executor.schedule(intent, snapshot=snapshot):
                self.intent_book.mark_dispatched(intent.intent_id)
                self.metrics["orders_submitted"] += 1
                if intent.limit_price is not None:
                    self.trade_journal.write(
                        "v3_resting_intent_dispatched",
                        {
                            **self._resting_intent_payload(intent),
                            "dispatch_bid": snapshot.bid,
                            "dispatch_ask": snapshot.ask,
                            "dispatch_timestamp": snapshot.timestamp,
                            "source": "fresh_quote",
                        },
                    )
                self.trade_journal.write(
                    "v3_intent_triggered",
                    {
                        "intent_id": intent.intent_id,
                        "purpose": intent.purpose.value,
                        "symbol": intent.symbol,
                        "side": intent.side,
                        "reduce_only": intent.reduce_only,
                        "source": "fresh_quote",
                    },
                )
            elif (intent.side.upper() == "BUY"
                  and self.executor.last_entry_risk_rejection is not None
                  and self.executor.last_entry_risk_rejection[0] == intent.intent_id):
                # An obsolete BUY cannot cross on the next quote either.
                reason = self.executor.last_entry_risk_rejection[1]
                self.intent_book.resolve(intent.intent_id)
                self.metrics["entry_risk_rejections"] += 1
                self.trade_journal.write("v3_entry_risk_rejected", {
                    "intent_id": intent.intent_id, "symbol": symbol,
                    "reason": reason, "timestamp": snapshot.timestamp,
                })

        if not session_allows_new_risk:
            return

        self._last_session_snapshots[symbol] = snapshot
        builder = self.candle_builders[symbol]
        builder.prepare_event(event)
        builder.on_snapshot(snapshot)
        result = builder.take_last_closed_result()
        if result is not None:
            self._process_closed_candle(
                symbol,
                result,
                now,
                source="event",
            )

    def _session_at(self, symbol: str, timestamp: datetime):
        return self.trading_session_service.evaluate(
            asset_class=self.asset_class_by_symbol[symbol], now=timestamp,
        )

    def _finalize_symbol_candles(self, symbol: str, now: datetime) -> None:
        snapshot = self._last_session_snapshots.get(symbol)
        if snapshot is None:
            return
        session = self._session_at(symbol, snapshot.timestamp)
        if session_timestamp_rejection_reason(decision=session, timestamp=snapshot.timestamp):
            return
        until = _utc(now)
        if not session.session_24_7:
            until = min(until, _utc(session.session_end_time) + timedelta(
                seconds=CANDLE_CLOCK_GRACE_SECONDS,
            ))
        for result in self.candle_builders[symbol].finalize_until(
            until,
            grace_seconds=CANDLE_CLOCK_GRACE_SECONDS,
            max_carry_forward_age_seconds=CANDLE_MAX_CARRY_FORWARD_AGE_SECONDS,
        ):
            self._process_closed_candle(symbol, result, now, source="clock")

    def _finalize_clocked_candles(self, now: datetime) -> None:
        for symbol in self.candle_builders:
            self._finalize_symbol_candles(symbol, now)

    def _process_closed_candle(
        self,
        symbol,
        result,
        now: datetime,
        *,
        source: str,
    ) -> None:
        candle = replace(
            result.candle,
            carried_forward=result.quality.carried_forward,
            source_price_age_seconds=result.quality.last_price_age_seconds,
            quality_degraded=result.quality.degraded,
        )
        session = self._session_at(symbol, candle.opened_at)
        if not self._candle_is_processable(
            symbol=symbol, candle=candle, session=session, source=source,
        ):
            return

        self._clear_maintenance_error(
            f"candle_session:{symbol}", "v3_candle_session_recovered", {"symbol": symbol},
        )
        self.multi_timeframe_service.on_base_candle(
            symbol=symbol,
            candle=candle,
            session_decision=session,
        )
        feature = self.feature_engine.update(candle)
        self.latest_features[symbol] = feature
        self.book.observe_candle(
            symbol=symbol,
            high=candle.high,
            low=candle.low,
            close=candle.close,
        )

        decision_snapshot, quote_in_bucket = _decision_quote(
            result=result,
            latest_snapshot=self.latest_snapshots.get(symbol),
            candle=candle,
        )
        if decision_snapshot is not None and not quote_in_bucket:
            self.metrics["decision_quotes_outside_bucket"] += 1

        quality_ok = bool(
            decision_snapshot is not None
            and quote_in_bucket
            and not candle.quality_degraded
        )
        entry_allowed = bool(
            quality_ok and self._operational_entry_allowed(symbol)
        )
        expected = self._expected_symbols_at(candle.opened_at)
        recorded = False
        if decision_snapshot is not None:
            recorded = self.windows.record(
                feature=feature,
                snapshot=decision_snapshot,
                quality_ok=quality_ok,
                expected_symbols=expected,
            )
        else:
            self._decision_reason_counts[
                DecisionReason.MARKET_DATA_INVALID.value
            ] += 1
            self._retain_reduce_only({symbol})

        self.metrics["candles_closed"] += 1

        self.candle_journal.write(
            "candle_finalized",
            {
                "symbol": symbol,
                "candle": candle,
                "quality": result.quality,
                "entry_allowed": entry_allowed,
                "feed_state": self.coordinator.state_for(symbol).value,
                "finalization_source": source,
                "finalized_at": _utc(now),
                "loop_id": self.loop_id,
                "v3_window_recorded": recorded,
                "decision_quote_available": decision_snapshot is not None,
                "decision_quote_in_bucket": quote_in_bucket,
                "decision_quote_timestamp": (
                    None
                    if decision_snapshot is None
                    else decision_snapshot.timestamp
                ),
            },
        )
        if decision_snapshot is not None and not recorded:
            self.trade_journal.write(
                "v3_decision_window_late_symbol",
                {
                    "symbol": symbol,
                    "closed_at": candle.closed_at,
                    "finalization_source": source,
                },
            )

    def _candle_is_processable(
        self, *, symbol: str, candle: Candle,
        session: TradingSessionDecision, source: str,
    ) -> bool:
        invalid_session = session_timestamp_rejection_reason(
            decision=session, timestamp=candle.opened_at,
        )
        if (invalid_session is not None or
                (not session.session_24_7 and session.session_end_time is not None
                 and _utc(candle.closed_at) > _utc(session.session_end_time))):
            self.metrics["candle_session_rejections"] += 1
            self._record_maintenance_error(
                f"candle_session:{symbol}", "v3_candle_session_rejected",
                {"symbol": symbol, "opened_at": candle.opened_at,
                 "reason": invalid_session or "candle_crosses_session_end"},
            )
            return False

        last_processed_opened_at = self.feature_engine.last_opened_at(symbol)
        if (
            last_processed_opened_at is not None
            and _utc(candle.opened_at) <= _utc(last_processed_opened_at)
        ):
            # The restart cache is authoritative for causal features. A newly
            # constructed candle builder can replay the last already-persisted M1
            # after a process restart; treating that as a fresh feature update used
            # to crash the runtime with a non-causal-order exception. Skip the
            # replay before MTF/book/feature mutation and keep an explicit audit
            # event rather than silently mutating state twice.
            self.metrics["candle_replay_skips"] += 1
            self.trade_journal.write(
                "v3_candle_replay_skipped",
                {
                    "symbol": symbol,
                    "opened_at": candle.opened_at,
                    "closed_at": candle.closed_at,
                    "last_processed_opened_at": last_processed_opened_at,
                    "finalization_source": source,
                    "reason": "already_processed_feature_state",
                },
            )
            return False
        return True

    def _flush_decision_windows(self, now: datetime) -> None:
        for batch in self.windows.pop_ready(now=now):
            self._process_decision_window(batch)

    def _process_decision_window(self, batch: _DecisionWindowBatch) -> None:
        self.runtime_state_store.save_feature_engine(
            self.feature_engine,
            symbols=batch.completed_symbols,
        )
        self.runtime_state_store.save_inventory_book(
            self.book,
            asof=batch.closed_at,
        )

        self.metrics["decision_windows"] += 1
        market_states: dict[str, MarketState] = {}
        for symbol, feature in batch.features.items():
            snapshot = batch.snapshots.get(symbol)
            if snapshot is None:
                self._retain_reduce_only({symbol})
                continue
            quality_ok = bool(batch.quality.get(symbol, False))
            market_states[symbol] = feature.market_state(
                snapshot=snapshot,
                entry_allowed=(
                    quality_ok and self._operational_entry_allowed(symbol)
                ),
                quality_ok=quality_ok,
            )

        # Entirely separate from broker equity, executor gates and the active
        # book. Shadow failure must never affect the baseline strategy.
        if self.shadow_experiment is not None and self.shadow_experiment.disabled_reason is None:
            try:
                self._step_adaptive_shadow(batch, market_states)
            except Exception:
                self._disable_adaptive_shadow()

        equity_reference = self._current_run_equity or self._exit_planning_equity
        if equity_reference is None:
            self._process_equity_independent_reduce_only(market_states)
            self._record_maintenance_error(
                "equity_unavailable",
                "v3_equity_reference_unavailable",
                {
                    "reason": "new_risk_blocked_reduce_only_equity_independent_proof",
                    "closed_at": batch.closed_at,
                    "reduce_only_planning_mode": (
                        "equity_independent_proof"
                        if self.planner.equity_independent_exit_supported()
                        else "blocked"
                    ),
                },
            )
            self._record_incomplete_decision_window(batch)
            return
        self._clear_maintenance_error(
            "equity_unavailable",
            "v3_account_equity_recovered",
            {},
        )

        portfolio = self.book.portfolio(equity=equity_reference)
        free_slots = max(
            0,
            self.config.risk.max_inventories - portfolio.active_inventory_count,
        )

        for inventory in portfolio.inventories:
            market = market_states.get(inventory.symbol)
            if market is None or not market.quality_ok:
                self._retain_reduce_only({inventory.symbol})
                self._decision_reason_counts[
                    DecisionReason.MARKET_DATA_INVALID.value
                ] += 1
                continue

            decision = self.planner.plan_existing_inventory(
                market=market,
                portfolio=portfolio,
                allow_new_risk=market.entry_allowed,
            )
            self._apply_planned_decision(
                inventory.symbol,
                decision,
                allow_new_risk=market.entry_allowed,
                extra={"role": "active_inventory"},
            )

        candidates: list[ForagerCandidate] = []
        if free_slots > 0 and self._current_run_equity is not None:
            for symbol, market in market_states.items():
                if self.book.active_for_symbol(symbol) is not None:
                    continue
                feature = batch.features[symbol]
                candidates.append(
                    ForagerCandidate(
                        market=market,
                        forager_volatility=feature.forager_volatility,
                        ema_readiness=feature.ema_readiness,
                    )
                )

        ranked_candidates = self.forager.rank(candidates, limit=free_slots)
        selected_flat = {item.market.symbol for item in ranked_candidates}
        for ranked in ranked_candidates:
            decision = self.planner.plan_symbol(
                market=ranked.market,
                portfolio=portfolio,
            )
            self._apply_planned_decision(
                ranked.market.symbol,
                decision,
                allow_new_risk=ranked.market.entry_allowed,
                extra={
                    "role": "flat_forager",
                    "forager_score": ranked.score,
                },
            )

        for symbol in market_states:
            if (
                self.book.active_for_symbol(symbol) is None
                and symbol not in selected_flat
            ):
                self._replace_resting_intents(
                    symbol,
                    (),
                    reason="flat_not_selected",
                )
                self._clear_logged_decision(symbol)

        self._record_incomplete_decision_window(batch)

    def _disable_adaptive_shadow(self) -> None:
        if self.shadow_experiment is not None:
            self.shadow_experiment.disabled_reason = "shadow_exception"
        logger.exception("Adaptive shadow disabled; active RR5 continues unchanged")

    def _step_adaptive_shadow(self, batch, market_states) -> None:
        # Use the session of the closed M1, not whichever session is current
        # after a delayed decision window has been processed.
        asof = batch.closed_at
        # Shadow research uses the exchange calendar, including Thanksgiving
        # and early closes. No change to broker order/session authority.
        session = session_for_shadow_bar(AssetClass.EQUITY_US, asof)
        if session is None:
            return
        expected = {s for s in batch.expected_symbols
                    if self.asset_class_by_symbol.get(s) == AssetClass.EQUITY_US}
        if not expected:
            return
        markets = {}
        for symbol in expected:
            market = market_states.get(symbol)
            quote = batch.snapshots.get(symbol)
            if (market is None or quote is None or not market.quality_ok
                    or quote.received_at > asof or quote.timestamp >= asof):
                continue
            markets[symbol] = replace(market, entry_allowed=bool(
                asof < session.end_utc - timedelta(minutes=60)
                and self._transport_entry_allowed()
                and self.coordinator.entry_allowed(symbol)))
        self.shadow_experiment.step(
            asof=asof, session=session.key,
            session_start=session.start_utc,
            expected=expected, markets=markets, features=batch.features)

    def _process_equity_independent_reduce_only(
        self,
        market_states: Mapping[str, MarketState],
    ) -> None:
        self.metrics["equity_independent_exit_windows"] += 1
        # Losing the equity reference must revoke all pre-existing BUY/reentry
        # authority immediately. Otherwise a stale new-risk intent could survive
        # the outage and become executable on the first quote after equity
        # recovers, before the next completed decision window has recomputed it.
        self._retain_reduce_only(self.symbols)
        if not self.planner.equity_independent_exit_supported():
            return

        for inventory in self._active_inventories():
            market = market_states.get(inventory.symbol)
            if market is None or not market.quality_ok:
                # Without an authoritative strategy state, preserve the last
                # known reduce-only protection rather than replacing it from
                # degraded or missing data.
                self._retain_reduce_only({inventory.symbol})
                self._decision_reason_counts[
                    DecisionReason.MARKET_DATA_INVALID.value
                ] += 1
                continue
            decision = self.planner.plan_existing_inventory_without_equity(
                market=market,
                inventory=inventory,
            )
            # Resting intents are one-candle strategy objects. A fresh,
            # authoritative no-equity proof therefore replaces the prior exact
            # or proof intent even when the new result is empty. This prevents a
            # stale SELL from surviving a later candle that no longer proves an
            # exit under the frozen geometry.
            self._apply_planned_decision(
                inventory.symbol,
                decision,
                allow_new_risk=False,
                extra={
                    "role": "active_inventory",
                    "planning_mode": "equity_independent_proof",
                },
            )

    def _apply_planned_decision(
        self,
        symbol: str,
        decision: DecisionBatch,
        *,
        allow_new_risk: bool,
        extra: dict[str, object],
    ) -> None:
        intents = tuple(
            intent for intent in decision.intents
            if intent.reduce_only or allow_new_risk
        )
        self._replace_resting_intents(
            symbol,
            intents,
            reason="decision_window_replaced",
        )
        self.metrics["intents_planned"] += len(intents)
        self._journal_decision(symbol, decision, intents, extra=extra)

    def _record_incomplete_decision_window(
        self,
        batch: _DecisionWindowBatch,
    ) -> None:
        if not (
            batch.missing_symbols
            or batch.finalization_reason != "all_symbols_completed"
        ):
            return
        self.metrics["decision_windows_incomplete"] += 1
        self.trade_journal.write(
            "v3_decision_window_incomplete",
            {
                "closed_at": batch.closed_at,
                "expected_count": len(batch.expected_symbols),
                "completed_count": len(batch.completed_symbols),
                "missing_symbols": list(batch.missing_symbols),
                "finalization_reason": batch.finalization_reason,
            },
        )

    def _maybe_schedule_equity_refresh(
        self,
        monotonic_now: float,
        *,
        force: bool = False,
    ) -> None:
        if not force and monotonic_now - self._last_equity_monotonic < 30.0:
            return
        if self.maintenance_runner.has_pending_kind("v3_account_equity"):
            return
        self.maintenance_runner.submit(
            kind="v3_account_equity",
            operation=self.execution_broker.get_account_equity,
        )
        self._last_equity_monotonic = monotonic_now
        self.metrics["equity_refresh_attempts"] += 1

    def _run_position_fallback_if_due(
        self,
        now: datetime,
        monotonic_now: float,
    ) -> None:
        if (
            monotonic_now - self._last_fallback_monotonic
            < POSITION_FALLBACK_INTERVAL_SECONDS
        ):
            return
        expected = getattr(
            self.live_market_data,
            "executable_data_expected",
            None,
        )
        if callable(expected) and not expected():
            return
        symbols = [inventory.symbol for inventory in self._active_inventories()]
        if not symbols:
            return
        fallback = self.coordinator.position_fallback_symbols(
            symbols=symbols,
            now=now,
        )
        if (
            not fallback
            or self.maintenance_runner.has_pending_kind("v3_position_fallback")
        ):
            return
        self.maintenance_runner.submit(
            kind="v3_position_fallback",
            operation=lambda symbols=tuple(fallback): (
                self.rest_market_data.get_market_snapshots(list(symbols))
            ),
            context={"symbols": list(fallback)},
            lane=BrokerTaskLane.STANDARD,
        )
        self._last_fallback_monotonic = monotonic_now

    def _schedule_close_confirmation_checks(self, monotonic_now: float) -> None:
        if monotonic_now - self._last_close_confirmation_monotonic < 1.0:
            return
        self._last_close_confirmation_monotonic = monotonic_now
        self.executor.schedule_close_confirmation_checks(
            monotonic_now=monotonic_now,
        )

    def _drain_broker_tasks(self) -> None:
        resolved = self.executor.drain()
        if resolved:
            for intent_id in resolved:
                self.intent_book.resolve(intent_id)
            self.runtime_state_store.save_inventory_book(
                self.book,
                asof=datetime.now(UTC),
            )

        for completion in self.maintenance_runner.drain():
            if completion.kind == "v3_account_equity":
                equity = completion.value
                if (completion.error is None and not isinstance(equity, bool)
                        and isinstance(equity, (int, float))
                        and math.isfinite(equity) and equity > 0):
                    now = datetime.now(UTC)
                    source = self.execution_broker.account_equity_source
                    self.runtime_state_store.save_broker_equity(
                        value=equity, observed_at=now, source=source,
                    )
                    self._current_run_equity = float(equity)
                    self._exit_planning_equity = float(equity)
                    self._equity_observed_at, self._equity_source = now, source
                    self._observe_risk_limit_breaches(equity=float(equity), now=now)
                    if self.metrics["equity_consecutive_failures"]:
                        self.metrics["equity_refresh_recoveries"] += 1
                    self.metrics["equity_consecutive_failures"] = 0
                    self.metrics["equity_last_success_at"] = now
                    self.trade_journal.write("v3_account_equity_snapshot", {
                        "equity": equity, "source": source, "observed_at": now,
                    })
                    # Every UTC 30-min bucket receives an independently
                    # labelled broker-equity checkpoint. Gross estimates and
                    # unverified costs are not silently called net profits.
                    bucket = now.strftime("%Y-%m-%dT%H:") + (
                        "00" if now.minute < 30 else "30"
                    )
                    if bucket != self._last_economic_checkpoint_bucket:
                        # Production uses AnalysisJournal (a routing wrapper)
                        # whose write() returns None, not a success boolean.
                        # Observe its physical JsonlJournal writer instead.
                        physical_journal = getattr(
                            self.trade_journal, "trade_journal", self.trade_journal
                        )
                        writes_before = getattr(physical_journal, "written_count", None)
                        write_result = self.trade_journal.write("v3_economic_checkpoint", {
                            "observed_at": now, "equity": float(equity),
                            "equity_source": source,
                            "open_exposure_account_notional": sum(
                                inv.total_notional for inv in self._active_inventories()
                            ),
                            "active_inventory_count": len(self._active_inventories()),
                            "realized_net_pnl_status": "unverified_costs_and_fx",
                            "cash_flows_status": "not_attested_by_equity_endpoint",
                            "fee_basis": "broker_confirmed_per_fill_when_available",
                        })
                        writes_after = getattr(physical_journal, "written_count", None)
                        persisted = (
                            writes_after > writes_before
                            if isinstance(writes_before, int)
                            and isinstance(writes_after, int)
                            else write_result is not False
                        )
                        if persisted:
                            self._last_economic_checkpoint_bucket = bucket
                            self._last_failed_economic_checkpoint_bucket = None
                        elif bucket != self._last_failed_economic_checkpoint_bucket:
                            self._last_failed_economic_checkpoint_bucket = bucket
                            self.metrics["economic_checkpoint_write_failures"] += 1
                            logger.error("Economic checkpoint not persisted | bucket=%s", bucket)
                    self._clear_maintenance_error(
                        "equity_refresh", "v3_account_equity_recovered", {"equity": equity},
                    )
                else:
                    error = completion.error
                    error_type = (
                        type(error).__name__
                        if error is not None
                        else "InvalidEquityValue"
                    )
                    http_status = getattr(
                        getattr(error, "response", None),
                        "status_code",
                        None,
                    )
                    self.metrics["equity_refresh_failures"] += 1
                    self.metrics["equity_consecutive_failures"] += 1
                    self.metrics["equity_last_error_type"] = error_type
                    self.metrics["equity_last_error_http_status"] = http_status
                    self._record_maintenance_error(
                        "equity_refresh", "v3_account_equity_error",
                        {
                            "reason": "broker_equity_refresh_failed",
                            "error_type": error_type,
                            "http_status": http_status,
                        },
                    )
            elif completion.kind == "v3_position_fallback":
                # A late quote may finish during shutdown, after the mutation
                # lane has closed. It must not dispatch a new exit then.
                if not self._stop_requested:
                    self._handle_position_fallback_completion(completion)

    def _handle_position_fallback_completion(self, completion) -> None:
        symbols = list((completion.context or {}).get("symbols", []))
        if completion.error is not None:
            self.metrics["errors"] += 1
            self.coordinator.mark_fallback_failed(symbols)
            self._record_maintenance_error(
                "position_fallback",
                "v3_position_fallback_error",
                {
                    "symbols": symbols,
                    "error_type": type(completion.error).__name__,
                    "message": str(completion.error),
                },
            )
            return

        snapshots = completion.value or {}
        recovered: list[str] = []
        for symbol in symbols:
            snapshot = snapshots.get(symbol)
            if snapshot is None:
                continue
            validation = self.fallback_validator.validate(
                snapshot,
                self._market_data_quality_config(symbol),
                now=datetime.now(UTC),
            )
            if validation.status != MarketDataStatus.ACCEPTED:
                continue
            recovered.append(symbol)
            for intent in self.intent_book.triggered(snapshot):
                if self._stop_requested:
                    break
                if not intent.reduce_only:
                    continue
                if self.executor.schedule(intent, snapshot=snapshot):
                    self.intent_book.mark_dispatched(intent.intent_id)
                    self.metrics["orders_submitted"] += 1
                    self.trade_journal.write(
                        "v3_intent_triggered",
                        {
                            "intent_id": intent.intent_id,
                            "purpose": intent.purpose.value,
                            "symbol": intent.symbol,
                            "side": intent.side,
                            "reduce_only": True,
                            "source": "rest_fallback",
                        },
                    )

        if recovered:
            self.coordinator.mark_fallback_succeeded(recovered)
            self._clear_maintenance_error(
                "position_fallback",
                "v3_position_fallback_recovered",
                {"symbols": recovered},
            )

    def _restore_exit_planning_equity_reference(self) -> None:
        reference = self.runtime_state_store.load_broker_equity()
        if reference is not None:
            self._exit_planning_equity = reference.value
            self._equity_observed_at = reference.observed_at
            self._equity_source = reference.source

    def _refresh_sessions(self, now: datetime) -> None:
        decisions = {symbol: self._session_at(symbol, now) for symbol in self.symbols}
        transitions = []
        ended_keys = set()
        for symbol, decision in decisions.items():
            previous = self.session_decisions.get(symbol)
            old_key = previous.session_key if previous is not None else None
            if old_key != decision.session_key:
                # Flush the old session's final M1 before resetting its builder.
                self._finalize_symbol_candles(
                    symbol, _utc(now) + timedelta(seconds=CANDLE_CLOCK_GRACE_SECONDS),
                )
                transitions.append(symbol)
                if old_key is not None:
                    ended_keys.add(old_key)
        if transitions:
            # Other sessions may share the closing minute. Finalize their due
            # candles before checking windows, and use the real clock for the
            # decision grace: ending EU must not expire an active US window.
            for symbol in self.symbols:
                if symbol not in transitions:
                    self._finalize_symbol_candles(symbol, now)
            self._flush_decision_windows(now)
        for symbol in transitions:
            self.candle_builders[symbol].reset()
            self.multi_timeframe_service.reset_symbol(symbol, clear_history=False)
            self.market_data_validator.reset_symbol(symbol)
            self.fallback_validator.reset_symbol(symbol)
            self.coordinator.reset_symbol(symbol, now=now)
            # A final candle can still be waiting for a symbol in another
            # session. Keep its frozen feature in the pending window until the
            # shared window completes or its real grace period expires.
            if self.research_pipeline is not None:
                self.research_pipeline.reset_symbol(symbol)
            self.latest_snapshots.pop(symbol, None)
            self.latest_features.pop(symbol, None)
            self._last_session_snapshots.pop(symbol, None)
            self._retain_reduce_only({symbol})
            self._clear_logged_decision(symbol)
            self.metrics["session_transitions"] += 1
        for session_key in ended_keys:
            self.market_context_service.reset_session(session_key)
        set_data_expected = getattr(
            self.live_market_data,
            "set_data_expected",
            None,
        )
        if callable(set_data_expected):
            set_data_expected(
                any(decision.session_active for decision in decisions.values())
            )
        for symbol, decision in decisions.items():
            previous = self.session_decisions.get(symbol)
            self.session_decisions[symbol] = decision
            if (decision.reason == YEAR_END_NEW_RISK_BLACKOUT
                    and (previous is None or previous.reason != YEAR_END_NEW_RISK_BLACKOUT)):
                self._retain_reduce_only({symbol})
            if previous is None or previous.state_signature() != decision.state_signature():
                self.trade_journal.write("v3_session_state", {
                    "symbol": symbol,
                    "session_key": decision.session_key,
                    "session_start_utc": (
                        _utc(decision.session_start_time) if decision.session_start_time else None
                    ),
                    "session_end_utc": (
                        _utc(decision.session_end_time) if decision.session_end_time else None
                    ),
                    "source_reason": decision.reason,
                    **self._symbol_risk_authority(symbol),
                    "v3_force_close_at_session_end": False,
                })

    def _expected_symbols_at(self, asof: datetime) -> set[str]:
        result: set[str] = set()
        for symbol in self.symbols:
            asset_class = self.asset_class_by_symbol[symbol]
            decision = self.trading_session_service.evaluate(
                asset_class=asset_class,
                now=asof,
            )
            if decision.session_active:
                result.add(symbol)
        return result

    def _entry_quote_fresh(self, snapshot: MarketSnapshot, *, now: datetime) -> bool:
        """Alpaca BUYs require an actually recent broker quote and local delivery.

        Test/replay clocks older than 5 minutes use their explicit now instead
        of mixing historical market timestamps with the real wall clock.
        This is an entry-authority gate; reduce-only exits stay independent.
        eToro/research feeds without this transport bound remain unchanged.
        """
        max_age = getattr(self.live_market_data, "max_entry_quote_age_seconds", None)
        if max_age is None:
            return True
        wall_now = datetime.now(UTC)
        replay_clock = _utc(now)
        live = abs((wall_now - replay_clock).total_seconds()) <= 300
        reference = wall_now if live else replay_clock
        exchange_age = (reference - _utc(snapshot.timestamp)).total_seconds()
        receive_age = (reference - _utc(snapshot.received_at)).total_seconds()
        return (
            -1.0 <= exchange_age <= max_age
            and (not live or -1.0 <= receive_age <= max_age)
        )

    def _operational_entry_allowed(self, symbol: str) -> bool:
        session = self.session_decisions.get(symbol)
        return bool(
            not self._stop_requested
            and session is not None
            and getattr(session, "session_active", False)
            and getattr(session, "new_entries_allowed", False)
            and self._current_run_equity is not None
            and self._transport_entry_allowed()
            and self.coordinator.entry_allowed(symbol)
            and self.executor.new_risk_allowed
        )

    def _open_dispatch_block_reason(self, symbol: str, quote_at: datetime, now: datetime) -> str | None:
        # Only the actual runtime bootstrap opts in. Historical/research
        # session service and fake/test runtimes without the guard are unchanged.
        service = self.trading_session_service
        if not getattr(service, "year_end_entry_guard", False):
            return None
        if symbol not in self.asset_class_by_symbol:
            return "entry_session_unknown_symbol"
        if quote_at.tzinfo is None or now.tzinfo is None:
            return "entry_session_unqualified_timestamp"
        decision = self._session_at(symbol, now)
        if not decision.session_active or not decision.new_entries_allowed:
            return decision.reason
        quote_session = self._session_at(symbol, quote_at)
        if (not quote_session.session_active or not quote_session.new_entries_allowed
                or quote_session.session_key != decision.session_key
                or quote_at > now):
            return "entry_session_quote_not_current"
        if self._stop_requested:
            return "runtime_stopping"
        return None

    def _transport_entry_allowed(self) -> bool:
        if not self.live_market_data.requires_websocket_health:
            return True
        executable = getattr(self.live_market_data, "executable_connection_healthy", None)
        if callable(executable):
            return bool(executable())
        return self.live_market_data.connection_healthy()

    def _symbol_risk_authority(self, symbol: str) -> dict[str, object]:
        session = self.session_decisions.get(symbol)
        checks = {
            "runtime_accepting_orders": not self._stop_requested,
            "session_active": bool(session and session.session_active),
            "session_new_entries_allowed": bool(session and session.new_entries_allowed),
            "market_data_entry_allowed": bool(self.coordinator.entry_allowed(symbol)),
            "market_data_transport_healthy": self._transport_entry_allowed(),
            "current_run_equity_available": self._current_run_equity is not None,
            "executor_new_risk_allowed": self.executor.new_risk_allowed,
        }
        blockers = [name for name, allowed in checks.items() if not allowed]
        if self.executor.halted_reason:
            blockers.append(self.executor.halted_reason)
        return {**checks, "v3_new_risk_allowed": all(checks.values()),
                "new_risk_blockers": blockers}

    def _risk_authority_snapshot(self) -> dict[str, object]:
        by_symbol = {symbol: self._symbol_risk_authority(symbol) for symbol in self.symbols}
        combined = any(value["v3_new_risk_allowed"] for value in by_symbol.values())
        equity_reference_available = (
            self._current_run_equity is not None
            or self._exit_planning_equity is not None
        )
        proof_supported = self.planner.equity_independent_exit_supported()
        if equity_reference_available:
            reduce_only_mode = "equity_reference"
        elif proof_supported:
            reduce_only_mode = "equity_independent_proof"
        else:
            reduce_only_mode = "blocked"
        return {
            "session_active": any(value["session_active"] for value in by_symbol.values()),
            "session_new_entries_allowed": any(value["session_new_entries_allowed"] for value in by_symbol.values()),
            "current_run_equity_available": self._current_run_equity is not None,
            "executor_new_risk_allowed": self.executor.new_risk_allowed,
            "v3_new_risk_allowed": combined,
            "new_risk_allowed": combined,
            "new_risk_blockers": {symbol: value["new_risk_blockers"] for symbol, value in by_symbol.items()},
            "risk_authority_by_symbol": by_symbol,
            "exit_planning_equity": self._exit_planning_equity,
            "equity_reference_source": self._equity_source,
            "equity_reference_observed_at": self._equity_observed_at,
            "reduce_only_planning_mode": reduce_only_mode,
            "reduce_only_planning_blocker": (
                "reduce_only_planning_blocked_no_equity_reference"
                if reduce_only_mode == "blocked" else None
            ),
        }

    def _active_inventories(self):
        return tuple(
            inventory
            for inventory in self.book.inventories
            if inventory.total_units > 0
        )

    def _retain_reduce_only(self, symbols) -> None:
        symbol_set = {str(symbol).strip().upper() for symbol in symbols}
        by_symbol: dict[str, list[OrderIntent]] = {}
        for intent in self.intent_book.snapshot():
            if intent.symbol in symbol_set and intent.reduce_only:
                by_symbol.setdefault(intent.symbol, []).append(intent)
        for symbol in symbol_set:
            self._replace_resting_intents(
                symbol,
                tuple(by_symbol.get(symbol, ())),
                reason="new_risk_authority_revoked",
            )

    def _replace_resting_intents(
        self,
        symbol: str,
        intents: tuple[OrderIntent, ...],
        *,
        reason: str,
    ) -> None:
        change = self.intent_book.replace_symbol(symbol, intents)
        for observation in change.removed:
            intent = observation.intent
            if intent.limit_price is None:
                continue
            self.trade_journal.write(
                "v3_resting_intent_expired",
                {
                    **self._resting_intent_payload(intent),
                    **self._resting_observation_payload(observation),
                    "expiration_reason": reason,
                },
            )
        for intent in change.added:
            if intent.limit_price is None:
                continue
            self.trade_journal.write(
                "v3_resting_intent_created",
                {
                    **self._resting_intent_payload(intent),
                    "creation_reason": reason,
                },
            )

    @staticmethod
    def _resting_intent_payload(intent: OrderIntent) -> dict[str, object]:
        return {
            "intent_id": intent.intent_id,
            "purpose": intent.purpose.value,
            "symbol": intent.symbol,
            "side": intent.side,
            "limit_price": intent.limit_price,
            "reduce_only": intent.reduce_only,
            "created_at": intent.created_at,
        }

    @staticmethod
    def _resting_observation_payload(
        observation: RestingIntentObservation,
    ) -> dict[str, object]:
        return {
            "observed_quote_count": observation.quote_count,
            "max_bid_while_active": observation.max_bid,
            "min_ask_while_active": observation.min_ask,
            "first_quote_at": observation.first_quote_at,
            "last_quote_at": observation.last_quote_at,
            "first_crossed_at": observation.first_crossed_at,
            "first_crossing_price": observation.first_crossing_price,
            "closest_distance_bp": observation.closest_distance_bp,
        }

    def _journal_decision(
        self,
        symbol: str,
        decision: DecisionBatch,
        intents: tuple[OrderIntent, ...],
        *,
        extra: dict | None = None,
    ) -> None:
        reasons = tuple(item.reason for item in decision.decisions)
        for reason in reasons:
            self._decision_reason_counts[reason.value] += 1

        material = bool(intents) or any(
            reason in _MATERIAL_DECISION_REASONS for reason in reasons
        )
        if not material:
            self._clear_logged_decision(symbol)
            return

        signature = (
            tuple(reason.value for reason in reasons),
            tuple(
                (
                    intent.purpose.value,
                    intent.side,
                    round(intent.notional, 4),
                    (
                        None
                        if intent.limit_price is None
                        else round(intent.limit_price, 8)
                    ),
                    intent.reduce_only,
                )
                for intent in intents
            ),
            tuple(sorted((extra or {}).items())),
        )
        if self._last_logged_decision_signature.get(symbol) == signature:
            return
        self._last_logged_decision_signature[symbol] = signature

        self.trade_journal.write(
            "v3_inventory_decision",
            {
                "symbol": symbol,
                "decisions": [
                    {
                        "reason": item.reason.value,
                        "detail": dict(item.detail),
                        "asof": item.asof,
                    }
                    for item in decision.decisions
                ],
                "intents": [
                    {
                        "intent_id": intent.intent_id,
                        "purpose": intent.purpose.value,
                        "side": intent.side,
                        "notional": intent.notional,
                        "limit_price": intent.limit_price,
                        "reduce_only": intent.reduce_only,
                        "expected_gross_capture": intent.expected_gross_capture,
                        "estimated_cost": (
                            intent.cost_estimate.total
                            if intent.cost_estimate is not None
                            else None
                        ),
                    }
                    for intent in intents
                ],
                **(extra or {}),
            },
        )

    def _clear_logged_decision(self, symbol: str) -> None:
        if self._last_logged_decision_signature.pop(symbol, None) is None:
            return
        self.trade_journal.write(
            "v3_inventory_decision_cleared",
            {"symbol": symbol},
        )

    def _record_market_quality_transition(
        self,
        *,
        symbol: str,
        source: MarketDataSource,
        status: MarketDataStatus,
        reasons: tuple[str, ...],
    ) -> None:
        # Only the journal record is coalesced; the quality validator and
        # new-risk gate have already rejected this market snapshot.
        observer = getattr(self, "_quality_coalescer", None)
        if observer is None:
            observer = self._quality_coalescer = QualityFlapCoalescer()
        event = observer.invalid(symbol=symbol, source=source.value,
                                 status=status.value, reasons=reasons)
        if event is not None:
            self.trade_journal.write(*event)

    def _record_market_quality_recovery(
        self,
        *,
        symbol: str,
        source: MarketDataSource,
    ) -> None:
        observer = getattr(self, "_quality_coalescer", None)
        if observer is None:
            observer = self._quality_coalescer = QualityFlapCoalescer()
        event = observer.recovery(symbol=symbol, source=source.value)
        if event is not None:
            self.trade_journal.write(*event)

    def _record_maintenance_error(
        self,
        key: str,
        event_type: str,
        payload: dict,
    ) -> None:
        if key in self._maintenance_errors:
            return
        self._maintenance_errors.add(key)
        self.trade_journal.write(event_type, payload)

    def _clear_maintenance_error(
        self,
        key: str,
        event_type: str,
        payload: dict,
    ) -> None:
        if key not in self._maintenance_errors:
            return
        self._maintenance_errors.discard(key)
        self.trade_journal.write(event_type, payload)

    def _journal_budget_metrics(self) -> dict[str, object]:
        return {
            "trades": self.trade_journal.trade_journal.budget_metrics(),
            "market": {
                **self.market_journal.journal.budget_metrics(),
                "sampled_out_count": self.market_journal.sampled_out_count,
                "budget_suppressed_count": self.market_journal.budget_suppressed_count,
                "budget_exhausted": self.market_journal.budget_exhausted,
            },
            "candles": {
                **self.candle_journal.journal.budget_metrics(),
                "sampled_out_count": self.candle_journal.sampled_out_count,
                "budget_suppressed_count": self.candle_journal.budget_suppressed_count,
                "budget_exhausted": self.candle_journal.budget_exhausted,
            },
        }

    def _observe_risk_limit_breaches(self, *, equity: float, now: datetime) -> None:
        """Detect already-over-budget holdings independently of new BUY crosses.

        A historic broker exposure cannot be erased by changing the book.
        Alert on transitions; keep reduce-only exits and all previous evidence.
        """
        if not math.isfinite(equity) or equity <= 0:
            return
        portfolio = self.book.portfolio(equity=equity)
        symbol_limits = self.config.risk.max_symbol_exposure_pct
        aggregate_limit = self.config.risk.max_portfolio_exposure_pct
        breached_symbols = tuple(sorted(
            inventory.symbol for inventory in portfolio.inventories
            if inventory.total_notional / equity > symbol_limits + 1e-9
        ))
        aggregate_exposure = sum(
            inv.total_notional for inv in portfolio.inventories
        ) / equity
        signature = breached_symbols + (
            ("PORTFOLIO",) if aggregate_exposure > aggregate_limit + 1e-9 else ()
        )
        if signature == self._last_risk_breach_signature:
            return
        previous = self._last_risk_breach_signature
        self._last_risk_breach_signature = signature
        self.metrics["risk_limit_breach_transitions"] += 1
        event_type = "v3_risk_limit_breach" if signature else "v3_risk_limit_recovered"
        payload = {
            "observed_at": now, "equity": equity,
            "symbols_over_cap": breached_symbols,
            "portfolio_exposure_pct": aggregate_exposure,
            "symbol_cap_pct": symbol_limits,
            "portfolio_cap_pct": aggregate_limit,
            "previous_breaches": previous,
            "global_new_risk_blocked": "PORTFOLIO" in signature,
            "new_risk_blocked_symbols": breached_symbols,
            "automatic_close_requested": False,
        }
        self.trade_journal.write(event_type, payload)
        if signature:
            logger.warning(
                "V3 exposure already beyond configured risk caps | %s", payload
            )

    def _adaptive_shadow_metrics(self):
        if self.shadow_experiment is None:
            return None
        try:
            return self.shadow_experiment.metrics()
        except Exception:
            self._disable_adaptive_shadow()
            return {"status": "disabled", "disabled_reason": "metrics_exception"}

    def _heartbeat_metrics(self) -> dict[str, object]:
        inventory_observability = []
        observed_at = datetime.now(UTC)
        for inventory in self._active_inventories():
            latest = self.latest_snapshots.get(inventory.symbol)
            bid = latest.bid if latest is not None else None
            resting_exits = [
                intent for intent in self.intent_book.snapshot()
                if intent.symbol == inventory.symbol
                and intent.side.upper() == "SELL"
                and intent.limit_price is not None
            ]
            inventory_observability.append({
                "symbol": inventory.symbol,
                "inventory_id": inventory.inventory_id,
                "age_hours": round(max(0.0, (observed_at - inventory.opened_at).total_seconds()) / 3600, 2),
                "entry_fill_count": inventory.entry_fill_count,
                "profit_exit_fill_count": inventory.profit_exit_fill_count,
                "units": inventory.total_units,
                "account_notional": inventory.total_notional,
                "average_entry_price": inventory.average_entry_price,
                "last_bid": bid,
                "active_resting_sell_limits": sorted(float(intent.limit_price)
                                                      for intent in resting_exits),
                "resting_sell_required_bid_improvement_bp": (
                    min((float(intent.limit_price) / bid - 1.0) * 10_000
                        for intent in resting_exits)
                    if bid is not None and bid > 0 and resting_exits else None
                ),
                "unrealized_price_units_proxy": (
                    (bid - inventory.average_entry_price) * inventory.total_units
                    if bid is not None else None
                ),
                "mfe_pct": inventory.mfe_pct,
                "mae_pct": inventory.mae_pct,
                "trailing_max_since_open": inventory.trailing_max_since_open,
                "trailing_min_since_max": inventory.trailing_min_since_max,
                "entry_economics_resolved": inventory.economics_resolved,
            })
        return {
            "active_inventory_observability": inventory_observability,
            "adaptive_shadow": self._adaptive_shadow_metrics(),
            "market_quality_coalescing": self._quality_coalescer.metrics(),
            **self.metrics,
            "decision_reason_counts": dict(
                sorted(self._decision_reason_counts.items())
            ),
            "market_data_coordinator": dict(self.coordinator.metrics),
            "market_data_transport": self.live_market_data.diagnostics(),
            "broker_confirmation": self.executor.confirmation_metrics(),
            "entry_risk_rejections_by_reason": dict(
                self.executor._entry_risk_rejection_counts
            ),
            "journal_budget": self._journal_budget_metrics(),
            "stop_reason": self.stop_reason,
            **self._risk_authority_snapshot(),
            "pending_close_confirmations": self.executor.pending_close_confirmation_snapshot(),
            "risk_halt_reason": self.executor.halted_reason,
        }

    def _market_data_quality_config(self, symbol: str):
        if symbol in self.asset_class_by_symbol:
            return self.instrument_registry.config_for(symbol).market_data_quality
        asset_class = self.context_asset_classes[symbol]
        return self.instrument_registry.instrument_configs[
            asset_class
        ].market_data_quality

    def _emit_due_research_state(self, now: datetime) -> None:
        if self.research_pipeline is None:
            return
        cadence = self.research_pipeline.sampling_cadence_minutes
        eligible = _utc(now) - timedelta(
            seconds=CANDLE_CLOCK_GRACE_SECONDS
        )
        minute = eligible.minute - eligible.minute % cadence
        boundary = eligible.replace(
            minute=minute,
            second=0,
            microsecond=0,
        )
        if boundary == self._last_research_boundary:
            return
        self._last_research_boundary = boundary
        try:
            self.research_pipeline.emit_boundary(
                symbols=self.symbols,
                state_at=boundary,
                session_decisions=self.session_decisions,
            )
        except Exception:
            self.metrics["errors"] += 1
            logger.exception("V3 research boundary failed")


def _utc(value: datetime) -> datetime:
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)
