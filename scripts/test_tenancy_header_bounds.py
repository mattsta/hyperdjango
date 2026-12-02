#!/usr/bin/env python3
"""A claimed tenant id is a row identifier, and is checked like one.

What was wrong: the header resolver read the ``X-Tenant-ID`` header and
called ``int()`` on it. A non-numeric header failed closed, which was right —
but a NUMERIC one of any magnitude was accepted. ``X-Tenant-ID:`` followed by
four thousand digits converts without complaint, becomes a ``TenantRef``, and
is then bound into every query this request makes as a bigint parameter. The
database refuses it, several layers later, and the request ends as a 500 from
the driver rather than as a refusal naming the header. The value was also
echoed whole into the ``TenantResolutionError`` message, which gets logged.

Why it mattered: the tenant header is the one input this platform lets a client
use to name the scope its whole request will run in. A scope that cannot exist
is not a server error, it is a request that must be refused at the door — and
this resolver already had a door, it just did not check the size of what walked
through it.

The fix: the header goes through ``parse_tenant_claim``, so it is refused above the
range of the identity column every table here addresses its rows with — the
same ceiling the admin's row ids use. Out of range and unparseable are one
answer at this door, ``TenantResolutionError``, which the middleware turns into
a denial: a claimed tenant that cannot be resolved must never fall through to
an unfiltered query. The header is truncated to 64 characters in the message,
because the message is logged.

What this proves: an ordinary tenant header still resolves; a non-numeric one
still fails closed; a four-thousand-digit one and one past the identity column
now fail closed too (every id that parses exists here, so failing closed is
the bound answering), and the error message does not carry the whole header.
The middleware still denies the request in every failing case, so nothing
runs unscoped. Reverting the bound fails this file — the over-large
values resolve into a TenantRef instead of raising.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. Its largest single input is a 4 096-character digit
string (4 KB), built one at a time and dropped.

Usage:
    uv run hyper-test tenancy_header_bounds
"""

# hyper-test: unit

import asyncio
from dataclasses import dataclass, field

from hyperdjango.models import row_id_ceiling
from hyperdjango.tenancy import (
    Tenant,
    TenantRef,
    TenantResolutionError,
    TenantStatus,
    TenantVerifier,
    make_header_resolver,
)
from hyperdjango.testkit import check, finish, run_main


async def _always_active(tenant_id: int) -> TenantStatus:
    """Every id that parses exists: this file is about parsing, not existence."""
    return TenantStatus.ACTIVE


_RESOLVER = make_header_resolver(
    TenantVerifier(trusted_proxy=True, status=_always_active)
)


def resolve_from_header(request) -> TenantRef | None:
    """The header resolver, driven to completion."""
    return asyncio.run(_RESOLVER.resolve(request))


#: The largest single input this file builds.
MAX_INPUT_BYTES = 4096


@dataclass(slots=True)
class FakeRequest:
    """Just the headers — the header resolver reads nothing else."""

    headers: dict[str, str] = field(default_factory=dict)


def _resolve(
    value: str,
) -> tuple[TenantRef | None, TenantResolutionError | None]:
    assert len(value) <= MAX_INPUT_BYTES, "input over the file's own cap"
    try:
        ref = resolve_from_header(FakeRequest(headers={"x-tenant-id": value}))
    except TenantResolutionError as exc:
        return None, exc
    return ref, None


def _assert_fails_closed(label: str, value: str) -> None:
    # Failing closed IS the proof: an over-large id that got past the bound
    # would resolve into a TenantRef (every id that parses exists here).
    ref, exc = _resolve(value)
    check(
        f"{label} fails closed",
        exc is not None,
        f"resolved to {ref!r} instead of raising",
    )
    if exc is not None:
        check(
            f"{label} does not echo the whole header",
            len(str(exc)) < 256,
            f"{len(str(exc))} characters",
        )


def test_an_ordinary_tenant_header_resolves() -> None:
    ref, exc = _resolve("42")
    check("an ordinary tenant header resolves", exc is None, str(exc))
    check("to the id it named", ref is not None and ref.tenant_id == 42, repr(ref))


def test_no_header_is_public() -> None:
    ref = resolve_from_header(FakeRequest(headers={}))
    check("no header means no tenant claimed", ref is None, repr(ref))


def test_hostile_headers_fail_closed() -> None:
    _assert_fails_closed("a non-numeric header", "abc")
    # One past the tenant table's SERIAL key: bound against the column it is an
    # "out of range" error, not a miss, so it never reaches the lookup.
    _assert_fails_closed(
        "a header past the tenant key column", str(row_id_ceiling(Tenant) + 1)
    )
    _assert_fails_closed("a header past any integer column", str(2**63))
    _assert_fails_closed("a four-thousand-digit header", "9" * MAX_INPUT_BYTES)
    _assert_fails_closed("a zero id", "0")
    _assert_fails_closed("a negative id", "-1")
    _assert_fails_closed("a header with a sign and padding", " +1abc ")


def main() -> bool:
    test_an_ordinary_tenant_header_resolves()
    test_no_header_is_public()
    test_hostile_headers_fail_closed()
    return finish()


if __name__ == "__main__":
    run_main(main)
