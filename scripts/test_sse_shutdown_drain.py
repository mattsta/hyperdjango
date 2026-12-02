"""On SIGTERM an open SSE stream ends first, and ordinary requests still drain.

What was wrong. On SIGTERM the native server stops accepting, then waits up
to its drain bound (30 s) for every request in flight before the
``on_shutdown`` hooks run. A ``Response.sse`` stream — a live dashboard, a
feed — never finishes by itself, so every replica with one open sat out the
whole bound on every deploy and restart.

What the fix is. After it stops accepting and before it waits, the native
server calls the shutdown hook every native boot registers
(``_server_set_shutdown_begin`` → ``hyperdjango.shutdown.SERVER_SHUTDOWN``).
Every open ``Response.sse`` stream is a waiter: it writes ``event: ended``
with data ``{"reason": "shutdown"}`` and ``retry: SSE_SHUTDOWN_RETRY_MS``,
closes the application's iterator (its ``finally`` runs) and ends the body.
The drain then waits for the ordinary requests, which still finish, and the
server keeps no connection alive past its current response — in both
connection models (reactor, threaded).

What this proves, in a served app, per model: a stream open when SIGTERM
arrives receives the ``ended`` / ``shutdown`` event with its ``retry`` hint
and then the end of its body, while an ordinary request is still in flight
(so before the drain could have timed out); the application's iterator's
``finally`` runs; the ordinary request, released only after the stream ended,
still completes with its answer; and the process exits cleanly with the drain
complete — its log has no drain timeout. Every bound here is a hang detector.

Measured peak RSS: 139 MB ReleaseFast, 202 MB Debug (run JSON ``peak_rss_mb``);
two small apps in turn.
"""

# hyper-test: e2e

import http.client
import os
import signal
import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The longest any one step may take before it is reported as hung.
HANG_BOUND_S = 60.0

#: Where the app and the test leave each other markers (the in-flight request
#: has started; the test releases it).
SCRATCH = (
    Path(__file__).resolve().parent.parent / "logs" / f"sse_shutdown_{os.getpid()}"
)

_APP = """
import asyncio
from pathlib import Path

from hyperdjango import HyperApp, Response

app = HyperApp(title="sse-shutdown")
started = Path({started!r})
release = Path({release!r})


@app.get("/stream")
async def stream(request):
    async def events():
        try:
            yield {{"event": "ready", "data": "{{}}"}}
            while True:
                await asyncio.sleep(3600)
                yield {{"data": "never"}}
        finally:
            print("STREAM-FINALLY", flush=True)

    return Response.sse(events())


@app.get("/slow")
async def slow(request):
    started.touch()
    while not release.exists():
        await asyncio.sleep(0.02)
    return Response.text("slow-done")


app.run(host="127.0.0.1", port={port})
"""


@dataclass(slots=True)
class StreamReader:
    """Reads one SSE response line by line on its own thread."""

    port: int
    lines: list[str] = field(default_factory=list)
    status: int = 0
    ready: threading.Event = field(default_factory=threading.Event)
    ended: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    error: str = ""

    def run(self) -> None:
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", self.port, timeout=HANG_BOUND_S
            )
            conn.request("GET", "/stream")
            resp = conn.getresponse()
            self.status = resp.status
            while True:
                raw = resp.readline()
                if not raw:
                    break
                line = raw.decode().rstrip("\n")
                self.lines.append(line)
                if line == "event: ready":
                    self.ready.set()
                if line == 'data: {"reason":"shutdown"}':
                    self.ended.set()
            conn.close()
        except OSError as exc:
            self.error = repr(exc)
        finally:
            self.ready.set()
            self.ended.set()
            self.done.set()


