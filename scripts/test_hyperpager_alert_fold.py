#!/usr/bin/env python3
# hyper-test: unit
"""The alert fold is order-free, non-overlapping and identity-stable (row B2).

What this proves about ``services.hyperpager.alert_fold``:

* I14 — every permutation of an event stream folds to the same lifetimes
  (bounds, acknowledgement, summary, events, identity);
* I4 — lifetimes never share an instant, and at most the last is open;
* a lifetime is named by its earliest-received trigger;
* adding any event to a stream never removes a lifetime identity that
  existed — the property the writer's reconciliation relies on (stored alert
  rows are only re-bounded or added, never lost);
* the fold RESUMES exactly: for every stream and every cut instant, the
  lifetimes closed before the cut followed by the fold of the events at and
  after it, resumed from ``prefix_of`` the events before, are the fold of
  the whole stream — what lets the writer refold from an out-of-order
  event's own instant instead of its lifetime's whole history;
* COMPACTION is exact (I14 over a compacted alert): an open lifetime whose
  settled events are compacted — twice, at two horizons, each time any part
  of what ``compaction_keeps`` lets go deleted and counted on the lifetime —
  refolds to the lifetimes of the whole stream, from before it began and
  resumed from any instant the intake can cut at, whatever later events
  arrive (one the intake would order inside the deleted history is ordered
  at the horizon, as the intake does) — the compacted events carrying
  counted repeats of their own;
* COALESCING is exact (I14 over a storm): a stream in arrival order of fresh
  events, repeats of an earlier trigger at ITS instant and at a later one,
  and late events — resolves and triggers of another content up to five
  minutes before the latest so far — written as the intake writes it (a
  trigger identical to a stored one at the same instant counted on it as a
  repeat, unless the intake must store it; every other event stored) folds,
  from the start and resumed at any instant, to the lifetimes of the whole
  stream: bounds, identity, content, last instant, how many events and how
  many of them are counted rather than stored. A late resolve splits a
  lifetime and the repeats go with their twin into the new one; a late
  trigger of another content never displaces the repeated content — the
  cases the former count-past-a-threshold rule got wrong;
* the cases the claim names: a resolve that overtook its trigger, a retried
  trigger, an acknowledge after a resolve, a source whose clock is outside
  the skew bound (its timestamp is not believed).

Measured peak RSS: about 200 MB (pure).
"""

from dataclasses import replace
from datetime import UTC, datetime, timedelta

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main, run_property
from services.hyperpager.alert_fold import (
    SOURCE_SKEW_MAX,
    FoldEvent,
    Lifetime,
    compaction_keeps,
    effective_instant,
    fold,
    order_key,
    prefix_of,
)
from services.hyperpager.models.events import EventAction, Severity

_EXAMPLES = 300
_MAX_EVENTS = 12
_MAX_COMPACTED = 20
"""A compaction keeps up to five settled events: the streams that compact are
longer."""
_MAX_ARRIVALS = 16
_MAX_REPEATS = 2
T0 = datetime(2026, 11, 2, 9, tzinfo=UTC)
T, A, R = EventAction.TRIGGER, EventAction.ACKNOWLEDGE, EventAction.RESOLVE


def _at(minutes: int) -> datetime:
    return T0 + timedelta(minutes=minutes)


@st.composite
def streams(
    draw,
    actions: tuple[EventAction, ...] = (T, T, A, R),
    least: int = 1,
    most: int = _MAX_EVENTS,
) -> list[FoldEvent]:
    """``least``..``most`` events at minute offsets 0..20 (ties likely),
    distinct ids, actions drawn from ``actions``."""
    count = draw(st.integers(least, most))
    ids = draw(st.permutations(list(range(1, count + 1))))
    return [
        FoldEvent(
            id=ids[n],
            action=draw(st.sampled_from(actions)),
            at=_at(draw(st.integers(0, 20))),
            summary=draw(st.sampled_from(("disk", "cpu"))),
            severity=draw(st.sampled_from((Severity.ERROR, Severity.INFO))),
        )
        for n in range(count)
    ]


@settings(max_examples=_EXAMPLES, deadline=None)
@given(stream=streams(), data=st.data())
@example(
    stream=[FoldEvent(2, R, _at(5)), FoldEvent(1, T, _at(1))],
    data=None,
)
def prop_order_free(stream: list[FoldEvent], data) -> None:
    order = stream if data is None else data.draw(st.permutations(stream))
    assert fold(order) == fold(stream), (order, stream)


