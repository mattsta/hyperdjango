"""A webhook receiver on loopback for end-to-end tests.

A service under test posts its webhooks to this receiver, which runs on its
own thread and event loop (the server posts to it while the test process is
blocked in a request of its own). Each path answers from its SCRIPT — a
queue of statuses or :class:`Answer` (status and body), ``200 {}`` once it
is empty — and every request is recorded:
path, method, headers (lower-cased), exact body bytes, so a test verifies the
signature over what was sent.

    receiver = Receiver(TEST_PORTS["myservice_receiver"])
    receiver.start()
    receiver.script("/in", 500, 200)        # fail once, then accept
    ...  # register receiver.url("/in") as an endpoint, cause an event
    hits = receiver.at("/in")
    receiver.stop()

The server must be allowed to send to loopback over plain HTTP:
``HYPER_WEBHOOK_ALLOW_HTTP=1`` and
``HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS=`` :data:`LOOPBACK_NETWORK`.
"""

import asyncio
import threading
from dataclasses import dataclass
from dataclasses import field as dataclass_field

from hyperdjango.immortal import pin_class
from hyperdjango.threadstart import platform_thread

LOOPBACK = "127.0.0.1"
LOOPBACK_NETWORK = "127.0.0.1/32"


@dataclass(frozen=True, slots=True)
class Answer:
    """What the receiver answers one request with.

    ``hold``: nothing. The request is recorded and its connection held open,
    unanswered, until :meth:`Receiver.release_held` closes it without an
    answer -- a peer that accepts and never answers (a partition, a provider
    that hangs), so the sender's own timeout, or its death, is what ends the
    request."""

    status: int = 200
    body: bytes = b"{}"
    hold: bool = False


_DEFAULT = Answer()


@dataclass(frozen=True, slots=True)
class Received:
    path: str
    headers: dict[str, str]
    body: bytes
    method: str = ""


@dataclass(slots=True)
class Receiver:
    """An HTTP receiver on loopback, on its own thread and event loop (the
    server posts to it while this process is blocked in a request). Each
    path answers from its script — a queue of statuses or :class:`Answer`s,
    ``200 {}`` once it is empty — and every request is recorded."""

    port: int
    scripts: dict[str, list[Answer]] = dataclass_field(default_factory=dict)
    served: dict[str, Answer] = dataclass_field(default_factory=dict)
    received: list[Received] = dataclass_field(default_factory=list)
    _lock: threading.Lock = dataclass_field(default_factory=threading.Lock)
    _loop: asyncio.AbstractEventLoop | None = None
    _server: asyncio.Server | None = None
    _thread: threading.Thread | None = None
    #: What every held request waits on; replaced by each release, so a
    #: request held after a release waits for the next one.
    _release: asyncio.Event | None = None

    def start(self) -> None:
        ready = threading.Event()

        def serve() -> None:
            loop = asyncio.new_event_loop()
            self._loop = loop

            async def begin() -> None:
                self._release = asyncio.Event()
                self._server = await asyncio.start_server(
                    self._handle, LOOPBACK, self.port
                )
                ready.set()

            loop.run_until_complete(begin())
            loop.run_forever()
            loop.close()

        self._thread = platform_thread(serve, name="webhook-receiver")
        self._thread.start()
        ready.wait(10.0)

    def stop(self) -> None:
        """Close every held request, then the server, then its loop."""
        loop, server = self._loop, self._server
        if loop is not None and server is not None:

            async def shut() -> None:
                self._release_now()
                server.close()
                # The released handlers close their connections on the next
                # turn of the loop; stopping before it would leave them
                # pending when the loop closes.
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                loop.stop()

            asyncio.run_coroutine_threadsafe(shut(), loop)
        if self._thread is not None:
            self._thread.join(10.0)

    def release_held(self) -> None:
        """Close every request held by an ``Answer(hold=True)`` without an
        answer; a request held after this waits for the next release."""
        loop = self._loop
        if loop is not None and loop.is_running():
            loop.call_soon_threadsafe(self._release_now)

    def _release_now(self) -> None:
        held = self._release
        self._release = asyncio.Event()
        if held is not None:
            held.set()

    def url(self, path: str) -> str:
        return f"http://{LOOPBACK}:{self.port}{path}"

    def script(self, path: str, *answers: int | Answer) -> None:
        """``path`` answers these next, in order (a bare int is that status
        with the body ``{}``)."""
        with self._lock:
            self.scripts[path] = [
                a if isinstance(a, Answer) else Answer(status=a) for a in answers
            ]

    def serve(self, path: str, answer: Answer) -> None:
        """``path`` answers ``answer`` to every request (a static resource:
        a certificate every server thread fetches for itself), after any
        script it has."""
        with self._lock:
            self.served[path] = answer

    def at(self, path: str) -> list[Received]:
        with self._lock:
            return [r for r in self.received if r.path == path]

    async def _handle(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            lines = head.decode("latin-1").split("\r\n")
            headers: dict[str, str] = {}
            for line in lines[1:]:
                if ":" in line:
                    name, _, value = line.partition(":")
                    headers[name.strip().lower()] = value.strip()
            body = await reader.readexactly(int(headers.get("content-length", "0")))
            request_line = lines[0].split(" ")
            path = request_line[1] if len(request_line) > 1 else ""
            with self._lock:
                self.received.append(Received(path, headers, body, request_line[0]))
                queued = self.scripts.get(path, [])
                answer = queued.pop(0) if queued else self.served.get(path, _DEFAULT)
            if answer.hold:
                release = self._release
                assert release is not None  # made with the server, before any request
                await release.wait()
                return
            writer.write(
                f"HTTP/1.1 {answer.status} X\r\nContent-Type: application/json\r\n"
                f"Content-Length: {len(answer.body)}\r\n\r\n".encode()
                + answer.body
            )
            await writer.drain()
        except ConnectionError, asyncio.IncompleteReadError:
            pass
        finally:
            writer.close()


for _cls in (Answer, Received):
    pin_class(_cls)
del _cls

__all__ = ["LOOPBACK", "LOOPBACK_NETWORK", "Answer", "Received", "Receiver"]
