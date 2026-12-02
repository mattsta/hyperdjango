"""
Do the native sitemap and feed date formatters render exactly what strftime did?

`sitemaps._format_lastmod` and `syndication._format_rfc3339` each called
`datetime.strftime` once per URL and once per entry. A sitemap page is allowed
fifty thousand URLs, and strftime measures 1665 ns/op and gets SLOWER with
threads (0.41x at twenty-four) because it reaches libc's calendar conversion,
which holds a process-global mutex. So the calls are worth removing — but only
if what replaces them is byte-for-byte what they produced, because a feed
reader or a search-engine crawler parses these strings strictly and a
one-character difference is a silently broken document.

The sitemap form is the exception to "byte-for-byte what strftime produced",
and deliberately so: a `<lastmod>` is defined against the W3C datetime
profile, whose zone designator is `+hh:mm` with a colon, while `%z` writes the
colonless `+0000`. So the shipped renderer was emitting a designator outside
the grammar the document is parsed with, and the reference here is the profile
— `isoformat(timespec="seconds")` — not the Python that was replaced.

The awkward part, and the reason this file exists rather than a couple of
assertions next to the change, is the zone designator's widening. Its grammar
widens with the offset: `±hh:mm` for a whole minute, `±hh:mm:ss` once the
offset carries seconds, and `±hh:mm:ss.ffffff` once it carries microseconds —
and a `timezone` accepts all three, even though the profile itself stops at
the first. So the corpus is built out of the shapes that discriminate: whole-hour
offsets across the legal range, the half-hour and quarter-hour zones real
places use, offsets of a few seconds and of a single microsecond in both
directions, naive datetimes, a `tzinfo` that declines to state an offset at
all, both sides of a DST transition (including the repeated hour, where `fold`
decides the answer), year boundaries, leap days, the epoch, and the first and
last representable instants — then several thousand seeded random
(instant, zone) pairs over the whole calendar.

# hyper-test: unit
"""

import random
import sys
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta, timezone, tzinfo
from zoneinfo import ZoneInfo

from hyperdjango._hyperdjango_native import (
    _time_format_rfc822,
    _time_format_rfc3339,
    _time_format_w3c,
)

from hyperdjango.sitemaps import _format_lastmod
from hyperdjango.syndication import _format_rfc822, _format_rfc3339

RANDOM_SAMPLES = 4_000

# The two zones whose offsets are not a whole number of hours and that actual
# users live in, plus one that is not a whole number of minutes either.
KATHMANDU = timezone(timedelta(hours=5, minutes=45))
MUMBAI = timezone(timedelta(hours=5, minutes=30))
CHATHAM = timezone(timedelta(hours=12, minutes=45))
NEW_YORK = ZoneInfo("America/New_York")
KOLKATA = ZoneInfo("Asia/Kolkata")
DUBLIN = ZoneInfo("Europe/Dublin")


class NoOffset(tzinfo):
    """A tzinfo that declines to state an offset.

    Pathological but legal, and the two modules disagree about it in a way the
    native path has to preserve: `%z` renders nothing for it, while the
    UTC-converting feed forms cannot use it at all.
    """

    def utcoffset(self, dt: datetime | None) -> timedelta | None:
        return None

    def dst(self, dt: datetime | None) -> timedelta | None:
        return None

    def tzname(self, dt: datetime | None) -> str | None:
        return None


@dataclass(slots=True)
class Results:
    """Pass/fail tally for one run of this file."""

    passed: int = 0
    failed: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, condition: bool, detail: str = "") -> None:
        if condition:
            self.passed += 1
            print(f"  PASS: {name}")
            return
        self.failed += 1
        message = f"{name}{': ' + detail if detail else ''}"
        self.failures.append(message)
        print(f"  FAIL: {message}")


# ── The corpus ───────────────────────────────────────────────────────────────


