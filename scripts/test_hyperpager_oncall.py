#!/usr/bin/env python3
# hyper-test: unit
"""On-call resolution is a pure function, and its two readings agree (row A3).

What this proves about ``services.hyperpager.oncall``:

* I2 — ``resolve(t)`` is exactly the interval of ``materialize`` containing
  ``t`` (who, and what put them there), or None exactly where materialize
  leaves a gap: Hypothesis over 1–3 layers in seven zones (DST, half-hour DST,
  midnight transitions, no DST at +05:30, +12:45/+13:45, Ramadan
  suspensions), 1–3 handoffs a day, turns of 1–10 boundaries, 0–2
  restriction spans, versions with an end, and 0–2 overrides;
* I3 — the same definition gives the same answer whatever order its layers
  and overrides are given in;
* an unrestricted rotation tiles time from its first boundary: no gap, no
  overlap, every turn's member in order;
* the boundaries R1 decided, as instants: New York's 02:30 handoff makes two
  23 h 30 min shifts around the 2027 spring forward and its 01:30 handoff one
  25 h shift at the fall back; Lord Howe's skipped 02:15 is its half-hour
  jump; and two layers restricted to complementary daily windows meet with
  no gap across the spring forward — the hole R1 found when handoffs and
  windows used different gap rules;
* I1 — the coverage checker is exact: an instant is in a reported gap
  exactly when nobody resolves there, and in a reported thin span exactly
  when one source alone has somebody — on an 11-minute grid and one
  microsecond either side of every edge it reports (two-day horizons);
  complementary restrictions are one thin span, stacked layers none;
* precedence: an override wins over every layer, a higher position over a
  lower one, and a layer version answers only inside its validity;
* a horizon past MATERIALIZE_MAX, and one that ends before it starts, are
  refused;
* the calendar's ends are instants like any other: the last microsecond of
  year 9999 resolves (a handoff past the calendar never comes, so the turn
  runs on), its last month materializes and is covered to the end, restricted
  layers included; in zones east and west of UTC, at both ends, resolve and
  materialize answer or refuse by name (ValueError) — never an overflow.

Measured peak RSS: about 150 MB (pure; the service's models are imported, no
database).
"""

from datetime import UTC, date, datetime, timedelta

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango.civil import ONE_MICROSECOND, zone_clock
from hyperdjango.testkit import check, finish, run_main, run_property
from services.hyperpager.oncall import (
    MATERIALIZE_MAX,
    Cover,
    CoverKind,
    OnCall,
    Rotation,
    ScheduleDefinition,
    Span,
    coverage,
    materialize,
    resolve,
)

ZONES = (
    "America/New_York",
    "Europe/London",
    "Australia/Lord_Howe",
    "America/Santiago",
    "Asia/Kolkata",
    "Pacific/Chatham",
    "Africa/Casablanca",
)
_EXAMPLES = 150
_MAX_HORIZON_DAYS = 20
_EPOCH = datetime(2026, 1, 1, tzinfo=UTC)
NY = "America/New_York"


def _instant(minutes: int) -> datetime:
    return _EPOCH + timedelta(minutes=minutes)


@st.composite
def restriction_sets(draw) -> tuple[tuple[int, int], ...]:
    """0–2 non-overlapping, non-wrapping spans of the local week."""
    count = draw(st.sampled_from((0, 0, 2, 4)))
    points = sorted(
        draw(
            st.lists(st.integers(0, 10079), min_size=count, max_size=count, unique=True)
        )
    )
    return tuple((points[i], points[i + 1]) for i in range(0, count, 2))


