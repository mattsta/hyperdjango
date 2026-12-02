"""Test pg.zig connection error reporting end-to-end.

# hyper-test: unit

Exercises each ConnectError variant we can trigger from userland and
asserts the Python-side error message contains the *specific* variant
name — not a collapsed "ConnectionRefused" for everything. This is the
regression net for the bug that hid 3 different CI root causes
(auth-failed, FD-exhaustion, real TCP refused) all behind one
ConnectionRefused string and made the whole CI fix take ~10 iterations.

A closed loopback port is refused by most hosts (a reset, ``ConnectionRefused``)
and goes unanswered behind a firewall that drops the SYN (``ConnectionTimedOut``).
The closed-port cases ask the host first (``closed_port_answer``) and require
the driver to name exactly that answer -- including when its retries run the
budget out: the last attempt cut by the deadline is not what the port said.
"""

import re
import sys

from hyperdjango._hyperdjango_native import _db_configure

from hyperdjango.testkit.pgwire import (
    ClosedPortAnswer,
    closed_loopback_port,
    closed_port_answer,
)


def _expect_err(name: str, url: str, expected_substr: str) -> tuple[bool, str]:
    try:
        h = _db_configure(url, 1, 5000, 0, None, None)
        return False, f"{name}: expected RuntimeError but got handle={h}"
    except RuntimeError as e:
        msg = str(e)
        if expected_substr in msg:
            return True, f"{name}: ✓ {expected_substr!r} in error"
        return False, f"{name}: expected {expected_substr!r} in error, got: {msg}"


_ACCOUNTING = re.compile(r"after (\d+) attempt\(s\), (\d+)ms, budget (\d+)ms")


def _closed_port_is_reported_as_the_host_answered(
    port: int, answer: ClosedPortAnswer
) -> tuple[bool, str]:
    return _expect_err(
        f"closed_port ({answer.value})",
        f"postgres://postgres@127.0.0.1:{port}/postgres",
        f"err={answer.driver_error}",
    )


def _refusal_is_reported_as_itself(
    port: int, answer: ClosedPortAnswer
) -> tuple[bool, str]:
    """A refused connect is retried, but never with the last crumb of the
    budget: an attempt started with ~1 ms left could not see the refusal on a
    loaded host and was reported as ConnectionTimedOut instead. So the loop
    must give up while budget remains, naming the refusal.

    On a host that drops the SYN there is no refusal: the attempts run the
    budget out, and the report names the timeout with the same accounting."""
    try:
        _db_configure(
            f"postgres://postgres@127.0.0.1:{port}/postgres", 1, 1000, 0, None, None
        )
        return False, "refusal_accounting: expected RuntimeError"
    except RuntimeError as e:
        msg = str(e)
    match = _ACCOUNTING.search(msg)
    if f"err={answer.driver_error}" not in msg or match is None:
        return (
            False,
            f"refusal_accounting: expected {answer.driver_error} with its "
            f"accounting, got: {msg}",
        )
    elapsed, budget = int(match[2]), int(match[3])
    if answer is ClosedPortAnswer.DROPPED:
        return (
            True,
            f"refusal_accounting: ✓ host drops the SYN; timed out at {elapsed}ms "
            f"of {budget}ms, accounted",
        )
    if elapsed >= budget:
        return (
            False,
            f"refusal_accounting: gave up at {elapsed}ms of a {budget}ms budget: {msg}",
        )
    return (
        True,
        f"refusal_accounting: ✓ refused, given up at {elapsed}ms of {budget}ms",
    )


def main() -> int:
    passed = 0
    failed = 0
    port = closed_loopback_port()
    answer = closed_port_answer(port)
    print(f"  this host answers a closed loopback port: {answer.value}")
    results = [
        _closed_port_is_reported_as_the_host_answered(port, answer),
        _expect_err(
            "dns_resolve_failed",
            "postgres://postgres@no-such-host-exists.invalid:5432/postgres",
            "DnsResolveFailed",
        ),
        _refusal_is_reported_as_itself(port, answer),
    ]
    for ok, line in results:
        print(f"  {line}")
        if ok:
            passed += 1
        else:
            failed += 1
    print(f"\n{passed} passed, {failed} failed")
    return 0 if failed == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
