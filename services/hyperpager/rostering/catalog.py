"""The rostering constraint catalog (plan row E3, R_rostering.md).

A problem is people and a horizon of slots (shifts, in order); an assignment
says who works which slot. Each constraint is a plugin with five parts:

* ``check(problem, works)`` — the REFERENCE: the violations of a concrete
  assignment, in words. The definition of the constraint.
* ``encode(problem, formula, x, guard)`` — its CNF over the assignment
  variables ``x[(person, slot)]``, every clause guarded by ``guard`` so a
  core names it. The property test holds that the encoding accepts exactly
  the assignments ``check`` accepts.
* ``presolve(problem)`` — necessary conditions that refuse a problem before
  any search (demand past capacity, a rule no one can meet).
* ``size(problem)`` — what ``encode`` will add (clauses, literals,
  variables), counted in closed form without building it, so a problem whose
  formula is too large is refused before a clause is allocated. The property
  test holds that it equals what ``encode`` adds.
* ``id`` — what an explanation names.

The constraints:

| Kind | Holds |
| --- | --- |
| ``Coverage`` | exactly ``k`` people on every slot |
| ``MaxStreak`` | nobody works more than ``m`` slots in a row |
| ``RestAfterNights`` | after ``r`` night slots in a row, the next ``d`` slots off |
| ``WeekendCap`` | each person works at most ``w`` weekend slots |
| ``Unavailable`` | a person works none of the slots they are away for |
| ``Cap`` | each person (or one) works at most ``c`` slots |
| ``SlotCap`` | each person works at most ``c`` of the named slots (the night cap) |
| ``TeamSize`` | at most ``n`` people work at all |
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.immortal import pin_class
from services.hyperpager.rostering.cnf import (
    Formula,
    Size,
    at_most_size,
    clause_size,
    exactly_size,
)


@dataclass(frozen=True, slots=True)
class Slot:
    """One shift of the horizon: ``[start, end)``, whether it is a night
    shift and whether it falls on a weekend."""

    start: datetime
    end: datetime
    night: bool = False
    weekend: bool = False


@dataclass(frozen=True, slots=True)
class Problem:
    """Who can be on call (``people``, account ids) over which ``slots``."""

    people: tuple[int, ...]
    slots: tuple[Slot, ...]


type Works = Mapping[tuple[int, int], bool]
"""An assignment: ``(person, slot index)`` → works it."""

type Assignment = Mapping[tuple[int, int], int]
"""The assignment variables: ``(person, slot index)`` → CNF variable."""


def _runs(problem: Problem, person: int, works: Works) -> list[tuple[int, int]]:
    """The person's runs of worked slots, as (first index, length)."""
    runs: list[tuple[int, int]] = []
    start = -1
    for i in range(len(problem.slots)):
        if works[(person, i)]:
            if start < 0:
                start = i
        elif start >= 0:
            runs.append((start, i - start))
            start = -1
    if start >= 0:
        runs.append((start, len(problem.slots) - start))
    return runs


@dataclass(frozen=True, slots=True)
class Coverage:
    """Exactly ``k`` people on every slot."""

    k: int = 1
    id: str = "coverage"

    def check(self, problem: Problem, works: Works) -> list[str]:
        return [
            f"slot {i} has {count} on call, not {self.k}"
            for i in range(len(problem.slots))
            if (count := sum(works[(p, i)] for p in problem.people)) != self.k
        ]

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        for i in range(len(problem.slots)):
            formula.exactly([x[(p, i)] for p in problem.people], self.k, guard)

    def presolve(self, problem: Problem) -> list[str]:
        if self.k > len(problem.people):
            return [f"{self.k} on call per slot, but only {len(problem.people)} people"]
        return []

    def size(self, problem: Problem) -> Size:
        return exactly_size(len(problem.people), self.k).times(len(problem.slots))