@settings(max_examples=_EXAMPLES, deadline=None)
@given(stream=streams())
def prop_disjoint_and_named(stream: list[FoldEvent]) -> None:
    lifetimes = fold(stream)
    for a, b in zip(lifetimes, lifetimes[1:], strict=False):
        assert a.end is not None and a.end < b.start, (a, b)
    assert all(life.end is not None for life in lifetimes[:-1])
    by_id = {e.id: e for e in stream}
    for life in lifetimes:
        triggers = [i for i in life.event_ids if by_id[i].action is T]
        assert life.opened_by == min(triggers), life


@settings(max_examples=_EXAMPLES, deadline=None)
@given(
    stream=streams(), extra=st.tuples(st.sampled_from((T, A, R)), st.integers(0, 20))
)
@example(
    stream=[FoldEvent(1, T, _at(10)), FoldEvent(2, T, _at(1))],
    extra=(R, 5),
)
def prop_identities_survive(stream: list[FoldEvent], extra) -> None:
    before = {life.opened_by for life in fold(stream)}
    added = FoldEvent(max(e.id for e in stream) + 1, extra[0], _at(extra[1]))
    after = {life.opened_by for life in fold([*stream, added])}
    assert before <= after, (before, after, added)


def _shape(life: Lifetime) -> tuple[object, ...]:
    """A lifetime as the writer stores it (its events counted, not listed)."""
    return (
        life.opened_by,
        life.start,
        life.end,
        life.acknowledged_at,
        life.summary,
        life.source,
        life.severity,
        life.events,
        life.last_event_at,
    )


@settings(max_examples=_EXAMPLES, deadline=None)
@given(stream=streams(), cut=st.integers(0, 21))
@example(
    stream=[FoldEvent(1, T, _at(1)), FoldEvent(2, T, _at(9)), FoldEvent(3, R, _at(5))],
    cut=5,
)
def prop_resumes(stream: list[FoldEvent], cut: int) -> None:
    before = [e for e in stream if e.at < _at(cut)]
    after = [e for e in stream if e.at >= _at(cut)]
    closed = [life for life in fold(before) if not life.is_open]
    resumed = fold(after, prefix_of(before))
    whole = fold(stream)
    assert [_shape(x) for x in (*closed, *resumed)] == [_shape(x) for x in whole], (
        stream,
        cut,
    )


def _expanded(stored: list[FoldEvent], first_id: int) -> list[FoldEvent]:
    """The whole stream ``stored`` stands for: each event's counted repeats
    as events of their own, ids from ``first_id`` (a repeat arrived after its
    twin, so its id is larger; it ties with the twin on everything else)."""
    out = [replace(e, repeats=0) for e in stored]
    for event in stored:
        for _ in range(event.repeats):
            out.append(replace(event, id=first_id, repeats=0))
            first_id += 1
    return out


def _compacted(
    stored: list[FoldEvent], horizon: datetime, drop: list[bool]
) -> tuple[list[FoldEvent], int]:
    """``stored`` after one compaction of its open lifetime at ``horizon``,
    deleting the part ``drop`` picks of what ``compaction_keeps`` lets go
    (the writer deletes a batch at a time), and how many events went — each
    deleted row with its repeats. Nothing when no lifetime is open or its
    identity is not yet settled — as the writer."""
    lifetimes = fold(stored)
    if not lifetimes or not lifetimes[-1].is_open:
        return stored, 0
    last = lifetimes[-1]
    held = set(last.event_ids)
    settled = [e for e in stored if e.id in held and e.at < horizon]
    if last.opened_by not in {e.id for e in settled}:
        return stored, 0
    keeps = compaction_keeps(settled, last.opened_by)
    loose = sorted(e.id for e in settled if e.id not in keeps)
    gone = {i for n, i in enumerate(loose) if drop[n % len(drop)]}
    counted = sum(1 + e.repeats for e in stored if e.id in gone)
    return [e for e in stored if e.id not in gone], counted