def offset_zones() -> list[tzinfo]:
    """Every offset shape `%z` renders differently, plus the boring ones."""
    zones: list[tzinfo] = [UTC]
    # Whole hours across the legal range. timezone() refuses |offset| >= 24h,
    # so 23 is the last one on each side.
    for hours in range(-23, 24):
        zones.append(timezone(timedelta(hours=hours)))
    # Fractional-hour zones that exist, on both sides of zero.
    zones.extend(
        [
            MUMBAI,
            KATHMANDU,
            CHATHAM,
            timezone(timedelta(hours=-3, minutes=-30)),
            timezone(timedelta(hours=-9, minutes=-30)),
        ]
    )
    # Sub-minute offsets: `%z` widens to six digits for these, and to a
    # fraction for the microsecond ones. Both signs, because the sign is taken
    # before the magnitude is formatted and getting that backwards produces a
    # plausible-looking string that is wrong by twice the offset.
    zones.extend(
        [
            timezone(timedelta(seconds=1)),
            timezone(timedelta(seconds=-1)),
            timezone(timedelta(seconds=30)),
            timezone(timedelta(seconds=-30)),
            timezone(timedelta(minutes=7, seconds=13)),
            timezone(timedelta(minutes=-7, seconds=-13)),
            timezone(timedelta(microseconds=1)),
            timezone(timedelta(microseconds=-1)),
            timezone(timedelta(microseconds=999_999)),
            timezone(timedelta(hours=3, minutes=25, seconds=7, microseconds=654_321)),
            timezone(
                timedelta(hours=-3, minutes=-25, seconds=-7, microseconds=-654_321)
            ),
        ]
    )
    # Real zones, whose offset depends on the instant.
    zones.extend([NEW_YORK, KOLKATA, DUBLIN])
    return zones


def edge_instants() -> list[datetime]:
    """Naive instants chosen because a calendar or a formatter breaks on them."""
    instants = [
        datetime(1970, 1, 1, 0, 0, 0),  # the epoch
        datetime(1969, 12, 31, 23, 59, 59, 999_999),  # one microsecond before it
        datetime(1, 1, 1, 0, 0, 0),  # datetime.min
        datetime(9999, 12, 31, 23, 59, 59, 999_999),  # datetime.max
        datetime(999, 12, 31, 23, 59, 59),  # the last three-digit year
        datetime(1000, 1, 1),  # the first four-digit one
        datetime(2026, 3, 23, 14, 30, 45, 123_456),
    ]
    # Leap days and the century rule around them, plus each year boundary.
    for year in (1600, 1700, 1800, 1900, 2000, 2024, 2100, 2104, 2400):
        for month, day in ((2, 28), (3, 1), (12, 31), (1, 1)):
            instants.append(datetime(year, month, day, 23, 59, 59, 999_999))
        if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0):
            instants.append(datetime(year, 2, 29, 12, 0, 0))
    # Midnight and the second either side of it, where an off-by-one in the
    # day/time split shows up as a whole day.
    for base in (datetime(2026, 6, 15), datetime(1955, 11, 5)):
        instants.extend(
            [
                base,
                base - timedelta(microseconds=1),
                base + timedelta(microseconds=1),
                base + timedelta(hours=12),
            ]
        )
    return instants


def dst_instants() -> list[datetime]:
    """Aware instants either side of a DST transition, including the fold.

    The repeated hour is the interesting one: the same wall clock maps to two
    different offsets and only `fold` tells them apart, so a formatter that
    reads the offset off the zone rather than off the datetime gets one of the
    two wrong.
    """
    out: list[datetime] = []
    for zone, spring, autumn in (
        (NEW_YORK, datetime(2026, 3, 8, 2), datetime(2026, 11, 1, 1)),
        (DUBLIN, datetime(2026, 3, 29, 1), datetime(2026, 10, 25, 1)),
    ):
        for wall in (spring, autumn):
            for delta in (timedelta(0), timedelta(minutes=-1), timedelta(minutes=1)):
                out.append((wall + delta).replace(tzinfo=zone))
                out.append((wall + delta).replace(tzinfo=zone, fold=1))
    return out


