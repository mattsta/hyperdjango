"""Bounded outbound HTTP (``hyperdjango.outbound``) against a local server.

A plain asyncio server on 127.0.0.1 answers each path its own way; the
client is let through to it by a policy naming 127.0.0.0/8 and http (the
production policy refuses both):

* a sized, a chunked and a close-delimited answer each read whole, with the
  status and the address answered from;
* refused by kind: an answer past ``max_bytes`` (sized, chunked and
  close-delimited) is TOO_LARGE; a status line that is not HTTP, a chunk with
  no size and a chunk not ending its line are MALFORMED; a server that never
  answers is TIMEOUT; a closed port is CONNECT where the host refuses it and
  TIMEOUT where it drops the SYN (asked first); the loopback address under
  the production policy is REFUSED;
* a host whose lookup fails or answers nothing is UNRESOLVED — the retryable
  kind — and one resolving to an internal address is REFUSED (the lookup
  failure subclasses the refusal, and used to be reported as one);
* a header carrying CR/LF, a header name with a colon and an unknown method
  are refused before anything is sent (the server saw no request);
* DNS rebinding: a name is resolved ONCE and the connection goes to the
  address that was judged -- a resolver whose next answer would be internal
  is never asked again -- and a name whose answer at the check is internal is
  refused with no connection made;
* the body is bounded WHILE it is read: a close-delimited answer far past
  ``max_bytes`` is TOO_LARGE and the server never gets to send all of it.

Peak RSS: about 150 MB from the run JSON (answers of a few KB; the endless
answer is one shared 64 KiB piece).

Run: uv run hyper-test outbound
"""

# hyper-test: unit

import asyncio
import ipaddress

from hyperdjango.outbound import OutboundFailed, OutboundFailure, request
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.pgwire import (
    ClosedPortAnswer,
    closed_loopback_port,
    closed_port_answer,
)
from hyperdjango.webhooks import TargetPolicy

LOOPBACK = TargetPolicy(
    allow_http=True, allowed_networks=(ipaddress.ip_network("127.0.0.0/8"),)
)
LIMIT = 1024
WAIT = 0.5
"""The deadline of the never-answering request (seconds)."""
HUGE_PIECE = b"h" * 65536
HUGE_PIECES = 64
"""The endless answer: 4 MiB in 64 KiB writes of one shared piece (no
socket buffer on either side holds it all)."""

_ANSWERS: dict[str, bytes] = {
    "/sized": b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello",
    "/chunked": (
        b"HTTP/1.1 201 Created\r\nTransfer-Encoding: chunked\r\n\r\n"
        b"3\r\nabc\r\n2\r\nde\r\n0\r\n\r\n"
    ),
    "/close": b"HTTP/1.1 200 OK\r\n\r\nto the close",
    "/big-sized": b"HTTP/1.1 200 OK\r\nContent-Length: 2048\r\n\r\n" + b"x" * 2048,
    "/big-chunked": (
        b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n"
        + b"400\r\n"
        + b"y" * 1024
        + b"\r\n1\r\nz\r\n0\r\n\r\n"
    ),
    "/big-close": b"HTTP/1.1 200 OK\r\n\r\n" + b"w" * 2048,
    "/not-http": b"SMTP ready\r\n\r\n",
    "/no-size": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n\r\n",
    "/bad-chunk": b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nabcd\r\n",
}


