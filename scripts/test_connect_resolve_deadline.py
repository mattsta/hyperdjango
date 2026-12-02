# hyper-test: unit
"""Resolving the database host ends inside the connect budget, or the connect fails naming it.

What was wrong
--------------
``tcpConnectWithTimeout`` in ``zig/src/pg/stream.zig`` began every TCP connect
with ``getaddrinfo(host)``, which takes no timeout. On macOS a name goes to the
mDNS responder — ``localhost`` included — and it answers when it answers. The
connect budget bounded the TCP connect and, since the handshake deadline, the
whole startup exchange; resolution was the one wait before them that nothing
bounded, so a stalled responder held ``Database.connect()`` (and every pool
open behind it) for as long as it stayed stalled, with no error to show for it.
Every address the lookup returned was also given the whole timeout again.

The fix
-------
An address literal (IPv4, IPv6, bracketed or not) is parsed with
AI_NUMERICHOST and never reaches a resolver. ``localhost`` is the loopback —
127.0.0.1, then ::1 — without a lookup (RFC 6761 §6.3 reserves the name for
exactly that). Any other name is looked up on a thread of its own while the
connecting thread waits for it until the attempt's deadline; past it the
connect fails with ``DnsResolveTimedOut`` and the lookup finishes and frees
itself. Every address's connect wait is what is left of the same deadline. A
real hostname still resolves through getaddrinfo, IPv4, as before.

What this proves
----------------
With the resolver replaced by one that never answers (``_test_resolver_stall``)
and a 1000 ms connect budget:

* a hostname connect fails with ``err=DnsResolveTimedOut`` and the budget in
  its message — ended by the deadline, not the stall (waiting the stall out
  yields the resolver's own answer, never a timeout) — having used the budget;
* ``127.0.0.1`` and ``localhost`` both open a pool against a scripted
  PostgreSQL stand-in on the loopback while the resolver is stalled, and the
  native lookup count does not move for either — proven by the count (which a
  hostname connect does move), not by how fast a pool opened.

Peak RSS: under 120 MB — one process, a handful of loopback sockets.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _pg_standin import PgStandIn  # noqa: E402
from hyperdjango._hyperdjango_native import _test_resolver_stall  # noqa: E402

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.db import OperationalError  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
)

BUDGET_MS = 1000
#: The stalled resolver's silence — several budgets, so only the deadline ends
#: a connect that waits on it.
STALL_MS = 6000
JOIN_CEILING_S = 15.0


@dataclass(slots=True)
class Outcome:
    error: str = ""
    elapsed_s: float = 0.0
    finished: bool = False


def _connect(url: str) -> Outcome:
    outcome = Outcome()

    def run() -> None:
        started = time.monotonic()
        db = Database(url)
        try:
            asyncio.run(db.connect())
        except OperationalError as exc:
            outcome.error = str(exc)
        else:
            asyncio.run(db.disconnect())
        outcome.elapsed_s = time.monotonic() - started
        outcome.finished = True

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(JOIN_CEILING_S)
    return outcome


def _check_stalled_name() -> None:
    before = _test_resolver_stall(STALL_MS)
    outcome = _connect("postgres://standin@resolver-stall.invalid:5432/standin")
    check(
        "a hostname does reach the resolver (the count the loopback cases rely on moves)",
        _test_resolver_stall(STALL_MS) - before >= 1,
        "no lookup counted",
    )
    check(
        "a connect whose name never resolves ends",
        outcome.finished,
        f"still running after {JOIN_CEILING_S}s",
    )
    check(
        "it fails as a resolution that ran out of time",
        "err=DnsResolveTimedOut" in outcome.error,
        outcome.error or "(connect succeeded)",
    )
    check(
        "and its message names the budget",
        f"budget {BUDGET_MS}ms" in outcome.error,
        outcome.error,
    )
    # The deadline, not the stall, ended it: a connect that waited the stall
    # out would have got the resolver's answer (DnsResolveFailed for an
    # .invalid name), never DnsResolveTimedOut naming the budget. Having used
    # the budget is a lower bound — a claim about the code; an upper one would
    # be a claim about how fast this machine was scheduled.
    check(
        "it ends by the connect budget, having used it",
        outcome.elapsed_s >= BUDGET_MS / 1000 * 0.9,
        f"{outcome.elapsed_s:.2f}s for a {BUDGET_MS}ms budget",
    )


def _check_no_lookup(host: str) -> None:
    server = PgStandIn(row=(0, 0))
    before = _test_resolver_stall(STALL_MS)
    try:
        outcome = _connect(server.url(host))
    finally:
        server.close()
    lookups = _test_resolver_stall(STALL_MS) - before
    check(
        f"{host} opens a pool while the resolver is stalled",
        outcome.finished and not outcome.error,
        outcome.error or f"still running after {JOIN_CEILING_S}s",
    )
    # The proof is the count, not the clock: how long a pool open takes on a
    # loaded machine says nothing about whether a lookup was started.
    check(
        f"{host} never reaches the resolver",
        lookups == 0,
        f"{lookups} lookup(s) started",
    )


def main() -> bool:
    _test_resolver_stall(STALL_MS)
    try:
        with override_setting("CONNECT_TIMEOUT_MS", BUDGET_MS):
            _check_stalled_name()
            _check_no_lookup("127.0.0.1")
            _check_no_lookup("localhost")
    finally:
        _test_resolver_stall(0)
    return finish()


if __name__ == "__main__":
    run_main(main)