def corpus() -> list[datetime]:
    """Every datetime both the deterministic matrix and the random sweep cover."""
    zones = offset_zones()
    instants = edge_instants()
    out: list[datetime] = []
    # The full cross product of edge instants and offset shapes.
    for instant in instants:
        out.append(instant)  # naive
        for zone in zones:
            out.append(instant.replace(tzinfo=zone))
    out.extend(dst_instants())
    # Seeded random pairs, so a failure names an instant that reproduces
    # instead of one that vanishes on re-run.
    rng = random.Random(20260913)
    span = (datetime(9999, 12, 31) - datetime(1, 1, 1)) // timedelta(microseconds=1)
    for _ in range(RANDOM_SAMPLES):
        moment = datetime(1, 1, 1) + timedelta(microseconds=rng.randrange(span))
        choice = rng.randrange(len(zones) + 1)
        out.append(
            moment if choice == len(zones) else moment.replace(tzinfo=zones[choice])
        )
    return out


def date_corpus() -> list[date]:
    """Plain dates — the other branch `_format_lastmod` takes."""
    dates = [
        date(1, 1, 1),
        date(999, 12, 31),
        date(1000, 1, 1),
        date(1970, 1, 1),
        date(2024, 2, 29),
        date(2026, 3, 23),
        date(9999, 12, 31),
    ]
    rng = random.Random(20260914)
    span = (date(9999, 12, 31) - date(1, 1, 1)).days
    dates.extend(
        date(1, 1, 1) + timedelta(days=rng.randrange(span)) for _ in range(500)
    )
    return dates


# ── What the replaced Python did, kept here as the reference ─────────────────


def reference_w3c(value: datetime | date) -> str:
    """A `<lastmod>` value as the W3C datetime profile spells it.

    The profile's zone designator is `+hh:mm` / `-hh:mm`, colon included, which
    is what `isoformat` writes and is NOT what `strftime`'s `%z` writes — `%z`
    gives the colonless `+0000`. So this reference is deliberately not the
    Python that the native call replaced: that Python emitted a designator
    outside the grammar a sitemap is parsed with, and matching it byte for byte
    was matching a defect. `timespec="seconds"` because the profile's seconds
    form carries no fraction and a `<lastmod>` has no use for one.

    For an offset the profile cannot express at all — one carrying seconds or
    microseconds, reachable only from a hand-built `timezone(timedelta(...))` —
    `isoformat` widens to `±hh:mm:ss[.ffffff]`. That is still the closest
    lossless rendering, and the native formatter widens identically.
    """
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=UTC)
        return value.isoformat(timespec="seconds")
    return value.isoformat()


def reference_rfc3339(value: datetime) -> str:
    """`_format_rfc3339` as it was written before the native call."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


_RFC822_DAYS = ("Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun")
_RFC822_MONTHS = (
    "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)  # fmt: skip


def reference_rfc822(value: datetime) -> str:
    """`_format_rfc822` as it was written before the native call.

    With one deliberate correction: the shipped f-string interpolated the year
    unpadded, so a year before 1000 produced `Mon, 01 Jan 1 00:00:00 +0000`,
    which is not a date any RFC 822 parser accepts — the year field is four
    digits. The native renderer pads. `test_rfc822_pads_a_short_year` asserts
    that divergence on its own rather than letting it hide inside a sweep.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    utc = value.astimezone(UTC)
    return (
        f"{_RFC822_DAYS[utc.weekday()]}, "
        f"{utc.day:02d} {_RFC822_MONTHS[utc.month - 1]} {utc.year:04d} "
        f"{utc.hour:02d}:{utc.minute:02d}:{utc.second:02d} +0000"
    )


def representable_in_utc(value: datetime) -> bool:
    """Can Python state this instant as UTC at all?

    `astimezone` raises when the shift would push the value past
    `datetime.min`/`max`, so the two feed references cannot answer for an
    instant within one offset of either end of the calendar. The native path
    refuses those too, which `test_calendar_extremes_are_refused` asserts.
    """
    try:
        (value if value.tzinfo else value.replace(tzinfo=UTC)).astimezone(UTC)
    except OverflowError, ValueError:
        return False
    return True