def _counted(
    lifetimes: list[Lifetime], opened_by: int, gone: int
) -> list[tuple[object, ...]]:
    """Shapes, the compacted lifetime's count raised by what went (the
    writer keeps it in ``coalesced_count``)."""
    out = []
    for life in lifetimes:
        shape = list(_shape(life))
        if life.opened_by == opened_by:
            shape[7] += gone
        out.append(tuple(shape))
    return out


_LATE = st.lists(
    st.tuples(st.sampled_from((T, T, A, R)), st.integers(0, 25), st.booleans()),
    max_size=3,
)


# About a quarter of these streams compact (measured 28 %): twice the examples.
@settings(max_examples=2 * _EXAMPLES, deadline=None)
@given(
    # Long open lifetimes are what compacts: triggers and acknowledgements
    # mostly, a resolve now and then (it may still close one or split it).
    stream=streams(actions=(T, T, T, T, A, A, A, R), least=6, most=_MAX_COMPACTED),
    horizons=st.tuples(st.integers(4, 22), st.integers(4, 22)).map(sorted),
    drop=st.lists(st.sampled_from((True, True, False)), min_size=1, max_size=6),
    late=_LATE,
    cut=st.integers(0, 26),
    repeats=st.lists(
        st.integers(0, _MAX_REPEATS), min_size=_MAX_COMPACTED, max_size=_MAX_COMPACTED
    ),
)
@example(
    # T1 T2 A3 T4 A5 T6: compacted at 5 keeps 1, 3, 4, 5 (T2 goes); a late
    # resolve at 3 lands in the deleted history and is ordered at 5.
    stream=[
        FoldEvent(1, T, _at(0), summary="disk"),
        FoldEvent(2, T, _at(1), summary="cpu"),
        FoldEvent(3, A, _at(2)),
        FoldEvent(4, T, _at(3), summary="disk"),
        FoldEvent(5, A, _at(4)),
        FoldEvent(6, T, _at(5), summary="cpu"),
    ],
    horizons=[5, 5],
    drop=[True],
    late=[(R, 3, False), (T, 8, True)],
    cut=6,
    repeats=[0, 2, 0, 1, 0, 0] + [0] * (_MAX_COMPACTED - 6),
)
def prop_compaction_exact(
    stream: list[FoldEvent],
    horizons: list[int],
    drop: list[bool],
    late: list[tuple[EventAction, int, bool]],
    cut: int,
    repeats: list[int],
) -> None:
    # Triggers carry counted repeats (the intake's same-instant coalescing):
    # a compaction deletes a row with its repeats, all of them counted.
    stream = [
        replace(e, repeats=repeats[n]) if e.action is T else e
        for n, e in enumerate(stream)
    ]
    whole_before = fold(stream)
    first, then = (_at(h) for h in horizons)
    stored, gone_first = _compacted(stream, first, drop)
    stored, gone_then = _compacted(stored, then, drop[::-1])
    gone = gone_first + gone_then
    open_life = whole_before[-1] if whole_before and whole_before[-1].is_open else None
    identity = 0 if open_life is None else open_life.opened_by
    # The alert's compacted_before: the horizon of the last compaction that
    # deleted anything.
    floor = then if gone_then else first if gone_first else None

    def ordered(minute: int) -> datetime:
        # The intake: an instant inside the deleted history [start, floor)
        # is ordered at the floor.
        at = _at(minute)
        if (
            floor is not None
            and open_life is not None
            and open_life.start <= at < floor
        ):
            return floor
        return at

    next_id = max(e.id for e in stream) + 1
    added = [
        FoldEvent(
            next_id + n, action, ordered(minute), summary="disk" if disk else "cpu"
        )
        for n, (action, minute, disk) in enumerate(late)
    ]
    whole = [
        _shape(life)
        for life in fold([*_expanded(stream, next_id + len(added)), *added])
    ]
    everything = [*stored, *added]
    assert _counted(fold(everything), identity, gone) == whole, (
        "refold from before the lifetime",
        stream,
        stored,
        added,
    )
    # Resumed at an instant the intake can cut at: never inside the deleted
    # history (every event that would land there is ordered at the horizon).
    at = ordered(cut)
    before = [e for e in everything if e.at < at]
    after = [e for e in everything if e.at >= at]
    closed = [life for life in fold(before) if not life.is_open]
    resumed = fold(after, prefix_of(before))
    assert _counted([*closed, *resumed], identity, gone) == whole, (
        "resumed",
        stream,
        stored,
        added,
        at,
    )