@dataclass(frozen=True, slots=True)
class MaxStreak:
    """Nobody works more than ``m`` slots in a row."""

    m: int
    id: str = "max_streak"

    def check(self, problem: Problem, works: Works) -> list[str]:
        return [
            f"person {p} works {length} slots in a row from slot {first} (at most {self.m})"
            for p in problem.people
            for first, length in _runs(problem, p, works)
            if length > self.m
        ]

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        n = len(problem.slots)
        for p in problem.people:
            for i in range(n - self.m):
                formula.add([-x[(p, j)] for j in range(i, i + self.m + 1)], guard)

    def presolve(self, problem: Problem) -> list[str]:
        return [] if self.m >= 1 else ["a streak of at most 0 slots lets nobody work"]

    def size(self, problem: Problem) -> Size:
        windows = max(0, len(problem.slots) - self.m)
        return clause_size(self.m + 1, windows * len(problem.people))


@dataclass(frozen=True, slots=True)
class RestAfterNights:
    """After ``r`` night slots in a row, the next ``d`` slots off."""

    r: int
    d: int
    id: str = "rest_after_nights"

    def check(self, problem: Problem, works: Works) -> list[str]:
        found: list[str] = []
        n = len(problem.slots)
        for p in problem.people:
            for i in range(n - self.r + 1):
                window = range(i, i + self.r)
                if all(problem.slots[j].night and works[(p, j)] for j in window):
                    for j in range(i + self.r, min(n, i + self.r + self.d)):
                        if works[(p, j)]:
                            found.append(
                                f"person {p} works slot {j} within {self.d} slots of "
                                f"{self.r} nights ending at slot {i + self.r - 1}"
                            )
        return found

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        n = len(problem.slots)
        for p in problem.people:
            for i in range(n - self.r + 1):
                window = range(i, i + self.r)
                if not all(problem.slots[j].night for j in window):
                    continue
                for j in range(i + self.r, min(n, i + self.r + self.d)):
                    formula.add([*(-x[(p, w)] for w in window), -x[(p, j)]], guard)

    def presolve(self, problem: Problem) -> list[str]:
        return [] if self.r >= 1 and self.d >= 0 else ["a rest rule needs r ≥ 1, d ≥ 0"]

    def size(self, problem: Problem) -> Size:
        n = len(problem.slots)
        clauses = 0
        run = 0  # night slots in a row ending at slot `last`
        for last, slot in enumerate(problem.slots):
            run = run + 1 if slot.night else 0
            if self.r >= 1 and run >= self.r:
                # The window of r nights ends at `last`; the rest follows it.
                clauses += max(0, min(n, last + 1 + self.d) - (last + 1))
        return clause_size(self.r + 1, clauses * len(problem.people))


@dataclass(frozen=True, slots=True)
class WeekendCap:
    """Each person works at most ``w`` weekend slots."""

    w: int
    id: str = "weekend_cap"

    def check(self, problem: Problem, works: Works) -> list[str]:
        weekend = [i for i, s in enumerate(problem.slots) if s.weekend]
        return [
            f"person {p} works {count} weekend slots (at most {self.w})"
            for p in problem.people
            if (count := sum(works[(p, i)] for i in weekend)) > self.w
        ]

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        weekend = [i for i, s in enumerate(problem.slots) if s.weekend]
        for p in problem.people:
            formula.at_most([x[(p, i)] for i in weekend], self.w, guard)

    def presolve(self, problem: Problem) -> list[str]:
        return [] if self.w >= 0 else ["a weekend cap below 0"]

    def size(self, problem: Problem) -> Size:
        weekend = sum(1 for s in problem.slots if s.weekend)
        return at_most_size(weekend, self.w).times(len(problem.people))


@dataclass(frozen=True, slots=True)
class Unavailable:
    """``person`` works none of ``slots`` (indices: they are away)."""

    person: int
    slots: tuple[int, ...]
    id: str = "unavailable"

    def check(self, problem: Problem, works: Works) -> list[str]:
        return [
            f"person {self.person} works slot {i}, away then"
            for i in self.slots
            if works[(self.person, i)]
        ]

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        for i in self.slots:
            formula.add([-x[(self.person, i)]], guard)

    def presolve(self, problem: Problem) -> list[str]:
        if self.person not in problem.people:
            return [f"person {self.person} is not one of the people"]
        return [
            f"slot {i} is outside the horizon"
            for i in self.slots
            if not 0 <= i < len(problem.slots)
        ]

    def size(self, problem: Problem) -> Size:
        return clause_size(1, len(self.slots))


