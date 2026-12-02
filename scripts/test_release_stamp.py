#!/usr/bin/env python3
"""Release stamps: the canonical UTC-ms trunk-release version format.

Covers format/parse round-trip, display rendering, the forward-only mint
guard (clock-skew clamp), rejection of non-stamps, and the `hyper release`
CLI against a scratch pyproject (dry-run + --apply + guard through the CLI).

``GET /version`` rendered its ``released_at`` field through ``strptime`` on
every request — a regex match, a time tuple, and the ``_strptime`` module's
locale and cache lock, shared by every thread (12 % of the machine's control
at 24 threads). The stamp is now read by position, and the text is built once
per version and pinned (``released_at_text``). This proves the positional
parse gives exactly strptime's instant or its refusal over 40,000 stamps and
every field boundary, refuses digits of other scripts (which the old ``\\d``
let through and ``int()`` reads), and that the text is one pinned object per
version, "" for a version that is not a stamp.

Usage:
    uv run hyper-test release_stamp
"""

# hyper-test: unit

import random
import string
import subprocess
import tempfile
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hyperdjango.immortal import is_immortal
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.versioning import (
    RELEASE_STAMP_LENGTH,
    format_release_stamp,
    mint_release_stamp,
    parse_release_stamp,
    release_stamp_display,
    released_at_text,
)

_T = datetime(2026, 7, 25, 14, 39, 40, 411_000, tzinfo=UTC)


def check_format_parse() -> None:
    stamp = format_release_stamp(_T)
    check("format is the canonical digit run", stamp == "20260725143940411")
    check("fixed width", len(stamp) == RELEASE_STAMP_LENGTH)
    check("round-trips exactly", parse_release_stamp(stamp) == _T)
    check(
        "sub-millisecond precision is truncated, not rounded up",
        format_release_stamp(_T.replace(microsecond=411_999)) == stamp,
    )
    check(
        "non-UTC input converts (stamps are always UTC)",
        format_release_stamp(_T.astimezone()) == stamp,
    )
    check(
        "pre-10:00 hours keep their leading zero",
        format_release_stamp(_T.replace(hour=9)) == "20260725093940411",
    )
    check(
        "lexical order == chronological order",
        format_release_stamp(_T) < format_release_stamp(_T + timedelta(milliseconds=1)),
    )
    check(
        "display rendering",
        release_stamp_display("20260725143940411") == "2026-07-25 14:39:40.411Z",
    )

    for bad in ("", "0.18.0", "20260725143940", "2026072514394041a", "9" * 18):
        try:
            parse_release_stamp(bad)
        except ValueError:
            check(f"rejects {bad!r}", True)
        else:
            check(f"rejects {bad!r}", False)
    try:
        parse_release_stamp("20261325143940411")  # month 13
    except ValueError:
        check("rejects impossible instants", True)
    else:
        check("rejects impossible instants", False)


