# Temporary year-end new-risk restriction (2026–2027)

The V3 runtime's regular-session service previously excluded weekends but did
not account for holiday closures or reduced hours. This is a bounded safety
mitigation, **not** an exchange calendar or an assertion of broker tradability.

- US equities: no new BUY/reentry on Dec 24/25 2026 or Jan 1 2027, New York date.
- EU equities: additionally Dec 28/31 2026, Paris date. This is deliberately
  conservative across an asset class whose exact venue/product-hours mapping
  is not available here. Milan/Oslo and Dublin have different holidays.
- The full day is blocked even when a morning session would be tradable.
  The dates are explicit, not recurring, and the safeguard does not cover
  subsequent holidays, arbitrary suspensions or broker-specific calendar changes.
- Normal session boundaries, observation, shadow, reduce-only SELLs and the V3
  no-forced-liquidation contract stay unchanged. A runtime may still expect
  market data during the nominal session when the exchange is closed; do not
  interpret missing/closed-session diagnostics as a verified market outage.
- The actual main runtime opts in; historical/default session service does
  not. The run manifest records the explicit blackout dates. Historical replay
  of the runtime's exact new-risk decisions would need to consume that policy.
- Before a BUY reservation and again immediately before invoking the broker
  method, check current wall-clock session and quote session identity. If the
  queued operation is locally blocked, durably record ORDER_SUBMISSION_FAILED
  with source=local_pre_broker_dispatch_guard and broker_call_attempted=false,
  then release the reservation. An actual attempted broker call is never
  classified by this local proof. Broker request delays/retries/venue status
  are not covered by this final local check.

Sources: [NYSE holidays and trading hours](https://www.nyse.com/trade/hours-calendars),
[Nasdaq UTP reminder](https://www.nasdaqtrader.com/TraderNews.aspx?id=UTP2026-37),
[Euronext market calendars](https://www.euronext.com/en/trading/trading-hours-holidays).

A durable solution needs verified per-instrument exchange and broker execution
sessions, explicit freshness and expiry, fail-closed new-risk authority and
independent collection/protective exits. No change to strategy thresholds or
risk limits, deployment workflows or account modes is intended.
