# Jobs: writing jobs

How to write a job: what a job class is, which durable primitive to
reach for, and what the platform promises about each one.

This is the task-oriented guide. Its companions:

- **[DXE.md](DXE.md)** — the durable execution engine itself: the checkpoint
  table, the fencing model, the invariants, and why they hold. Read it when
  you want to know _why_; read this when you want to know _what to write_.
- **[CLIENT_LIBRARY.md](CLIENT_LIBRARY.md)** — enqueueing, waiting for
  results, pipelines, tags, DAGs.
- **[OPERATIONS.md](OPERATIONS.md)** — running workers, retention, what a
  stuck queue looks like from outside.

Every complete job class below is executed against a real worker by
`pyjobby_tests/test_writing_jobs.py`. Fragments — snippets that need a service this
repository does not have — are marked as such and are the only code here
that is not run on every test run.

---

## A job is a class with a `task()`

```python
from hyperdjango.jobs import Job


class Greet(Job):
    """A synchronous job: arguments in, JSON-serializable result out."""

    def task(self, name: str, greeting: str = "hello") -> dict[str, str]:
        return {"message": f"{greeting}, {name}!"}
```

The worker finds the class by its **dotted path** (`myapp.jobs.Greet`), which
is what the enqueue call stores on the row, so the module must be importable
by the worker process (`hyper jobs worker --sys-path ...`) **and inside one of
the worker's job packages**:

```toml
[worker]
jobs = ["myapp.jobs"]   # or --jobs myapp.jobs, or JOBS_WORKER_JOBS='["myapp.jobs"]'
```

A row's text never decides what a worker imports. Every `Job` subclass
registers itself in the job registry when its class statement runs, and the
worker resolves a row's `job_name` from there first — a class the worker
process already loaded resolves wherever it lives. Any other path is imported
only when it is a job package or lies under one (`myapp.jobs` admits
`myapp.jobs.Greet` and `myapp.jobs.mail.Send`, never `myapp.jobsfoo.X`), and
is otherwise refused **without being imported**, by name: the error names the
path and the packages, and the job takes its ordinary retry path, so adding
the package to `[worker] jobs` and restarting lets it run. Without that
check, anyone who could write a job row or a schedule could make every worker
import any module on its path.

A deployment that wants the original engine's resolution back — any
importable dotted path a row names is imported (`pydoc.locate`) — says so
explicitly, with the wildcard and nothing beside it:

```toml
[worker]
jobs = ["*"]   # or --jobs '*', or JOBS_WORKER_JOBS='["*"]'
```