@dataclass(frozen=True, slots=True)
class Cap:
    """Each person (``person``: only them) works at most ``c`` slots."""

    c: int
    person: int | None = None
    id: str = "cap"

    def _people(self, problem: Problem) -> Sequence[int]:
        return problem.people if self.person is None else (self.person,)

    def check(self, problem: Problem, works: Works) -> list[str]:
        return [
            f"person {p} works {count} slots (at most {self.c})"
            for p in self._people(problem)
            if (count := sum(works[(p, i)] for i in range(len(problem.slots)))) > self.c
        ]

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        for p in self._people(problem):
            formula.at_most(
                [x[(p, i)] for i in range(len(problem.slots))], self.c, guard
            )

    def presolve(self, problem: Problem) -> list[str]:
        return [] if self.c >= 0 else ["a cap below 0"]

    def size(self, problem: Problem) -> Size:
        people = len(self._people(problem))
        return at_most_size(len(problem.slots), self.c).times(people)


@dataclass(frozen=True, slots=True)
class SlotCap:
    """Each person works at most ``c`` of ``slots`` (indices) — with the
    night slots named, the fairness bound (row E5)."""

    c: int
    slots: tuple[int, ...]
    id: str = "slot_cap"

    def check(self, problem: Problem, works: Works) -> list[str]:
        return [
            f"person {p} works {count} of the {self.id} slots (at most {self.c})"
            for p in problem.people
            if (count := sum(works[(p, i)] for i in self.slots)) > self.c
        ]

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        for p in problem.people:
            formula.at_most([x[(p, i)] for i in self.slots], self.c, guard)

    def presolve(self, problem: Problem) -> list[str]:
        if self.c < 0:
            return ["a slot cap below 0"]
        return [
            f"slot {i} is outside the horizon"
            for i in self.slots
            if not 0 <= i < len(problem.slots)
        ]

    def size(self, problem: Problem) -> Size:
        return at_most_size(len(self.slots), self.c).times(len(problem.people))


@dataclass(frozen=True, slots=True)
class TeamSize:
    """At most ``n`` of the people work at all (row E6, the staffing
    advisor's bound)."""

    n: int
    id: str = "team_size"

    def check(self, problem: Problem, works: Works) -> list[str]:
        working = [
            p
            for p in problem.people
            if any(works[(p, i)] for i in range(len(problem.slots)))
        ]
        if len(working) > self.n:
            return [f"{len(working)} people work, more than {self.n}"]
        return []

    def encode(
        self, problem: Problem, formula: Formula, x: Assignment, guard: int
    ) -> None:
        # y[p]: the person is on the team; working any slot puts them on it.
        chosen = {p: formula.new_var() for p in problem.people}
        for p in problem.people:
            for i in range(len(problem.slots)):
                formula.add([-x[(p, i)], chosen[p]], guard)
        formula.at_most(list(chosen.values()), self.n, guard)

    def presolve(self, problem: Problem) -> list[str]:
        return [] if self.n >= 0 else ["a team of fewer than 0 people"]

    def size(self, problem: Problem) -> Size:
        people = len(problem.people)
        return (
            Size(variables=people)
            + clause_size(2, people * len(problem.slots))
            + at_most_size(people, self.n)
        )


type Constraint = (
    Coverage
    | MaxStreak
    | RestAfterNights
    | WeekendCap
    | Unavailable
    | Cap
    | SlotCap
    | TeamSize
)

for _cls in (
    Slot,
    Problem,
    Coverage,
    MaxStreak,
    RestAfterNights,
    WeekendCap,
    Unavailable,
    Cap,
    SlotCap,
    TeamSize,
):
    pin_class(_cls)
del _cls

__all__ = [
    "Assignment",
    "Cap",
    "Constraint",
    "Coverage",
    "MaxStreak",
    "Problem",
    "RestAfterNights",
    "Slot",
    "SlotCap",
    "TeamSize",
    "Unavailable",
    "WeekendCap",
    "Works",
]