@st.composite
def arrivals(draw) -> list[tuple[FoldEvent, bool]]:
    """A stream in ARRIVAL order (ids ascending) and, for each event, whether
    the intake may coalesce it (False: storing it would move an incident, so
    it is stored even when it has a twin). Each arrival is one of: a fresh
    event (any action, minute 0..20); a repeat of an earlier trigger at ITS
    instant (coalescible) or one to five minutes later (stored); a late
    resolve, or a late trigger of a content no fresh trigger states, at an
    instant up to five minutes before the latest so far (the skew window)."""
    out: list[tuple[FoldEvent, bool]] = []
    minutes: list[int] = []
    latest = 0
    for n in range(draw(st.integers(1, _MAX_ARRIVALS))):
        kind = draw(
            st.sampled_from(("fresh", "fresh", "same", "same", "later", "late"))
        )
        triggers = [i for i, (e, _) in enumerate(out) if e.action is T]
        if kind in ("same", "later") and triggers:
            twin_at = draw(st.sampled_from(triggers))
            twin = out[twin_at][0]
            minute = minutes[twin_at] + (
                0 if kind == "same" else draw(st.integers(1, 5))
            )
            event = FoldEvent(
                n + 1, T, _at(minute), summary=twin.summary, severity=twin.severity
            )
        elif kind == "late":
            minute = max(0, latest - draw(st.integers(0, 5)))
            event = (
                FoldEvent(n + 1, R, _at(minute))
                if draw(st.booleans())
                else FoldEvent(
                    n + 1, T, _at(minute), summary="late", severity=Severity.WARNING
                )
            )
        else:
            minute = draw(st.integers(0, 20))
            event = FoldEvent(
                n + 1,
                draw(st.sampled_from((T, T, A, R))),
                _at(minute),
                summary=draw(st.sampled_from(("disk", "cpu"))),
                severity=draw(st.sampled_from((Severity.ERROR, Severity.INFO))),
            )
        minutes.append(minute)
        latest = max(latest, minute)
        out.append((event, draw(st.sampled_from((True, True, False)))))
    return out


def _written(arrived: list[tuple[FoldEvent, bool]]) -> list[FoldEvent]:
    """What the intake stores of ``arrived``: a trigger whose twin — a stored
    trigger tying with it on everything the order reads, the smallest id
    first — exists is counted on the twin when it may be coalesced; every
    other event is stored."""
    stored: list[FoldEvent] = []
    for event, may in arrived:
        if event.action is T and may:
            twin = next(
                (
                    n
                    for n, e in enumerate(stored)
                    if e.action is T and order_key(e) == order_key(event)
                ),
                None,
            )
            if twin is not None:
                stored[twin] = replace(stored[twin], repeats=stored[twin].repeats + 1)
                continue
        stored.append(event)
    return stored


def _counted_shape(life: Lifetime, coalesced: int) -> tuple[object, ...]:
    return (*_shape(life), coalesced)


@settings(max_examples=2 * _EXAMPLES, deadline=None)
@given(arrived=arrivals(), cut=st.integers(0, 26))
@example(
    # T1 at 0; T2 at 10 and its same-instant repeat T3 (coalesced); a late
    # resolve at 5 splits the lifetime: the second opens at 10 with T2 and
    # its repeat — two events, one counted.
    arrived=[
        (FoldEvent(1, T, _at(0), summary="disk"), True),
        (FoldEvent(2, T, _at(10), summary="cpu"), True),
        (FoldEvent(3, T, _at(10), summary="cpu"), True),
        (FoldEvent(4, R, _at(5)), True),
    ],
    cut=7,
)
@example(
    # A storm of "cpu" at 10, then a late trigger of other content at 8: the
    # alert still states "cpu" (the repeats are at 10, after it).
    arrived=[
        (FoldEvent(1, T, _at(10), summary="cpu"), True),
        (FoldEvent(2, T, _at(10), summary="cpu"), True),
        (FoldEvent(3, T, _at(10), summary="cpu"), True),
        (FoldEvent(4, T, _at(8), summary="late"), True),
    ],
    cut=9,
)
def prop_coalescing_exact(arrived: list[tuple[FoldEvent, bool]], cut: int) -> None:
    stored = _written(arrived)
    kept = {e.id for e in stored}
    whole = [
        _counted_shape(life, sum(1 for i in life.event_ids if i not in kept))
        for life in fold(e for e, _ in arrived)
    ]
    written = [_counted_shape(life, life.coalesced) for life in fold(stored)]
    assert written == whole, ("from the start", arrived, stored)
    before = [e for e in stored if e.at < _at(cut)]
    after = [e for e in stored if e.at >= _at(cut)]
    closed = [life for life in fold(before) if not life.is_open]
    resumed = [
        _counted_shape(life, life.coalesced)
        for life in (*closed, *fold(after, prefix_of(before)))
    ]
    assert resumed == whole, ("resumed", arrived, stored, cut)


