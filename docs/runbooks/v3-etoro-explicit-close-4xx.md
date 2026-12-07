# eToro DEMO — explicit broker CLOSE 4xx quarantine

## Incident and verified scope

Archive `-9` (7 Dec 2026) captured **150** explicitly rejected HTTP 400
partial-close submissions between 08:03 and 11:02 UTC on Volkswagen
`VOW3.DE`, broker leg `3653920403`. Requested units
`3.94087848`, preceding broker-leg units `4.691522`, with
`full_close=false`. The **actual reason** for eToro's refusal was not in
the audit logs. Do not claim it was precision, volume, market hours,
or market holidays without independent broker evidence.

## New safety behavior

- A *confirmed eToro broker* terminal 4xx response (not 408/409/425/429)
  is durably journaled as `CLOSE_SUBMISSION_FAILED`, now with sanitized
  numeric HTTP status and `broker_explicit_rejection=true`.
- On the first such explicit refusal, quarantine that **position ID**,
  across new profit-exit intent IDs and process restarts. On upgrade,
  legacy `ClosePositionRejectedError ...status=400` events in SQLite
  are replayed into the guard, so **VOW3.DE is blocked before a new POST**.
- Freeze further BUY risk on the affected broker while the leg still
  exists. Other independent `reduce_only` exits still work. Never
  execute a partial pro-rata close of only the unblocked legs.
- No fabricated EXIT_FILLED, no auto force-full-close, no deletion of
  broker positions or event history, no change to 84% profit-exit target.
- The heartbeats expose
  `explicit_close_rejection_quarantine.blocked_legs`,
  `blocked_leg_count` and `suppressed_plans`.
- **Alpaca and paper are unchanged.** Their local/pre-submit rejections
  do not use eToro's quarantine semantics. An ambiguous timeout or
  408/409/425/429 goes through the existing read-only confirmation path,
  never a blind POST retry.

## Operator diagnosis and explicit restart-safe acknowledgment

1. Investigate eToro's precise HTTP 400 cause, including the actual
   request payload, broker response/error code via approved internal
   diagnostic access, account permissions, minimum notional, remaining
   partial units, and broker position status. Do not assume one cause.
2. Before maintenance, verify independently whether the position is
   still open. **Never infer successful execution from a 400.**
3. Stop the eToro DEMO container. Maintain the existing data volume.
   The command requires an exclusive `RuntimeStorageScope` lock and
   refuses concurrent runtime access.
4. From the same configured deployment environment, use **freshly
   confirmed** broker units (do not reuse units from the 7 Dec audit):
   
   ```bash
   python -m scripts.ack_etoro_close_rejection \\
     --position-id <BROKER_POSITION_ID> \\
     --expected-units <LATEST_VERIFIED_UNITS> \\
     --reason "Observed broker rejection corrected; details in incident ticket"
   ```

   Default is read-only dry run; broker GET units, current ledger quantity,
   and outstanding rejection must agree within existing broker precision.
5. After independent remediation and explicit operator approval, repeat
   with `--apply`. This appends
   `CLOSE_REJECTION_OPERATOR_ACKNOWLEDGED` under optimistic ledger
   concurrency, without executing any broker mutation.
6. Restart DEMO, observe the startup reconciliation and the very next
   attempted close. Another 4xx will quarantine the leg again. Do not
   repeatedly acknowledge without addressing the cause.

If broker units do not match, if confirmation outcome is uncertain, or
if the actual cause remains unknown, DO NOT acknowledge. Use the existing
manual broker reconciliation incident process instead.

## Research cohort

The Adaptive shadow session-age correction creates a clean v2 checkpoint
in `data/shadow/adaptive_rr5_v2/state.json`. The faulty v1 checkpoint is
preserved, and v1 historical P/L must not be joined to v2 as a single
continuously validated experiment. No active strategy threshold is changed.