# ── Tests ────────────────────────────────────────────────────────────────────


def _report(results: Results, name: str, mismatches: list[str], total: int) -> None:
    results.check(
        f"{name} ({total} inputs)",
        not mismatches,
        f"{len(mismatches)} mismatches, first: {mismatches[0]}" if mismatches else "",
    )


def test_w3c_matches_the_profile(results: Results) -> None:
    """Every datetime renders in the profile's grammar, byte for byte."""
    values = corpus()
    mismatches = [
        f"{value!r}: native={_time_format_w3c(value)!r} profile={reference_w3c(value)!r}"
        for value in values
        if _time_format_w3c(value) != reference_w3c(value)
    ]
    _report(results, "W3C datetime matches the profile", mismatches, len(values))


def test_w3c_matches_the_profile_for_dates(results: Results) -> None:
    """A plain `date` renders as `YYYY-MM-DD`, four-digit year included."""
    values = date_corpus()
    mismatches = [
        f"{value!r}: native={_time_format_w3c(value)!r} profile={reference_w3c(value)!r}"
        for value in values
        if _time_format_w3c(value) != reference_w3c(value)
    ]
    _report(results, "W3C date matches the profile", mismatches, len(values))


def test_rfc3339_matches_strftime(results: Results) -> None:
    """Atom's date form matches `astimezone(UTC)` + strftime, byte for byte."""
    values = [value for value in corpus() if representable_in_utc(value)]
    mismatches = [
        f"{value!r}: native={_time_format_rfc3339(value)!r} "
        f"strftime={reference_rfc3339(value)!r}"
        for value in values
        if _time_format_rfc3339(value) != reference_rfc3339(value)
    ]
    _report(results, "RFC 3339 matches strftime", mismatches, len(values))


def test_rfc822_matches_the_python_renderer(results: Results) -> None:
    """RSS's date form matches the hand-written renderer it replaced."""
    values = [value for value in corpus() if representable_in_utc(value)]
    mismatches = [
        f"{value!r}: native={_time_format_rfc822(value)!r} "
        f"python={reference_rfc822(value)!r}"
        for value in values
        if _time_format_rfc822(value) != reference_rfc822(value)
    ]
    _report(results, "RFC 822 matches the Python renderer", mismatches, len(values))


def test_module_helpers_match_the_reference(results: Results) -> None:
    """The two modules' own helpers still produce what they used to produce.

    The tests above drive the native entry points directly; this one drives the
    callers, so a wrapper that mangles the argument or the result on the way
    through is caught as well as the formatter itself.
    """
    values = corpus()[:2000]
    lastmod = [v for v in values if _format_lastmod(v) != reference_w3c(v)]
    results.check(
        "sitemaps._format_lastmod matches the reference",
        not lastmod,
        f"{len(lastmod)} mismatches, first {lastmod[0]!r}" if lastmod else "",
    )
    feedable = [v for v in values if representable_in_utc(v)]
    atom = [v for v in feedable if _format_rfc3339(v) != reference_rfc3339(v)]
    results.check(
        "syndication._format_rfc3339 matches the reference",
        not atom,
        f"{len(atom)} mismatches, first {atom[0]!r}" if atom else "",
    )
    rss = [v for v in feedable if _format_rfc822(v) != reference_rfc822(v)]
    results.check(
        "syndication._format_rfc822 matches the reference",
        not rss,
        f"{len(rss)} mismatches, first {rss[0]!r}" if rss else "",
    )
    dates = date_corpus()
    bad_dates = [d for d in dates if _format_lastmod(d) != reference_w3c(d)]
    results.check(
        "sitemaps._format_lastmod matches the reference for dates",
        not bad_dates,
        f"{len(bad_dates)} mismatches, first {bad_dates[0]!r}" if bad_dates else "",
    )