A path that imports to something other than a `Job` subclass is still
refused by name (`pathlib.PurePath is not a Job subclass`), and one
that does not import is the `Job class not found` failure. `["*", "myapp.jobs"]`
says two things at once and is refused at startup (`one or the other`). The
worker logs a warning at every launch that it resolves any import: the opt-in
hands whoever can write a job row or a schedule the choice of what module the
workers import, so take it only when that is everyone who can already deploy
code (see [deployment-guide.md](deployment-guide.md#job-packages-and-the-any-import-opt-in)).

**Arguments** are the enqueue call's keyword arguments. They are stored in
`jorb.kwargs` as `JSONB` and handed back as `task(**kwargs)`, so:

- they must be JSON-serializable — pass an id, not an ORM object, and not a
  `datetime`. What is JSON comes back as itself: an integer of any width
  keeps every digit (`2**70` reaches the task as `2**70`, not a float);
- they are keyword arguments only. A task with a required _positional-only_
  parameter can never be given one, and `@job` rejects it at import time;
- they survive the process. A retry six hours later gets the same arguments.

**The return value** is stored in `jorb.result` as `JSONB` and must be
JSON-serializable too. Return a reference (an S3 key, a row id) rather than a
payload; enqueue with `save_result=False` when the result is large and nobody
reads it.

### Sync, async, and async generators

`task()` may be a plain function, a coroutine function, or an async
generator. The worker calls `run()` — which by default is
`self.task(**self.job["kwargs"])` — in a thread from its own pool, then
awaits whatever came back and drains a generator:

```python
class StreamBatches(Job):
    """An async generator: the worker stores the list of everything yielded."""

    async def task(self, count: int = 3) -> Any:
        for i in range(count):
            yield {"batch": i}


# result == [{"batch": 0}, {"batch": 1}, {"batch": 2}]
```

Which to write:

| Shape                           | Use it when                                               | Cost                                                                       |
| ------------------------------- | --------------------------------------------------------- | -------------------------------------------------------------------------- |
| `def task(...)`                 | the work is blocking (a C library, `requests`, heavy CPU) | runs in a worker thread; **cannot be interrupted** by any timeout          |
| `async def task(...)`           | the work waits on I/O, or uses any DXE primitive          | interruptible at every `await`; required for `step()`, `sleep()`, `recv()` |
| `async def task(...)` + `yield` | you want partial progress recorded in the result          | the stored result is the list of every value yielded                       |

DXE primitives are `await`ed, so a job that checkpoints anything is an
`async def task`.

Override `run()` only when you need to change how arguments reach `task()`;
overriding it is also how a job gets at the row before dispatch.

### What you have on `self`

- `self.job` — the job's **whole row** as a dict: every `jorb` column is
  present. The commonly useful keys: `id`, `kwargs`, `queue`, `priority`,
  `uid`, `tags`, `error_count`, `attempts`, `run_epoch`, `admin_data`
  (your own annotations), the tenant and policy columns,
  and `schedule_id` (the schedule that minted this job, else None — see
  RECURRING_SCHEDULER.md § Pending keys). The examples below use
  `self.job["error_count"]` to mean "which attempt is this".
- `self.s` — the `Worker` running the job. `self.s.database` is the
  worker's platform `Database` (also what `transaction()` hands you) and
  `self.s.cache` is a plain per-worker dict for expensive objects you want to
  build once per worker, not once per job.
- The workers of one `hyper jobs worker` are THREADS of one process, so
  module-level state in your job code is shared by all of them, in parallel
  (the interpreter is free-threaded). Keep per-run state on the instance and
  per-worker objects in `self.s.cache`; a module-level object every worker
  writes needs its own lock, exactly as in any threaded program. A fleet run
  with `isolation = "processes"` (deployment-guide.md § Isolation) gives
  each worker a process of its own instead: module state is then per
  worker, and a job that kills its interpreter kills only its worker.
- `self.cancelled` — see [cooperative cancellation](#selfcancelled-stop-a-long-synchronous-loop).

---

## Registering and enqueueing

The dotted path always works:

```python
job_id = await client.enqueue("myapp.jobs.Greet", queue="default", name="ada")
```

The `@job` decorator adds a typed enqueue that validates keyword arguments
against the task signature **before** anything reaches the database:

```python
from hyperdjango.jobs import Job, job


@job
class ResizeImage(Job):
    """Registered, so it enqueues itself with checked keyword arguments."""

    async def task(self, url: str, width: int = 128) -> dict[str, Any]:
        return {"url": url, "width": width}


job_id = await ResizeImage.enqueue(client, queue=..., url="s3://bucket/a.png", width=64)
await ResizeImage.enqueue(client, widht=64)  # TypeError, before any INSERT
```

`enqueue_handle(...)` returns a `JobHandle` you can wait on, cancel, or read
events from. Decorate **every** subclass you enqueue: an inherited typed
enqueue is refused rather than silently enqueueing the parent's class.

A plain function can be decorated too, and becomes a Job subclass:

```python
@job  # fragment: registration shape only
async def resize_image(url: str, width: int = 128) -> dict: ...
```

Function jobs get no `self`, so they cannot use any durable primitive. Use a
`Job` subclass for anything that checkpoints.

### A stable name, apart from the module

A row carries its class's dotted path, so moving or renaming the module
strands every queued row and every schedule that names the old path. Give
the job a name of its own and the name is what every row and schedule
carries instead:

```python
@job(name="resize_image")
class ResizeImage(Job):
    async def task(self, url: str, width: int = 128) -> dict[str, Any]: ...


@job(name="send_receipt")  # fragment: a function job takes a name the same way
async def send_receipt(order_id: int) -> None: ...
```

`ResizeImage.enqueue(...)`, `job_name_of(ResizeImage)` and a schedule firing it
all write `resize_image`; `client.enqueue("resize_image", ...)` works too.
The module can then move anywhere -- the name follows the class, and rows
queued before the move run after it.

- A name is 1-255 letters, digits, `_`, `:` or `-`, starts with a letter or
  `_`, and has **no `.`**: a dotted string is a module path, a bare one is a
  name.
- A name is one class's. A second class declaring it is refused when it
  registers (`DuplicateJobName`, naming both); the same class statement run
  again (`--reload`) keeps its own name. A subclass of a named job is not
  that job: it keeps its own dotted path.
- A worker resolves a bare name **from the registry only** and never imports
  anything a bare name says -- not even with `jobs = ["*"]`. So the class
  must have registered: the worker imports every entry of `[worker] jobs` at
  start (a missing one is refused then, by name, before any worker runs), and
  a package's `__init__` imports the modules whose named jobs it offers -- or
  name the module itself in `[worker] jobs`. A name no class registered is
  refused by name, like a path outside the packages, and takes the ordinary
  retry path.
- A job without `name=` keeps its dotted path, exactly as before.

Enqueue-time options (queue, priority, `run_at`, `pending_key`,
`waitfor_job`, `capability`, retries, timeouts, tags) are documented in
[CLIENT_LIBRARY.md](CLIENT_LIBRARY.md#enqueuejob_name-kwargs).

When a job may run is measured on the **database's** clock, the one every
claim judges `run_at <= now()` on: an enqueue without `run_at` is due at the
database's `now()`, `run_in_seconds` is that `now()` plus the interval, and
an explicit `run_at` is an absolute instant written as given. Defer with
`run_in_seconds=`, never `run_at=utc_now() + …` — the application's clock is
not the one the claim reads, so a skewed host (or a test that moved the
platform's clock) would park the job in the database's future or past.

One of them reads backwards: **`priority` is inverted — LOWER is MORE
urgent** (100 is the default, 10 goes first, 900 is background work), and a
worker claims only jobs at or below its own ceiling (`hyper jobs worker --priority-ceiling`,
default 1000). `priority=5000` is therefore not "whenever you get around to
it" but a job no ordinary worker will ever claim, so the client refuses that
enqueue instead of writing a row nothing would run. If you really do run
workers for less-urgent work, say so on both sides —
`hyper jobs worker --priority-ceiling 5000` and `JobClient(db, priority_ceiling=5000)`; see
[OPERATIONS.md](OPERATIONS.md#priority-and-the-ceiling-a-worker-claims-under).

### Choosing your dedupe primitive

Three of those options stop the same job being enqueued twice, and they mean
different things. Pick by what you want to be true, not by which name reads
better — and the question that separates them is **what happens to the
duplicate**.

| Option         | Unique among                            | A duplicate enqueue…                                                                                        |
| -------------- | --------------------------------------- | ----------------------------------------------------------------------------------------------------------- |
| `pending_key` | `queued` rows, per queue                | is **ignored** — it raises, and the pending job is untouched; the key re-arms once claimed                  |
| `idempotency_key` | all rows, table-wide                    | **returns the existing job** untouched: this exact work happens at most once, until retention reaps the row |
| `debounce()`   | `queued` rows never claimed, table-wide | **moves the job** — later, and with the new arguments: the burst collapses into one run once it goes quiet  |

**`pending_key` collapses, then re-arms.** The unique index covers queued
rows only, so while a job sits in the queue a duplicate submission raises
`PendingKeyHeld` and you treat that as "already scheduled" —
but the instant a worker claims it, the key is free again. That is exactly
right for work that recurs: a nightly digest, a debounced re-index, a "the
cart changed, schedule a reminder" job. Tomorrow's is a legitimately new
job, and the key must not stop it.

Once released, the key is not taken back: a **retry, re-run or dead-letter retry
clears `pending_key` from the row it requeues** (as does a job's own
`reschedule()` or durable `sleep()`, which park it back in `queued` for the
nap; the monitor when it reclaims a job from a dead worker; and a waiter's
wake). So a job that failed
and was retried no longer collapses anything — it just runs, and a duplicate
submitted while it was out of the queue is a job of its own. That is the only
answer that works: the duplicate may already hold the key, and a requeue that
tried to take it back would raise instead of requeueing.

```python
# one pending reminder per cart; tomorrow's is a different job
from hyperdjango.jobs import PendingKeyHeld

try:
    await client.enqueue(
        "myapp.jobs.CartReminder",
        pending_key=f"cart_reminder:{cart_id}",
        cart_id=cart_id,
    )
except PendingKeyHeld:
    pass  # a reminder is already queued for this cart
```

That "queued rows only" predicate is also why **`pending_key` cannot be
combined with `waitfor_job` / `waitfor_group`** (a `ValueError` at the door,
beside the identical refusal for `debounce()`). A dependent job is inserted
`waiting`, which is outside the index, and the wake clears `pending_key` on
its way into `queued` — so the key would collapse nothing at any point in the
row's life and every duplicate would run, silently. Put the key on the job
that does the work, and let an unkeyed waiter depend on that job.

**`idempotency_key` holds, and does not re-arm.** The unique index has no state
predicate, so the row holds the key for its whole life — queued, running,
finished, dead-lettered alike — and a second enqueue does not raise: it returns
the existing job's id, which you observe or wait on exactly as if you had
just created it. That is right for work that must happen once and only
once: ship this order, charge this invoice, provision this account.

```python
# whoever calls this, however often, one shipment happens
job_id = await client.enqueue(
    "myapp.jobs.ShipOrder",
    idempotency_key=f"order:{order_id}:ship",
    order_id=order_id,
)
await client.wait_for_result(job_id)
```

**The horizon.** "At most once" lasts as long as the row does. When
retention reaps the terminal job (`--retention-days`, 30 by default) the key
is released, and the same identity enqueued afterwards is a new job. So
scope the key to a time the platform cannot outlive: `order:4711:ship` is
safe because order ids are never reused, `nightly-rebuild` is not, and
`nightly-rebuild:2026-07-29` is. If your key would be re-used inside the
retention window on purpose — because the work genuinely recurs — you wanted
`pending_key`.

**`debounce()` collapses a burst, and runs the freshest arguments.** The
other two leave the pending job alone; this one changes it. Each call parks
one job `period` seconds out (on the database's clock) and every duplicate
while it is still queued pushes `run_at` further out _and replaces the row's
kwargs_, so what
finally runs is a single job carrying the arguments of the last call. That
is right for work whose input is a moving target: re-index this document,
recompute this cart, reload the config that just changed nine times.

```python
# one re-index per document, 5s after the edits stop -- and never more
# than 30s after the first one, however long the editing goes on
job_id, created = await client.debounce(
    "myapp.jobs.ReindexDocument",
    key=f"reindex:{doc_id}",
    period_seconds=5.0,
    cap_seconds=30.0,
    doc_id=doc_id,
    revision=revision,  # the LAST revision is the one indexed
)
```

Because the kwargs are replaced, `debounce()` is **only** for work whose
latest arguments are the right ones. Work that must run with the arguments
it was first submitted with wants `pending_key`.

Two things bound it. `period` restates the wait rather than extending it, so
a caller asking for a shorter quiet window pulls the job in; and without
`cap`, a key bounced faster than its own period is deferred forever. Pass a
`cap` unless indefinite deferral is genuinely what you want. The key is
released when a **worker claims** the job, so the next burst opens a new
window while the collapsed one runs.

None of the three is an execution-side guarantee. All of them stop a
duplicate **row**; they do nothing about a job whose own `task()` runs twice
after a retry. That is what [`step()`](#step-do-not-do-that-twice) and
[`transaction()`](#transaction-exactly-once-for-writes-to-this-database)
are for, and the two layers compose: an `idempotency_key` makes the work exist
once, `step()` makes each part of it execute once.

---

## Which primitive, and when

This is the decision the rest of the document exists for. Plain code is the
default; everything else buys a specific guarantee at the price of a database
write.

| Reach for                                             | When                                                      | What you get                                                          |
| ----------------------------------------------------- | --------------------------------------------------------- | --------------------------------------------------------------------- |
| plain code                                            | cheap, deterministic, side-effect-free work               | nothing durable — it simply re-runs on the next attempt               |
| `await self.step(name, fn, ...)`                      | expensive or side-effecting work you do not want repeated | **at-least-once**: once its checkpoint commits, `fn` never runs again |
| `await self.transaction(name, fn, ...)`               | the work is a write to **this** database                  | **exactly-once**: the write and the checkpoint are one commit         |
| `await self.sleep(seconds)`                           | you need to wait                                          | the job leaves the worker entirely and resumes later                  |
| `await self.set_event(key, value)`                    | someone outside wants progress                            | a durable key/value readable by clients and operators                 |
| `await self.send(id, msg)` / `await self.recv(topic)` | jobs must coordinate                                      | a durable mailbox, each message consumed once                         |
| `await self.stream_write(key, value)`                 | output arrives in pieces and someone wants it as it does  | an ordered, durable stream a client reads live from any position      |
| `if self.cancelled:`                                  | a long **synchronous** loop                               | an operator's cancel can actually stop it                             |

Two rules apply to all of them, and they are the whole contract:

1. **Every checkpointed call consumes a sequence number, in call order.** The
   sequence must be identical on every attempt — see
   [determinism](#the-determinism-obligation).
2. **Everything checkpointed must be JSON-serializable** — a step's return
   value, an event's value, a message's payload.

### Plain code — the default

Recomputing a hash, formatting a string, filtering a list: cheaper to redo
than to checkpoint. A step costs a round trip and a row; do not spend one to
avoid an addition.

### `step()` — do not do that twice

```python
class ImportOrder(Job):
    """Two steps; the second fails once, and the first never runs twice."""

    async def task(self, order_id: int) -> dict[str, Any]:
        order = await self.step("fetch", self.fetch_order, order_id)
        await self.step("charge", self.charge, order)
        return {"imported": order["id"]}

    def fetch_order(self, order_id: int) -> dict[str, Any]:
        FETCHES.append(order_id)  # the expensive call you do not want repeated
        return {"id": order_id, "cents": 1999}

    def charge(self, order: dict[str, Any]) -> dict[str, Any]:
        if self.job["error_count"] == 0:  # fail once, to show the retry
            raise RuntimeError("payment gateway timed out")
        return {"charged": order["cents"]}
```

`FETCHES` is a module-level list standing in for the remote system, so the
test can count real executions. It enqueues this job, watches it fail and
retry, and asserts that `fetch` ran **once** across both attempts while
`charge` ran twice. That is the whole
value: the second attempt fast-forwards the completed prefix and resumes at
the failure.

`fn` may be sync or async; its result is recorded as `JSONB`. A **failed**
step is not a cached result — it re-executes on the next attempt — but the
error is recorded, so `hyper jobs jobs steps <id>` names the step that broke.

**`step()` is at-least-once.** The effect commits, then the checkpoint does,
and a crash in between re-runs `fn`. That window is inherent for work outside
this database, so **make the effect idempotent yourself**:

```python
async def charge(self, order_id: int, cents: int) -> dict:  # fragment
    return await payments.charge(
        idempotency_key=f"order-{order_id}",  # the provider dedupes the retry
        cents=cents,
    )
```

### `transaction()` — exactly-once for writes to this database

When the effect is a write to the same PostgreSQL the engine lives in, the
window closes completely: `fn` is handed the worker's platform `Database`
with a transaction open on it, and the checkpoint is written in that same
transaction.

```python
class RecordPayment(Job):
    """The write and its checkpoint are one commit, so neither can be lost."""

    async def task(self, order_id: int, cents: int) -> dict[str, Any]:
        return await self.transaction("record", self.record, order_id, cents)

    async def record(self, conn: Any, order_id: int, cents: int) -> dict[str, Any]:
        await conn.execute(
            "INSERT INTO guide_payment (order_id, cents) VALUES ($1, $2)",
            order_id,
            cents,
        )
        if self.job["error_count"] == 0:
            # a crash here rolls the INSERT back with the checkpoint
            raise RuntimeError("crashed after the write, before the commit")
        return {"order": order_id, "cents": cents}
```

The first attempt inserts and then raises; the insert rolls back with the
checkpoint. The second attempt inserts again and commits. The table ends with
**exactly one** row — which is what the test asserts.

The constraint is exact: **`fn` must use the `Database` it is handed**
(`conn.execute`, `conn.query`, `conn.query_one`, `conn.query_val`).
Anything it does through another database handle, over HTTP, or on the
filesystem is outside the transaction, is not rolled back with it, and is
at-least-once exactly like `step()`. Do not commit, roll back, or disconnect
it.

`transaction()` is otherwise identical to `step()` — same sequence number,
same replay, same `timeout=`, same recorded error. Details and the fencing
argument are in [DXE.md](DXE.md#transactional-steps).

### `sleep()` — wait without holding a worker

```python
class PollShipment(Job):
    """Publishes where it is, sleeps durably, then finishes."""

    async def task(self, order_id: int) -> dict[str, Any]:
        await self.set_event("stage", {"at": "awaiting-carrier"})
        await self.sleep(1)
        return {"order": order_id, "stage": "delivered"}
```

`await self.sleep(n)` checkpoints a wake time, requeues the job for the
future, and unwinds. While it sleeps the job is `queued` with a future
`run_at`, holding **no worker and no connection** — the test asserts
exactly that before waiting for the finish. Sleeping an hour costs nothing;
`await asyncio.sleep(3600)` costs a worker for an hour.

On resume, execution continues _past_ the sleep. A job requeued early sleeps
out the remainder rather than starting the wait again.

For "run me again later, from the top", use `await self.reschedule(30,
"minutes")` instead: it requeues the job without checkpointing a resume
point.

### `set_event()` / `send()` / `recv()` — coordination

`set_event()` publishes a durable key/value on the job. `send()`/`recv()` are
a durable mailbox: each message is consumed exactly once, and a retry of the
receiver replays the message it already consumed rather than eating another.

```python
class WaitForApproval(Job):
    """Announces itself, then blocks on its mailbox until someone decides."""

    async def task(self, order_id: int, timeout: float = 20) -> dict[str, Any]:
        await self.set_event("awaiting", {"order": order_id})
        decision = await self.recv(topic="approval", timeout_seconds=timeout)
        return {"approved": bool(decision and decision.get("ok"))}


class Approve(Job):
    """Delivers the decision to another job's mailbox."""

    async def task(self, dest: int) -> str:
        await self.send(dest, {"ok": True}, topic="approval")
        return "sent"
```

Both directions are executed: another job delivers the decision with
`send()`, and a client delivers the same decision with
`await client.send_message(job_id, {"ok": True}, topic="approval")`. Readers
outside the job use `await client.get_event(job_id, "awaiting", timeout=...)`.

`recv()` **occupies a worker while it waits** (it polls), so keep its
`timeout` short-ish and prefer `waitfor_job` dependencies for plain
"run after that one finished" ordering.

### `stream_write()` — output somebody reads while you produce it

Four ways a job says something to the outside, and each answers a different
question. Pick by the **conversation**, not by which call is nearest:

| Use              | To answer               | Reader sees                                         | Readable    |
| ---------------- | ----------------------- | --------------------------------------------------- | ----------- |
| `return`         | "how did it come out?"  | ONE value, once, at the end                         | after       |
| `set_event()`    | "where is it up to?"    | the LATEST value; earlier ones are overwritten      | during      |
| `stream_write()` | "what has it produced?" | EVERY value, in order, from any position            | during      |
| `send()`         | "who should act next?"  | one consumer takes each message and nobody else can | on delivery |

So: the answer the caller was waiting for is the **result** — one value, at
the end, and `enqueue_handle().wait()` or `use_result_from=` is how it
travels. A percentage, a phase name, a machine's current state is an
**event** — a reader wants the current answer and does not care how many
times it changed. A log line, a report row, a partial result is a **stream**
— dropping the middle would lose the output itself, and a reader can resume
at an offset. Work handed to exactly one other job is **mail**.

The two failure modes this table exists to prevent: returning a growing list
so a caller can watch it (nothing can read a result until the job ends —
stream it), and streaming a value that is only ever read last (two rows per
write to deliver what `return` delivers in none).

```python
class ReportJob(Job):
    """Streams each row as it is produced, then closes the stream."""

    async def task(self, account: int) -> dict[str, Any]:
        rows = await self.step("query", self.fetch_rows, account)
        for row in rows:
            await self.stream_write("rows", row)
        await self.stream_close("rows")
        return {"rows": len(rows)}
```

```python
async for row in client.read_stream(job_id, "rows"):
    render(row)
```

Each call site appends **exactly once** across every attempt — the row and
its checkpoint are one commit — so a job that streams half its rows and then
crashes streams the _rest_ on the retry rather than repeating what it already
sent. That is what makes the loop above safe to retry, and it is also why the
loop's LENGTH must be deterministic: `rows` comes from a checkpointed
`step()`, so the retry sees the same list and the same call sequence.

`stream_close()` is optional. Readers also stop when the job reaches a
terminal state, so close only when the stream ends before the job does.

The costs are worth knowing: two rows per value (the stream row and its
checkpoint), and a job whose reader is live pays a notification per append.
Stream what a human or a client is watching; write bulk output to storage and
stream the progress.

### `self.cancelled` — stop a long synchronous loop

An operator cancel (`hyper jobs jobs cancel`, `client.cancel_job`) is delivered
to the running worker, which cancels the task **at its next `await`**. An
async job therefore stops on its own. A synchronous loop has no await points,
so nothing can interrupt it — unless it looks:

```python
class ReindexEverything(Job):
    """A long synchronous loop that asks whether an operator cancelled it."""

    def task(self, batches: int = 600) -> dict[str, int]:
        done = 0
        for _ in range(batches):
            if self.cancelled:  # operator asked us to stop
                break
            time.sleep(0.05)  # one batch of real work
            done += 1
        return {"batches": done}
```

The job is recorded `cancelled` either way — the worker does not wait for the
loop. What polling buys is that the **thread ends**: a loop that never looks
keeps a slot in the worker's job-thread pool until it finishes on its own,
and enough of those make the worker stop claiming (see
[OPERATIONS.md](OPERATIONS.md)). The test asserts the pool is empty seconds
after the cancel, against a loop that would otherwise have run for 30.

Two things `self.cancelled` is **not**:

- **It is not a timeout signal.** It reports only that an operator requested
  cancellation. Neither the job's deadline nor a step budget sets it. A
  synchronous loop that wants to bound itself must watch its own clock.
- **It is not observable from a blocking call inside an async job.** The flag
  is set by the worker's event loop, so a synchronous `fn` that blocks the
  loop inside `await self.step(...)` never sees it change. It works in a
  wholly synchronous `task()`, which the worker runs in a thread while the
  loop stays free.

---

## The determinism obligation

Checkpoints are keyed by **position**: the first checkpointed call in an
attempt is step 1, the second is step 2. So the _sequence_ of those calls
must be the same on every attempt — `step()`, `transaction()`, `sleep()`,
`send()`, `recv()`, `stream_write()` and `stream_close()` all consume a
number. (`set_event()` does not: it overwrites one row per key and has
nothing to replay.)

This is enforced. The recorded name is compared on replay:

```python
class BranchOutsideStep(Job):
    """WRONG: the branch changes which step is number 1."""

    async def task(self) -> dict[str, Any]:
        if self.job["error_count"] == 0:
            await self.step("probe", lambda: {"seen": True})
            raise RuntimeError("something transient")
        return await self.step("finish", lambda: {"ok": True})
```

Attempt 2 records nothing and fails with `NondeterminismError`, retries until
`max_attempts` is spent, and dead-letters carrying this message — which the
test asserts verbatim:

```
step 1 was 'probe' on a previous attempt but is 'finish' now
— job code must be deterministic outside steps
```

The fix is never "make the code deterministic" — it is to move the
nondeterminism **inside** a step, where its answer is checkpointed and every
later attempt replays the same one:

```python
class BranchInsideStep(Job):
    """RIGHT: the choice is checkpointed, so every attempt makes it again."""

    async def task(self, order_id: int) -> dict[str, Any]:
        charged = await self.step("was-charged", self.was_charged, order_id)
        if charged:
            await self.step("refund", self.refund, order_id)
        return {"refunded": charged}

    def was_charged(self, order_id: int) -> bool:
        CHARGE_LOOKUPS.append(order_id)  # a fact that could change under us
        return True

    def refund(self, order_id: int) -> dict[str, Any]:
        if self.job["error_count"] == 0:
            raise RuntimeError("refund API unavailable")
        return {"refunded": order_id}
```

The lookup happens once, on the first attempt. The retry takes the same
branch even if the answer would be different now — which is the point:
`self.job`, `now()`, `random`, and a remote read are all things that change
between attempts, and a step is how you freeze one.

Loops are fine as long as their length is fixed by something checkpointed
(the job's kwargs, or a step's result). A loop over "whatever the API returns
today" is not.

---

## Timeouts

Two ceilings, and the tighter one wins.

**The job's deadline** comes from `timeout_seconds` at enqueue, else the
class attribute, else the worker's `--default-timeout-seconds` (an hour):

```python
class Impatient(Job):
    """A job-level ceiling: this job may never run longer than a second."""

    timeout_seconds = 1

    async def task(self) -> str:
        await asyncio.sleep(30)
        return "never"
```

`timeout_seconds` is seconds, fractional (`0.5` is half a second -- the same
meaning as the in-process task queue's option of that name).
`timeout_seconds = None` means no ceiling (the platform's one spelling of "no
limit"; `0` is refused when the class is defined); leaving it unset
(`WORKER_TIMEOUT`, the default) defers to the worker's
`--default-timeout-seconds`, whose own `none` is no timeout either. Blowing it records `Job timed out after 1s` and takes the retry path,
so a job that always overruns eventually dead-letters. Enqueue with
`on_timeout="fail"` to make the first overrun terminal instead. That policy
is about the job's deadline whichever of the three sources supplied it — pass
it alone and it still applies to the class attribute and to the worker
default, neither of which the caller can see from the enqueue site.
`on_timeout` is `"retry"` or `"fail"`; anything else raises at enqueue,
because the worker reads any non-`"retry"` value as terminal.

**A per-step budget** bounds one step, so one slow call cannot spend the
job's whole budget anonymously:

```python
class RenderReport(Job):
    """A per-step budget: the step that hangs is the one that is blamed."""

    step_timeout_seconds = 5  # default budget for every step in this job

    async def task(self) -> dict[str, Any]:
        rows = await self.step("gather", self.gather)
        return await self.step("render", self.render, rows, timeout_seconds=0.2)
```

`timeout_seconds=` on the call wins over `step_timeout_seconds` on the class; `timeout_seconds=None`
removes the budget for that call; `None` on the class (its default) means
unbounded, and 0 is refused on either. `timeout` is consumed by the primitive,
not forwarded — a function with its own `timeout=` keyword must be bound first
(`self.step("x", lambda: fn(timeout=5), timeout_seconds=30)`).

Blowing a step budget is a **step failure**, not a job verdict: it records
`StepTimeoutError` against that step (`hyper jobs jobs steps <id>` names it) and
takes the ordinary retry path, so the next attempt fast-forwards the
completed prefix and re-runs only the step that hung. The test asserts both
halves: `gather`'s output survives, `render` carries the error.

**How they compose.** The job deadline is a ceiling: a step budget is armed
only while it is _strictly tighter_ than the time the job has left. Once the
job's own deadline binds, the step budget is not armed at all and the job
timeout fires alone. A step can never extend the job, and one overrun is
never reported as two failures.

**What a timeout cannot do.** Cancellation is delivered at an `await`. An
async `fn` is genuinely stopped; a **blocking synchronous** `fn` starves the
timer that would fire and runs to completion, and if it succeeded its result
is recorded as a success. The overrun is logged and nothing else can be done
about it — bound blocking work by making it interruptible, or give it its own
worker. See [DXE.md](DXE.md#what-a-timeout-can-and-cannot-interrupt).

Catching your own cancellation to release something and re-raising is fine.
Catching it and returning normally is refused: the timeout is recorded
instead of the invented result.

---

## Retries and failure

Any exception out of the job is a failure. The **same row** is requeued with
a backoff delay until the retry budget is spent:

- `max_attempts` (default 10) is the number of _attempts_, not extra ones.
- `retry_strategy` is `exponential` (default), `linear`, `fibonacci`,
  `quadratic` or `fixed`, shaped by `retry_delay_seconds` (1s; fractional,
  so `0.05` is 50 ms), `retry_backoff` (the exponential multiplier, 2.0) and
  `max_retry_delay_seconds` (3600s), with jitter (up to 10% of the delay, capped
  at 5s) so a fleet does not retry in lockstep.
- Override `rescheduleBackoff()` on the class for a policy of your own.

Those five are the retry options, and each can be named in four places. For
every one of them the first that names it wins:

1. the enqueue's own (`enqueue(..., max_attempts=2)`), or a DAG node's
   (`.node(max_attempts=2)`);
2. for a DAG node, its DAG's `@dag(node_defaults={...})`
   ([DAGS.md](DAGS.md#declaring-a-dag));
3. the job class's setting, below;
4. the worker's `--max-attempts`, else the defaults above.

The worker that runs the job resolves them, so the order holds however the job
was enqueued: by class, by name from a process that never imported the class,
by a schedule, in a batch, as a DAG node. A retry option the enqueue does not
name is `NULL` on the row until then; once the job has run, the row carries
the policy it ran under (the monitor, which never loads your class, retries a
timed-out or lost attempt under the same one).

A class declares its policy as class settings, checked when the class is
defined (a value that is no policy is refused by name):

```python
class SyncInventory(Job):
    """Declares its own retry policy: every enqueue of it -- by name, from a
    schedule, as a DAG node -- spends it unless the enqueue names its own."""

    max_attempts = 4
    retry_strategy = "fixed"
    retry_delay_seconds = 0

    def task(self) -> None:
        raise ConnectionError("warehouse API down")
```

Enqueued with no retry options it attempts four times; enqueued with
`max_attempts=2`, twice.

A FUNCTION job declares the same settings on its decorator -- the five retry
options, `timeout_seconds`, `retry_on` and `idempotent` (below) -- and they
are set on its generated class and checked there exactly as a class's own
(a value that is no policy is refused by name at the decorator):

```python
@job(
    name="sync_prices",
    max_attempts=4,
    retry_strategy="fixed",
    retry_delay_seconds=0,
    timeout_seconds=60,
    retry_on=(ConnectionError,),
)
async def sync_prices(region: str) -> int: ...
```

Left out, each is the Job default (nothing declared: the worker's budget and
timeout, every failure retried, idempotent). A `Job` subclass declares them
as class attributes; naming them on `@job(...)` for a class is refused, as
hooks are, so a class never has two sources of one setting.

```python
class AlwaysFails(Job):
    """Exhausts its retries and ends `dead_lettered` — the dead-letter state."""

    def task(self) -> None:
        raise ValueError("nothing here works")
```

Enqueued with `max_attempts=2`, this attempts twice and ends `dead_lettered` with
`error_count == 2`.

Two class declarations refuse a retry the budget would allow, each writing
its reason into the row's `error_message`:

```python
class ChargeCard(Job):
    idempotent = False  # charging twice is NOT harmless
    retry_on = (ConnectionError,)  # a declined card is not fixed by retrying

    def task(self, order_id: int) -> None: ...
```

- **`retry_on`** — a failure whose exception is outside the tuple
  dead-letters at once (`not retried: ValueError is not in retry_on
  (ConnectionError)`); `None`, the default, retries every exception. A
  timeout follows `on_timeout`, not this.
- **`idempotent = False`** — the engine is at-least-once by default: a job whose
  worker was lost mid-run is requeued (that lost attempt counts as a failed
  one against `max_attempts`, so a job that crashes its worker every time
  dead-letters at its budget), and a timed-out attempt retried. A
  class that is not idempotent is stamped on its row as it starts running,
  and then: the monitor DEAD-LETTERS it when its worker is lost mid-run
  (`the worker running this job was lost mid-run and the job is not
  idempotent`), and a timeout is not retried when the attempt may still be
  running — a sync task's thread, which nothing can stop, or any attempt the
  monitor finds past its deadline. A job still only `claimed` never ran your
  code and is requeued either way. Prefer making the effect idempotent
  (`transaction()`, an idempotency key) over declaring it not: a
  non-idempotent job's failure is a human's to look at.

**`dead_lettered` is terminal, and it _is_ where the dead letters are** — there is no
separate table. The row keeps its arguments, its `error_message`, its
`error_backtrace`, and every checkpoint it wrote, which is what makes a
dead-lettered job debuggable and resumable:

```
hyper jobs jobs steps <id>            # which step failed, and why
hyper jobs jobs rerun <id> --resume   # resume: completed steps fast-forward
hyper jobs jobs rerun <id>            # restart: discard checkpoints first
```

Fresh is the default — a plain `rerun` discards the checkpoints; there is
no `--fresh` flag (`fresh=` is the `AdminAPI.rerun_job` keyword). Rerun
fresh when the recorded results are _wrong_ (you fixed a bug in a step);
`--resume` when they are merely incomplete.

Failures that are not exceptions from your code:

| Situation                        | Recorded as                       | Retried?                                              |
| -------------------------------- | --------------------------------- | ----------------------------------------------------- |
| the job's deadline expires       | `Job timed out after Ns`          | yes, unless `on_timeout='fail'`                       |
| a step blows its budget          | `StepTimeoutError` on that step   | yes, as an ordinary step failure                      |
| the step sequence changed        | `NondeterminismError`             | yes, and it will keep failing until the code is fixed |
| an operator cancels              | state `cancelled`                 | no — terminal                                         |
| the worker is superseded mid-run | nothing; the attempt is abandoned | the live attempt owns the row                         |

### Lifecycle hooks — act on an outcome once it is recorded

Override any of three methods to hear how an attempt ended:

```python
class NotifyOnOutcome(Job):
    """Says how it went once the outcome is recorded: never before, and
    nothing it raises can change it."""

    async def task(self, order_id: int, fail: bool = False) -> dict[str, int]:
        if fail:
            raise ConnectionError("carrier unreachable")
        return {"order_id": order_id}

    async def on_success(self, result: dict[str, int]) -> None:
        OUTCOMES.append(("shipped", result["order_id"]))

    def on_retry(self, error: BaseException, attempt: int, delay: timedelta) -> None:
        OUTCOMES.append((f"retry {attempt}", self.job["kwargs"]["order_id"]))

    def on_failure(self, error: BaseException) -> None:
        OUTCOMES.append(("gave up", self.job["kwargs"]["order_id"]))
```

- **`on_success(result)`** — the job finished; `result` is what `task()`
  returned (also when the row does not store it, `save_result=False`).
- **`on_retry(error, attempt, delay)`** — attempt number `attempt` (1 for the
  first) failed with `error` and the row is requeued to run as `attempt + 1`
  after `delay` (a `timedelta`).
- **`on_failure(error)`** — the job was dead-lettered (`dead_lettered`): retries
  spent, a retry refused (`retry_on`, `idempotent`), `on_timeout='fail'`, or a
  result that cannot be stored -- refused at its write, or where the task
  built it (`ResultRefused` from `MaterializeResult` / `CheckResult`), never
  retried either way. A timeout's `error` is the worker's
  `JobTimeout`.

The worker calls the hook **after** the outcome is written, so a hook can
never change it: one that raises (or overruns the class's `hook_timeout_seconds`,
60 s by default) is logged with the job, counted in
`hyperdjango_jobs_hook_errors_total{hook}`, and the worker carries on. Each runs
once per outcome, in the job's tenant and under the span that enqueued it: an
`async def` hook on the worker's loop, a `def` hook on one of its job threads
(so it may block). Only an outcome the worker itself wrote fires a hook — a
**cancel fires none** (the operator's decision, not the job's result; the
circuit breaker does not count it either), nor does a reschedule or durable
sleep, an attempt that was superseded, or a lost worker's job that the
monitor requeues or dead-letters. So a hook is a notification, not a
guarantee: work that must happen with the outcome belongs in the job (or in a
`transaction()`), not in its hook.

A function job takes its hooks from the decorator, without `self`:

```python
@job(on_success=record_done, on_failure=alert_oncall)
async def resize_image(url: str, width: int = 128) -> dict: ...
```

---

## Resources and large results

A task names the clients it needs by **type**, as a route handler does with
`app.provide`, and a job whose answer is too big for a row keeps it in a
**result store**. The warehouse below exports a day of orders -- possibly
millions of rows -- and loads it; the warehouse client is handed to both
jobs, and the export never touches JSONB:

<!-- writing-jobs-example: warehouse/jobs.py -->
```python
from dataclasses import dataclass, field

from hyperdjango.jobs import Job, dag, job
from hyperdjango.jobs.stored_results import StoredResults
from hyperdjango.storage import default_storage


@dataclass
class Warehouse:
    """The warehouse client: one per process, handed to each task asking for it."""

    dsn: str
    loaded: dict[str, int] = field(default_factory=dict)

    async def rows(self, day: str) -> list[dict[str, int | str]]:
        return [{"day": day, "order": n, "amount": 10 * n} for n in range(1, 4)]

    async def load(self, table: str, rows: list[dict[str, int | str]]) -> int:
        self.loaded[table] = self.loaded.get(table, 0) + len(rows)
        return len(rows)


#: Big results go to the platform's storage; the job's row keeps a pointer.
EXPORTS = StoredResults(default_storage(), name="warehouse_exports", prefix="exports")


@job(name="wh_export", result_store=EXPORTS)
class ExportDay(Job):
    async def task(
        self, wh: Warehouse, day: str | None = None
    ) -> list[dict[str, int | str]]:
        # outside a DAG run, the day it is asked for; inside one, the run's day
        when = day if day is not None else self.run.logical_at.date().isoformat()
        return await wh.rows(when)


@job(name="wh_load")
async def load_day(rows: list[dict[str, int | str]], wh: Warehouse) -> int:
    return await wh.load("orders", rows)  # rows: the export, read back from its store


@dag(name="warehouse.daily")
def daily() -> None:
    load_day.node(rows=ExportDay.node())
```

<!-- writing-jobs-example: warehouse/app.py -->
```python
from hyperdjango import HyperApp
from hyperdjango.conf import get_setting
from hyperdjango.jobs.queue import JobQueue

from warehouse.jobs import Warehouse, daily

app = HyperApp(title="Warehouse", database=get_setting("DATABASE_URL"))


async def connect_warehouse():
    warehouse = Warehouse(dsn="postgresql://warehouse.internal/analytics")
    yield warehouse  # built once per process, when the queue starts
    # ... close its connections here: after the workers drained ...


loads = JobQueue(app.db, name="warehouse")
loads.provide(Warehouse, connect_warehouse)
loads.dag(daily)
loads.schedule(daily, cron="0 3 * * *")
loads.install(app)
```

**Resources** (`hyperdjango.jobs.resources`):

- **Which parameter is a resource is decided by its annotation alone.** Job
  arguments are JSON values, so a parameter annotated with a class that
  cannot be one -- anything but `str`, `int`, `float`, `bool`, `None`,
  `bytes`, the containers, a `BaseModel`, an `Enum`, a `TypedDict` /
  `NamedTuple`, the date, time, decimal and UUID types, `object` and `Any`
  -- is a resource (`*args` / `**kwargs` never are).
  `wh: Warehouse` is one; `day: str`, `rows: list[...]` and
  `wh: Warehouse | None` (a union, not a class) are arguments. The enqueuing
  process, the DAG declaration and the worker agree on it without sharing
  anything.
- **Never an argument, never stored.** An enqueue, a schedule or a DAG node
  that passes one is refused by name (`ResourceArgumentRefused`), and the
  typed enqueue does not count one as missing: `ExportDay.enqueue(client)`
  needs no `wh`.
- **Provided by type**: `queue.provide(Warehouse, provider)` -- the object
  itself, or a function or class building it (sync, `async`, or a generator
  that yields it and closes it after the `yield`). A factory runs once per
  process when the queue starts (`install(app)`'s startup awaits
  `queue.start_resources()` before the workers start) and its generator is
  closed after the shutdown sequence drained the workers. A type only the
  application provides -- `app.provide(Database, db)`, the route providers --
  is injected too: one mapping of type to object; the queue's own wins.
- **A missing provider fails the job at claim, by name**: the worker checks
  every resource parameter before the task runs; one with no provider (and no
  default) dead-letters the job naming the parameter and the type -- never
  midway through its work. A parameter with a default gets the default.
- **A standalone worker gets the same providers**: `hyper jobs worker --app
  myapp.app:app` (or `app = "myapp.app:app"` in `jobs.toml`'s `[worker]`
  table) imports the application and injects what it declares for the
  queues the worker serves -- each installed queue's `queue.provide`, then
  `app.provide` -- built once per worker process before any job is claimed
  and closed after the workers stop (with `--isolation processes`, each
  worker process builds its own). Two served queues providing one type two
  ways are refused at start, naming both. Without `--app` the fleet provides
  nothing, and a job needing a resource is dead-lettered at claim, naming it.
- **Assets and checks take them too**: a function `@asset` or `@asset_check`
  names its resources after its context -- `def prices(ctx, api: PricingApi)`
  -- injected and refused exactly as a task's ([ASSETS.md](ASSETS.md#declaring-assets)).

**Large results** (`hyperdjango.jobs.stored_results`):

- `@job(result_store=StoredResults(storage))` -- or `@dag(result_store=...)`
  for every node of a DAG's runs (a job's own store wins) -- writes the
  result through `hyperdjango.storage` (`default_storage()`, or any
  `Storage`, an S3 backend registered with `register_storage_backend`
  included). A `jorb_stored_result` row records the store's name, the
  object's path, its size and its SHA-256; `jorb.result` holds only the
  pointer `{"$stored": <row id>}`.
- **Read back transparently, and checked**: a downstream node's binding,
  `self.run.upstream`, a `use_result_from` reader's `upstream_result`,
  `wait_for_result` and `get_job_result` get the value. An object whose size
  or SHA-256 differs from its row is refused by name (`StoredResultCorrupt`:
  the row, the store, the path), one that is gone is `StoredResultMissing`;
  a node whose upstream reads back wrong is dead-lettered before it runs.
- **Lossless or refused**: the object is the result's JSON document, given
  back exactly (dict key order included); a value with no JSON form is
  refused as an inline result is. `{"$stored": <int>}` is the pointer's shape,
  so an inline result that is one (or a top-level list holding one) is
  refused when the job finishes.
- **The list a mapped node expands over stays inline** (the run's gate
  expands it in the database); the mapped children's results are stored, and
  the collected list resolves element by element.
- **Deleted with the job**: the row's job is a foreign key `ON DELETE SET
  NULL`, so whatever deletes the job -- retention, an operator -- leaves the
  row for the monitor's `stored results` sweep, which deletes the object and
  then the row. The sweep runs in a process that declares the store (its
  name resolves to its storage there): an application's embedded
  housekeeping, or `hyper jobs monitor --app module:variable`. A store no
  sweeping process declares is named in the monitor's warning, never
  silently left.
- A run whose store this process does not declare dead-letters its node at
  claim, by name: its result never goes to JSONB instead.
- **An asset's value** (`MaterializeResult(value=...)`) goes through its
  `@asset(result_store=...)` the same way; the stored row is held by its
  materialization too, so it outlives the job until the materialization
  ages out, and a downstream asset taking it (`ins=`) reads it back checked
  ([Values between assets](ASSETS.md#values-between-assets)).

Testing both without a worker -- the fake warehouse handed in -- is in
[TESTING.md](TESTING.md#running-jobs-inline).

---

## Job tags

`tags` are your own labels — customer, region, batch — indexed for filtering:

```python
job_id = await client.enqueue(
    "myapp.jobs.Greet", tags={"customer": "acme", "batch": 42}, name="acme"
)
jobs = await client.search_jobs(tags={"customer": "acme"})
```

...and `hyper jobs jobs list --tag customer=acme`. They are a flat dict of
scalars, each its own `jorb_tag` row, matched pair by pair (extra tags never
disqualify a job; a value matches its own type only), and they
are deliberately _not_ `admin_data`, which is your free-form annotation and
is not indexed. Full rules in
[CLIENT_LIBRARY.md](CLIENT_LIBRARY.md#8-job-tags).

## Tenant and trace

A job runs inside the tenant its enqueue was inside, and as a child of the
span that enqueued it, whether its `task` is async (it runs on the worker's
loop) or sync (a job thread, which inherits the same context):

```python
with tenant_context(42, kind=TenantKind.ORGANIZATION):
    await client.enqueue("myapp.jobs.Rollup")  # runs in org 42

await client.enqueue("myapp.jobs.Rollup", tenant=None)  # unscoped, on purpose
await client.enqueue("myapp.jobs.Rollup", tenant=TenantRef(7))
```

Inside the job `get_tenant()` answers the enqueuer's tenant, so tenant-scoped
querysets scope themselves, and every log line and span of the job joins the
enqueuing request's trace. The row records both as columns -- the tenant in
`tenant_kind`, `tenant_id`, `tenant_hierarchy` and `tenant_slug`
(`hyperdjango.tenancy.TenantColumns`), the traceparent in `trace` -- and the
table refuses a tenant half set (kind without id, or id without kind), so a
job never runs in no tenant or the wrong one. The same holds for the rest of
what the worker reads per job (`save_result`, `use_result_from`, the retry
and timeout columns): see
[CLIENT_LIBRARY.md](CLIENT_LIBRARY.md#what-the-row-records).

---

## Serving HTTP from a job class

A job class can answer HTTP addressed to it — a webhook that enqueues the
job, a status page for its own work, a small control surface. Override the
`web()` classmethod; the application serving the class's queue — the PyJobby
front, `hyper jobs web`, and any application that `JobQueue.install(app)`s
— serves it at `/jobs/web/<job_name>` and every path below it, for
`GET`, `POST`, `PUT`, `PATCH` and `DELETE`:

```python
from hyperdjango import Response
from hyperdjango.body import read_body
from hyperdjango.jobs import Job
from hyperdjango.jobs.access import VIEW
from hyperdjango.jobs.job_web import JobWebContext
from hyperdjango.request import Request
from hyperdjango.validation.core import BaseModel


class EnqueueBody(BaseModel):
    queue: str
    note: str


class EchoWeb(Job):
    def task(self, note: str = "") -> str:
        return note

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response:
        if request.method == "POST":
            body = await read_body(request, EnqueueBody)
            job_id = await context.client.enqueue(
                context.job_name, queue=body.queue, note=body.note
            )
            return Response.json({"enqueued": job_id}, status=201)
        return Response.json({"class": context.job_name, "subpath": context.subpath})


class StatusPage(Job):
    web_permission = VIEW  # a read a viewer may make

    @classmethod
    async def web(cls, request: Request, context: JobWebContext) -> Response: ...
```

What the handler is given: the platform `Request`, and a `JobWebContext`
naming the class (`job_name`, the dotted path the request addressed),
`subpath` (the rest of the path below it, `""` for the class's own path), the
jobs `database` the serving application keeps its rows on and a `client`
(`JobClient`) on it for this request. The original engine handed `web()` the
request alone, on a listener of each worker's own; the context is what that
listener's process gave a handler implicitly.

Who reaches it is decided before the handler runs, by the platform's guards:

- an anonymous caller is refused **401** on every path — whether the class
  exists is not said;
- a path naming no class this process defined, or a class that does not
  override `web()`, is the unified **404**. A class the serving process
  defined (an application's own, beside its `JobQueue`) resolves from the job
  registry; a front also imports the deployment's declared job packages
  (`[worker] jobs`) on its first request, exactly as a worker imports them at
  start, and serves the classes they register. The URL is **never imported**
  — not even a module below a declared package: the class's permission is
  asked once the class is in hand, so an import the URL chose would run
  module code for any signed-in caller. The `"*"` any-import opt-in opens
  rows, never URLs;
- a caller without the class's `web_permission` is refused **403**. The
  default is the operator permission (`jobs.operate`); a class names
  `jobs.view` for a read, or any permission codename the
  application's RBAC grants;
- a caller is a signed-in session, or a platform API key whose owner holds
  the permission (`Authorization: Bearer`, `X-API-Key`; see
  [ADMIN_TOOLS.md](ADMIN_TOOLS.md#scripting-the-api-with-a-key)). An unsafe
  method on a session cookie is CSRF-checked like every other route; a
  request whose one credential is a key is not.

What the handler raises is answered as every platform route answers it: an
`HTTPException(409, "busy")` is a 409 with the unified body
(`{"detail", "status"}`), anything else the unified 500 (its text is not
echoed). Read a request body with the platform's reader (`read_body(request,
Model)`), so a malformed body is the unified 400 naming the field.

The old `[web_listen]` table (TCP or Unix sockets per worker, a `paths`
allowlist) is refused by name: there is no listener to configure and nothing
to allowlist — overriding `web()` is the declaration, and the guard is the
permission.

## A checklist for a new job

1. Are the arguments JSON-serializable ids rather than objects? A client is a
   resource (`queue.provide`), not an argument.
2. Is the result small — a reference, not a payload? If not, give the job a
   `result_store`.
3. Is every expensive or side-effecting call inside a `step()`?
4. Is every external effect idempotent, or is it a `transaction()` on this
   database?
5. Is the sequence of checkpointed calls the same on every attempt?
6. Does anything nondeterministic that a branch depends on live _inside_ a
   step?
7. Does every wait use `sleep()` rather than `asyncio.sleep()`?
8. Does the slowest step have a `timeout=`, and does the job have a `timeout`
   it could actually meet?
9. If it is a long synchronous loop, does it check `self.cancelled`?
10. Will its module ever move? Then give it `@job(name=...)` before the first
    row is queued.

---

## Where the examples live

`pyjobby_tests/test_writing_jobs.py` holds every class above and runs each one
against a live worker: the retry that skips a completed step, the rolled-back
transaction, the durable sleep that releases its worker, the mailbox
round-trip, the cancelled loop that frees its thread, the blown step budget,
the dead-lettered job, and the `NondeterminismError` message quoted here.
The warehouse example above runs from the page itself, with the inline
runner and a fake warehouse (`pyjobby_tests/test_inline_page_examples.py`).
Change the API and the guide fails a test.
