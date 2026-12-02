"""Fixture app and launcher for the native server's connection-lifecycle tests.

The lifecycle behaviour under test — ``Connection: close`` producing a prompt
FIN, the idle sweep reaping a silent connection while leaving an active
keep-alive alone, the WebSocket receive loop draining a batch of frames written
in one ``send()`` — only exists in the real accept loop, so the tests drive a
real server in a subprocess and talk to it over a raw socket.

Every part of getting that server up is already solved by
:class:`~hyperdjango.testkit.e2e.AppRunner`: it reclaims a reserved port from a
stale server this checkout left behind (and REFUSES the port, loudly, when
another checkout holds it), it waits for TCP and then for ``/_ready`` with a
real deadline, it raises with the child's own output when the child dies, and it
takes the whole process group down afterwards. It also sets ``HYPER_DEBUG``,
which is what lets a fixture app with no configured ``SECRET_KEY`` boot at all —
a hand-rolled launcher that missed it got a server that refused to start, and
the test suite that skipped on it asserted nothing for as long as it existed.

So this module is the fixture app plus the two lifecycle-specific settings:
which connection model the server runs, and how long a connection may sit idle.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from hyperdjango import HyperApp, Response
from hyperdjango.testkit.e2e import AppRunner

#: The two connection models the native server implements. Both are exercised.
SERVER_MODELS: tuple[str, ...] = ("reactor", "threaded")

#: Short enough that an idle-reap test finishes quickly, long enough that a
#: prompt ``Connection: close`` FIN is clearly distinguishable from it.
DEFAULT_IDLE_TIMEOUT_MS = 2000

app = HyperApp(title="connection-lifecycle-fixture")


@app.get("/ping")
def ping(request):
    return Response.text("pong")


@app.websocket("/ws")
async def ws_echo(ws):
    await ws.accept()
    async for message in ws.iter_text():
        await ws.send_text(message)


@dataclass(slots=True)
class LifecycleServer:
    """The fixture app running under one connection model, on one port.

    A context manager: entering starts the server and returns self once it
    answers, leaving stops it and its whole process group. A server that does
    not come up raises — there is nothing here that can turn a server that
    never started into a test that reports success.
    """

    mode: str
    port: int
    host: str = "127.0.0.1"
    idle_timeout_ms: int = DEFAULT_IDLE_TIMEOUT_MS
    timeout_seconds: float = 60.0
    _runner: AppRunner | None = field(default=None, init=False, repr=False)

    def __post_init__(self) -> None:
        if self.mode not in SERVER_MODELS:
            raise ValueError(
                f"unknown connection model {self.mode!r}; expected one of "
                f"{', '.join(SERVER_MODELS)}"
            )

    @property
    def idle_timeout_s(self) -> float:
        return self.idle_timeout_ms / 1000

    def start(self) -> None:
        self._runner = AppRunner(
            module_app="hyperdjango.testkit.lifecycle_server:app",
            host=self.host,
            port=self.port,
            timeout_seconds=self.timeout_seconds,
            env={
                "HYPER_HTTP_SERVER_MODEL": self.mode,
                "HYPER_IDLE_TIMEOUT_MS": str(self.idle_timeout_ms),
                # The lifecycle paths are per-connection, not per-core; a small
                # worker pool keeps a parallel run from spending the machine on
                # two servers that each handle one socket at a time.
                "HYPER_CPU_BUDGET": "4",
            },
        )
        self._runner.start()

    def stop(self) -> None:
        if self._runner is not None:
            self._runner.stop()
            self._runner = None

    def __enter__(self) -> LifecycleServer:
        self.start()
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.stop()
