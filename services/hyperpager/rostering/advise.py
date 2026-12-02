"""Fair rosters, the smallest team, and what-if comparisons (plan rows E5,
E6, R_fairness.md).

``generate_fair`` — a roster keeping the rules whose largest share of NIGHT
slots for any one person is the smallest any roster keeping them can have:
the min-max of night load, found by binary search over a per-person night
cap (``SlotCap`` on the night slots) between the counting lower bound
(⌈k·nights / people⌉) and the plain roster's own maximum. Provably optimal
for that measure — each step is an exact SAT answer, and feasibility only
grows with the cap.

``smallest_team`` — the fewest of the candidates that can keep the rules
(``TeamSize``), by binary search; feasibility only grows with the team.

``compare`` — two rule sets on one problem, side by side: whether each can
hold, the conflict when not, the largest night share and slot load.

Every solve of one of these draws on the caller's one
:class:`~services.hyperpager.rostering.generate.ConflictBudget`; a search
step answered undecided (the budget ran out) ends the search undecided —
it is never read as "no roster", which would claim a fairer roster or a
smaller team impossible without proof.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from hyperdjango.immortal import pin_class
from services.hyperpager.rostering.catalog import (
    Constraint,
    Coverage,
    Problem,
    SlotCap,
    TeamSize,
)
from services.hyperpager.rostering.generate import (
    ConflictBudget,
    Infeasible,
    Outcome,
    Roster,
    Undecided,
    generate,
)


def night_slots(problem: Problem) -> tuple[int, ...]:
    return tuple(i for i, s in enumerate(problem.slots) if s.night)


def _max_share(roster: Roster, problem: Problem, slots: Sequence[int]) -> int:
    counts = {p: 0 for p in problem.people}
    for i in slots:
        for p in roster.on_call(i):
            counts[p] += 1
    return max(counts.values(), default=0)


def _coverage(rules: Sequence[Constraint]) -> int:
    return max((r.k for r in rules if isinstance(r, Coverage)), default=0)


@dataclass(frozen=True, slots=True)
class Fair:
    """The fair roster and its largest night share (0 with no night slot)."""

    roster: Roster
    max_nights: int


def generate_fair(
    problem: Problem, rules: Sequence[Constraint], *, budget: ConflictBudget
) -> Fair | Outcome:
    """The roster minimising the most night slots any one person works
    (undecided when ``budget`` runs out before that is proven)."""
    first = generate(problem, rules, budget=budget)
    nights = night_slots(problem)
    if not isinstance(first, Roster):
        return first
    if not nights or not problem.people:
        return Fair(first, 0)
    best, high = first, _max_share(first, problem, nights)
    demand = _coverage(rules) * len(nights)
    low = -(-demand // len(problem.people))
    while low < high:
        middle = (low + high) // 2
        trial = generate(
            problem,
            [*rules, SlotCap(middle, nights, id="night_cap")],
            budget=budget,
            explain=False,
        )
        if isinstance(trial, Undecided):
            return trial
        if isinstance(trial, Roster):
            best, high = trial, _max_share(trial, problem, nights)
        else:
            low = middle + 1
    return Fair(best, high)


@dataclass(frozen=True, slots=True)
class Team:
    """The smallest team that keeps the rules, and its roster."""

    size: int
    people: tuple[int, ...]
    roster: Roster


def smallest_team(
    problem: Problem, rules: Sequence[Constraint], *, budget: ConflictBudget
) -> Team | Outcome:
    """The fewest of ``problem.people`` that can keep ``rules`` (undecided
    when ``budget`` runs out before that is proven)."""
    whole = generate(problem, rules, budget=budget)
    if not isinstance(whole, Roster):
        return whole
    low, high, best = max(1, _coverage(rules)), len(problem.people), whole
    while low < high:
        middle = (low + high) // 2
        trial = generate(
            problem, [*rules, TeamSize(middle)], budget=budget, explain=False
        )
        if isinstance(trial, Undecided):
            return trial
        if isinstance(trial, Roster):
            best, high = trial, middle
        else:
            low = middle + 1
    working = tuple(
        p
        for p in problem.people
        if any(p in best.on_call(i) for i in range(len(problem.slots)))
    )
    return Team(len(working), working, best)


@dataclass(frozen=True, slots=True)
class Summary:
    """One rule set's outcome, reduced to what a comparison reads."""

    feasible: bool
    conflict: tuple[str, ...]
    max_nights: int
    max_slots: int


def summarize(problem: Problem, outcome: Outcome) -> Summary:
    if isinstance(outcome, Roster):
        return Summary(
            True,
            (),
            _max_share(outcome, problem, night_slots(problem)),
            _max_share(outcome, problem, range(len(problem.slots))),
        )
    if isinstance(outcome, Infeasible):
        return Summary(
            False, tuple(r.id for r in outcome.conflict) or outcome.presolve, 0, 0
        )
    return Summary(False, ("undecided",), 0, 0)


def compare(
    problem: Problem,
    first: Sequence[Constraint],
    second: Sequence[Constraint],
    *,
    budget: ConflictBudget,
) -> tuple[Summary, Summary]:
    """Two rule sets on one problem, side by side: each side on half of what
    is left of ``budget``, so one cannot spend the other's."""
    mine = budget.share(2)
    theirs = budget.share(1)
    return (
        summarize(problem, generate(problem, first, budget=mine)),
        summarize(problem, generate(problem, second, budget=theirs)),
    )


for _cls in (Fair, Team, Summary):
    pin_class(_cls)
del _cls

__all__ = [
    "Fair",
    "Summary",
    "Team",
    "compare",
    "generate_fair",
    "night_slots",
    "smallest_team",
    "summarize",
]
