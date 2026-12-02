# Jobs: running at scale

Reference workload throughout: **1,000,000 jobs/hour** — about 278/second
sustained. Every number below was measured on this schema, not estimated. Where
something is a projection from a smaller measurement, it says so.

The short version: write throughput has **~25× headroom** at this target
on the host it was last measured on (6,823 jobs/s in production shape, see
below) and had ~125× on the host it was first measured on (34,671 jobs/s).
What a `NOTIFY` on the commit path costs is the length of a commit — see [Why
NOTIFY set the ceiling](#why-notify-set-the-ceiling), which is worth reading
before tuning anything, because the fix is the opposite of the obvious one.

What breaks first is now unambiguously everything that has to read or retain
the _accumulated_ table, not the writes.

Every number here is reproducible with `hyper jobs bench` — see [Reproducing
these numbers](#reproducing-these-numbers). They are not hand-measurements.

**Where the current numbers come from.** One run of each `hyper jobs bench`
arm on 2026-11-07, on a 10-core macOS host shared with other work (1-minute
load average 6–16 during the runs, recorded beside each table), against
PostgreSQL 18.3 configured with `fsync = off`, `synchronous_commit = off` and
`full_page_writes = off` — a server whose commits do not wait for the disk,
which matters below. Python 3.15t, the native extension in ReleaseFast. The
concurrent arms hold one connection per flow and open their timed window only
once every flow is started (see [Reproducing these
numbers](#reproducing-these-numbers)). Read every rate to one significant
figure and against its own spread; the ratios are the part that travels.
Figures quoted as "when first measured" are the earlier host's, kept where a
decision below was argued from them.

---

## What one job costs

| Per job                                             | Count                        | At 278 jobs/s                      |
| --------------------------------------------------- | ---------------------------- | ---------------------------------- |
| `jorb` row writes (insert + claim + run + terminal) | 4                            | ~1,100 writes/s                    |
| `jorb_history` rows (trigger, one per transition)   | 4                            | ~1,100 inserts/s, **96M rows/day** |
| Notifications emitted                               | **0** unobserved, 2 observed | ~0/s (was ~1,390/s)                |
| `jorb_step` rows                                    | 1 per `step()` call          | workload-dependent                 |

### Measuring enqueue honestly

How you measure this changes the answer **several times over** (6× when first
measured, 7.5× on 2026-11-07), so it is worth being precise
about what production actually does: each job is enqueued in **its own
transaction**, and many clients do so **concurrently**.

```
                                                    2026-11-07       first measured
one bulk transaction, 20k rows                     51,083 rows/s     68,105 rows/s   ← misleading
serial, one transaction per job                     5,159 jobs/s      5,979 jobs/s
16 concurrent connections, one transaction each     6,823 jobs/s     34,671 jobs/s   ← production shape
```

(`hyper jobs bench enqueue --allow-trigger-toggle`, median of 3, load 6.6–8.2.
The concurrent arm's three runs were 4,537 / 6,823 / 8,753 jobs/s — a 72%
spread; the serial and bulk arms' were 12–19%.)

The bulk number is the one a careless benchmark reports, and it is meaningless:
a single transaction pays the per-commit costs **once**, amortised across 20,000
rows — here it overstates production enqueue by **7.5×** (6× when first
measured). It barely moved when the real ceiling was lifted, which is the
clearest proof that it was measuring the wrong thing all along.

Against a 278/s requirement, 6,823/s is **~25× headroom** (34,671/s, ~125×,
when first measured). On this host the concurrent arm is only 1.3× the serial
one: with commits that do not wait for the disk, there is little commit time
for concurrency to overlap.

When first measured, the concurrent figure was **11,326/s** before the
notification work below — the same benchmark, on the same schema, reported a
third of the truth while a single `NOTIFY` remained on the commit path.

### Why NOTIFY set the ceiling

Committing a transaction that calls `NOTIFY` requires Postgres to take a
**global exclusive lock**, held until the commit completes and reaches disk.
Postgres does this because notifications must be delivered in commit order, and
commit order is not established until commits finish — so it serialises every
commit containing a `NOTIFY`, defeating group commit. DBOS documented the same
wall and recovered ~20× by moving notifications out of the commit path
([writeup](https://www.dbos.dev/blog/postgres-listen-notify-scalability)).

**How much that costs is how long a commit holds the lock** — on a server
whose commits wait for the WAL flush, the flush. The tables in this section
were first measured on such a server. Re-measured on 2026-11-07 on one whose
commits do not wait (`synchronous_commit = off`), the same conditions land
within tens of percent of each other — see the end of this section — because
there is almost nothing for the lock to serialise. The mechanism, and which
commits take the lock, is the same on both; only the price differs.

When first measured, 16 concurrent connections, one transaction per job:

|                                                  | jobs/s     |
| ------------------------------------------------ | ---------- |
| as shipped when this was measured (all channels) | 11,326     |
| `job_state_change` firehose disabled             | 11,668     |
| all `NOTIFY` triggers disabled                   | **28,790** |

**The cost is per-COMMIT, not per-notification.** Disabling the transition
firehose alone — four of the five notifications a job emitted, one per
transition through `queued -> claimed -> running -> finished` — recovered only
**3%**: the lock is per COMMIT, so a transaction that still issues one
`NOTIFY` pays exactly what a transaction that issued several paid, and every
commit on every path still issued one. Reducing notification _volume_ does not
raise the ceiling; only removing `NOTIFY` from the commit path does.

**What was done about it.** Every channel is now emitted only when a consumer
has registered demand for it, so a job nobody is watching notifies nobody — and
the last ungated channel, `job_state_change`, was **deleted** rather than
gated, because its consumer (the websocket dashboard) is push-only and a gate
would have dropped its events rather than delayed them. That consumer now polls
aggregates instead: one index-backed query per interval, shared by every
connected dashboard, independent of job throughput.

Measured on the completion path, 16 concurrent connections, one transaction per
job, median of 5 (`pyjobby_tests/test_notify_gating_throughput.py`, which rebuilds
the deleted trigger so the "before" stays measurable):

|                                       | first measured | 2026-11-07 |
| ------------------------------------- | -------------- | ---------- |
| before: a client waiting, firehose on | 11,917         | 6,571      |
| before: fire and forget, firehose on  | 12,193         | 7,043      |
| after: `job_state_change` deleted     | **35,191**     | **10,658** |

When first measured, gating the completion channel alone bought 1.02x and
deleting the firehose as well bought **2.9x** (repeat runs 2.6–2.9x). On the
2026-11-07 server (commits not waiting for the disk, load 8–10) the deletion
bought 1.51x over the gated condition in this run and 1.03x in the run before
it; the enqueue gate, measured beside it, recovered 1.18x (10,825 → 12,818
jobs/s, against an 11,838 jobs/s no-trigger ceiling) and 1.05x. Either side of
the 1.5x and 1.4x that file once asserted, on unchanged code — so it no
longer asserts a ratio of rates. It asserts what the design is responsible
for, by condition, before it measures: a shut gate's enqueue and an unwatched
completion issue **no** notification, an open gate's and a watched one's
issue one per commit, the rebuilt firehose one per transition (read through a
listener up to a sentinel NOTIFY, so "none arrived" is a fact), and it prints
the server's `synchronous_commit` beside the rates. Same lesson either way: it
is the number of _notifying commits_ that matters, not the number of
notifications.

This is the single most important thing to understand before tuning: it is
invisible to a serial benchmark (3% there), invisible to a bulk benchmark, and
small on a server whose commits do not wait for the disk; it appears under
concurrent, durable commits — which is exactly the production shape.

### What the history trigger costs

Measured under the production shape, 16 concurrent connections, one
transaction per job, median of 3 (`hyper jobs bench enqueue --allow-trigger-toggle`):

|                                | first measured | 2026-11-07 (runs)      |
| ------------------------------ | -------------- | ---------------------- |
| as shipped                     | 29,768         | 6,823 (4,537–8,753)    |
| history trigger off            | 41,431         | 14,785 (13,280–15,737) |
| all NOTIFY off                 | 36,238         | 15,551 (13,982–16,105) |
| all NOTIFY **and** history off | 42,112         | 13,633 (12,966–15,291) |

So history cost roughly **1.4×** when first measured and about **2×** in the
2026-11-07 run — real, but nowhere near what isolating it in a bulk benchmark
implied (on the bulk arm the same run reads 2.4×: 51,083 → 121,942 rows/s).
That bulk methodology overstated enqueue headroom several times over, and it is
the reason no design decision was allowed to rest on it.

**Decision: keep it, unchanged.** At ~25× headroom on the slower host the
throughput cost buys a complete, reliable audit trail, and the alternatives are
all worse trades — sampling makes the trail untrustworthy exactly when you need
it, and writing it asynchronously loses rows on the crashes it exists to
explain. `jorb_history` is still the largest table in the system, but that is a
**storage** problem and retention already answers it.

Note the spread: 16–34% when first measured, 15–72% on 2026-11-07 (the
as-shipped arm the widest). The history and NOTIFY figures overlap at the
edges — treat them as "about 1.4–2×", not as three significant figures, and
re-measure on your own hardware rather than trusting these.

---

## What breaks first

### 1. Anything that scans the accumulated table

This is the real scaling wall, and it is entirely about _plans_, not volume. A
query that reads the whole job table stays correct as the table grows and
simply gets slower, which is the failure you discover months in.

Measured on the retention probe — the query the monitor runs every cycle,
forever, whose honest answer once caught up is usually "nothing expired":

|                                                                      | Buffers   | Rows examined       |
| -------------------------------------------------------------------- | --------- | ------------------- |
| unindexed, 300k rows (before the index)                              | 5,741     | 300,000 → returns 0 |
| unindexed, 20k rows, `ORDER BY id` (before the index)                | 465       | 20,000 → returns 0  |
| indexed + ordered by the indexed expression (2026-11-07: 20k / 200k) | **2 / 3** | 0                   |

Two things were required, because the index alone was not enough:

- `jorb_retention_idx` on `COALESCE(finished, updated_at)`, partial over terminal
  states.
- **Ordering by that same expression.** `ORDER BY id` makes the planner prefer
  a primary-key scan to avoid a sort, then filter every row anyway. Ordering by
  the indexed expression is a 2-buffer index scan — and "oldest first" is what
  retention means regardless.

`pyjobby_tests/test_scale_plans.py` asserts the _plan_ for these paths, not a duration.
Timings flake on a loaded CI box and pass on a fast one with the index dropped;
a plan is a fact.

The same file checks that **every foreign key to `jorb` has a leading index**.
Postgres does not create one automatically, and a cascade delete without one is
a sequential scan of the child table _per deleted row_ — precisely what
retention does in bulk. That check found `jorb_dependency.depends_on`, which
had no index because the primary key leads with the other column.

### 2. Retention falling behind ingest

A sweep that takes one batch per cycle deletes `batch_size / monitor_interval_seconds`
jobs per second. At the shipped defaults that is 360k/hour against 1M/hour of
arrivals: **retention is enabled, and the table still grows forever.**

Retention therefore drains — it keeps taking batches until it is caught up or
its per-cycle time budget expires — and it reports which of those two happened,
because a retention sweep that silently cannot keep up is worse than none: the
dashboard says retention is on.

The time budget exists so one retention cycle can never starve the
latency-critical sweeps (timeouts, dead workers). Retention is not urgent;
recovering a job from a dead worker is.

### 3. NOTIFY queue saturation — the cliff

This is the highest-severity failure mode in the system, because it is a cliff
rather than a gradient.

`pg_notification_queue_usage()` reports how full Postgres's shared async
notification queue is. It is server-wide and bounded. **At 1.0, every
transaction that issues a NOTIFY fails** — which, in the engine, means no job can
be enqueued or completed anywhere.

The queue drains only as fast as the **slowest connected listener**. So a single
wedged dashboard that stops reading fills it, and an observability client takes
down job processing. Everything is fine until it is a total outage.

This is far less pressing than it was: at ~1,390 notifications/second there was
no margin for a slow consumer at all, and an unobserved job now emits none. But
the cliff is a property of Postgres, not of the engine, and one wedged listener on
a busy install can still reach it — so it stays monitored (`notify_queue_usage`
metric, and a `doctor` check that WARNs well before the edge) rather than
assumed away.

There is deliberately NO per-transition notification channel — an
unfiltered firehose (no queue filter, broadcast to every listener) would be
~830 messages/second no consumer could use, and a dashboard wants
aggregates, so the dashboard polls instead (see [Why NOTIFY sets the
ceiling](#why-notify-set-the-ceiling)).

What remains is gated on demand, which means the notification rate now scales
with how many consumers are actually parked rather than with job throughput:
`jorb_enqueued` fires only when a worker is idle on that queue, `jorb_done`,
`jorb_event` and `jorb_stream` only when a client is waiting, `jorb_cancel`
only for a running job. Under load — the regime that fills the queue — almost nobody is parked, so
almost nothing is sent. There is no longer a channel to turn off for relief;
the levers are the consumer side (find the listener that stopped draining) and
the `notify_queue_usage` metric that warns before the cliff.

### 4. Vacuum pressure

Four row versions per job means **~4M dead tuples/hour** on the hottest table.
Default autovacuum thresholds are proportional to table size, so on a large
`jorb` they trigger too late and the claim index bloats.

**The schema already tunes this per table** — it is part of the install, not a
runbook step you have to remember:

```sql
ALTER TABLE jorb SET (autovacuum_vacuum_scale_factor  = 0.02,
                      autovacuum_vacuum_threshold     = 1000,
                      autovacuum_analyze_scale_factor = 0.02,
                      autovacuum_vacuum_cost_limit    = 2000,
                      fillfactor                      = 85);
```

`fillfactor` leaves room on each page for an updated row version to live beside
its original, which is what allows a **HOT update** — one that does not have to
touch every index. That is also why `jorb.updated_at` is deliberately _not_
indexed: it is rewritten by every state transition, so an index on it would add
a write to each of the ~4 updates per job and defeat HOT, paying permanent
write-path bloat for a read that happens once per scrape. Reporting windows use
`created_at`, which is written once.

The dead-tuple ratio for `jorb` is reported in metrics, because "is autovacuum
keeping up" is a survival question at this rate and nothing else answers it.

---

## What holds up

- **Claiming.** `jorb_claim()` uses `FOR UPDATE SKIP LOCKED` against a partial
  index over claimable rows only, so claim cost is independent of how many
  finished jobs are in the table. Workers never block each other.
- **Enqueue.** 6,823 jobs/s in the production shape on 2026-11-07 (34,671
  when first measured) — 16 concurrent connections, one transaction per job —
  against a 278/s requirement. (The 51k figure is the single-bulk-transaction
  number, which [measures the wrong thing](#measuring-enqueue-honestly).)
- **Fencing.** `run_epoch` comparisons are per-row and add nothing measurable.
- **Cascade deletes** — now that every foreign key has a leading index.
- **Resolving the job class.** 0.22 µs/job from the class cache, and the
  `--reload` dev flag adds 6.3 µs — measured, not assumed; see
  [Caching the resolved job class](#caching-the-resolved-job-class-and-what-the-reload-flag-costs).

### The one caveat on capped queues

`max_active_jobs` and `rate_limit` are exact rather than approximate, which
requires serialising claims for that queue through an advisory lock. Queues with
no limits never take the lock at all and are unaffected by any of this.

A capped queue runs at `1 / (critical section)`, and **no lock strategy changes
that** — it is set by the serialised section itself. Do not put a
million-jobs-per-hour queue under a cap and expect uncapped throughput.

Measured, on the shape where the lock is the only thing binding — a cap too
high to refuse, short jobs, claimers to spare — that ceiling is **1,410
claims/s, 5.1× the reference workload** on 2026-11-07 (3,211, 11.6×, when
first measured), so it is a caveat and not a wall.
Raising it further would take claiming a _batch_ per lock acquisition; that was
measured against this number and [rejected](#claiming-a-batch-per-lock-acquisition-rejected-on-the-measurement),
along with what would change the answer.

A cap that is _low_ is a different thing entirely and no claim strategy touches
it: `max_active_jobs` bounds in-flight work, so the queue permits
`cap / job duration` and that is the whole story.

What the lock choice _does_ decide is what happens to a claimer that loses it.
The lock waits up to 50ms rather than failing instantly, and the reason is
worth knowing because it is not the obvious one:

A worker does not retry in a tight loop. It reads an empty claim as _"the queue
is empty"_ — so it publishes idle demand, which re-arms that queue's enqueue
notifications for **every producer** (see [Why NOTIFY set the
ceiling](#why-notify-set-the-ceiling)), and then parks for `poll_interval_seconds`, 5
seconds by default, waiting for a wakeup nobody is going to send. Measured with
4 real workers against a cap that could never bind: failing instantly left **1
of 4 workers ever claiming anything** when first measured and 2 of 4 on
2026-11-07; waiting briefly left **4 of 4** both times.

So losing the lock never cost a round trip. It cost a worker — and quietly
undid the notification gating at the same time. Wasted claim round trips went
from 87% to 2.3% when first measured; on 2026-11-07, 8 claimers draining 2,000
jobs (median of 3, `test_claim_contention_throughput.py`) wasted 10,432 round
trips under the try-lock — 84% of all claim attempts — and **none** under the
50 ms wait. Swept, the waste is a step: 1,161 empty returns per 2,000 claims at
a 1 ms wait, 4 at 5 ms, 0 at 20, 50 and 200 ms.

The wait stays bounded so a claim held open by a stuck transaction can still
never freeze the queue, which is what the non-blocking version was protecting.

### Lane-limited claims: what fairness costs

`lane_limits` re-scopes a queue's limits to each `jorb.lane`
([OPERATIONS.md](OPERATIONS.md#lane_limits-the-same-limits-per-tenant)).
It changes what the claim counts, not who serialises: the same queues take
the same lock, and a queue with no limit still never takes it.

Two things were measured, both gated in `hyper jobs bench plans` against a seed of
20,000 jobs spread over 8 lanes:

- **The per-lane count** (`lane_inflight_count`) — the `GROUP BY
lane` that runs inside the advisory lock. **18 buffers, 0 rows
  discarded** for 200 rows in flight (10 at a 200,000-row seed): an
  index-only scan of `jorb_lane_inflight_idx (queue, lane)
WHERE state IN ('claimed','running')`, so it reads one queue's in-flight
  rows and nothing else. That index is the cheapest one in
  the schema to keep — enqueue never touches it, because a `queued` row is
  not in it.
- **The claim probe** (`lane_claim`) — **5 buffers, 0 rows
  discarded** when nothing is saturated (6 at 200,000), which is the same
  first-index-entry stop the lane-unlimited probe makes. The caught-up case is
  free.

The cost appears only where the feature is doing work, and it is the walk:
with a lane at its cap the probe reads past that lane's queued rows to reach
one it may take. Measured in the worst arrangement — a saturated tenant with
**500 queued jobs sorting ahead of everybody**, tens of thousands of other
queued rows behind them — that is **22 buffers and exactly 500 rows
discarded** (`lane_claim_blocked`; the same at 20,000 and 200,000 rows). The bound is the **held-back
tenant's own backlog**, not the table's, and the gate fails if it ever
becomes the latter.

So the shape to avoid is one lane parked at its cap with an enormous backlog
in front of the queue's ordering: every claim on that queue re-walks it. If
that is your workload, give the hog its own queue, or raise its lane's share
so the backlog drains.

---

## Sizing

Per million jobs, with an average of 3 steps each:

| Table          | Rows | Notes                                              |
| -------------- | ---- | -------------------------------------------------- |
| `jorb`         | 1M   | plus 3 dead versions each until vacuumed           |
| `jorb_history` | 4M   | the largest table; one row per transition          |
| `jorb_step`    | 3M   | prunable on a much shorter window than the job row |

`jorb_step` exists to make a job **resumable**. Once the job reaches a terminal
state, resume is impossible and every checkpoint it holds is dead weight kept
only for audit — which is why checkpoints get their own, much shorter retention
window than the job row. See [DXE.md](DXE.md#retention-checkpoints-outlive-the-run-but-not-the-job).

### The worker fleet: threads of one process

`hyper jobs worker` runs every worker as a thread of ONE process (see
ARCHITECTURE.md); `--isolation processes` runs each in a process of its own
under a supervisor (next section). Measured on 2026-11-07 with
`hyper jobs bench e2e -w N --isolation threads --isolation processes`, which
runs a round of each back to back (`--jobs 2000 --repeat 3` at 2 and 4
workers, `--jobs 4000 --repeat 1` at 8 and 24), on the 10-core host under a
load average of 10–16 — so the jobs/s column moved with the host, and the CPU
and memory columns are the comparison. The CPU is the fleet's whole process
tree, start to stop (`RUSAGE_CHILDREN`), startup included; RSS is the tree's
peak, sampled every 0.5 s:

| Workers | Isolation | Peak RSS | Fleet CPU | CPU per job | Jobs/s (rounds)       | claim→finished p50 |
| ------- | --------- | -------- | --------- | ----------- | --------------------- | ------------------ |
| 2       | threads   | 196 MB   | 1.8 s     | 0.89 ms     | 970 / 1,296 / 1,299   | 0.9 ms             |
| 2       | processes | 374 MB   | 2.9 s     | 1.47 ms     | 926 / 1,115 / 1,211   | 1.0 ms             |
| 4       | threads   | 207 MB   | 2.0 s     | 1.01 ms     | 1,224 / 1,259 / 1,364 | 1.5 ms             |
| 4       | processes | 564 MB   | 4.7 s     | 2.34 ms     | 1,137 / 1,172 / 1,182 | 1.6 ms             |
| 8       | threads   | 229 MB   | 3.3 s     | 0.82 ms     | 1,461                 | 2.5 ms             |
| 8       | processes | 948 MB   | 9.8 s     | 2.46 ms     | 1,201                 | 3.0 ms             |
| 24      | threads   | 314 MB   | 3.6 s     | 0.89 ms     | 1,209                 | 4.7 ms             |
| 24      | processes | 2.47 GB  | 21.0 s    | 5.24 ms     | 944                   | 4.2 ms             |

CPU per job counts claim, execute, complete and the logging around them, and
not the database's work. A process per worker pays an interpreter, an import
of every job module and a pool per worker; the thread fleet pays them once,
so its CPU per job stays under 1 ms from 2 workers to 24 while the process
model's grows with the worker count. Each worker keeps a DB executor of its
own: with one shared executor a 24-worker fleet ran every statement through 8
threads and one submit lock, the largest frames in its profile.

Those threads are fed by a `threadstart.BlockingOffloader` (one queue put
per statement, one `call_soon_threadsafe` back), not `run_in_executor`:
the `concurrent.futures` hand-off -- a future condition the loop and the
thread take at the same instant, and a process-global submit lock -- was
then ~70% of the fleet's busy samples. An async job's `run()` is called on
the worker's loop (creating its coroutine runs no job code); only a
synchronous job takes a job thread. Measured interleaved when it was made,
against the thread fleet before it: CPU per job 0.89–0.94 → 0.60–0.63 ms at 8
workers, 0.92–0.98 → 0.64–0.77 ms at 24, throughput higher in every pair (the
table above, on a host under load 10–16 and counting startup, reads
0.82–1.01 ms).

The fleet's database threads are per-op (`hyperdjango.threadstart`): each
statement takes a pool connection and gives it back, and the pool resets the
session on the give-back — one more round trip per statement, which profiled
at 16% of a claim statement's wall time in `hyper jobs bench claim` before
that arm began holding a connection per claimer. A claim in a running fleet
pays it; the claim arm (below) does not.

Reproduce with `hyper jobs bench e2e -w N` (`--isolation` as above);
`scripts/profile_collapsed_summary.py` reads a Tachyon capture of the fleet
(`hyper profile attach <pid> --format collapsed`).

### When isolation is worth it: `--isolation processes`

The thread fleet's one trade is isolation: a job that kills its interpreter
(a segfault in an extension, `os._exit`, an OOM kill) takes every worker of
the fleet with it, memory a job leaks is the fleet's, and module state is
shared. `[worker] isolation = "processes"` puts each worker back in a
process of its own under a supervising fleet process (ARCHITECTURE.md),
and pays for it per worker — the `processes` rows of the table above. A
worker process costs about 90–100 MB resident (564 MB for 4, 948 MB for 8,
2.47 GB for 24, against a thread fleet's 207–314 MB) and an interpreter and
an import of the job modules to start, and a pool, a LISTEN connection and a
heartbeat of its own; the supervisor itself is about 90–180 MB. Choose it when a job can take its interpreter down
or grows it without bound — native extensions of uncertain quality, code
that calls `os._exit`, a leak you cannot fix yet — or when job code keeps
module state that must not be shared. Otherwise threads: the same work for
half the CPU and a fraction of the memory.

### The tables that do not scale with jobs

These grow on their own clocks, which is exactly why they were missed: none of
them is reachable from a job's `ON DELETE CASCADE`, so job retention could run
perfectly and leave all three growing forever.

| Table               | Grows with                                 | Bounded by                                         |
| ------------------- | ------------------------------------------ | -------------------------------------------------- |
| `jorb_dag`          | DAG executions                             | the DAG sweep, once its jobs are gone              |
| `jorb_schedule_log` | schedule _fires_ (cron rate, not job rate) | the schedule-log sweep, minus one row per schedule |
| `jorb_worker`       | worker **starts** — i.e. deploys           | the retired-worker sweep                           |

`jorb_worker` is the one that surprises people: it is a _deployment_ clock,
completely unrelated to throughput. A 100-worker fleet redeployed daily writes
36,500 rows a year at zero jobs/second.

`jorb_dag` is the one where size was never the point. Its rows are tiny; the
cost of keeping them was that `jorb_dag_status` LEFT JOINs `jorb`, so a DAG
whose jobs had aged out reported `total_jobs = 0` **permanently**. That is a
wrong answer served to an operator, and unlike a slow query it does not
announce itself.

### Durable machines have a different cost model

A state machine (`start_machine`) is a job that PARKS on its mailbox between
events, so its cost scales with **how many events machines handle**, not with
how many are alive:

- **A machine holds a worker only for a turn.** Between events it is parked
  (`Job.wait_message` with no timeout, `StateMachineJob.task()` in
  `hyperdjango/jobs/statemachine.py`): `waiting`, holding no worker, no
  connection and no thread, and the send that delivers its next event wakes
  it in the sending transaction. A parked machine costs one row in the
  `jorb_parked_idx` / `jorb_parked_due_idx` partial indexes and nothing on
  any hot path; size the `machines` queue's `--workers` to concurrent
  TURNS (events in flight), not to live machines. Machines still default to
  their own `machines` queue so a burst of simultaneous events cannot starve
  the workers serving latency-sensitive job queues.
- **A long-lived machine accumulates `jorb_history` and consumed mail.** The
  job-scoped `ON DELETE CASCADE` never fires for a machine that never
  terminates, so its wake/sleep history and read messages are bounded only by
  the history and mailbox sweeps (`--retention-days`), not by job completion.
  Those two sweeps, not job retention, are what keep a fleet of durable
  machines from growing without limit.

The per-machine `recv` and event-wait rates depend on how chatty your
machines are; measure yours with `hyper jobs bench` rather than assuming, the same
way the job-cost numbers above were measured.

---

## Checklist before running at this rate

1. Set `--retention-days` deliberately. It is on by default; the default is
   unlikely to match your storage budget.
2. Autovacuum is already tuned per table in the schema — verify it survived if
   you have customised `jorb`.
3. Alert on `notify_queue_usage`, backlog age (**not** depth), and
   completions/sec versus arrivals/sec. Those three catch almost everything.
4. Watch that retention reports "caught up" rather than "out of budget".
5. Run `hyper jobs bench plans` in CI. It is the only item here that catches a problem
   _before_ it reaches production.

Nothing on this list asks you to disable a notification channel. That used to
be step 3, and it was wrong: the channels that remain are gated on demand, so
they cost nothing when nobody is waiting, and the one that could not be gated
is gone. If you find yourself reaching for `ALTER TABLE ... DISABLE TRIGGER`,
measure with `hyper jobs bench notify` first — the answer for an unobserved job should
be zero.

---

## Reproducing these numbers

Every measurement above comes from `hyper jobs bench`, which ships with the platform so
the numbers can be re-taken on your hardware and re-checked after a change:

```
hyper jobs bench enqueue    # write throughput; bulk vs serial vs concurrent, and the
                    # per-NOTIFY-channel breakdown that shows the commit lock
hyper jobs bench claim      # claim throughput, advisory-lock contention, and what a
                    # capped queue sustains with short jobs at a high and a
                    # low cap (--hold-ms / --high-cap / --low-cap)
hyper jobs bench e2e        # finished jobs/sec and enqueue->finished p50/p95/p99
hyper jobs bench notify     # notifications per lifecycle, per channel, + queue usage
hyper jobs bench plans      # EXPLAINs every hot query; exits non-zero on a seq scan
hyper jobs bench resolve    # per-job class resolution, four interleaved arms: cached,
                    # the --reload mtime check, no cache at all, and a real
                    # re-import (--resolutions / --reloads)
hyper jobs bench all --json # everything, machine-readable, for diffing runs
```

`hyper jobs bench plans` is the one to wire into CI: it is the gate that catches a lost
index before it reaches production, and it needs no baseline to compare against
— a sequential scan of the job table is wrong regardless of hardware.

The rest are hardware-dependent, so compare runs against **your own** previous
`--json` output rather than against the figures here. Ratios travel between
machines; absolute numbers do not.

Measurement traps these tools exist to avoid, each of which produced wrong
answers here before the harness handled it:

- **Bulk inserts amortise per-commit costs.** Measure one transaction per job.
- **The NOTIFY commit lock only appears under concurrency** — and only as
  large as the server's commit is long. A serial benchmark reports 3% for
  something that costs 62% in production on a server whose commits wait for
  the disk; on one whose commits do not, it is small at any concurrency.
  Record the server's `synchronous_commit` beside the number.
- **Coroutines on one event loop are not concurrent.** The driver's calls
  block the thread making them, so N coroutines gathered on one loop issue
  their statements strictly in turn: no commit waits on another, no claimer
  ever finds the claim lock held. Three throughput tests measured that way
  until 2026-11-07 — the claim contention test recorded "0 wasted round trips"
  for the try-lock and failed on 0 < 0. Every concurrent arm runs each flow on
  a thread of its own (`hyperdjango.jobs.bench.timed_flows`).
- **A per-statement connection checkout measures the pool too.** The flow
  threads are per-op database threads, so each statement would take a pool
  connection and give it back with a session reset — a second round trip,
  16% of a claim statement's wall time when profiled. Each flow holds one
  connection for its run (`Database.hold_connection()`), and the timed
  window opens only once every flow has started its loop and taken its
  connection, closing when the last flow's work ends.
- **Statistics taken on an empty table make every partial index look empty.**
  `e2e` was bimodal on one host (~65 vs ~1500 jobs/s): its own cleanup left
  `jorb` ANALYZEd while empty, the by-id transitions then planned on a partial
  in-flight index and the upstream-wake gate on the finished-retention index,
  and with anything holding the vacuum horizon those walks grew with every
  round. Each round now runs `VACUUM (ANALYZE) jorb` after enqueueing and
  reports `table_at_start` (`planner_rows`, `dead_tuples`): dead tuples that
  stay non-zero mean something in the database holds the horizon back.

---

## Design decisions on the write path — and on retention

These are recorded because each one is a place where the obvious improvement
makes the platform slower (or, for the retention entries, quieter about being
wrong), and someone will propose it again.

### Cumulative per-queue counters: rejected

A per-queue completion counter sourced from the DATABASE — a hypothetical
`finished_total{queue}` that every process's scrape would agree on, monotonic
and cumulative — has one O(1) source: an incrementally-maintained rollup row
updated by the same trigger that writes history. No such series exists, for
this reason.

That is exactly the wrong trade. At the reference workload it funnels ~1,100
updates/second onto a handful of rows: every transition in a queue serialises
on one tuple, on the write path, forever — to make a read cheaper that happens
once per scrape. A sharded counter (`PRIMARY KEY (queue, event, shard)`) fixes
the contention and adds a write per transition anyway.

The scrape-time collectors instead expose **windowed gauges** for per-queue
traffic (`hyperdjango_jobs_terminal_recent`, the `*_per_second` rates) and one
database-sourced counter, `hyperdjango_jobs_enqueued_total`, read from the id
sequence — O(1), catalog-only, and structurally immune to retention, because
deleting rows does not un-issue their ids. The other counters
(`hyperdjango_jobs_claimed_total`, `hyperdjango_jobs_attempts_total`, the
failure counters) are counted IN PROCESS by the worker, monitor or scheduler
that did the work, cost the write path nothing, and are summed across scrape
targets ([ADMIN_TOOLS.md](ADMIN_TOOLS.md#the-web-admin-on-the-service-front)
lists every series).

Revisit only if someone genuinely needs `rate()` over per-queue crash events
specifically. The write path is the scarcest resource in the system; a
monitoring convenience does not get to spend it.

### Tags as rows: accepted, because an untagged job never pays

A tag is a fact the database filters on, so it is rows of `jorb_tag` — the
key, its kind, the value in that kind's typed column — with one B-tree,
`jorb_tag_lookup_idx` `(key, kind, text_value, int_value, float_value,
bool_value, job_id)`, that answers every "jobs with tag k = v" as one index
range. (It replaced a partial GIN index on a `jorb.tags` JSONB document:
containment inside JSON is the shape the platform no longer allows for a
fact it filters on.)

The write-path argument is structural. An enqueue that sets no tags is the
same bare `INSERT ... RETURNING id` it always was — `enqueue_statement()`
picks the statement that also writes tag rows only for a job that carries
tags — so the untagged hot path writes nothing to `jorb_tag` or its indexes
at all. A tagged enqueue writes one row and two index entries (the primary
key and the lookup index) per tag, in the same statement and round trip as
the job row. `pytest:pyjobby:test_job_tags_throughput` measures the three
arms (untagged, one shared tag, a distinct tag per job) interleaved, and
fails if a tagged arm costs more than 2× the untagged one.

Contrast this with the rejected rollup below. Both are "an index/table to make
a read cheaper". The difference is that this one charges nothing to jobs that
do not use it, while the rollup charged every transition in a queue whether
anyone read the counter or not. **That is the test to apply to the next
proposal: not "is it cheap", but "who pays when it is unused".**

### A column and a doubly-partial index for the scheduler: accepted

The scheduler's `max_active_runs` check filtered `admin_data->>'schedule_id'`
with no index serving it — a sequential scan of `jorb` on every firing, growing
with the table rather than with the schedule's own load.

It became a real `jorb.schedule_id` column rather than an expression index,
measured with nine interleaved A/B pairs on two identically
installed databases:

| enqueue                      | jobs/s (median of 9) |
| ---------------------------- | -------------------- |
| without the column and index | 27,941               |
| with them                    | 28,010               |

1.002×, against a within-run spread of 10–33%. No difference, which is the
argument.

**The predicate is doubly partial, and the second clause is the load-bearing
one:**

```sql
WHERE schedule_id IS NOT NULL
  AND state IN ('queued', 'claimed', 'running', 'waiting')
```

`IS NOT NULL` alone would have been used, would have reported no sequential
scan, and would have handed the check **every job the schedule had ever
created** — about 525,000 a year for a minutely schedule — to count and
discard. An index scan that discards every row costs what a scan costs. The
live-state clause bounds the index by in-flight work, which
`max_active_runs` itself bounds.

Gated as `schedule_concurrency` in `hyper jobs bench plans` with a discard budget of
**zero**, because that is the property worth defending rather than the access
method.

### Recounting for counters: rejected, and it is a correctness bug

A counter derived by recounting rows (`COUNT(*) FROM jorb_history WHERE
event='finished'`) **decreases when retention prunes**. Prometheus reads a
falling counter as a process restart and attributes the entire window's traffic
to a reset — silently. The old `_total` metrics did exactly this.

Such counters were therefore **removed** rather than re-typed in place, so a
dashboard built on one breaks loudly with a missing series instead of quietly
reporting garbage. A metric that lies is worse than one that is absent. The
counters that exist count events in process, and a pruned row cannot
un-count one.

### An index on `jorb.worker_id`: rejected, on who pays

Retention cannot delete a worker registry row whose jobs are still `claimed`
or `running` — `worker_id` has no foreign key, so removing the row would
strand that work where neither recovery sweep can find it (the dead-worker
sweep JOINs `jorb_worker`; the stuck-claims sweep covers only `claimed`
rows). The obvious way to ask "does this worker still hold
anything?" is an index on `jorb.worker_id`.

Same test as the rollup and the GIN index: **who pays when it is unused.**
`worker_id` is written on the claim path, on the hottest table in the
system, for every job — and the only question anyone asks of it is one
retention asks a few times a day. A plain index also stores an entry for
every `queued` job's NULL, and a partial one moves the row in and out of the
index as its state changes, defeating HOT on exactly the update it is added
to.

The refusal instead rides `jorb_inflight_idx`, which already exists for the
reaper and whose partial predicate is exactly `state IN ('claimed',
'running')`. In-flight work is bounded by the fleet, never by the table:
measured at 20,000 jobs with 25 in flight, the anti-join's inner side reads
**25 rows and 3 buffers** — and `pyjobby_tests/test_scale_plans.py` asserts that it
reads the in-flight set rather than merely "used an index".

### Fixing the empty-DAG report in the view: rejected, in favour of deleting the row

`jorb_dag_status` LEFT JOINs `jorb`, so a DAG whose jobs retention removed
reports `total_jobs = 0` forever. The cheap fix is an inner join — hide DAGs
with no jobs — and it is wrong, because **a view cannot tell "never had jobs"
from "had jobs, they aged out"**. A DAG with no jobs _yet_ is a real state:
`DAGBuilder` writes that row before the jobs it will own, so an inner join
would hide a DAG from `dags runs` exactly while it is being built.

Recording a job count on `jorb_dag` was rejected on the rollup argument
above: it is a counter maintained by the write path so a read can be cheap.

So the row is **deleted** rather than reinterpreted, and the sweep runs
immediately after job retention in the same cycle. Because a DAG row is
created before its own jobs, `created_at` is always earlier than any of their
terminal timestamps — so a DAG becomes eligible on the very cycle that
removes its last job, and the empty-DAG window is one `--monitor-interval-seconds`
wide instead of unbounded.

### A retention knob per table: rejected

Five job-scoped tables outlive the job cascade (`jorb_mailbox` and
`jorb_history` for live jobs, `jorb_dag`, `jorb_schedule_log`,
`jorb_worker`) and they all share `--retention-days`. Per-table windows were
considered and rejected: none of them has a lifetime of its own to argue for
— they all mean "as long as the work they describe" — and five more knobs is
five more ways for an install to be quietly wrong in a direction nobody
checks. `--checkpoint-retention-days` stays separate because checkpoints
genuinely do have their own lifetime: bulkiest rows in the system, useless
the instant their job goes terminal. `jorb_stream` joins that window rather
than earning a third knob — a stream is read while the job runs and every
reader stops at the terminal state, which is the same lifetime written out.

### `DELETE ... USING (a CTE of victims)`: rejected, measured, three times

Every sweep here **probes for victims by index, then deletes them by primary
key**, in two statements. The one-statement form reads better and plans
worse: its second stage is costed against the target table's whole-table
statistics and hash-joins a **sequential scan** of it against the batch it
was just handed. Measured at a 20,000-row seed: 1,006 buffers on the
checkpoint sweep to delete nothing, and 3,300 buffers on the DAG sweep on top
of the probe to delete 1,000 rows it already had the keys for. A batch is
bounded; a scan per batch grows with the table forever.

Two statements also mean the delete is **not executed at all** when the probe
comes back empty — which is the steady state of every retention sweep in the
system.

### Claiming a batch per lock acquisition: rejected, on the measurement

`jorb_claim()` admits **one** job per advisory-lock acquisition, so a capped
queue's claims serialise and its ceiling is `1 / (critical section)`. Claiming
N jobs under one acquisition would divide the serialised part by N. The
proposal is sound; it is the requirement that is missing.

Measured with `hyper jobs bench claim --workers 8 --jobs 2000 --repeat 7`, all arms
**interleaved**, each claimer holding its own connection (median of 7,
PostgreSQL 18.3, 10-core box; first measured under load ~4, re-measured
2026-11-07 under load 8–9):

| arm                     | claimers | cap   | job  | first: claims/s | vs 278/s  | 2026-11-07: claims/s (min–max) | vs 278/s |
| ----------------------- | -------- | ----- | ---- | --------------- | --------- | ------------------------------ | -------- |
| uncapped, no completion | 8        | none  | —    | 19,037          | 68×       | 6,320 (4,669–10,252)           | 23×      |
| capped, no completion   | 8        | 3,000 | —    | 2,953           | 10.6×     | 2,042 (792–2,629)              | 7.3×     |
| uncapped, short jobs    | 32       | none  | 5 ms | 5,042           | 18×       | 2,761 (1,613–4,385)            | 9.9×     |
| **capped, short jobs**  | 32       | 1,000 | 5 ms | **3,211**       | **11.6×** | **1,410** (737–2,852)          | **5.1×** |
| capped, short jobs      | 2        | 2     | 5 ms | 236             | 0.85×     | 248 (221–250)                  | 0.89×    |

The fourth row is the whole question: a cap too high to ever refuse, jobs short
enough that admission is all the work there is, and enough claimers that the
serialised section is the only thing left binding. It sustained **11.6× the
reference workload** when first measured and **5.1×** on the loaded host on
2026-11-07 — its slowest of seven runs still 2.6×. One capped queue would have
to run **5M jobs/hour on its own** (11.5M when first measured) before the lock
is what stops it, against a platform target of 1M/hour across all queues.
Exactness costs 0.64–0.68× (first measured) and 0.51× (2026-11-07) against the
same shape with no cap (row 4 vs row 3) — that is the price of the lock, paid,
and it is already priced in above.

**Read these to one significant figure.** Repeat runs of the capped short-job
arm landed at 2,969–3,260 claims/s when first measured, and its _within-run_
spread was 16% on one run, 89% on another and 150% on 2026-11-07, on the same
unchanged schema — it is the noisiest arm here, because it is the one whose
rate is set by a serialised section competing with everything else on the
box. That is survivable for this decision and would not be for a 1.2× one:
nothing at 5× turns into a problem at that noise. The low-cap arm is quiet by
comparison (12%) because its rate is set by the cap and the round trips rather
than by contention.

**A low cap does not need batching; it forbids it.** `max_active_jobs` bounds
in-flight work, so the rate it permits is `cap / duration` and nothing else —
row 5 is cap 2 on 5 ms jobs, which permits 400/s in theory and measures
210–250/s because the claim and completion round trips land _on top of_ the
job, not inside it. A batch cannot admit more than the cap has slots for. When a capped
queue is too slow, the cap is the thing that is too small; every other answer
is arithmetic denial.

**Who pays when it is unused.** Uncapped queues — the common case, which never
takes the lock at all — would still get the batch worker model, and everything
the one-at-a-time model gets for free becomes something that has to be
maintained: a worker holding N claimed jobs strands N when it dies rather than
one, `run_epoch` fencing, cancellation and per-job timeouts have to stay
per-job while admission became per-batch, and "how big a batch, and does one
greedy worker starve the others" turns into a policy with a tuning knob and a
fairness bug waiting in it. That is a permanent tax on the entire worker model
to speed up the one shape that already has 5–11× headroom. Same test as the
rollup above: not "is it cheap", but _who pays when it is unused_.

**What would change this answer**, in the order it is likely to arrive:

1. A single capped queue that genuinely needs more than ~1,400–3,000 claims/s
   sustained — 5–11M jobs/hour through one cap. Two capped queues at half the
   rate are not this: the lock is per queue.
2. **The cap count losing its index.** The `count(*)` over
   `state IN ('claimed','running')` runs _inside_ the lock, so it is subtracted
   from the queue's whole throughput rather than from one timer. It is gated as
   `concurrency_cap` by `hyper jobs bench plans`, which measures it (2026-11-07)
   at **18 buffers** with 200 jobs in flight in a 20k-row table and **10** in a
   200k-row one, an index-only scan of `jorb_lane_inflight_idx` (33–34
   buffers through `jorb_inflight_idx` when first measured). That plan holds
   while in-flight is a small fraction of the table, which is what a cap
   _makes_ it. Drive in-flight up to the whole table and the planner correctly
   switches to a scan: 20,000 jobs claimed and none completing measured **581
   claims/s** when first measured — still 2.1× the requirement, but that is the
   number that falls with _table_ size instead of with the queue's own load.
   A capped queue holding tens of thousands of jobs in flight means jobs are
   not finishing; fix the count, or the workers, before touching the claim.

Until one of those is a measurement rather than a worry, the ceiling is not
where this platform runs out.

### Caching the resolved job class, and what the reload flag costs

A worker turns `jorb.job_name` — a dotted path carried on every job row — into
a class object once per job, in `Worker.resolve_job_class`. That result is
cached. With the `--reload` dev flag the resolver first stats the module's
source file and re-imports only when the mtime has moved.

The cache was added for **correctness**: an unconditional `importlib.reload` was
re-executing job modules between jobs, re-evaluating decorators and breaking
Hypothesis tests. Its effect on throughput was never measured, and "turn
`--reload` off in production" has been folklore ever since. Measured with
`hyper jobs bench resolve --repeat 7 --resolutions 50000 --reloads 2000`, four arms
**interleaved** (median of 7, Python 3.15t, PostgreSQL 18.3, 10-core box under
load ~11, 2026-11-07):

| arm                                                  | µs/job   | vs cached | ceiling, if resolution were the only work |
| ---------------------------------------------------- | -------- | --------- | ----------------------------------------- |
| cached — `--reload` off                              | **0.22** | —         | 4,500,000 jobs/s                          |
| `--reload` on, module unchanged: the mtime **check** | **6.6**  | 30×       | 152,000 jobs/s                            |
| no class cache: the job-registry lookup per job      | **0.52** | 2.4×      | 1,913,000 jobs/s                          |
| `--reload` on, module edited: the **reload**         | **136**  | 611×      | 7,400 jobs/s                              |

(The check arm's spread was 34%, the others' 3–7%.) The third row was
`pydoc.locate` per job (7.0 µs, 14×) until the resolver began resolving
through the job registry (every `Job` subclass registers itself; a path
outside the worker's `[worker] jobs` packages is refused unimported), so the
class cache now saves a dict lookup, not an import-system walk. The first
measurement, on Python 3.14, read 0.49 / 5.5 / 0.50 / 104 — the same shape.

Rows two and four are different questions and the gap between them is the flag's
whole design. **The check is what a production worker with `--reload` left on
pays on every job. The reload is what a developer pays on the first job after
each edit** — and, before the cache existed, what every job paid.

**`--reload` is safe to leave on, on throughput grounds.** Six and a half
microseconds against a measured `claim->finished` p50 of 0.9–1.5 ms (2 and 4
workers, `hyper jobs bench e2e`) is under 1% of a job, under a benchmark whose
own round-to-round spread is 4–15%. As a ceiling it permits 152,000 jobs/s in
one worker process — about 24× the uncapped claim arm's 6,320 claims/s in the
same session (8× its first-measured 19,037), so the flag cannot become the
binding constraint before claiming does.

It stays off by default anyway, and the reason is not throughput: a flag that
re-executes module-level code whenever a file's mtime moves will do that under
running jobs, on a deploy that rsyncs into a live tree. That argument stands on
its own. The throughput argument never existed.

**What the cache is worth is mostly correctness too — but not entirely.**
Dropping it costs 0.3 µs/job now that the fallback is the registry (6.5 µs
when it was `pydoc.locate`), which would not be visible end to end. Making
resolution _unconditional_ in the old sense — `importlib.reload` on every job —
costs 136 µs and implies **7,400 jobs/s, the same order as the claim path's
own ceiling** (6,320 claims/s uncapped in the same session; 9,600 against
19,037 when first measured). That is the shape that turns a per-job overhead
into the system's bottleneck, and it is the number the correctness fix also
bought.

**Why this is not measured through `hyper jobs bench e2e`,** which is the window the
cost actually lands in: e2e is the honest window and a dishonest instrument. Its
spread is percent-scale on a p50 of milliseconds and the effect is microseconds,
three orders of magnitude under its own noise floor. An e2e comparison could
only ever return "no difference" — and there, "no difference" is
indistinguishable from "the flag never reached the workers" and from "the
harness is broken". A measurement with no failure mode is not a measurement.
Two runs at 200 jobs on 4 workers landed at 1,454 jobs/s with the flag off and
1,497 with it on; the flag-on run was _faster_, which is the noise floor
demonstrating itself. `hyper jobs bench e2e --reload` exists for exactly that smell test
and is documented as not being an arm.

**What would change these answers**, in the order it is likely to arrive:

1. **A different operating system.** The check is two `stat()` calls, so its
   cost belongs to the kernel and the filesystem rather than to this platform —
   6.6 µs is APFS on macOS. A Linux box with a warm dentry cache stats faster, and
   unusually for this document the _ratio_ will not travel either, because its
   numerator is a syscall and its denominator is a dict lookup. Re-take it with
   `hyper jobs bench resolve`; do not quote this row.
2. **A jobs module that does real work at import time.** `importlib.reload`
   re-executes only the target module — everything it imports is already in
   `sys.modules` and costs a dict lookup — so 136 µs is a **floor**, measured on
   a four-class file. A module that builds a client or reads config at import
   time pays that on every edit, and would have paid it on every job.
   `hyper jobs bench resolve`'s own reload is warm, too: page cache hot, bytecode
   already compiled. A developer's first edit after a cold boot costs more, and
   that number belongs to their filesystem.
3. **Jobs short enough for 6 µs to matter.** At the 278 jobs/s reference
   workload the per-job budget is 3.6 ms and the flag is 0.18% of it. A claim
   round trip alone is longer than 6 µs, so a job this cheap does not exist
   here.
