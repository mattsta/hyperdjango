"""The organizations layer reads and writes caller datetimes with their zone.

# hyper-test: unit

Run: uv run hyper-test orgs_datetime_zone_suffix

What was wrong
--------------
The organizations layer read caller-supplied datetimes with
``datetime.fromisoformat`` — the usage window's ``start``/``end`` query
parameters (``routes._moment``) and an API key's ``expires_at`` when minted
(``service._validated_expiry``) — and wrote them back with ``isoformat()``.
(The key's stored expiry is now a TIMESTAMPTZ column holding the instant, so
its verification reads no text at all.) The platform's datetime text names a
ZoneInfo zone after the offset (RFC 9557, ``…-05:00[America/New_York]``), which
``fromisoformat`` refuses: a window or an expiry written by the platform's own
writers was a 400 or an "unreadable expiry" (a key that 401s forever). And
the echo of the caller's window, the audit record of a minted key's expiry and
the refusal messages wrote the zone away.

What the platform does now
--------------------------
Every orgs read of a caller datetime goes through ``coercion.parse_datetime``
and every write of one through ``coercion.format_datetime``; the instants read
from timestamptz columns (UTC) keep ``isoformat()``, stated at each site, and
a minted expiry is bound to its column as the aware datetime.

What this proves
----------------
A suffixed window bound and a suffixed expiry to mint are read back as the
zoned datetime they name (the later of a repeated hour included); a mismatched
suffix is refused (400 / a named policy error); a refusal message names the
caller's datetime with its zone.

Peak RSS: 156 MB measured — the orgs package imports the REST and auth layers.
"""

from __future__ import annotations

import datetime as dt
import zoneinfo

from hyperdjango.exceptions import HTTPException
from hyperdjango.orgs.policy import OrgPolicyError
from hyperdjango.orgs.routes import _moment
from hyperdjango.orgs.service import _validated_expiry
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.roundtrip import difference
from hyperdjango.validation.core.coercion import format_datetime

NEW_YORK = zoneinfo.ZoneInfo("America/New_York")
SECOND_ONE_THIRTY = dt.datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=NEW_YORK)
SECOND_TEXT = "2024-11-03T01:30:00-05:00[America/New_York]"
MISMATCHED = "2024-11-03T01:30:00-06:00[America/New_York]"


def test_the_usage_window_reads_a_zone_suffix() -> None:
    got = _moment(SECOND_TEXT)
    diff = difference(SECOND_ONE_THIRTY, got)
    check(
        "a suffixed window bound reads back as its zone and fold",
        diff is None,
        diff or "",
    )
    naive = _moment("2024-01-01T00:00:00")
    check(
        "a window bound with no offset is still read as UTC",
        naive == dt.datetime(2024, 1, 1, tzinfo=dt.UTC) and naive.tzinfo is dt.UTC,
        repr(naive),
    )
    try:
        _moment(MISMATCHED)
    except HTTPException as exc:
        check("a mismatched suffix is a 400", exc.status_code == 400, repr(exc))
    else:
        check("a mismatched suffix is a 400", False, "accepted")


def test_a_minted_expiry_reads_and_names_its_zone() -> None:
    future = (dt.datetime.now(NEW_YORK) + dt.timedelta(days=2)).replace(microsecond=0)
    text = format_datetime(future)
    got = _validated_expiry(text)
    check(
        "a suffixed expiry to mint is read as its zoned datetime",
        got is not None and difference(future, got) is None,
        repr(got),
    )
    past = dt.datetime(2020, 7, 4, 12, 0, tzinfo=NEW_YORK)
    try:
        _validated_expiry(format_datetime(past))
    except OrgPolicyError as exc:
        check(
            "a past expiry is refused naming it with its zone",
            "expires_at 2020-07-04T12:00:00-04:00[America/New_York] is in the past"
            in str(exc),
            str(exc),
        )
    else:
        check("a past expiry is refused", False, "accepted")
    try:
        _validated_expiry(MISMATCHED)
    except OrgPolicyError as exc:
        check(
            "a mismatched suffix is refused as not a timestamp",
            "is not an ISO-8601 timestamp" in str(exc),
            str(exc),
        )
    else:
        check("a mismatched suffix is refused", False, "accepted")


def main() -> bool:
    test_the_usage_window_reads_a_zone_suffix()
    test_a_minted_expiry_reads_and_names_its_zone()
    return finish()


if __name__ == "__main__":
    run_main(main)