@st.composite
def rotations(draw, position: int, lo: datetime, hi: datetime) -> Rotation:
    """A layer in force over most of ``[lo, hi)``: valid from at or before
    ``lo`` (by up to 30 days), ending — when it ends — inside or after the
    horizon, and started within 30 days before it, so covered instants
    dominate and a version ending mid-horizon is still drawn."""
    handoffs = tuple(
        sorted(draw(st.sets(st.integers(0, 1439), min_size=1, max_size=3)))
    )
    valid_from = lo - timedelta(minutes=draw(st.integers(0, 30 * 1440)))
    span = int((hi - valid_from).total_seconds() // 60)
    ends = draw(st.booleans())
    return Rotation(
        position=position,
        zone=draw(st.sampled_from(ZONES)),
        start_date=lo.date() - timedelta(days=draw(st.integers(0, 30))),
        handoffs=handoffs,
        members=tuple(draw(st.lists(st.integers(1, 5), min_size=1, max_size=4))),
        valid_from=valid_from,
        valid_until=valid_from + timedelta(minutes=draw(st.integers(1, span + 1440)))
        if ends
        else None,
        start_index=draw(st.integers(0, len(handoffs) - 1)),
        boundaries_per_turn=draw(st.integers(1, 10)),
        restrictions=draw(restriction_sets()),
    )


@st.composite
def definitions(
    draw, max_days: int = _MAX_HORIZON_DAYS
) -> tuple[ScheduleDefinition, datetime, datetime]:
    """A definition and a horizon (at most ``max_days``) it is laid out over."""
    lo = _instant(draw(st.integers(0, 2 * 365 * 1440)))
    hi = lo + timedelta(minutes=draw(st.integers(60, max_days * 1440)))
    positions = draw(st.lists(st.integers(0, 15), min_size=1, max_size=3, unique=True))
    layers = tuple(draw(rotations(position, lo, hi)) for position in positions)
    cuts = sorted(
        draw(
            st.lists(
                st.integers(0, int((hi - lo).total_seconds() // 60)),
                max_size=4,
                unique=True,
            )
        )
    )
    overrides = tuple(
        Cover(
            draw(st.integers(1, 5)),
            lo + timedelta(minutes=cuts[i]),
            lo + timedelta(minutes=cuts[i + 1]),
            CoverKind.OVERRIDE,
            -1,
        )
        for i in range(0, len(cuts) - 1, 2)
    )
    return ScheduleDefinition(rotations=layers, overrides=overrides), lo, hi


_PINNED_LO = datetime(2027, 3, 13, tzinfo=UTC)
_PINNED_HI = datetime(2027, 3, 16, tzinfo=UTC)
_PINNED = (
    ScheduleDefinition(
        rotations=(
            Rotation(
                position=0,
                zone="America/New_York",
                start_date=date(2027, 3, 1),
                handoffs=(150,),
                members=(1, 2),
                valid_from=_EPOCH,
                restrictions=((0, 10080 - 1440),),
            ),
            Rotation(
                position=2,
                zone="Australia/Lord_Howe",
                start_date=date(2027, 3, 1),
                handoffs=(135, 1200),
                members=(3,),
                valid_from=_EPOCH,
                valid_until=datetime(2027, 3, 14, 12, tzinfo=UTC),
            ),
        ),
        overrides=(
            Cover(
                5,
                datetime(2027, 3, 15, 1, tzinfo=UTC),
                datetime(2027, 3, 15, 3, tzinfo=UTC),
                CoverKind.OVERRIDE,
                -1,
            ),
        ),
    ),
    _PINNED_LO,
    _PINNED_HI,
)
"""Three layers of behaviour in one definition: a restricted New York
rotation (closed on Sundays), a Lord Howe layer above it whose version ends
mid-horizon, and an override — over New York's 2027 spring forward."""


def _containing(covers: list[Cover], t: datetime) -> Cover | None:
    for cover in covers:
        if cover.start <= t < cover.end:
            return cover
    return None


@given(case=definitions(), share=st.floats(min_value=0.0, max_value=0.999999))
@example(case=_PINNED, share=0.15)  # pinned: 03-13 10:48Z, the Lord Howe layer (2)
@example(case=_PINNED, share=0.69)  # pinned: 03-15 01:41Z, the override
@example(case=_PINNED, share=0.84)  # pinned: 03-15 12:29Z, Monday in New York — layer 0
@example(
    case=_PINNED, share=0.55
)  # pinned: 03-14 15:36Z, Sunday, Lord Howe ended — a gap
@settings(max_examples=_EXAMPLES, deadline=None)
def prop_resolve_is_the_materialized_interval(
    case: tuple[ScheduleDefinition, datetime, datetime], share: float
) -> None:
    """I2: resolve(t) is materialize's interval containing t, or a gap there."""
    definition, lo, hi = case
    t = lo + (hi - lo) * share
    t = t.replace(microsecond=0)
    covers = materialize(definition, lo, hi)
    for left, right in zip(covers, covers[1:], strict=False):
        assert left.end <= right.start, (left, right)
    cover = _containing(covers, t)
    expected = (
        None if cover is None else OnCall(cover.user_id, cover.kind, cover.position)
    )
    assert resolve(definition, t) == expected, (t, expected, resolve(definition, t))


@given(case=definitions())
@settings(max_examples=_EXAMPLES // 3, deadline=None)
def prop_order_does_not_matter(
    case: tuple[ScheduleDefinition, datetime, datetime],
) -> None:
    """I3: the answer is a function of the definition, not of input order."""
    definition, lo, hi = case
    reordered = ScheduleDefinition(
        rotations=tuple(reversed(definition.rotations)),
        overrides=tuple(reversed(definition.overrides)),
    )
    assert materialize(definition, lo, hi) == materialize(reordered, lo, hi)


@given(
    zone=st.sampled_from(ZONES),
    handoffs=st.sets(st.integers(0, 1439), min_size=1, max_size=3),
    members=st.lists(st.integers(1, 5), min_size=1, max_size=4),
    per_turn=st.integers(1, 10),
    start=st.dates(min_value=date(2026, 1, 1), max_value=date(2027, 12, 1)),
    days=st.integers(1, _MAX_HORIZON_DAYS),
)
@example(NY, {150}, [1, 2], 1, date(2027, 3, 10), 10)
@example(NY, {90}, [1, 2], 1, date(2027, 11, 3), 10)
@example("Australia/Lord_Howe", {135}, [1, 2, 3], 1, date(2026, 10, 1), 8)
@settings(max_examples=_EXAMPLES, deadline=None)
def prop_a_rotation_tiles_time(
    zone: str,
    handoffs: set[int],
    members: list[int],
    per_turn: int,
    start: date,
    days: int,
) -> None:
    """From its first boundary an unrestricted rotation leaves no gap and no
    overlap, and turn j belongs to member j mod m."""
    rotation = Rotation(
        position=0,
        zone=zone,
        start_date=start,
        handoffs=tuple(sorted(handoffs)),
        members=tuple(members),
        valid_from=_EPOCH - timedelta(days=60),
        boundaries_per_turn=per_turn,
    )
    lo = rotation.boundary(0)
    hi = lo + timedelta(days=days)
    covers = rotation.covers(lo, hi)
    assert covers[0].start == lo and covers[-1].end == hi, (covers[0], covers[-1])
    for left, right in zip(covers, covers[1:], strict=False):
        assert left.end == right.start, (left, right)
    turn = 0
    for cover in covers:
        while rotation.boundary((turn + 1) * per_turn) <= cover.start:
            turn += 1
        assert cover.user_id == members[turn % len(members)], (cover, turn)


def _daily(zone: str, minute: int, members: tuple[int, ...], start: date) -> Rotation:
    return Rotation(
        position=0,
        zone=zone,
        start_date=start,
        handoffs=(minute,),
        members=members,
        valid_from=_EPOCH,
    )


def test_pinned_paths() -> None:
    """The four instants pinned on the I2 property resolve as their comments
    say, so the pins exercise the paths they name."""
    print("\n── The pinned paths ──")
    definition, lo, hi = _PINNED
    span = hi - lo
    for share, expected, what in (
        (0.15, OnCall(3, CoverKind.LAYER, 2), "the Lord Howe layer"),
        (0.69, OnCall(5, CoverKind.OVERRIDE, -1), "the override"),
        (0.84, OnCall(1, CoverKind.LAYER, 0), "the New York layer's turn 14"),
        (0.55, None, "a gap"),
    ):
        t = (lo + span * share).replace(microsecond=0)
        check(
            f"pinned {t:%m-%d %H:%MZ} resolves to {what}",
            resolve(definition, t) == expected,
            repr(resolve(definition, t)),
        )


_COVERAGE_GRID = timedelta(minutes=11)
"""The brute-force probe step: with a two-day horizon, at most ~262 probes."""


def _in(spans: tuple[Span, ...], t: datetime) -> bool:
    return any(span.start <= t < span.end for span in spans)


def _depth(definition: ScheduleDefinition, t: datetime) -> int:
    """How many sources have somebody at ``t``, counted source by source."""
    depth = sum(1 for o in definition.overrides if o.start <= t < o.end)
    return depth + sum(1 for r in definition.rotations if r.user_at(t) is not None)


@given(case=definitions(max_days=2))
@example(case=_PINNED)  # pinned: a gap (Sunday), a layer alone, two layers, an override
@settings(max_examples=_EXAMPLES // 3, deadline=None)
def prop_coverage_is_exact(case: tuple[ScheduleDefinition, datetime, datetime]) -> None:
    """I1: an instant is in a reported gap exactly when nobody resolves there,
    and in a reported thin span exactly when one source alone has somebody —
    on a grid, and one microsecond either side of every reported edge."""
    definition, lo, hi = case
    report = coverage(definition, lo, hi)
    probes: list[datetime] = []
    t = lo
    while t < hi:
        probes.append(t)
        t += _COVERAGE_GRID
    for span in (*report.gaps, *report.thin):
        for edge in (span.start, span.end):
            probes.extend((edge - ONE_MICROSECOND, edge))
    for t in probes:
        if not lo <= t < hi:
            continue
        assert (resolve(definition, t) is None) == _in(report.gaps, t), (t, report)
        assert (_depth(definition, t) == 1) == _in(report.thin, t), (t, report)


def test_r1_boundaries() -> None:
    print("\n── The boundaries R1 decided ──")
    spring = _daily(NY, 150, (1, 2), date(2027, 3, 10))
    k = spring.index_at(datetime(2027, 3, 13, 12, tzinfo=UTC))
    b0, b1, b2 = spring.boundary(k), spring.boundary(k + 1), spring.boundary(k + 2)
    check(
        "New York 02:30 handoff: 07:30Z, then the jump 07:00Z, then 06:30Z",
        (b0, b1, b2)
        == (
            datetime(2027, 3, 13, 7, 30, tzinfo=UTC),
            datetime(2027, 3, 14, 7, 0, tzinfo=UTC),
            datetime(2027, 3, 15, 6, 30, tzinfo=UTC),
        ),
        f"{b0} {b1} {b2}",
    )
    check(
        "…two shifts of 23 h 30 min either side of the spring forward",
        b1 - b0 == b2 - b1 == timedelta(hours=23, minutes=30),
    )
    fall = _daily(NY, 90, (1, 2), date(2027, 11, 3))
    k = fall.index_at(datetime(2027, 11, 6, 12, tzinfo=UTC))
    f0, f1, f2 = fall.boundary(k), fall.boundary(k + 1), fall.boundary(k + 2)
    check(
        "New York 01:30 handoff: one 25 h shift at the fall back (first reading)",
        f1 == datetime(2027, 11, 7, 5, 30, tzinfo=UTC)
        and f1 - f0 == timedelta(hours=24)
        and f2 - f1 == timedelta(hours=25),
        f"{f0} {f1} {f2}",
    )
    howe = zone_clock("Australia/Lord_Howe")
    jump = howe.next_change(
        datetime(2026, 10, 1, tzinfo=UTC), datetime(2026, 10, 10, tzinfo=UTC)
    )
    lord_howe = _daily("Australia/Lord_Howe", 135, (1, 2), date(2026, 10, 1))
    k = lord_howe.index_at(jump - timedelta(hours=1))
    check(
        "Lord Howe's skipped 02:15 handoff is its half-hour jump",
        lord_howe.boundary(k + 1) == jump,
        f"{lord_howe.boundary(k + 1)} vs {jump}",
    )


def _every_day(start: int, end: int) -> tuple[tuple[int, int], ...]:
    """A daily window [start, end) minutes of the day, overnight when end <= start."""
    spans = []
    for day in range(7):
        a = day * 1440 + start
        b = (day * 1440 + end + (1440 if end <= start else 0)) % 10080
        spans.append((a, b))
    return tuple(spans)


def test_complementary_restrictions_meet() -> None:
    print("\n── Complementary restrictions meet with no gap ──")
    night = Rotation(
        position=1,
        zone=NY,
        start_date=date(2027, 3, 1),
        handoffs=(150,),
        members=(1,),
        valid_from=_EPOCH,
        restrictions=_every_day(22 * 60, 150),
    )
    day = Rotation(
        position=0,
        zone=NY,
        start_date=date(2027, 3, 1),
        handoffs=(150,),
        members=(2,),
        valid_from=_EPOCH,
        restrictions=_every_day(150, 22 * 60),
    )
    definition = ScheduleDefinition(rotations=(night, day))
    lo = datetime(2027, 3, 13, tzinfo=UTC)
    hi = datetime(2027, 3, 16, tzinfo=UTC)
    covers = materialize(definition, lo, hi)
    gaps = [
        (left.end, right.start)
        for left, right in zip(covers, covers[1:], strict=False)
        if left.end != right.start
    ]
    check(
        "a night layer to 02:30 and a day layer from 02:30 cover the spring "
        "forward with no gap",
        covers[0].start == lo and covers[-1].end == hi and gaps == [],
        str(gaps),
    )
    hand = [c for c in covers if c.start.date() == date(2027, 3, 14) and c.user_id == 2]
    check(
        "…and the day layer takes over at the jump, 07:00Z (03:00 EDT)",
        bool(hand) and hand[0].start == datetime(2027, 3, 14, 7, tzinfo=UTC),
        str(hand[:1]),
    )
    report = coverage(definition, lo, hi)
    check(
        "the coverage checker agrees: no gap, and one source alone throughout",
        report.gaps == () and report.thin == (Span(lo, hi),),
        repr(report),
    )


def test_precedence_and_validity() -> None:
    print("\n── Precedence and validity ──")
    t = datetime(2027, 6, 2, 15, tzinfo=UTC)
    low = _daily(NY, 540, (1,), date(2027, 6, 1))
    high = Rotation(
        position=3,
        zone=NY,
        start_date=date(2027, 6, 1),
        handoffs=(540,),
        members=(7,),
        valid_from=_EPOCH,
    )
    stacked = ScheduleDefinition(rotations=(low, high))
    check(
        "a higher position wins", resolve(stacked, t) == OnCall(7, CoverKind.LAYER, 3)
    )
    covered = ScheduleDefinition(
        rotations=(low, high),
        overrides=(
            Cover(
                9,
                t - timedelta(hours=1),
                t + timedelta(hours=1),
                CoverKind.OVERRIDE,
                -1,
            ),
        ),
    )
    check(
        "an override wins over every layer",
        resolve(covered, t) == OnCall(9, CoverKind.OVERRIDE, -1),
    )
    edit = datetime(2027, 6, 2, 12, tzinfo=UTC)
    old = Rotation(
        position=0,
        zone=NY,
        start_date=date(2027, 6, 1),
        handoffs=(540,),
        members=(1,),
        valid_from=_EPOCH,
        valid_until=edit,
    )
    new = Rotation(
        position=0,
        zone=NY,
        start_date=date(2027, 6, 1),
        handoffs=(540,),
        members=(2,),
        valid_from=edit,
    )
    versions = ScheduleDefinition(rotations=(old, new))
    check(
        "a layer version answers only inside its validity",
        resolve(versions, edit - timedelta(seconds=1)) == OnCall(1, CoverKind.LAYER, 0)
        and resolve(versions, edit) == OnCall(2, CoverKind.LAYER, 0),
    )
    check(
        "before a rotation's first boundary nobody is on call",
        resolve(ScheduleDefinition(rotations=(low,)), datetime(2027, 6, 1, tzinfo=UTC))
        is None,
    )


def test_horizon_refusals() -> None:
    print("\n── Horizons are bounded ──")
    definition = ScheduleDefinition(
        rotations=(_daily(NY, 540, (1,), date(2027, 1, 4)),)
    )
    for reason, lo, hi in (
        (
            "a horizon past MATERIALIZE_MAX",
            _EPOCH,
            _EPOCH + MATERIALIZE_MAX + timedelta(seconds=1),
        ),
        ("a horizon that ends before it starts", _EPOCH, _EPOCH - timedelta(seconds=1)),
    ):
        refused = False
        try:
            materialize(definition, lo, hi)
        except ValueError:
            refused = True
        check(f"refused: {reason}", refused)


LAST_INSTANT = datetime.max.replace(tzinfo=UTC)
FIRST_INSTANT = datetime.min.replace(tzinfo=UTC)


def _outcome(what: str, fn) -> str:
    """``"answered"``, ``"refused"`` (a ValueError naming why) or the name of
    anything else raised — which is what a caller would have got as a 500."""
    try:
        fn()
    except ValueError:
        return "refused"
    except Exception as exc:  # noqa: BLE001 — the answer under test
        return f"{what} raised {type(exc).__name__}: {exc}"
    return "answered"


def test_calendar_ends() -> None:
    print("\n── The calendar's ends: an answer or a named refusal ──")
    utc_week = Rotation(
        position=0,
        zone="UTC",
        start_date=date(2026, 1, 5),
        handoffs=(540,),
        members=(1, 2, 3),
        valid_from=_EPOCH,
        boundaries_per_turn=7,
    )
    definition = ScheduleDefinition(rotations=(utc_week,))
    on_call = resolve(definition, LAST_INSTANT)
    check(
        "the last representable instant resolves (its next handoff is past the "
        "calendar, so the turn runs on)",
        on_call is not None and on_call.kind is CoverKind.LAYER,
        repr(on_call),
    )
    tail = LAST_INSTANT - timedelta(days=30)
    covers = materialize(definition, tail, LAST_INSTANT)
    check(
        "the calendar's last month materializes with no gap to its end",
        bool(covers)
        and covers[0].start == tail
        and covers[-1].end == LAST_INSTANT
        and all(a.end == b.start for a, b in zip(covers, covers[1:], strict=False)),
        repr(covers[-2:]),
    )
    check(
        "…and its coverage has no gap",
        coverage(definition, tail, LAST_INSTANT).gaps == (),
    )
    restricted = Rotation(
        position=0,
        zone="UTC",
        start_date=date(2026, 1, 5),
        handoffs=(540,),
        members=(1, 2),
        valid_from=_EPOCH,
        restrictions=((0, 600),),
    )
    check(
        "a restricted layer materializes the calendar's last month",
        _outcome(
            "materialize",
            lambda: materialize(
                ScheduleDefinition(rotations=(restricted,)), tail, LAST_INSTANT
            ),
        )
        == "answered",
    )
    for zone in ("Pacific/Kiritimati", NY, "Asia/Kolkata"):
        rotation = Rotation(
            position=0,
            zone=zone,
            start_date=date(2026, 1, 5),
            handoffs=(540,),
            members=(1, 2),
            valid_from=_EPOCH,
        )
        lone = ScheduleDefinition(rotations=(rotation,))
        for what, fn in (
            ("resolve", lambda: resolve(lone, LAST_INSTANT)),
            ("materialize", lambda: materialize(lone, tail, LAST_INSTANT)),
            ("coverage", lambda: coverage(lone, tail, LAST_INSTANT)),
        ):
            outcome = _outcome(what, fn)
            check(
                f"{zone}: {what} at the calendar's end answers or refuses by name",
                outcome in ("answered", "refused"),
                outcome,
            )
        early = Rotation(
            position=0,
            zone=zone,
            start_date=date(1, 1, 2),
            handoffs=(540,),
            members=(1, 2),
            valid_from=FIRST_INSTANT,
        )
        first = ScheduleDefinition(rotations=(early,))
        for what, fn in (
            ("resolve", lambda: resolve(first, FIRST_INSTANT)),
            (
                "materialize",
                lambda: materialize(
                    first, FIRST_INSTANT, FIRST_INSTANT + timedelta(days=30)
                ),
            ),
        ):
            outcome = _outcome(what, fn)
            check(
                f"{zone}: {what} at the calendar's start answers or refuses by name",
                outcome in ("answered", "refused"),
                outcome,
            )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — on-call resolution")
    print("=" * 64)
    run_property(prop_resolve_is_the_materialized_interval)
    run_property(prop_order_does_not_matter)
    run_property(prop_a_rotation_tiles_time)
    run_property(prop_coverage_is_exact)
    test_pinned_paths()
    test_r1_boundaries()
    test_complementary_restrictions_meet()
    test_precedence_and_validity()
    test_horizon_refusals()
    test_calendar_ends()
    return finish()


if __name__ == "__main__":
    run_main(main)
