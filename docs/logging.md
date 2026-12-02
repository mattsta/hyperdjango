# Logging

Production-grade structured logging with loguru-compatible API, native Zig timestamp acceleration, ANSI colorization, and four sink types. HyperDjango's logging system is purpose-built for high-throughput servers: timestamps are generated in Zig (8.3x faster than Python's `datetime.now()`), basename extraction is 1.9x faster, and module resolution is 3.7x faster than stdlib equivalents.

Unlike Python's `logging` module which requires configuring loggers, handlers, filters, and formatters separately, HyperDjango logging uses a single `logger` object with a chainable API. Add sinks, bind context, filter by level or module -- all from one import.

## Quick Start

```python
from hyperdjango.logging import logger

logger.info("Server started on {host}:{port}", host="0.0.0.0", port=8000)
logger.warning("Slow query: {ms}ms", ms=150)
logger.error("Connection failed: {err}", err=e)
```

Output (with default console sink):

```
2026-03-26 14:30:00.123 | INFO     | app:startup:42 - Server started on 0.0.0.0:8000
2026-03-26 14:30:00.456 | WARNING  | app:handle:87 - Slow query: 150ms
2026-03-26 14:30:01.789 | ERROR    | app:connect:23 - Connection failed: ConnectionRefusedError(...)
```

## Logger API

The global `logger` singleton is the primary interface. All logging methods accept a message template with `{}` placeholders and keyword arguments for interpolation.

### Log Level Methods

```python
logger.trace("Entered function {name}", name="process_order")
logger.debug("Cache lookup key={key} hit={hit}", key="user:42", hit=True)
logger.info("User {user} logged in from {ip}", user="alice", ip="10.0.0.1")
logger.success("Migration {name} applied in {ms}ms", name="0042_add_index", ms=12)
logger.warning("Connection pool at {pct}% capacity", pct=85)
logger.error("Failed to send email to {to}: {err}", to="bob@example.com", err=e)
logger.critical("Database connection lost, shutting down")
```

Each method has the signature:

<!-- doc-example: illustrative — a signature, not a statement; there is no body to parse -->

```python
def info(message: str, *args: object, **kwargs: object) -> None
```

The `message` parameter supports Python-style `{}` format placeholders. Named placeholders are filled from `**kwargs`. Positional `{0}`, `{1}` placeholders are filled from `*args`.

### Log Levels

| Level      | Value | Description                                                   |
| ---------- | ----- | ------------------------------------------------------------- |
| `TRACE`    | 5     | Fine-grained debugging (function entry/exit, variable values) |
| `DEBUG`    | 10    | Diagnostic information for developers                         |
| `INFO`     | 20    | General operational messages (startup, shutdown, config)      |
| `SUCCESS`  | 25    | Confirmation that something worked as expected                |
| `WARNING`  | 30    | Something unexpected but non-fatal (deprecation, fallback)    |
| `ERROR`    | 40    | A significant problem that prevented an operation             |
| `CRITICAL` | 50    | A fatal condition requiring immediate attention               |

### Custom Levels

Register application-specific log levels:

```python
logger.level("AUDIT", no=35, color="<cyan>", icon="@")

logger.log("AUDIT", "User {user} changed password", user="alice")
```

Parameters:

- `name` -- level name (uppercase string)
- `no` -- numeric severity (determines filtering order)
- `color` -- ANSI markup tag for console output (optional)
- `icon` -- single-character icon shown in formatted output (optional)

## Sinks

Sinks are output destinations for log records. The default configuration includes a single `ConsoleSink` writing to stderr — stdout carries a command's payload (`hyper doctor --json`, `hyper inspectdb`, `hyper routes`), so diagnostics stay out of it. Add additional sinks with `logger.add()`.

### logger.add()

<!-- doc-signature: hyperdjango.logging.Logger.add -->

```python
handler_id = logger.add(
    sink,  # Sink target (see below)
    level="DEBUG",  # Minimum level for this sink
    format="",  # Custom format string ("" = default template)
    filter=None,  # Filter function or dict
    colorize=None,  # Force color on/off (None = auto-detect)
    serialize=False,  # Output as JSON lines
    enqueue=True,  # This handler's records go to the background writer (False: written on the logging thread)
    rotation=None,  # Path sinks only: when to start a new file
    retention=None,  # Path sinks only: how many rotated files to keep
    compression=None,  # Path sinks only: how to compress rotated files
)
```

`sink` may be omitted (`logger.add(level="WARNING")`), which adds a console
sink on stderr. `format` defaults to `""`, which selects the built-in template.

`sink` is either a DESTINATION — a path, a stream, `None`, `"json"`, a
callable, a `logging.Handler` — which `add()` builds a sink around, or a SINK
INSTANCE (`ConsoleSink`, `JsonSink`, `FileSink`, or any object with `write()`
and `stop()`), which is installed as the handler's sink exactly as given.
`level`, `format`, `filter` and `colorize` are honoured either way. A sink
instance is never wrapped: it already owns its destination, and a second sink
over the same file or stream would be a second writer.