def test_offset_grammar_widens_exactly_when_it_must(results: Results) -> None:
    """The three widths, named rather than merely swept over.

    The first four are the whole of the profile's grammar and cover every zone
    anyone actually keeps time in. The last four are offsets the profile cannot
    express; they widen the way `isoformat` widens, because the alternative is
    truncating to whole minutes and moving the instant.
    """
    moment = datetime(2026, 3, 23, 14, 30, 45)
    cases = [
        (UTC, "2026-03-23T14:30:45+00:00"),
        (MUMBAI, "2026-03-23T14:30:45+05:30"),
        (KATHMANDU, "2026-03-23T14:30:45+05:45"),
        (timezone(timedelta(hours=-8)), "2026-03-23T14:30:45-08:00"),
        (timezone(timedelta(seconds=30)), "2026-03-23T14:30:45+00:00:30"),
        (timezone(timedelta(seconds=-30)), "2026-03-23T14:30:45-00:00:30"),
        (timezone(timedelta(microseconds=1)), "2026-03-23T14:30:45+00:00:00.000001"),
        (timezone(timedelta(microseconds=-1)), "2026-03-23T14:30:45-00:00:00.000001"),
    ]
    for zone, expected in cases:
        rendered = _time_format_w3c(moment.replace(tzinfo=zone))
        results.check(
            f"offset renders as {expected[19:]!r}",
            rendered == expected,
            f"got {rendered!r}",
        )


def test_a_tzinfo_with_no_offset(results: Results) -> None:
    """A tzinfo answering None renders no offset, exactly as `isoformat` does.

    The profile allows a datetime that states no zone, so an unstated offset
    has a legal rendering and does not need to abort the document. The feed
    forms take the other reading — they need an instant, so a zone that states
    none is read as UTC.
    """
    value = datetime(2026, 3, 23, 14, 30, 45, tzinfo=NoOffset())
    results.check(
        "no-offset tzinfo renders no suffix",
        _time_format_w3c(value) == "2026-03-23T14:30:45",
        f"got {_time_format_w3c(value)!r}",
    )
    results.check(
        "no-offset tzinfo matches the profile",
        _time_format_w3c(value) == value.isoformat(timespec="seconds"),
        f"got {_time_format_w3c(value)!r}",
    )
    results.check(
        "no-offset tzinfo is read as UTC by the feed forms",
        _time_format_rfc3339(value) == "2026-03-23T14:30:45Z"
        and _time_format_rfc822(value) == "Mon, 23 Mar 2026 14:30:45 +0000",
        f"got {_time_format_rfc3339(value)!r} / {_time_format_rfc822(value)!r}",
    )


def test_rfc822_pads_a_short_year(results: Results) -> None:
    """A year before 1000 gets four digits, which the f-string did not give it.

    `Mon, 01 Jan 1 00:00:00 +0000` is not a date an RFC 822 parser accepts; the
    year field is four digits. This is the one place the native renderer
    deliberately disagrees with the Python it replaces, and it disagrees by
    being right.
    """
    for value, expected in (
        (datetime(1, 1, 1, tzinfo=UTC), "Mon, 01 Jan 0001 00:00:00 +0000"),
        (datetime(999, 12, 31, tzinfo=UTC), "Tue, 31 Dec 0999 00:00:00 +0000"),
        (datetime(1000, 1, 1, tzinfo=UTC), "Wed, 01 Jan 1000 00:00:00 +0000"),
    ):
        rendered = _time_format_rfc822(value)
        results.check(
            f"RFC 822 year {value.year} is four digits",
            rendered == expected,
            f"got {rendered!r}",
        )


