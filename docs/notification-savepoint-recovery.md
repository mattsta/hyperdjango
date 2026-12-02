# Preserve caller-owned savepoint recovery after SQL errors

Date: 2026-09-10. Base revision: c966fb4.

Mesh's notification audit found that pg/conn.zig handled ReadyForQuery transaction status E by sending
an unsolicited full ROLLBACK. An error inside a nested database transaction therefore destroyed the
outer transaction before Python could issue ROLLBACK TO SAVEPOINT. A best-effort notification failure
could silently discard its authoritative outer write.

The native connection now tracks transaction_failed separately from protocol/connection failure.
PostgreSQL remains authoritative for rejecting ordinary statements in an aborted transaction; the
caller can recover with ROLLBACK TO SAVEPOINT or ROLLBACK. Pool.release still replaces non-idle returned
connections. No automatic recovery is added at the application layer.

Validated from the Mesh checkout through python3 tools/dev.py server-build and server-test. The final
suite passed 2,248 assertions in 27 modules, including 89 notification regressions and SQL-error
savepoint recovery under thread-owned and multiplexed async transactions. The full hyperdjango suite
was not executed in this task. Durable evidence and exact logs are in the sibling Mesh checkout's
report at `docs/planning/FEATURE-AUDIT-2026-09-10-DELIVERY.md` (outside this repository).

The framework source and rebuilt native runtime must accompany the Mesh rollout. The source fix and
this evidence record are committed together; no running production service was restarted or deployed.
