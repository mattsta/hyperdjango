#!/usr/bin/env python3
# hyper-test: unit
"""A guard denial is logged as fields, and a post-authentication refusal warns.

What was wrong: ``_log_denial`` is the one record that names both the actor and
the check that refused it, and it built a pre-rendered f-string. The framework
logger's JSON sink carries ``extra`` as structured fields, so everything an
operator wants to filter on — the check, the reason, the actor, the route, the
status — arrived inside one opaque ``message`` instead.

Why it mattered: "denials grouped by check for the last hour" was a regex over
a message rather than an aggregation over fields, and the regex broke the first
time a username contained a space or a parenthesis. Every denial was also
emitted at INFO on an unbounded, attacker-reachable path, so a credential sweep
and a 403 against a signed-in caller were the same level — and the second,
which is the one worth waking up for, was invisible at a production INFO floor.

What this proves, by driving a real requirement chain and capturing what the
JSON sink wrote:

- the record carries ``actor``, ``check``, ``reason``, ``route``, plus
  ``method``, ``status`` and ``user_id``, as fields rather than as text;
- each field holds the value for THIS denial, not a value parsed back out of
  the message;
- an actor whose name contains a space and a parenthesis — the shape that broke
  the regex — survives intact in the field;
- a 401 stays at INFO and a 403 is raised to WARNING, so a refusal that got
  past authentication is visible at the default production level.

Reverting ``_log_denial`` to the f-string leaves ``extra`` empty and fails every
field assertion here.

Usage:
    uv run hyper-test guard_denial_log_fields
"""

import asyncio
import io
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import contextlib

from hyperdjango.auth.user import SessionUser  # noqa: E402
from hyperdjango.exceptions import HTTPException  # noqa: E402
from hyperdjango.guard import Require  # noqa: E402
from hyperdjango.guard.evaluator import evaluate_guard  # noqa: E402
from hyperdjango.guard.types import GuardSpec  # noqa: E402
from hyperdjango.logging import logger  # noqa: E402
from hyperdjango.testkit import check, finish, run_main, wait_until  # noqa: E402


@dataclass(slots=True)
class FakeRequest:
    """The attributes a requirement and the denial log line read."""

    user: object
    path: str = "/reports/2024"
    method: str = "DELETE"
    path_params: dict[str, str] = field(default_factory=dict)
    api_key_valid: bool = False
    api_principal: object | None = None


def _denial_line(buf: io.StringIO) -> dict[str, object]:
    """The denial record among whatever else the sink caught, or empty."""
    for line in buf.getvalue().splitlines():
        if not line.strip():
            continue
        obj = json.loads(line)
        if "DENIED" in obj["message"]:
            return obj
    return {}


def denial_record(user: object, spec: GuardSpec) -> dict[str, object]:
    """Drive one denial with a JSON sink attached and return what it wrote.

    The logger may hand records to a background writer, so the sink is polled
    for the line rather than read once — the test waits for the record it
    caused instead of racing the writer thread.
    """
    buf = io.StringIO()
    handler_id = logger.add(buf, serialize=True, level="DEBUG")
    try:
        with contextlib.suppress(HTTPException):
            asyncio.run(evaluate_guard(FakeRequest(user=user), spec))
        try:
            wait_until(lambda: bool(_denial_line(buf)), 5.0, desc="denial record")
        except TimeoutError:
            return {}
        return _denial_line(buf)
    finally:
        logger.remove(handler_id)


def main() -> bool:
    print("=" * 64)
    print("Guard denial log fields")
    print("=" * 64)

    # A member who is signed in and still refused: the 403 case.
    member = SessionUser(_data={"id": 42, "username": "dana ops (eu)"})
    record = denial_record(member, GuardSpec(requirements=(Require.staff(),)))
    check("a denial produced a log record", bool(record), str(record)[:120])
    if not record:
        return finish()

    extra = record.get("extra", {})
    for key in ("actor", "check", "reason", "route", "method", "status", "user_id"):
        check(f"the record carries {key!r} as a field", key in extra, str(extra))

    check(
        "actor is the caller, punctuation and all",
        extra.get("actor") == "dana ops (eu)",
        repr(extra.get("actor")),
    )
    check("user_id is the caller's id", extra.get("user_id") == 42, str(extra))
    check(
        "check names the requirement that refused",
        extra.get("check") == "staff",
        str(extra.get("check")),
    )
    check(
        "reason is the denial reason value",
        extra.get("reason") == "not_staff",
        str(extra.get("reason")),
    )
    check(
        "route is the path that was refused",
        extra.get("route") == "/reports/2024",
        str(extra.get("route")),
    )
    check("method is the request method", extra.get("method") == "DELETE", str(extra))
    check("status is the effective status", extra.get("status") == 403, str(extra))

    check(
        "a refusal that got past authentication is a WARNING",
        record.get("level") == "WARNING",
        str(record.get("level")),
    )

    # The unauthenticated case: ordinary traffic, stays at INFO.
    anon = denial_record(None, GuardSpec(requirements=(Require.authenticated(),)))
    check("an anonymous denial produced a record", bool(anon), str(anon)[:120])
    if anon:
        check(
            "a 401 stays at INFO",
            anon.get("level") == "INFO",
            str(anon.get("level")),
        )
        anon_extra = anon.get("extra", {})
        check(
            "the anonymous record still carries the fields",
            anon_extra.get("status") == 401
            and anon_extra.get("check") == "authenticated"
            and anon_extra.get("reason") == "not_authenticated",
            str(anon_extra),
        )

    check(
        "the rendered message still reads as a denial line",
        "[GUARD] DENIED" in record["message"] and "/reports/2024" in record["message"],
        record["message"],
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