def test_named_cases() -> None:
    print("\n── The cases the claim names ──")
    overtaken = fold([FoldEvent(2, R, _at(5)), FoldEvent(1, T, _at(1))])
    check(
        "a resolve that arrived before its trigger still closes it",
        len(overtaken) == 1 and overtaken[0].end == _at(5),
        repr(overtaken),
    )
    retried = fold([FoldEvent(1, T, _at(1)), FoldEvent(2, T, _at(1))])
    check(
        "a retried trigger is the same lifetime",
        len(retried) == 1 and retried[0].event_ids == (1, 2) and retried[0].is_open,
        repr(retried),
    )
    late_ack = fold(
        [FoldEvent(1, T, _at(1)), FoldEvent(2, R, _at(2)), FoldEvent(3, A, _at(3))]
    )
    check(
        "an acknowledge after the resolve changes nothing",
        len(late_ack) == 1 and late_ack[0].acknowledged_at is None,
        repr(late_ack),
    )
    acked = fold(
        [FoldEvent(1, T, _at(1)), FoldEvent(2, A, _at(2)), FoldEvent(3, T, _at(3))]
    )
    check(
        "a trigger after an acknowledge stays acknowledged",
        acked[0].acknowledged_at == _at(2) and acked[0].is_open,
        repr(acked),
    )
    compactable = [
        FoldEvent(1, T, _at(0), summary="disk"),
        FoldEvent(2, T, _at(1), summary="cpu"),
        FoldEvent(3, A, _at(2)),
        FoldEvent(4, T, _at(3), summary="disk"),
        FoldEvent(5, A, _at(4)),
        FoldEvent(6, T, _at(5), summary="cpu"),
    ]
    kept, gone = _compacted(compactable, _at(5), [True])
    check(
        "a compaction at a horizon keeps the identity, the first and latest "
        "trigger and acknowledgement before it, and lets the rest go",
        gone == 1 and [e.id for e in kept] == [1, 3, 4, 5, 6],
        repr((gone, kept)),
    )
    first_ack_lost = fold([e for e in compactable if e.id != 3])[0]
    check(
        "…each of which a fold reads: without the first acknowledgement the "
        "lifetime would be acknowledged later",
        first_ack_lost.acknowledged_at == _at(4)
        and fold(kept)[0].acknowledged_at == _at(2),
        repr(first_ack_lost),
    )
    split = fold(
        [
            FoldEvent(1, T, _at(0), summary="disk"),
            FoldEvent(2, T, _at(10), summary="cpu", repeats=3),
            FoldEvent(4, R, _at(5)),
        ]
    )
    check(
        "a late resolve before a trigger with counted repeats splits the "
        "lifetime, and the repeats go with their twin into the new one",
        [(life.events, life.coalesced, life.opened_by) for life in split]
        == [(2, 0, 1), (4, 3, 2)],
        repr(split),
    )
    received = _at(10)
    check(
        "a source timestamp inside the skew bound orders the event",
        effective_instant(received - SOURCE_SKEW_MAX, received)
        == received - SOURCE_SKEW_MAX,
    )
    check(
        "…one outside it is not believed: the receive instant orders it",
        effective_instant(received - SOURCE_SKEW_MAX - timedelta(seconds=1), received)
        == received
        and effective_instant(None, received) == received,
    )


def main() -> bool:
    run_property(prop_order_free)
    run_property(prop_disjoint_and_named)
    run_property(prop_identities_survive)
    run_property(prop_resumes)
    run_property(prop_compaction_exact)
    run_property(prop_coalescing_exact)
    test_named_cases()
    return finish()


if __name__ == "__main__":
    run_main(main)
