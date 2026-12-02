"""Reactor model: SIGTERM under keep-alive traffic never re-arms onto a closed
poll fd.

What was wrong. In the reactor connection model a worker that has served a
request re-arms its connection on its shard's poll fd (kqueue / epoll). The
shutdown closed every shard's poll fd right after joining the reactor threads,
while workers were still finishing their last requests: a worker that read the
shutdown flag as unset just before it flipped went on to re-arm on a poll fd
that was closing — or already closed, and its number reused by whatever the
process opened next, another thread's kqueue/epoll among them.

What the fix is. The poll fds stay open until every worker is joined; a re-arm
on one nobody waits on is harmless (the connection is in the parked registry,
closed with it after the join). The reactor records its teardown, and the
safety builds (Debug, ReleaseSafe) panic on any arm after it — so the order is
checked on every arm, not trusted.

What this proves: across several rounds, a server under steady keep-alive
traffic from many clients is sent SIGTERM mid-traffic, and every round it
exits cleanly — exit 0, the drain complete, no panic — with requests having
been served right up to the signal. Run it under ``--build=debug`` (or
``--build=releasesafe``) for the teardown-order check to be armed; under
ReleaseFast it proves the clean exits. Every bound here is a hang detector.

Measured peak RSS: 236 MB ReleaseFast (run JSON ``peak_rss_mb``); one small
app at a time.
"""

# hyper-test: e2e

import http.client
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

#: Rounds of start → traffic → SIGTERM → exit.
ROUNDS = 5

#: Keep-alive clients per round, each sending requests back to back.
CLIENTS = 32

#: Requests every client has had answered before the signal is sent, so the
#: signal lands in the middle of steady traffic.
WARM_REQUESTS = 50

_APP = """
from hyperdjango import HyperApp, Response

app = HyperApp(title="reactor-rearm-stress")


@app.get("/ping")
async def ping(request):
    return Response.text("pong")


app.run(host="127.0.0.1", port={port})
"""


@dataclass(slots=True)
class Client:
    """One keep-alive connection sending requests until the server goes."""

    port: int
    served: int = 0
    warm: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    wrong: str = ""

    def run(self) -> None:
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=HANG_BOUND_S)
        try:
            while True:
                conn.request("GET", "/ping")
                resp = conn.getresponse()
                body = resp.read()
                if resp.status != 200 or body != b"pong":
                    self.wrong = f"status={resp.status} body={body!r}"
                    return
                self.served += 1
                if self.served == WARM_REQUESTS:
                    self.warm.set()
        except OSError, http.client.HTTPException:
            # The server is going: a refused, reset or closed connection is
            # how this client learns it.
            return
        finally:
            conn.close()
            self.warm.set()
            self.done.set()


def _round(n: int, port: int) -> None:
    label = f"[round {n}]"
    runner = AppRunner(
        app_source=_APP.format(port=port),
        port=port,
        env={"HYPER_HTTP_SERVER_MODEL": "reactor"},
    )
    runner.start()
    clients = [Client(port) for _ in range(CLIENTS)]
    try:
        for i, client in enumerate(clients):
            threading.Thread(
                target=client.run, name=f"client-{n}-{i}", daemon=True
            ).start()
        warmed = all(client.warm.wait(HANG_BOUND_S) for client in clients)
        check(
            f"{label} every client is in steady keep-alive traffic",
            warmed and all(client.served >= WARM_REQUESTS for client in clients),
            [client.served for client in clients],
        )

        runner.send_signal(signal.SIGTERM)

        check(
            f"{label} every client sees the server go",
            all(client.done.wait(HANG_BOUND_S) for client in clients),
        )
        check(
            f"{label} every answer up to the signal was right",
            not any(client.wrong for client in clients),
            [client.wrong for client in clients if client.wrong],
        )
        try:
            exit_code = runner.wait_exit(HANG_BOUND_S)
        except TimeoutError as exc:
            check(f"{label} the process exits", False, str(exc))
            return
        output = runner.captured_output
        check(f"{label} the process exits cleanly", exit_code == 0, f"exit={exit_code}")
        check(
            f"{label} the drain completed, and nothing armed a torn-down reactor",
            "Server stopped cleanly" in output
            and "Drain timeout" not in output
            and "panic" not in output
            and "torn down" not in output,
            output[-1500:],
        )
    finally:
        runner.stop()


def main() -> bool:
    port = TEST_PORTS["reactor_shutdown_rearm"]
    for n in range(1, ROUNDS + 1):
        _round(n, port)
    return finish()


if __name__ == "__main__":
    run_main(main)