def test_calendar_extremes_are_refused(results: Results) -> None:
    """An instant that shifts off the calendar is refused, not silently wrong.

    Both feed formats state the year in a fixed four-digit field, so an offset
    that pushes `datetime.max` into year 10000 has no honest rendering — it
    would come out as `0000`. Python's own `astimezone` raises here, so this is
    the same answer with a message that names the problem.
    """
    latest = datetime(9999, 12, 31, 23, 59, 59, tzinfo=timezone(timedelta(hours=-12)))
    earliest = datetime(1, 1, 1, 0, 0, 0, tzinfo=timezone(timedelta(hours=12)))
    for label, value in (("past the end", latest), ("before the start", earliest)):
        for fn in (_time_format_rfc3339, _time_format_rfc822):
            try:
                fn(value)
            except ValueError as exc:
                results.check(
                    f"{fn.__name__} refuses an instant {label} of the calendar",
                    "1-9999" in str(exc),
                    str(exc),
                )
            else:
                results.check(
                    f"{fn.__name__} refuses an instant {label} of the calendar",
                    False,
                )
    # The sitemap form does not convert, so its year is whatever the object
    # holds and both ends render.
    results.check(
        "the sitemap form still renders both ends of the calendar",
        _time_format_w3c(latest) == "9999-12-31T23:59:59-12:00"
        and _time_format_w3c(earliest) == "0001-01-01T00:00:00+12:00",
        f"got {_time_format_w3c(latest)!r} / {_time_format_w3c(earliest)!r}",
    )


def test_wrong_type_is_a_named_error(results: Results) -> None:
    """A non-date argument raises TypeError rather than reading random bytes."""
    for bad in ("2026-03-23", 1774281045, None, [datetime(2026, 3, 23)]):
        try:
            _time_format_w3c(bad)
        except TypeError:
            results.check(f"_time_format_w3c rejects {type(bad).__name__}", True)
        else:
            results.check(f"_time_format_w3c rejects {type(bad).__name__}", False)
    for fn in (_time_format_rfc3339, _time_format_rfc822):
        try:
            fn(date(2026, 3, 23))
        except TypeError:
            results.check(f"{fn.__name__} rejects a plain date", True)
        else:
            results.check(f"{fn.__name__} rejects a plain date", False)


def test_a_raising_tzinfo_propagates(results: Results) -> None:
    """An exception from a caller's tzinfo comes back out, not swallowed."""

    class Angry(tzinfo):
        def utcoffset(self, dt: datetime | None) -> timedelta | None:
            raise RuntimeError("no offset for you")

    value = datetime(2026, 3, 23, tzinfo=Angry())
    for fn in (_time_format_w3c, _time_format_rfc3339, _time_format_rfc822):
        try:
            fn(value)
        except RuntimeError as exc:
            results.check(
                f"{fn.__name__} propagates a raising tzinfo",
                str(exc) == "no offset for you",
                str(exc),
            )
        else:
            results.check(f"{fn.__name__} propagates a raising tzinfo", False)


def test_subclasses_are_accepted(results: Results) -> None:
    """A datetime subclass takes the datetime branch, not the date branch."""

    class MyDateTime(datetime):
        pass

    class MyDate(date):
        pass

    value = MyDateTime(2026, 3, 23, 14, 30, 45, tzinfo=UTC)
    results.check(
        "a datetime subclass renders as a datetime",
        _time_format_w3c(value) == "2026-03-23T14:30:45+00:00",
        f"got {_time_format_w3c(value)!r}",
    )
    plain = MyDate(2026, 3, 23)
    results.check(
        "a date subclass renders as a date",
        _time_format_w3c(plain) == "2026-03-23",
        f"got {_time_format_w3c(plain)!r}",
    )


def main() -> int:
    print("\n── Native sitemap / feed date formatting parity ──\n")
    results = Results()
    for test in (
        test_w3c_matches_the_profile,
        test_w3c_matches_the_profile_for_dates,
        test_rfc3339_matches_strftime,
        test_rfc822_matches_the_python_renderer,
        test_module_helpers_match_the_reference,
        test_offset_grammar_widens_exactly_when_it_must,
        test_a_tzinfo_with_no_offset,
        test_rfc822_pads_a_short_year,
        test_calendar_extremes_are_refused,
        test_wrong_type_is_a_named_error,
        test_a_raising_tzinfo_propagates,
        test_subclasses_are_accepted,
    ):
        test(results)

    total = results.passed + results.failed
    print(f"\n{'=' * 60}")
    print(f"Native date formatting parity: {results.passed}/{total} passed")
    if results.failed:
        for failure in results.failures:
            print(f"  - {failure}")
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