`rotation`, `retention` and `compression` describe a FILE's lifecycle, and
`add()` can only apply them by constructing the file sink itself — which it
does for one sink form, a path. Passing any of the three with a stream,
`"json"`, a callable, a `logging.Handler` or a sink instance is refused with a
`ValueError` naming the argument and the sink form, rather than accepted and
dropped. That includes a `FileSink` instance: its policy belongs to the
`FileSink(...)` constructor, which is the code that applies it.

```python
from hyperdjango.logging import FileSink, logger

# A FileSink instance carries its own policy; add() installs it as given.
handler_id = logger.add(FileSink(path="logs/app.log", rotation="10 MB", retention=7))
```

```python
import io

from hyperdjango.logging import ConsoleSink, logger

buffer = io.StringIO()
logger.add(ConsoleSink(stream=buffer, colorize=False), level="WARNING")
```

Returns an integer `handler_id` that can be passed to `logger.remove()`.

### logger.remove()

```python
logger.remove(handler_id)  # Remove a specific sink
logger.remove()  # Remove ALL sinks (including the default stderr console)
```

### Writing your own sink

A sink is any object with `write(message, record)` and `stop()`. By default the
handler takes its own lock around every call to `write`, so a sink never sees
two threads at once and never has to think about them.

That lock is also the one serialized section every thread that logs queues on,
and the platform serves on twenty-four of them. A sink that does not need it
says so with one class attribute:

```python
class MetricsSink:
    #: This sink's write is safe to enter from several threads at once.
    serializes = True

    def write(self, message: str, record) -> None:
        self._queue.put_nowait(message)  # one atomic call

    def stop(self) -> None:
        self._queue.join()
```

The handler then calls `write` without a lock. Declaring it promises three
things:

- a record arrives **whole** — never interleaved with another thread's,
- a record arrives **exactly once**,
- whatever the sink keeps around the write (counters, a file handle, a
  rotation) stays correct under the same concurrency.

One `list.append`, one `queue.put_nowait`, one `TextIOWrapper.write` of an
already-terminated line, or a sink that takes its own lock, all qualify. A
`self._count += 1` does not: that is a read, an add and a store, and two
threads lose increments between them. Neither shape promises anything about
the order records from DIFFERENT threads reach the destination in; one
thread's own records stay in order either way.

The shipped sinks declare it where they can. `ConsoleSink` and `JsonSink`
declare it when the stream they were given is one of the interpreter's own io
types, whose `write` is atomic on the free-threaded build, and decline for a
file-like object of any other kind. `FileSink` declares it and holds its own
lock, because a rotation exchanges the handle and a writer caught mid-write
cannot afterwards tell whether its line landed. `CallableSink`, `AsyncSink`
and `StandardSink` do not declare it: the work they do belongs to the caller
or to the standard library.

#### Batch writes: `write_many`

