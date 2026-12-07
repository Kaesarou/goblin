# Adaptive RR5 — prospective research v1

Two isolated virtual portfolios receive the same accepted US equity M1 decision
quotes: frozen RR5 ETORO5 and INVENTORY_ADAPTIVE_RR5_V1. No broker, executor,
real order, real SQLite state, risk authority, or real order intent book is
passed to the experiment. Active RR5 remains unchanged. Both demo brokers enable
the experiment by default, paper/live do not. An exception disables shadow for
the current runtime, not trading.

## Experimental assumptions (not calibrated)

- Each arm starts flat at USD 100,000 **only when no broker-scoped shadow
  checkpoint exists**. Subsequent restarts restore both arms, pending intents,
  trailing history and regime; invalid/mismatched snapshots disable shadow
  instead of silently reinitializing. Existing demo positions are not
  imported into either arm. EU/crypto remain excluded pending currency checks.
- Fills use the next consecutive accepted M1 decision quote, ask for buys and
  bid for sells. No intraminute fills, no bridging missing minutes or overnight
  gaps. This intentionally conservative proxy is not execution parity.
- Same RR5 planner/forager and 5 slots, 5 fills, 4%/15% principal caps in both
  arms; fill-time caps use marked equity including immediate spread and fees.
  $10 entry/dust proxy for both, not an authoritative broker minimum. RR5
  profit exits have precedence except at hard experimental age expiry.
- Costs use broker research schedule (eToro $1 per entry or per physical
  simulated close leg, Alpaca $0); not broker-confirmed fees. No latency,
  slippage, market impact, financing, or taxes modeled beyond quoted spread.
- Market regime uses return from the first observed quote of the US session,
  15-minute benchmark momentum, and positive-return breadth of the configured
  US watchlist. Require 60% coverage and at least 5 valid symbols. Stress:
  benchmark <= -1.5% and breadth <=25%; bearish: <=-0.5% and breadth <=40%.
  Non-stress transitions require 3 consecutive windows. Unknown blocks adaptive
  entries and reinforces; stress blocks both; bearish blocks both. Recovery
  requires observed rebound momentum and breadth; not an AI-bubble predictor.
- Age counts observed US session transitions since initial fill, not calendar
  days or guaranteed complete exchange sessions. No reset on reinforcement.
  At 5 transitions stale: block reinforces; stress can once reduce 50%;
  rotation may close a losing stale inventory when all slots occupied and a
  ranked alternative has readiness <=0 and a positive RR5 gross-capture proxy
  after estimated costs including incumbent exit fees. It does NOT predict
  superior return. At 10 transitions schedule full risk exit. A risk-closed
  symbol cannot reopen in the same observed session. Rotation waits for an
  actual simulated sell before planning fresh risk. Cash is permitted.
- Sector limit: two inventories per sector, unknowns grouped conservatively.
  Partial static sector map, explicitly not a validated factor model.

## Evidence and replay

`adaptive_shadow.jsonl.gz` is per run, capped at 32 MiB with 1 GiB minimum free
disk reserve; logs are reset by deployment policy. It records regime/lifecycle
transitions, fills, rotation proposals and five-minute equity/age/exposure
checkpoints. Heartbeats include both arms and suppression/failure counts.
Mark-to-bid equity includes unrealized P/L. Stale marks are identified and block
new exposure. Capital-time and saturation are observed-window estimates, not
wall-clock totals. A full simulation on historical archives must feed the same
ShadowExperiment.step and observe_benchmark methods in chronological order
with the original decision/receive timestamps. No historical experiment or
statistical validation is claimed by this implementation.
Compare baseline/adaptive only on the same run/same broker, then examine
robustness across brokers and sessions. Do not promote to order authority.


## Integrity correction (PR #133)

The shadow-only exchange schedule rejects US/Paris holidays and US/Paris
shortened-session bars. Live RR5 session authority remains unchanged.
The calendar is curated/explicit; unsupported years fail closed and
unscheduled exchange suspensions are NOT represented. Review each year
against official calendars before enabling new dates.

Per-arm equity and unrealized P/L are labelled VERIFIED only when all held
symbols have a bid in the same decision window. ESTIMATED (up to 2-minute
carry) and UNAVAILABLE (older/missing marks) are diagnostic only. Missing
marks never grant new simulated exposure. Drawdown uses verified windows
only; it is a sampling bound, not an observed-path maximum.


## Persistence and restart

The runtime lease protects a broker-scoped atomic JSON snapshot in
`data/shadow/adaptive_rr5_v1/state.json` (relative to its dedicated database
parent), **outside** `data/logs`; normal log-reset deployments do not touch it.
The state has version, SHA-256 integrity digest, broker/universe/strategy/cost
and calendar fingerprint. The entire two-arm simulation persists after each
observed M1 decision, including hanging intents and market/regime context.
No SQLite/broker ledger tables are changed. A corrupted state or changed
universe fails closed for shadow and records an explicit startup diagnostic;
RR5 broker processing remains independently active.
Session age counts real verified market sessions between successive observed
market days, even if a broker missed an intermediate day.

First deployment of this PR creates a NEW state because previous versions did
not checkpoint shadow. Comparisons before that deployment are separate cohorts.


## Shadow session aging correction (candidate v2)

The initial release of shadow aging had an ordering bug: the session key was
assigned before computing the exchange-calendar gap, leaving every inventory's
age at zero. The corrected engine computes and validates the transition from
the **previous** key/date, then mutates state once. Weekends and holidays do
not age an inventory, abbreviated exchange sessions count exactly once, and
missing observed market days are included in age. A reinforcement does not
reset the first-entry age.

To avoid mixing invalid pre-fix measurements with valid measurements, checkpoint
schema and path advance to `shadow/adaptive_rr5_v2/state.json`. The old
`adaptive_rr5_v1/state.json` remains untouched for audit; the v2 arms start
flat at 100,000 USD exactly once, then resume normally from their v2 checkpoint.
Do not splice the two cohorts into one performance series.