class Server:
    """The local server: each path's answer, and the requests it saw."""

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.huge_finished = False
        self.port = 0
        self._server: asyncio.Server | None = None

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._serve, "127.0.0.1", 0)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
            await self._server.wait_closed()

    async def _serve(
        self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        line = (await reader.readline()).decode("ascii", "replace")
        path = line.split(" ")[1] if line.count(" ") >= 2 else ""
        self.seen.append(path)
        while (await reader.readline()) not in (b"\r\n", b""):
            pass
        if path == "/silent":
            await asyncio.sleep(WAIT * 4)
        elif path == "/huge-close":
            writer.write(b"HTTP/1.1 200 OK\r\n\r\n")
            try:
                for _ in range(HUGE_PIECES):
                    writer.write(HUGE_PIECE)
                    await writer.drain()
            except OSError:
                pass
            else:
                self.huge_finished = True
        else:
            writer.write(_ANSWERS.get(path, b"HTTP/1.1 404 Not Found\r\n\r\n"))
            await writer.drain()
        writer.close()

    def url(self, path: str) -> str:
        return f"http://127.0.0.1:{self.port}{path}"


async def _kind(call) -> OutboundFailure | None:
    try:
        await call
    except OutboundFailed as exc:
        return exc.kind
    return None


async def run() -> None:
    server = Server()
    await server.start()
    try:
        answers = {
            path: await request(
                "GET",
                server.url(path),
                policy=LOOPBACK,
                max_bytes=LIMIT,
                timeout_seconds=5,
            )
            for path in ("/sized", "/chunked", "/close")
        }
        check(
            "a sized, a chunked and a close-delimited answer are each read whole, "
            "with their status and the address that answered",
            (answers["/sized"].status, answers["/sized"].body) == (200, b"hello")
            and (answers["/chunked"].status, answers["/chunked"].body)
            == (201, b"abcde")
            and answers["/close"].body == b"to the close"
            and all(a.address == "127.0.0.1" for a in answers.values()),
            repr(answers),
        )

        def get(path: str, timeout: float = 5.0):
            return request(
                "GET",
                server.url(path),
                policy=LOOPBACK,
                max_bytes=LIMIT,
                timeout_seconds=timeout,
            )

        kinds = {
            path: await _kind(get(path))
            for path in (
                "/big-sized",
                "/big-chunked",
                "/big-close",
                "/not-http",
                "/no-size",
                "/bad-chunk",
            )
        }
        kinds["/silent"] = await _kind(get("/silent", timeout=WAIT))
        try:
            await get("/silent", timeout=WAIT)
            silent_text = ""
        except OutboundFailed as exc:
            silent_text = str(exc)
        check(
            "a timeout names the host, never the URL (a URL may be its own "
            "credential, and this text is stored, logged and answered)",
            "127.0.0.1" in silent_text and "/silent" not in silent_text,
            silent_text,
        )
        # A closed port: hosts answer it differently (refused at once, or the
        # SYN dropped by a firewall and the connect timed out).
        # The host is asked first; the client must name exactly that answer.
        dead = closed_loopback_port()
        answer = await asyncio.to_thread(closed_port_answer, dead)
        closed_kind = {
            ClosedPortAnswer.REFUSED: OutboundFailure.CONNECT,
            ClosedPortAnswer.DROPPED: OutboundFailure.TIMEOUT,
        }[answer]
        kinds["closed port"] = await _kind(
            request(
                "GET",
                f"http://127.0.0.1:{dead}/",
                policy=LOOPBACK,
                max_bytes=LIMIT,
                timeout_seconds=5,
            )
        )
        kinds["production policy"] = await _kind(
            request(
                "GET",
                server.url("/sized"),
                policy=TargetPolicy(),
                max_bytes=LIMIT,
                timeout_seconds=5,
            )
        )
        check(
            "each failure is refused by its kind: too large (sized, chunked, to "
            "the close), malformed (not HTTP, no chunk size, a chunk not ending "
            "its line), timeout, connect, refused by the production policy",
            kinds
            == {
                "/big-sized": OutboundFailure.TOO_LARGE,
                "/big-chunked": OutboundFailure.TOO_LARGE,
                "/big-close": OutboundFailure.TOO_LARGE,
                "/not-http": OutboundFailure.MALFORMED,
                "/no-size": OutboundFailure.MALFORMED,
                "/bad-chunk": OutboundFailure.MALFORMED,
                "/silent": OutboundFailure.TIMEOUT,
                "closed port": closed_kind,
                "production policy": OutboundFailure.REFUSED,
            },
            repr(kinds),
        )

        async def lookup_fails(host: str, port: int) -> list[str]:
            raise OSError("name or service not known")

        async def lookup_empty(host: str, port: int) -> list[str]:
            return []

        async def lookup_internal(host: str, port: int) -> list[str]:
            return ["10.0.0.7"]

        resolved = {
            name: await _kind(
                request(
                    "GET",
                    "https://pager.example.test/",
                    policy=TargetPolicy(),
                    max_bytes=LIMIT,
                    timeout_seconds=5,
                    resolver=resolver,
                )
            )
            for name, resolver in (
                ("lookup fails", lookup_fails),
                ("lookup empty", lookup_empty),
                ("internal address", lookup_internal),
            )
        }
        check(
            "a name that does not resolve is UNRESOLVED (retryable), never "
            "REFUSED; a name resolving to an internal address is REFUSED",
            resolved
            == {
                "lookup fails": OutboundFailure.UNRESOLVED,
                "lookup empty": OutboundFailure.UNRESOLVED,
                "internal address": OutboundFailure.REFUSED,
            },
            repr(resolved),
        )
        before = len(server.seen)
        refused: list[str] = []
        for headers, method in (
            ((("X-Injected", "a\r\nHost: evil"),), "GET"),
            ((("Bad:Name", "v"),), "GET"),
            ((), "TRACE"),
        ):
            try:
                await request(
                    method,
                    server.url("/sized"),
                    policy=LOOPBACK,
                    max_bytes=LIMIT,
                    timeout_seconds=5,
                    headers=headers,
                )
            except ValueError as exc:
                refused.append(str(exc))
        check(
            "a header with CR/LF, a header name with a colon and an unknown method "
            "are refused before anything is sent",
            len(refused) == 3 and len(server.seen) == before,
            repr(refused),
        )

        # DNS rebinding: the first answer is the (policy-allowed) loopback,
        # every later one internal. The request asks once and dials what it
        # judged, so the later answer never moves it.
        asked: list[str] = []

        async def rebinding(host: str, port: int) -> list[str]:
            asked.append(host)
            return ["127.0.0.1"] if len(asked) == 1 else ["10.0.0.7"]

        pinned = await request(
            "GET",
            f"http://rebind.example.test:{server.port}/sized",
            policy=LOOPBACK,
            max_bytes=LIMIT,
            timeout_seconds=5,
            resolver=rebinding,
        )
        check(
            "rebinding: the name is resolved once and the judged address is the "
            "one connected to",
            pinned.body == b"hello"
            and pinned.address == "127.0.0.1"
            and asked == ["rebind.example.test"],
            f"asked={asked} address={pinned.address}",
        )

        before = len(server.seen)

        async def internal_at_check(host: str, port: int) -> list[str]:
            return ["127.0.0.1", "169.254.169.254"]

        kind = await _kind(
            request(
                "GET",
                f"http://rebind.example.test:{server.port}/sized",
                policy=LOOPBACK,
                max_bytes=LIMIT,
                timeout_seconds=5,
                resolver=internal_at_check,
            )
        )
        check(
            "a name with an internal answer at the check is REFUSED and nothing "
            "is connected to",
            kind is OutboundFailure.REFUSED and len(server.seen) == before,
            f"kind={kind} seen={server.seen[before:]}",
        )

        huge = await _kind(get("/huge-close"))
        # The verdict came back while the server was still writing: 4 MiB
        # cannot sit in the two socket buffers, so a client that read the
        # whole answer first could not have returned yet.
        check(
            "an answer far past max_bytes is TOO_LARGE, refused while it is read "
            "(the server never sent all of it)",
            huge is OutboundFailure.TOO_LARGE and not server.huge_finished,
            f"kind={huge} finished={server.huge_finished}",
        )
    finally:
        await server.stop()


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
