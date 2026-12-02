#!/usr/bin/env python3
# hyper-test: unit
"""The request id a request is minted comes from the thread's own generator.

Run: uv run hyper-test request_id_mint

What was wrong
--------------
A request that carries neither ``X-Request-ID`` nor ``traceparent`` and has
no live span is minted a correlation id on the dispatch boundary, and that
mint was ``uuid.uuid4().hex``. The app-pin bisect read it as the largest
single per-thread piece left in a dispatch: 24 per cent of the machine's
control on twenty-four threads, 3.2 µs of a 4.0 µs dispatch. ``uuid4`` asks
``os.urandom`` for its bytes — the kernel's entropy path is a shared
resource, the same one the token salt row measured at twelve per cent
before it moved to the thread-owned generator — and then builds a ``UUID``
through the stdlib ``__init__`` the column decoders were measured against.

What the fix is
---------------
The sixteen bytes come from the platform's per-thread native generator, the
RFC 4122 version and variant bits are set on them, and the id is their hex —
the same 32-character lowercase form, a valid version-4 UUID to any consumer
that parses it, and nothing shared on the way.

What this proves
----------------
* SHAPE: every minted id is 32 lowercase hex characters, parses as a UUID
  of version 4 with the RFC 4122 variant, and differs from the last.
* PRECEDENCE unchanged: a safe inbound ``X-Request-ID`` is adopted, an
  unsafe one is not, and a ``traceparent`` trace id wins over minting.
* WIDTH: twenty-four threads minting two thousand ids each produce no
  duplicate — a shared generator misused across threads, or a thread
  reading another's buffer, shows up as a repeat, not as an exception.
* The mint reaches no ``uuid`` name: put ``uuid.uuid4().hex`` back and the
  shape check names it.

Measured peak RSS: 70 MB.
"""

import threading
import uuid

from hyperdjango.app import _resolve_request_id
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.testkit import check, finish, run_main

_HEX = set("0123456789abcdef")


def _request(headers: dict[str, str]) -> Request:
    return Request(
        method="GET",
        path="/health",
        headers=CaseInsensitiveDict._adopt_lowercased(dict(headers)),
        query_string="",
        body=b"",
        path_params={},
    )


def check_shape() -> None:
    minted = [_resolve_request_id(_request({"host": "t"})) for _ in range(64)]
    check(
        "32 lowercase hex characters",
        all(len(m) == 32 and set(m) <= _HEX for m in minted),
        repr(minted[:2]),
    )
    parsed = [uuid.UUID(m) for m in minted]
    check("every id is a version-4 UUID", all(p.version == 4 for p in parsed))
    check(
        "every id carries the RFC 4122 variant",
        all(p.variant == uuid.RFC_4122 for p in parsed),
    )
    check("consecutive mints differ", len(set(minted)) == len(minted))
    names = _resolve_request_id.__code__.co_names
    check(
        "the mint reaches no uuid name",
        "uuid" not in names and "uuid4" not in names,
        f"co_names={names}",
    )


def check_precedence() -> None:
    check(
        "a safe inbound id is adopted",
        _resolve_request_id(_request({"x-request-id": "abc-123.x_y"})) == "abc-123.x_y",
    )
    unsafe = _resolve_request_id(_request({"x-request-id": "bad id\n<script>"}))
    check(
        "an unsafe inbound id is replaced by a mint",
        len(unsafe) == 32 and set(unsafe) <= _HEX,
    )
    trace = _resolve_request_id(
        _request(
            {"traceparent": "00-0af7651916cd43dd8448eb211c80319c-b7ad6b7169203331-01"}
        )
    )
    check(
        "a traceparent trace id wins over minting",
        trace == "0af7651916cd43dd8448eb211c80319c",
    )


def check_width() -> None:
    per_thread: list[set[str]] = [set() for _ in range(24)]

    def worker(index: int) -> None:
        request = _request({"host": "t"})
        ids = per_thread[index]
        for _ in range(2000):
            ids.add(_resolve_request_id(request))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    total = sum(len(ids) for ids in per_thread)
    union: set[str] = set().union(*per_thread)
    check(
        "each thread minted 2000 distinct ids",
        all(len(ids) == 2000 for ids in per_thread),
    )
    check(
        "no id repeats across threads",
        len(union) == total,
        f"{total - len(union)} duplicates",
    )


def main() -> bool:
    check_shape()
    check_precedence()
    check_width()
    return finish()


if __name__ == "__main__":
    run_main(main)