def _strptime_reference(stamp: str) -> datetime:
    """The parse this module used before it read the fields by position."""
    base = datetime.strptime(stamp[:14], "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    return base.replace(microsecond=int(stamp[14:]) * 1000)


def _outcome(parse: Callable[[str], datetime], stamp: str) -> str:
    try:
        return parse(stamp).isoformat()
    except ValueError:
        return "refused"


def check_parse_matches_strptime() -> None:
    """Every 17-digit string parses to what strptime parsed it to, or both
    refuse it: fixed-width fields leave strptime no other way to split them."""
    rng = random.Random(20260925)
    stamps = [
        "00000101000000000",  # year 0
        "00010101000000000",
        "99991231235959999",
        "20260229000000000",  # not a leap year
        "20280229000000000",
        "20260431000000000",  # April 31
        "20261301000000000",  # month 13
        "20260001000000000",  # month 0
        "20260100000000000",  # day 0
        "20260101240000000",  # hour 24
        "20260101006000000",  # minute 60
        "20260101000060000",  # second 60
        "20260101000061000",  # second 61
        "20260101000059999",
    ]
    for _ in range(20_000):
        stamps.append("".join(rng.choice(string.digits) for _ in range(17)))
    for _ in range(20_000):
        stamps.append(
            f"{rng.randint(1, 9999):04d}{rng.randint(0, 13):02d}"
            f"{rng.randint(0, 32):02d}{rng.randint(0, 24):02d}"
            f"{rng.randint(0, 60):02d}{rng.randint(0, 61):02d}"
            f"{rng.randint(0, 999):03d}"
        )
    differ = [
        s
        for s in stamps
        if _outcome(parse_release_stamp, s) != _outcome(_strptime_reference, s)
    ]
    check(
        f"{len(stamps)} stamps: the same instant or the same refusal as strptime",
        not differ,
        str(differ[:5]),
    )
    accepted = [s for s in stamps if _outcome(parse_release_stamp, s) != "refused"]
    check(
        "every accepted stamp formats back to itself",
        all(format_release_stamp(parse_release_stamp(s)) == s for s in accepted),
    )
    check(
        "and a UTC instant",
        all(parse_release_stamp(s).tzinfo is UTC for s in accepted[:100]),
    )
    # Fullwidth and Arabic-Indic digits: int() reads them, and the old `\d`
    # pattern let them through; they are not a stamp anything writes.
    for other in ("２０２６０７２５１４３９４０４１１", "٢٠٢٦٠٧٢٥١٤٣٩٤٠٤١١"):
        refused = _outcome(parse_release_stamp, other) == "refused"
        check(f"refuses non-ASCII digits {other!r}", refused)


def check_released_at_text() -> None:
    """/version's text: built once per version, pinned, "" for a non-stamp."""
    stamp = "".join(["2026072514", "3940411"])  # not the interned literal
    first = released_at_text(stamp)
    check("the display text", first == "2026-07-25 14:39:40.411Z", first)
    check("the same object on the next request", released_at_text(stamp) is first)
    check("pinned", is_immortal(first))
    check("a content hash has no released_at", released_at_text("a1b2c3d4e5f6") == "")
    for _ in range(2):
        try:
            release_stamp_display("a1b2c3d4e5f6")
        except ValueError:
            check("release_stamp_display still refuses a non-stamp", True)
        else:
            check("release_stamp_display still refuses a non-stamp", False)


def check_mint_guard() -> None:
    check(
        "mint with no floor uses the clock",
        mint_release_stamp(last="", now=_T) == "20260725143940411",
    )
    check(
        "legacy static version imposes no floor",
        mint_release_stamp(last="0.18.0", now=_T) == "20260725143940411",
    )
    check(
        "normal forward mint passes through",
        mint_release_stamp(last="20260725143940410", now=_T) == "20260725143940411",
    )
    check(
        "clock at the floor clamps to floor+1ms",
        mint_release_stamp(last="20260725143940411", now=_T) == "20260725143940412",
    )
    check(
        "clock BEHIND the floor clamps forward (never sorts backwards)",
        mint_release_stamp(last="20270101000000000", now=_T) == "20270101000000001",
    )


def check_cli() -> None:
    with tempfile.TemporaryDirectory() as td:
        pp = Path(td) / "pyproject.toml"
        pp.write_text('[project]\nname = "demo"\nversion = "0.18.0"\n')

        r = subprocess.run(
            ["uv", "run", "hyper", "release", "--pyproject", str(pp)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        check("dry run exits 0", r.returncode == 0, r.stderr[-200:])
        check("dry run prints a stamp", "release stamp: 2" in r.stdout, r.stdout)
        check(
            "dry run leaves pyproject untouched", 'version = "0.18.0"' in pp.read_text()
        )

        r = subprocess.run(
            ["uv", "run", "hyper", "release", "--apply", "--pyproject", str(pp)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        check("apply exits 0", r.returncode == 0, r.stderr[-200:])
        content = pp.read_text()
        applied = next(
            line for line in content.splitlines() if line.startswith("version")
        )
        stamp = applied.split('"')[1]
        check(
            "apply writes a valid canonical stamp",
            len(stamp) == RELEASE_STAMP_LENGTH and stamp.isdigit(),
            applied,
        )
        parse_release_stamp(stamp)  # raises on corruption
        check("rest of pyproject intact", 'name = "demo"' in content)

        r = subprocess.run(
            ["uv", "run", "hyper", "release", "--apply", "--pyproject", str(pp)],
            capture_output=True,
            text=True,
            timeout=60,
        )
        stamp2 = pp.read_text().split('version = "')[1].split('"')[0]
        check(
            "second release through the CLI moves strictly forward",
            r.returncode == 0 and stamp2 > stamp,
            f"{stamp} -> {stamp2}",
        )


def main() -> bool:
    check_format_parse()
    check_parse_matches_strptime()
    check_released_at_text()
    check_mint_guard()
    check_cli()
    return finish()


if __name__ == "__main__":
    run_main(main)
