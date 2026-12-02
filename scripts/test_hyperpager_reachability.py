#!/usr/bin/env python3
# hyper-test: unit
"""The reachability checker is exact (row B4, I5).

``services.hyperpager.reachability.level_reach`` reports where a level
reaches nobody over a horizon; ``reaches_at`` is the definition at one
instant. For random worlds — accounts active or not, teams of them,
schedules with random on-call covers — and random levels of schedule, user
and team targets:

* the reported spans lie inside the horizon, sorted, disjoint, non-empty,
  and not touching (two adjacent gaps would be one);
* at every instant a cover begins or ends, the horizon's start, and every
  midpoint between two of those, an instant is inside a reported span
  exactly when the level reaches nobody there — the spans are the
  definition, cut exactly;

and the cases a person reasons about: a suspended person on call is a gap; an
active user or a team with an active member reaches everywhere; the
fallback is reported last by ``first_gap``.

Peak RSS: 179 MB measured.
"""

from datetime import UTC, datetime, timedelta

from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check, finish, run_main, run_property
from services.hyperpager.models.escalation import TargetKind
from services.hyperpager.oncall import Cover, CoverKind, Span
from services.hyperpager.reachability import (
    LevelView,
    Target,
    World,
    level_reach,
    reach,
    reaches_at,
)

_EXAMPLES = 300
_MINUTES = 240
T0 = datetime(2026, 3, 8, 6, 0, tzinfo=UTC)
START, END = T0, T0 + timedelta(minutes=_MINUTES)
USERS = range(1, 6)


def _at(minute: int) -> datetime:
    return T0 + timedelta(minutes=minute)


@st.composite
def schedule_covers(draw) -> tuple[Cover, ...]:
    """Sorted, non-overlapping covers (as materialize produces), some
    reaching past the horizon on either side."""
    cuts = sorted(draw(st.sets(st.integers(-30, _MINUTES + 30), max_size=10)))
    covers = []
    for a, b in zip(cuts, cuts[1:], strict=False):
        if draw(st.booleans()):
            covers.append(
                Cover(draw(st.sampled_from(USERS)), _at(a), _at(b), CoverKind.LAYER, 0)
            )
    return tuple(covers)


@st.composite
def worlds(draw) -> World:
    return World(
        active=frozenset(draw(st.sets(st.sampled_from(USERS)))),
        team_members=frozendict(
            {
                team: frozenset(draw(st.sets(st.sampled_from(USERS), max_size=3)))
                for team in (1, 2)
            }
        ),
        on_call=frozendict({sid: draw(schedule_covers()) for sid in (1, 2, 3)}),
    )


targets = st.one_of(
    st.builds(Target, st.just(TargetKind.SCHEDULE), st.sampled_from((1, 2, 3))),
    st.builds(Target, st.just(TargetKind.USER), st.sampled_from(USERS)),
    st.builds(Target, st.just(TargetKind.TEAM), st.sampled_from((1, 2))),
    # A target of only schedules is the case that has real gaps.
    st.builds(Target, st.just(TargetKind.SCHEDULE), st.sampled_from((1, 2, 3))),
)


def _probes(world: World) -> list[datetime]:
    points = {START, END}
    for covers in world.on_call.values():
        for cover in covers:
            for t in (cover.start, cover.end):
                if START <= t <= END:
                    points.add(t)
    ordered = sorted(points)
    mids = [a + (b - a) / 2 for a, b in zip(ordered, ordered[1:], strict=False)]
    return [t for t in ordered + mids if START <= t < END]


@settings(max_examples=_EXAMPLES, deadline=None)
@given(world=worlds(), chosen=st.lists(targets, min_size=1, max_size=4))
def prop_exact(world: World, chosen: list[Target]) -> None:
    level = LevelView(1, tuple(chosen))
    spans = level_reach(level, world, START, END).unreachable
    for span in spans:
        assert START <= span.start < span.end <= END, spans
    for a, b in zip(spans, spans[1:], strict=False):
        assert a.end < b.start, spans
    for t in _probes(world):
        inside = any(span.start <= t < span.end for span in spans)
        assert inside == (not reaches_at(level, world, t)), (t, spans)


def test_cases() -> None:
    print("\n── The cases a person reasons about ──")
    covers = (
        Cover(1, _at(0), _at(60), CoverKind.LAYER, 0),
        Cover(2, _at(60), _at(120), CoverKind.LAYER, 0),
        Cover(1, _at(120), _at(_MINUTES), CoverKind.LAYER, 0),
    )
    world = World(
        active=frozenset({1, 3}),
        team_members=frozendict({1: frozenset({2}), 2: frozenset({2, 3})}),
        on_call=frozendict({1: covers}),
    )
    on_schedule = LevelView(1, (Target(TargetKind.SCHEDULE, 1),))
    check(
        "a suspended person's turn on call is the one gap",
        level_reach(on_schedule, world, START, END).unreachable
        == (Span(_at(60), _at(120)),),
    )
    check(
        "an active user target reaches everywhere",
        level_reach(
            LevelView(1, (Target(TargetKind.SCHEDULE, 1), Target(TargetKind.USER, 3))),
            world,
            START,
            END,
        ).unreachable
        == (),
    )
    check(
        "a team of only suspended members reaches nobody, at any instant",
        level_reach(
            LevelView(1, (Target(TargetKind.TEAM, 1),)), world, START, END
        ).unreachable
        == (Span(START, END),),
    )
    check(
        "a team with one active member reaches everywhere",
        level_reach(
            LevelView(1, (Target(TargetKind.TEAM, 2),)), world, START, END
        ).unreachable
        == (),
    )
    report = reach(
        (
            LevelView(1, (Target(TargetKind.USER, 3),)),
            LevelView(2, (Target(TargetKind.SCHEDULE, 1),)),
            LevelView(0, (Target(TargetKind.TEAM, 1),)),
        ),
        world,
        START,
        END,
    )
    first = report.first_gap()
    check(
        "first_gap names the first level proper before the fallback",
        not report.reachable and first is not None and first.position == 2,
    )
    only_fallback = reach(
        (
            LevelView(1, (Target(TargetKind.USER, 3),)),
            LevelView(0, (Target(TargetKind.TEAM, 1),)),
        ),
        world,
        START,
        END,
    ).first_gap()
    check(
        "…and the fallback when it is the only one",
        only_fallback is not None and only_fallback.is_fallback,
    )


def main() -> bool:
    test_cases()
    print("\n── Exact against the definition ──")
    run_property(prop_exact)
    return finish()


if __name__ == "__main__":
    run_main(main)