The background writer (see [The background writer](#the-background-writer))
hands each destination its share of a drain at once, up to 256 records per
call. A sink that also has `write_many` receives them in one call, already
rendered, in output order:

```python
from hyperdjango.logging._handler import BatchNotWritten


class SocketSink:
    serializes = True

    def write(self, message: str, record) -> None:
        self._sock.sendall(message.encode())

    def write_many(self, lines: list[tuple[str, dict]]) -> None:
        try:
            payload = "".join(message for message, _record in lines).encode()
        except UnicodeEncodeError as exc:
            # Nothing was sent: the handler retries line by line, so only the
            # record that cannot be encoded is lost.
            raise BatchNotWritten(str(exc)) from exc
        self._sock.sendall(payload)

    def stop(self) -> None:
        self._sock.close()
```

`write_many` must write the lines in the order given — that order is the
output order — and should cost what one `write` of their joined text costs:
one stream write and one flush, where the record-at-a-time path is a write(2)
per record. `ConsoleSink` and `JsonSink` implement it. If it fails before
writing any of the batch, it raises `BatchNotWritten` and the handler retries
the lines one `write` at a time, so only the record that cannot be written is
lost. Any other exception is reported once, to stderr, for the whole batch. A
sink without `write_many` is called with `write` once per record, in the same
order. A handler added with `enqueue=False` — and every handler while no writer
is running — gets `write` on the logging thread, before the logging call
returns.

### ConsoleSink

ANSI-colored terminal output with automatic TTY detection. When the stream is not a terminal (e.g., piped to a file or running in Docker), colors are automatically disabled unless `colorize=True` is forced.

`sys.stderr` (or `None`) and `sys.stdout` both select `ConsoleSink`; its
`stream` field is a writable text stream, never a stream name. Pass a stream
and `logger.add()` builds the sink; pass a `ConsoleSink` you built yourself and
it is installed as given.

```python
import sys

from hyperdjango.logging import logger

logger.add(sys.stdout, colorize=True)  # Force ANSI colors (default: auto-detect)
```

The colorizer supports full ANSI markup in format strings:

```python
import sys

from hyperdjango.logging import logger

logger.add(
    sys.stderr,
    format="<green>{time:HH:mm:ss}</green> | <level>{level: <8}</level> | {message}",
)
```

Supported color tags:

- Named colors: `<red>`, `<green>`, `<blue>`, `<yellow>`, `<cyan>`, `<magenta>`, `<white>`, `<black>`
- Styles: `<bold>`, `<dim>`, `<italic>`, `<underline>`, `<strike>`
- 256-color: `<fg 196>`, `<bg 232>`
- True-color: `<fg #FF5733>`, `<bg #1A1A2E>`
- Level-aware: `<level>` uses the color defined for each log level

### JsonSink

Structured JSON lines output, one JSON object per log record. Ideal for log aggregation systems.

`serialize=True` says the OUTPUT is JSON, and the sink `logger.add()` builds for
the destination produces it: on a stream that is a `JsonSink`, on a path it is a
`FileSink` in serializing mode. `logger.add("json")` is shorthand for JSON lines
on `sys.stderr`.

```python
import sys

from hyperdjango.logging import logger

logger.add("json")  # JSON lines on stderr
logger.add(sys.stdout, serialize=True)  # JSON lines on stdout
logger.add("logs/app.json", serialize=True)  # JSON lines in a file
```

Each line is a complete JSON object:

```json
{
  "timestamp": "2026-03-26T14:30:00.123456+00:00",
  "level": "INFO",
  "message": "User alice logged in",
  "module": "auth",
  "function": "login",
  "line": 42,
  "name": "app.auth",
  "thread": { "id": 8631234, "name": "MainThread" },
  "process": { "id": 4711, "name": "MainProcess" },
  "elapsed": 1.234567,
  "extra": { "user": "alice", "ip": "10.0.0.1" }
}
```

`timestamp` is the record's own time — the moment it was logged, as
`record["time"]` holds it — with a six-digit fraction and an explicit offset,
never the moment a writer got round to serializing it.

`trace_id`, `span_id` and `trace_flags` are promoted from `extra` to the top
level when a record carries them, so a log aggregator joins logs to traces with
no extra mapping. An `exception` object is added when the record carries one.

To write JSON lines to a file, pass the path with `serialize=True`. The file
sink still owns the file, so `rotation`, `retention` and `compression` apply
exactly as they do to a text log:

```python
from hyperdjango.logging import logger

logger.add(
    "logs/app.json",
    serialize=True,
    rotation="100 MB",
    retention="30 days",
    compression="gz",
)
```

Passing a `JsonSink` instance works too, and `serialize=True` alongside one is
the same request stated twice — accepted, with no second writer. `serialize=True`
with any other sink instance is refused at `logger.add()`, by name: honouring it
would mean wrapping the sink you supplied.

### FileSink

File output with automatic rotation, retention, and compression. The workhorse for production logging.

A `str` sink selects `FileSink`, and `rotation`, `retention` and `compression`
are forwarded to it:

```python
from hyperdjango.logging import logger

logger.add("logs/app.log", rotation="10 MB", retention=7, compression="gz")
```

The file is opened in append mode and written as UTF-8; neither is
configurable through `logger.add()`.

#### Rotation Options

Rotation determines when a new log file is created. The current file is renamed
`<stem>.<timestamp><suffix>` — `logs/app.log` becomes
`logs/app.2026-03-26_14-30-00.log` — and a fresh file is started. The timestamp
goes before the extension so a shipper or `logrotate` glob written as `*.log`
collects the rotated history as well as the live file.

Every form below is parsed once, when the sink is constructed. A `rotation`,
`retention` or `compression` value this sink cannot honour is refused there with
a `ValueError` naming it — it is never accepted and then silently ignored.

| Value       | Description                               | Example                                        |
| ----------- | ----------------------------------------- | ---------------------------------------------- |
| Size string | Rotate when file exceeds size             | `"10 MB"`, `"500 KiB"`, `"1 GB"`               |
| Time string | Rotate at interval                        | `"1 day"`, `"12 hours"`, `"1 week"`, `"daily"` |
| Time of day | Rotate at specific time daily             | `"00:00"`, `"12:30"`, `"23:59"`                |
| `int`       | Rotate after N bytes                      | `10_000_000`                                   |
| `callable`  | Custom function `(message, file) -> bool` | `lambda m, f: f.tell() > 5e6`                  |

Named intervals are `"hourly"`, `"daily"`, `"weekly"` and `"monthly"`.

A size string is read by `hyperdjango.units.parse_byte_size`, the platform's
one byte-size grammar: SI prefixes are decimal and IEC prefixes binary, in any
case — `"10 MB"` is 10,000,000 bytes and `"10 MiB"` is 10,485,760. Trailing
text (`"10 MB garbage"`) and a fraction of a byte are refused, never truncated.

```python
# Rotate at midnight every day
logger.add("logs/app.log", rotation="00:00")

# Rotate every 500 KB
logger.add("logs/app.log", rotation="500 KB")

# Rotate weekly
logger.add("logs/app.log", rotation="1 week")


# Custom rotation logic
def should_rotate(message, file):
    # Rotate if file is over 5 MB and it's a new hour
    return file.tell() > 5_000_000


logger.add("logs/app.log", rotation=should_rotate)
```

#### Retention Options

Retention determines what is kept after a rotation. It is applied at each
rotation, so a sink with no rotation configured never deletes anything.

A duration string is an **age**, compared against each rotated file's mtime. An
`int` is a **count** of rotated files to keep, newest first. The two are
different policies: `retention="30 days"` keeps a month of history however many
files that is, `retention=30` keeps thirty files however old they are.

| Value           | Description                          | Example                              |
| --------------- | ------------------------------------ | ------------------------------------ |
| Duration string | Delete rotated files older than this | `"7 days"`, `"1 month"`, `"90 days"` |
| `int`           | Keep this many rotated files         | `10` (keep 10 most recent)           |

Duration units are seconds, minutes, hours, days, weeks, months (30 days) and
years (365 days), in their short and long spellings: `"90s"`, `"12 hours"`,
`"1 month"`. Rotation intervals and retention ages read the same grammar —
the platform's one (`hyperdjango.timedeltas.parse_duration`, also REST
throttle rates) — so `"10 mins"` means ten minutes in both, and an unknown
unit (`"3 fortnights"`) is refused naming the unit.

```python
# Keep 30 days of logs
logger.add("logs/app.log", rotation="10 MB", retention="30 days")

# Keep only the 5 most recent rotated files
logger.add("logs/app.log", rotation="10 MB", retention=5)
```

#### Compression Options

Compression is applied to rotated files (not the active file), which gain the
format's extension: `app.2026-03-26_14-30-00.log.gz`. These three are the whole
list — any other value is refused when the sink is constructed.

| Value   | Description                               |
| ------- | ----------------------------------------- |
| `"gz"`  | Gzip compression (recommended)            |
| `"bz2"` | Bzip2 compression (higher ratio, slower)  |
| `"xz"`  | LZMA compression (highest ratio, slowest) |

```python
logger.add("logs/app.log", rotation="10 MB", retention="30 days", compression="gz")
```

### AsyncSink

A coroutine sink. Pass an `async def` callable to `logger.add()` and it is
wrapped in `AsyncSink`, which schedules the coroutine on the running event loop
and returns immediately. It has no buffer and no thread of its own: with no
running event loop the message is dropped and a warning goes to stderr, so this
is for shipping records from inside request handling, not from startup code.

```python
from hyperdjango.logging import logger


async def ship(record, message):
    await outbound.put(message)


logger.add(ship)
```

### The background writer

Non-blocking writing for ordinary sinks is `enqueue=True` — the default — which
starts one background writer thread; from then on that handler's records are
handed to it rather than written by the thread that logged them:

```python
logger.add("logs/app.log", rotation="10 MB", enqueue=True)
```

`enqueue` belongs to the handler. One added with `enqueue=False` is written on
the thread that logs, before the call returns, while every queued handler on
the same logger still goes through the writer — so a test's capture list is
full the moment the logging call returns, with no `complete()`:

```python
lines: list[str] = []
handler = logger.add(lambda record, message: lines.append(message), enqueue=False)
logger.info("claimed")
assert lines  # already delivered, on this thread
logger.remove(handler)
```

A logger holding only synchronous handlers never starts a writer.

**What a logging thread does.** It builds the record and appends it to a
buffer that thread alone appends to — one per thread, kept in the thread's own
native slot — stamped with the monotonic clock at the moment of the append.
Nothing on that path is an object another logging thread touches: no shared
queue, no lock, no wake-up of the writer unless the writer is asleep with
nothing to do. The call returns as soon as the record is in the buffer.

**Who renders.** Rendering — level, filter, template, colour, traceback, a
JSON object: everything `emit` does before the write — is most of what a line
costs. While the writer keeps up, it renders, and a logging call pays only for
the record and the append. While the writer is saturated — from a drain that
finds a full batch (256) until one that finds almost nothing (under 16), by
any thread that drains — one thread rendering for every thread would cap
them all at what it can render, so each logging thread renders its own lines
before appending them and the writer only writes; rendering then runs on as
many threads as are logging. So a `filter` or a `format` callable runs on the
writer thread, or — under that load — on the thread that logged, as it always
does with `enqueue=False`.

**What the writer does.** It reads the clock (the *cut*), takes everything
from every thread's buffer, sorts what it took by the append stamp, and writes
the lines stamped at or before the cut in batches of up to 256 per
destination (`write_many` above); records stamped after the cut wait for the
next drain. While records keep arriving it drains every few milliseconds, and
at once again when a drain was a full batch or more; when a drain finds
nothing it sleeps until the next record wakes it.

**Back-pressure.** A thread's buffer holds at most 1024 records
(`THREAD_BUFFER_BOUND`). A thread whose buffer reaches that runs the writer's
own drain itself — the same lock, the same cut, the same merged order — before
its call returns. No record is ever dropped, an ERROR or any other; the thread
waits only on the drain lock, never on the writer thread (which may be
descheduled, or parked in a slow sink); and the backlog — memory, and the
work the free-threaded garbage collector does over live records — stays at
most a buffer per logging thread. A thread that is itself inside a drain (a
sink that logs) never waits for one: its record goes past the bound and is
taken by the next drain. The price of never losing a line: a sink that never
returns stalls every thread that reaches the bound.

**The ordering guarantee, precisely.**

- One thread's records are written in the order that thread logged them.
- If a logging call on thread A *returned* before thread B's logging call
  began, and B could only have begun after something A did following that
  return — a lock A released and B acquired, an `Event` A set and B waited
  on, a queue item A put and B got, a thread A started or joined — A's record
  is written before B's. The record is in A's buffer, stamped, before A's call
  returns, so before A can signal anyone; B's stamp is therefore later, and if
  B's record is at or before a drain's cut, A's was already buffered when that
  drain began.
- Records from threads that did not synchronize with each other have no order
  to keep: they come out by their stamps, which may interleave either way.
  Their relative order was never defined, with this writer or the one before
  it.

The guarantee rests on the monotonic clock advancing between A's append and
B's stamp. Its resolution is a nanosecond or tens of nanoseconds on every
supported platform, and no synchronization between two Python threads takes
less time than that.

**`logger.complete()`** blocks until everything logged before the call — on
the calling thread and on every other thread whose logging call returned
before it — has been written to every destination. Several threads may call
it at once.

```python
# Wait for everything logged so far to be written
logger.complete()
```

Called from inside a sink — on the writer thread, or on a thread draining for
itself — `complete()` returns at once: that thread holds the drain lock, so
waiting would be waiting on itself.

**Shutdown.** `logger.shutdown()` — and the interpreter's exit, through an
`atexit` hook — stops the writer after a final drain that writes everything
still buffered. If the writer exits for any reason while records are being
logged, the thread that finds it gone writes what is buffered itself, so no
record is stranded; after that, records are written in place by the thread
that logs them. A stop that times out waiting for a writer stuck in a sink
leaves that writer in charge: records keep going to the buffers it will write,
and no second writer is started beside it.

**Fork.** A forked child starts with no writer and empty buffers — for every
logger's core, not only the module logger's: what the parent had buffered is
the parent's to write, and is never written twice. Every lock the logging
package holds — each core's, each handler's, a `FileSink`'s — is
re-initialised in the child, so a child forked while another parent thread was
inside `add()` or a write does not block on it. The child's records are
written in place until something in the child starts a writer again
(`logger.add(..., enqueue=True)`).

A sink that logs from inside its own `write` or `write_many` does not
deadlock. Inside a drain the record goes into that thread's own buffer and is
written, to every destination, by a later drain. Written in place (no writer
running), a record that would re-enter the handler that is writing is dropped
for that handler only and still reaches the others; so is one logged from a
handler's own `filter` or `format` callable.

## Context Binding

Attach structured key-value context to log records without repeating it in every message.

### bind()

Create a child logger with permanently bound context. The child inherits all sinks and configuration from the parent.

```python
log = logger.bind(request_id="abc-123", user="alice")
log.info("Processing request")  # includes request_id and user
log.info("Query executed in {ms}ms", ms=12)  # also includes request_id and user

# Bind additional context (creates a new child, does not mutate)
log2 = log.bind(db="primary")
log2.info("Connected")  # has request_id, user, AND db
```

### contextualize()

Temporary context scoped to a `with` block. Uses Python's `contextvars` so it works correctly across async tasks.

```python
with logger.contextualize(trace_id="xyz-789", span="auth"):
    logger.info("Checking credentials")  # has trace_id and span
    await verify_password(user, pw)  # any logging inside also has trace_id and span
logger.info("Outside context")  # no trace_id or span
```

This is particularly useful in middleware to tag all log messages for a request:

```python
async def logging_middleware(request, handler):
    with logger.contextualize(
        request_id=request.headers.get("X-Request-ID", ""),
        method=request.method,
        path=request.path,
    ):
        return await handler(request)
```

### patch()

Modify log records dynamically with a function. Applied to every record produced by the patched logger.

```python
log = logger.patch(lambda record: record["extra"].update(app="myservice"))
log.info("Started")  # record["extra"]["app"] == "myservice"

# Useful for adding dynamic context like elapsed time
import time

start = time.monotonic()
log = logger.patch(lambda r: r["extra"].update(elapsed=time.monotonic() - start))
log.info("Step 1 done")  # elapsed=0.012
log.info("Step 2 done")  # elapsed=0.037
```

## opt() Options

Fine-tune individual log calls with `logger.opt()`. Returns a temporary logger for a single use.

### Lazy Evaluation

Defer expensive computations until the message is actually processed (i.e., not filtered out).

```python
logger.opt(lazy=True).debug(
    "Cache stats: {stats}",
    stats=lambda: compute_expensive_stats(),
)
# compute_expensive_stats() is only called if DEBUG level is active
```

With `lazy=True`, all keyword arguments must be zero-argument callables.

### Exception Logging

Attach the current exception traceback to a log record, even outside an `except` block.

```python
try:
    process_order(order_id)
except OrderError:
    logger.opt(exception=True).error("Failed to process order {id}", id=order_id)
    # The full traceback is included in the log record
```

You can also pass an explicit exception:

```python
logger.opt(exception=exc).error("Caught: {err}", err=exc)
```

### Call Depth

Adjust the caller frame depth for correct file/function/line reporting when logging from wrapper functions.

```python
def my_log_wrapper(msg, **kwargs):
    logger.opt(depth=1).info(msg, **kwargs)
    # depth=1 means "report the caller of my_log_wrapper, not my_log_wrapper itself"


my_log_wrapper("Hello from {place}", place="wrapper")
# Correctly reports the file/line of the call to my_log_wrapper
```

### Raw Mode

Write the message without any formatting or metadata (no timestamp, no level prefix).

```python
logger.opt(raw=True).info("This is written exactly as-is\n")
```

### Combining Options

Options can be combined:

```python
logger.opt(lazy=True, exception=True).error(
    "Failed: {details}",
    details=lambda: gather_diagnostic_info(),
)
```

## catch Decorator

Automatically catch and log exceptions from decorated functions. Works as both a decorator and a context manager.

### As a Decorator

The call parentheses are optional: `@logger.catch` and `@logger.catch()` mean
the same thing.

```python
@logger.catch
def process_webhook(payload):
    # If this raises, the exception is logged with full traceback
    # and the function returns None
    validate(payload)
    handle(payload)


@logger.catch(level="CRITICAL", message="Webhook handler failed")
async def webhook(data):
    # Works on async functions too; on exception it logs with the custom
    # message at the custom level.
    return await process(data)
```

By default the exception is logged and swallowed and the call returns `None`.
`reraise=True` logs and then lets the exception through, so the caller still
sees the failure; `default=` gives the call a substitute return value of the
right shape instead of `None`.

```python
@logger.catch(reraise=True)
def charge_card(order):
    # Logged here, and still raised for the caller to handle.
    gateway.charge(order)


@logger.catch(default=[])
def recent_posts(user):
    # On failure the caller gets an empty list, not None.
    return query_posts(user)
```

`exception=` narrows what is caught and `exclude=` names types that pass
straight through, so a control-flow exception is never eaten. `onerror=` is
handed the exception after it is logged and before it is re-raised.

```python
@logger.catch(ValueError, exclude=KeyboardInterrupt, onerror=alert_oncall)
def parse(raw):
    return int(raw)
```

### As a Context Manager

The same object protects a block.

```python
with logger.catch(message="import step failed"):
    import_rows(batch)

with logger.catch(reraise=True):
    # Logged here, and still raised out of the block.
    reconcile(ledger)
```

`default=` has no meaning for a block, which has no return value.

### Parameters

<!-- doc-signature: hyperdjango.logging.Logger.catch -->

```python
logger.catch(
    exception=Exception,  # Exception type, or tuple of types, to act on
    level="ERROR",  # Log level for caught exceptions
    message="An error occurred",  # Custom log message
    reraise=False,  # Re-raise after logging instead of swallowing
    onerror=None,  # Called with the exception after it is logged
    exclude=None,  # Types to let through without logging
    default=None,  # What a swallowed decorated call returns
)
```

## Module-Level Filtering

Enable or disable logging for specific modules (Python dotted paths). This is useful for silencing noisy third-party libraries or focusing on specific parts of your application.

```python
# Disable all logging from a noisy library
logger.disable("noisy_library")

# Re-enable it later
logger.enable("noisy_library")

# Disable your own module's debug spam in production
logger.disable("myapp.internal.cache")
```

The module name is matched as a prefix: disabling `"myapp"` also disables `"myapp.models"`, `"myapp.views"`, etc.

By default, all modules are enabled. The `"hyperdjango"` module itself is always enabled.

## configure() -- Bulk Setup

Set up the entire logging configuration in a single call. Useful at application startup.

```python
logger.configure(
    handlers=[
        {
            "sink": "logs/app.log",
            "level": "INFO",
            "rotation": "10 MB",
            "retention": "30 days",
            "compression": "gz",
        },
        {
            "sink": "logs/errors.log",
            "level": "ERROR",
            "rotation": "50 MB",
        },
        {
            "sink": "logs/app.json",
            "serialize": True,
            "level": "DEBUG",
        },
    ],
    levels=[
        {"name": "AUDIT", "no": 35, "color": "<cyan>"},
    ],
    extra={"app": "myservice", "env": "production"},
    activation=[
        ("noisy_lib", False),  # disable noisy_lib
        ("myapp.debug", False),  # disable myapp.debug
    ],
)
```

Parameters:

- `handlers` -- list of dicts, each passed as kwargs to `logger.add()`
- `levels` -- list of dicts, each passed as kwargs to `logger.level()`
- `extra` -- default extra context bound to all loggers
- `activation` -- list of `(module_name, enabled)` tuples

Calling `configure()` removes all existing sinks first, then adds the new ones.

## stats()

Inspect the current state of all registered handlers.

```python
stats = logger.stats()
for handler_id, info in stats.items():
    print(f"Handler {handler_id}: level={info['level']}, messages={info['count']}")
```

Returns a dict mapping handler IDs to dicts with:

- `level` -- minimum level for the handler
- `sink` -- string representation of the sink
- `count` -- number of messages processed
- `id` -- handler ID

## AccessLogMiddleware

Pre-built middleware for HTTP access logging. Logs every request with method, path, status code, and response time.

```python
from hyperdjango.logging.access import AccessLogMiddleware

# Basic usage
app.use(AccessLogMiddleware())
# Logs: GET /api/users 200 3.2ms

# With options — the two it has
app.use(
    AccessLogMiddleware(
        level="DEBUG",  # Level of a request's line (default: "INFO")
        logger_instance=logger.bind(component="access"),  # Optional bound logger
    )
)
```

Those are the only two parameters. `level` is the level a request's line is
emitted at, by name or number. A request that ended in a server error — a
5xx status, or a handler result that was not a `Response`, so no status could
be read (the line says `-1`) — is emitted at `ERROR` instead, or at `level`
when that is higher. A name the logger does not define is refused with a
`ValueError` when the middleware is built.

Which lines reach a destination is then the sink's own level. Emitting normal
lines at `DEBUG` and adding the file sink at `WARNING` keeps a file of failed
requests only:

```python
app.use(AccessLogMiddleware(level="DEBUG"))
logger.add("logs/errors.log", level="WARNING")
```

Path exclusion, header capture and a slow-request threshold are not
configurable here; a deployment that needs them filters on the sink
(`logger.add(..., filter=...)`), which sees the same records — each carries
`status` and `duration_ms` in its extra fields.

Example output:

```
2026-03-26 14:30:00.123 | INFO     | GET /api/users 200 3.2ms
2026-03-26 14:30:00.456 | INFO     | POST /api/orders 201 12.7ms
2026-03-26 14:30:01.789 | ERROR    | GET /api/reports/annual 503 1523.4ms
2026-03-26 14:30:02.012 | INFO     | GET /static/app.js 304 0.4ms
```

When used with `contextualize`, the access log automatically includes bound context:

```python
# In auth middleware:
with logger.contextualize(user=request.user.username):
    response = await handler(request)
# Access log now includes user in extra fields
```

## Native Zig Timestamp Performance

HyperDjango's logging module uses native Zig for timestamp generation, file basename extraction, and module name resolution. These are hot-path operations called on every log record.

| Operation   | Python stdlib        | Zig native                   | Speedup     |
| ----------- | -------------------- | ---------------------------- | ----------- |
| Timestamp   | `datetime.now()`     | Zig `clock_gettime` + format | 8.3x faster |
| Basename    | `os.path.basename()` | Zig reverse scan             | 1.9x faster |
| Module name | `inspect` frame walk | Zig frame introspection      | 3.7x faster |

These optimizations are always active -- there is no fallback. The native extension must be built.

## Standard Library Bridge

HyperDjango's logger can intercept records from Python's standard `logging` module. This captures log messages from third-party libraries (SQLAlchemy, urllib3, etc.) and routes them through HyperDjango's sinks with consistent formatting.

Importing `hyperdjango.logging` installs the bridge already, at the level
`HYPER_LOG_LEVEL` names — so a third-party library's records reach your sinks
without any call at all. Reinstalling it at a different level is one function,
and it is idempotent:

```python
import logging

from hyperdjango.logging import install_stdlib_intercept

# Already installed at import; this raises the root threshold to WARNING.
install_stdlib_intercept(level="WARNING")

# Any library using stdlib logging is routed to HyperDjango sinks:
std_logger = logging.getLogger("urllib3")
std_logger.warning("Connection pool full")
# → appears in HyperDjango sinks with consistent formatting
```

The bridge installs a custom `logging.Handler` on Python's root logger. Level mapping is preserved: `logging.WARNING` maps to HyperDjango's `WARNING`, etc.

## Filter Functions

Sinks can be filtered with callable or dict-based filters.

### Callable Filter

```python
def only_errors_from_db(record):
    return record["level"].no >= 40 and record["module"] == "database"


logger.add("db_errors.log", filter=only_errors_from_db)
```

### Dict Filter

A dict maps module names to minimum levels:

```python
logger.add(
    "app.log",
    filter={
        "myapp.views": "DEBUG",  # Verbose logging for views
        "myapp.models": "WARNING",  # Only warnings+ from models
        "": "INFO",  # Everything else at INFO
    },
)
```

The empty string key `""` sets the default level for unmatched modules.

## Format Strings

Customize log record formatting with Python-style format strings. Available fields:

| Field          | Description                              | Example                                |
| -------------- | ---------------------------------------- | -------------------------------------- |
| `{time}`       | Timestamp (supports strftime sub-format) | `{time:YYYY-MM-DD HH:mm:ss.SSS}`       |
| `{level}`      | Log level name                           | `INFO`                                 |
| `{level.no}`   | Numeric level                            | `20`                                   |
| `{message}`    | Formatted message                        | `User alice logged in`                 |
| `{module}`     | Python module name                       | `views`                                |
| `{function}`   | Function name                            | `login`                                |
| `{line}`       | Line number                              | `42`                                   |
| `{file}`       | Source file path                         | `views.py`                             |
| `{file.name}`  | Source file basename                     | `views.py`                             |
| `{name}`       | Logger name (module path)                | `myapp.views`                          |
| `{thread}`     | Thread name                              | `MainThread`                           |
| `{thread.id}`  | Thread ID                                | `140234567`                            |
| `{process}`    | Process name                             | `MainProcess`                          |
| `{process.id}` | Process ID (PID)                         | `12345`                                |
| `{elapsed}`    | Time since logger creation               | `0:00:12.345678`                       |
| `{extra}`      | Dict of all bound extra context          | `{"request_id": "abc"}`                |
| `{exception}`  | Exception traceback (if any)             | `Traceback (most recent call last)...` |

```python
# Compact format for development
logger.add(
    "logs/dev.log",
    format="{time:HH:mm:ss} | {level: <8} | {module}:{function}:{line} - {message}",
)

# Verbose format for production
logger.add(
    "logs/prod.log",
    format="{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {process.id}:{thread.id} | {name}:{function}:{line} - {message}",
)
```

## Complete Configuration Example

A production-ready logging setup:

Every dict in `handlers` is splatted into `logger.add()`, so each key must be a
parameter that method accepts, and `sink` is a stream, a path string, `"json"`
or a callable — never a URI.

```python
import sys

from hyperdjango.logging import install_stdlib_intercept, logger

# Remove the default stderr console handler
logger.remove()

logger.configure(
    handlers=[
        # Console: colored, human-readable, INFO+
        {
            "sink": sys.stderr,
            "level": "INFO",
            "format": "<green>{time:HH:mm:ss.SSS}</green> | <level>{level: <8}</level> | <cyan>{name}</cyan>:<cyan>{function}</cyan>:<cyan>{line}</cyan> - <level>{message}</level>",
            "colorize": True,
        },
        # Application log: rotated daily, 30 days retention
        {
            "sink": "logs/app.log",
            "level": "DEBUG",
            "rotation": "00:00",
            "retention": "30 days",
            "compression": "gz",
            "format": "{time:YYYY-MM-DD HH:mm:ss.SSS} | {level: <8} | {name}:{function}:{line} - {message}",
        },
        # Error log: separate file, rotated by size
        {
            "sink": "logs/errors.log",
            "level": "ERROR",
            "rotation": "50 MB",
            "retention": "90 days",
            "compression": "gz",
        },
        # JSON log: for log aggregation systems. serialize= makes the file sink
        # write JSON lines, so rotation and retention apply here too.
        {
            "sink": "logs/structured.json",
            "serialize": True,
            "level": "INFO",
            "rotation": "100 MB",
            "retention": "14 days",
            "enqueue": True,
        },
    ],
    levels=[
        {"name": "AUDIT", "no": 35, "color": "<cyan>"},
    ],
    extra={"service": "myapp", "env": "production"},
    activation=[
        ("urllib3", False),
        ("botocore", False),
    ],
)

# The stdlib bridge is installed on import; raise its threshold here.
install_stdlib_intercept(level="WARNING")

# Access log middleware
from hyperdjango.logging.access import AccessLogMiddleware

app.use(AccessLogMiddleware(level="INFO"))
```

## API Reference

| Method                                                  | Description                                        |
| ------------------------------------------------------- | -------------------------------------------------- |
| `logger.trace(msg, **kw)`                               | Log at TRACE level (5)                             |
| `logger.debug(msg, **kw)`                               | Log at DEBUG level (10)                            |
| `logger.info(msg, **kw)`                                | Log at INFO level (20)                             |
| `logger.success(msg, **kw)`                             | Log at SUCCESS level (25)                          |
| `logger.warning(msg, **kw)`                             | Log at WARNING level (30)                          |
| `logger.error(msg, **kw)`                               | Log at ERROR level (40)                            |
| `logger.critical(msg, **kw)`                            | Log at CRITICAL level (50)                         |
| `logger.log(level, msg, **kw)`                          | Log at a named or numeric level                    |
| `logger.add(sink, **opts)`                              | Add an output sink, returns handler ID             |
| `logger.remove(id=None)`                                | Remove a sink by ID, or all sinks                  |
| `logger.bind(**kw)`                                     | Create child logger with bound context             |
| `logger.contextualize(**kw)`                            | Context manager for temporary context              |
| `logger.patch(fn)`                                      | Create logger with record-patching function        |
| `logger.opt(lazy, exception, depth, raw)`               | Temporary logger with per-call options             |
| `logger.catch(exception, **opts)`                       | Decorator and context manager that logs exceptions |
| `logger.level(name, no, color, icon)`                   | Register or query a custom level                   |
| `logger.enable(name)`                                   | Enable logging for a module prefix                 |
| `logger.disable(name)`                                  | Disable logging for a module prefix                |
| `logger.configure(handlers, levels, extra, activation)` | Bulk configuration (replaces all sinks)            |
| `logger.stats()`                                        | Handler statistics (count, level, sink info)       |
| `logger.complete()`                                     | Block until the background writer has drained      |
| `install_stdlib_intercept(level)`                       | Re-install the stdlib bridge (installed on import) |