@dataclass(slots=True)
class SlowRequest:
    """One ordinary request, in flight across the shutdown."""

    port: int
    status: int = 0
    body: str = ""
    error: str = ""
    done: threading.Event = field(default_factory=threading.Event)

    def run(self) -> None:
        try:
            conn = http.client.HTTPConnection(
                "127.0.0.1", self.port, timeout=HANG_BOUND_S
            )
            conn.request("GET", "/slow")
            resp = conn.getresponse()
            self.status = resp.status
            self.body = resp.read().decode()
            conn.close()
        except OSError as exc:
            self.error = repr(exc)
        finally:
            self.done.set()


def _wait_for_file(path: Path, done: threading.Event) -> bool:
    """Wait for ``path`` to exist, giving up when ``done`` (the request it
    belongs to ended) or the hang bound passes."""
    ticks = int(HANG_BOUND_S / 0.02)
    for _ in range(ticks):
        if path.exists():
            return True
        if done.wait(0.02):
            return path.exists()
    return path.exists()


def _scenario(model: str, port: int) -> None:
    label = f"[{model}]"
    scratch = SCRATCH / model
    scratch.mkdir(parents=True, exist_ok=True)
    started = scratch / "slow-started"
    release = scratch / "slow-release"
    for marker in (started, release):
        marker.unlink(missing_ok=True)
    runner = AppRunner(
        app_source=_APP.format(started=str(started), release=str(release), port=port),
        port=port,
        env={"HYPER_HTTP_SERVER_MODEL": model},
    )
    runner.start()
    try:
        stream = StreamReader(port)
        threading.Thread(target=stream.run, name=f"sse-{model}", daemon=True).start()
        check(
            f"{label} the stream is open and sent its first event",
            stream.ready.wait(HANG_BOUND_S)
            and stream.status == 200
            and not stream.error,
            f"status={stream.status} error={stream.error} lines={stream.lines}",
        )
        slow = SlowRequest(port)
        threading.Thread(target=slow.run, name=f"slow-{model}", daemon=True).start()
        check(
            f"{label} an ordinary request is in flight",
            _wait_for_file(started, slow.done),
            slow.error,
        )

        runner.send_signal(signal.SIGTERM)

        check(
            f"{label} SIGTERM ends the stream with ended/shutdown while a request "
            "is still in flight",
            stream.ended.wait(HANG_BOUND_S)
            and "event: ended" in stream.lines
            and not slow.done.is_set(),
            f"lines={stream.lines} slow_done={slow.done.is_set()}",
        )
        check(
            f"{label} the ended event carries the retry hint",
            "retry: 2000" in stream.lines,
            stream.lines,
        )
        check(
            f"{label} the stream's body ends after it",
            stream.done.wait(HANG_BOUND_S) and not stream.error,
            stream.error,
        )

        release.touch()
        check(
            f"{label} the in-flight request still completes during the drain",
            slow.done.wait(HANG_BOUND_S)
            and slow.status == 200
            and slow.body == "slow-done",
            f"status={slow.status} body={slow.body!r} error={slow.error}",
        )

        try:
            code = runner.wait_exit(HANG_BOUND_S)
        except TimeoutError as exc:
            check(f"{label} the process exits", False, str(exc))
            return
        output = runner.captured_output
        check(f"{label} the process exits cleanly", code == 0, f"exit={code}")
        check(
            f"{label} the drain completed: no drain timeout",
            "Drain timeout" not in output and "Server stopped cleanly" in output,
            output[-1500:],
        )
        check(
            f"{label} the application's iterator was closed (its finally ran)",
            "STREAM-FINALLY" in output,
            output[-1500:],
        )
        check(
            f"{label} the shutdown named the stream it ended",
            "told 1 long-lived response(s) to end" in output,
            output[-1500:],
        )
    finally:
        runner.stop()
        for marker in (started, release):
            marker.unlink(missing_ok=True)


def main() -> bool:
    port = TEST_PORTS["sse_shutdown_drain"]
    _scenario("reactor", port)
    _scenario("threaded", port)
    return finish()


if __name__ == "__main__":
    run_main(main)
