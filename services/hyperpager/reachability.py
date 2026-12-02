"""Whether an escalation policy reaches a person, instant by instant (row B4, I5).

Pure: given what the targets resolve to — which accounts are ACTIVE members of
the organization now, who each team's members are, and who each schedule has
on call over the horizon (``oncall.materialize``) — a level reaches somebody
at instant ``t`` when any of its targets does:

* a user target, when the account is an active member;
* a team target, when any of its members is an active member;
* a schedule target, when somebody is on call at ``t`` and is an active
  member — the person on call is the person paged, so a schedule whose
  on-call person was suspended after the rotation was written reaches nobody
  for that turn, whatever its layers say.

User and team targets do not depend on the instant; a level holding a
reachable one reaches somebody everywhere. Otherwise its reachable time is
the union of its schedules' active covers, and :func:`level_reach` reports
the complement — exact, cut at every instant a cover begins or ends, never
sampled.
"""

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.immortal import pin_class
from services.hyperpager.models.escalation import FALLBACK_POSITION, TargetKind
from services.hyperpager.oncall import Cover, Span


@dataclass(frozen=True, slots=True)
class Target:
    """One target: what it names and the id of the thing named."""

    kind: TargetKind
    id: int


@dataclass(frozen=True, slots=True)
class LevelView:
    """One level as the checker reads it (position 0: the fallback)."""

    position: int
    targets: tuple[Target, ...]


@dataclass(frozen=True, slots=True)
class World:
    """What the targets resolve to over one horizon."""

    active: frozenset[int]
    """The accounts that are ACTIVE members of the organization."""
    team_members: frozendict[int, frozenset[int]]
    """Each team's member accounts, active or not."""
    on_call: frozendict[int, tuple[Cover, ...]]
    """Each schedule's materialized covers over the horizon."""


@dataclass(frozen=True, slots=True)
class LevelReach:
    """Where one level reaches nobody inside the horizon."""

    position: int
    unreachable: tuple[Span, ...]

    @property
    def is_fallback(self) -> bool:
        return self.position == FALLBACK_POSITION


@dataclass(frozen=True, slots=True)
class ReachReport:
    """Every level's unreachable spans over ``[start, end)``."""

    start: datetime
    end: datetime
    levels: tuple[LevelReach, ...]

    @property
    def reachable(self) -> bool:
        """Whether every level reaches somebody at every instant."""
        return all(not level.unreachable for level in self.levels)

    def first_gap(self) -> LevelReach | None:
        """The first level (fallback last) with an unreachable span."""
        ordered = sorted(self.levels, key=lambda r: (r.is_fallback, r.position))
        return next((level for level in ordered if level.unreachable), None)


def _always(level: LevelView, world: World) -> bool:
    for target in level.targets:
        if target.kind is TargetKind.USER and target.id in world.active:
            return True
        if target.kind is TargetKind.TEAM and (
            world.team_members.get(target.id, frozenset()) & world.active
        ):
            return True
    return False


def _covered(
    level: LevelView, world: World, start: datetime, end: datetime
) -> list[Span]:
    """The union of the level's schedules' active covers inside the horizon."""
    pieces: list[tuple[datetime, datetime]] = []
    for target in level.targets:
        if target.kind is not TargetKind.SCHEDULE:
            continue
        for cover in world.on_call.get(target.id, ()):
            if cover.user_id not in world.active:
                continue
            a, b = max(cover.start, start), min(cover.end, end)
            if a < b:
                pieces.append((a, b))
    pieces.sort()
    merged: list[Span] = []
    for a, b in pieces:
        if merged and a <= merged[-1].end:
            if b > merged[-1].end:
                merged[-1] = Span(merged[-1].start, b)
        else:
            merged.append(Span(a, b))
    return merged


def level_reach(
    level: LevelView, world: World, start: datetime, end: datetime
) -> LevelReach:
    """Where ``level`` reaches nobody inside ``[start, end)``."""
    if _always(level, world):
        return LevelReach(level.position, ())
    gaps: list[Span] = []
    cursor = start
    for span in _covered(level, world, start, end):
        if cursor < span.start:
            gaps.append(Span(cursor, span.start))
        cursor = max(cursor, span.end)
    if cursor < end:
        gaps.append(Span(cursor, end))
    return LevelReach(level.position, tuple(gaps))


def reaches_at(level: LevelView, world: World, t: datetime) -> bool:
    """Whether ``level`` reaches somebody at the one instant ``t`` — the
    definition, instant by instant (what :func:`level_reach` must agree with)."""
    if _always(level, world):
        return True
    return any(
        cover.start <= t < cover.end and cover.user_id in world.active
        for target in level.targets
        if target.kind is TargetKind.SCHEDULE
        for cover in world.on_call.get(target.id, ())
    )


def reach(
    levels: Iterable[LevelView], world: World, start: datetime, end: datetime
) -> ReachReport:
    """Every level's reach over ``[start, end)``."""
    return ReachReport(
        start, end, tuple(level_reach(level, world, start, end) for level in levels)
    )


for _cls in (Target, LevelView, World, LevelReach, ReachReport):
    pin_class(_cls)
del _cls

__all__ = [
    "LevelReach",
    "LevelView",
    "ReachReport",
    "Target",
    "World",
    "level_reach",
    "reach",
    "reaches_at",
]
