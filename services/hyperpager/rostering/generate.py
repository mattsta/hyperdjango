"""Generate a roster that keeps every rule, or say which rules cannot all
hold (plan row E4).

    result = generate(problem, [Coverage(1), MaxStreak(3), Cap(5)])
    match result:
        case Roster(): result.on_call(slot)      # who works each slot
        case Infeasible(): result.conflict       # the rules that cannot all hold
        case Undecided(): ...                    # the conflict budget ran out

Every constraint is encoded behind its own selector literal (``Formula.add``
guards), and the solve assumes all of them. When the answer is UNSAT the
solver's core names the selectors it used; the core is then MINIMISED by
deletion — each constraint dropped in turn, kept out when the rest still
refute — so the conflict reported is one where every rule named matters:
remove any one and a roster exists. A presolve refusal (a rule no roster
can meet on its own) is reported before any search, and so is the one
counting argument CDCL search cannot make cheaply — more person-slots
demanded than the caps and absences leave (``capacity_shortfall``).

Two bounds make one request's cost a stated quantity, whatever it asks:

* SIZE — before a clause is built, the formula's size is counted in closed
  form (each constraint's ``size``); a problem whose formula would hold more
  than :data:`MAX_ENCODED_LITERALS` literals is refused
  (:class:`EncodingTooLarge`), naming the count and the ceiling.
* SEARCH — every solve a request makes (the search, each minimisation step,
  every step of a fair-roster or smallest-team search, both sides of a
  comparison) draws its conflict limit from one :class:`ConflictBudget` and is
  charged the whole limit it was granted (the most it may spend — the solver
  does not report less), so the request's total conflicts never pass the
  budget. Shares are deterministic: one input, one answer, on every host.
  A minimisation step that runs out keeps its rule in the conflict, which is
  then reported as not proven minimal (``Infeasible.minimal``).
"""

from collections.abc import Sequence
from dataclasses import dataclass

from hyperdjango.immortal import pin_class
from hyperdjango.sat import DEFAULT_CONFLICT_LIMIT, SatResult, SatStatus, solve
from services.hyperpager.rostering.catalog import (
    Assignment,
    Cap,
    Constraint,
    Coverage,
    Problem,
    Unavailable,
)
from services.hyperpager.rostering.cnf import Formula, Size

MAX_ENCODED_LITERALS = 2**21
"""The most literals (guards included) one generation's formula may hold.

The formula is built as Python lists and copied once into the solver, so its
memory is its size: measured 2026-11-07, 0.93 M literals peaked at 267 MB and
3.5 M at 839 MB. 2^21 admits a month of three shifts a day for a team of
twenty under a coverage, a streak and a cap (0.93 M) and refuses the
encodings that would take a server's memory (a coverage of 100 among 200
people over 1344 slots is ~10^8)."""


@dataclass(frozen=True, slots=True)
class Roster:
    """Who works each slot: ``assigned[i]`` is slot i's people, in order."""

    assigned: tuple[tuple[int, ...], ...]

    def on_call(self, slot: int) -> tuple[int, ...]:
        return self.assigned[slot]


@dataclass(frozen=True, slots=True)
class Infeasible:
    """No roster keeps every rule: ``conflict`` is a set of the rules that
    cannot all hold — minimal (drop any one and a roster exists) when
    ``minimal``, which is False only when the conflict budget ran out before
    every rule in it was tried; ``presolve`` the refusals found before
    searching, when the problem failed there."""

    conflict: tuple[Constraint, ...]
    presolve: tuple[str, ...] = ()
    minimal: bool = True


@dataclass(frozen=True, slots=True)
class Undecided:
    """The conflict budget ran out before an answer; ``conflict_limit`` is
    the budget the request had."""

    conflict_limit: int


class EncodingTooLarge(ValueError):
    """The problem's formula would hold more than :data:`MAX_ENCODED_LITERALS`
    literals — refused before any of it is built."""

    def __init__(self, size: Size, ceiling: int) -> None:
        self.size = size
        self.ceiling = ceiling
        super().__init__(
            f"these people, slots and rules encode to {size.literals} literals "
            f"({size.clauses} clauses); a generation encodes at most {ceiling} — "
            "fewer people, a shorter horizon, fewer handoffs a day or smaller "
            "coverage, caps and streaks"
        )


@dataclass(slots=True)
class ConflictBudget:
    """The conflicts one request may spend across every solve it makes.

    ``grant(parts)`` is a solve's limit (``share(parts)`` a sub-budget): an
    even share of what is left among the ``parts`` solves it is to be spread
    over, charged in full when granted (the solver does not report what it used, so the grant is the
    bound). ``spent`` never passes ``total``; a grant of 0 is a solve that
    cannot run (answered UNKNOWN without starting it)."""

    total: int
    spent: int = 0

    def grant(self, parts: int = 1) -> int:
        limit = (self.total - self.spent) // max(1, parts)
        self.spent += limit
        return limit

    def share(self, parts: int = 1) -> ConflictBudget:
        """A budget of its own for one of ``parts`` pieces of work still to
        come — an even share of what is left, charged here in full — so one
        piece (one side of a comparison) cannot spend another's."""
        return ConflictBudget(self.grant(parts))


def _solve(
    clauses: list[list[int]],
    assumptions: Sequence[int],
    budget: ConflictBudget,
    parts: int,
) -> SatResult:
    limit = budget.grant(parts)
    if limit < 1:
        return SatResult(SatStatus.UNKNOWN)
    return solve(clauses, assumptions, conflict_limit=limit)


type Outcome = Roster | Infeasible | Undecided


@dataclass(frozen=True, slots=True)
class _Encoded:
    clauses: list[list[int]]
    x: Assignment
    guards: tuple[int, ...]
    variables: int


def encoding_size(problem: Problem, constraints: Sequence[Constraint]) -> Size:
    """What :func:`encode` would build, counted without building it."""
    total = Size(variables=len(problem.people) * len(problem.slots) + len(constraints))
    for constraint in constraints:
        total = total + constraint.size(problem)
    return total


def encode(problem: Problem, constraints: Sequence[Constraint]) -> _Encoded:
    """The CNF of ``constraints`` over ``problem``, one guard per constraint.

    Raises:
        EncodingTooLarge: the formula would hold more than
            :data:`MAX_ENCODED_LITERALS` literals (nothing is built).
    """
    size = encoding_size(problem, constraints)
    if size.literals > MAX_ENCODED_LITERALS:
        raise EncodingTooLarge(size, MAX_ENCODED_LITERALS)
    formula = Formula()
    x = {
        (p, i): formula.new_var()
        for p in problem.people
        for i in range(len(problem.slots))
    }
    guards = tuple(formula.new_var() for _ in constraints)
    for constraint, guard in zip(constraints, guards, strict=True):
        constraint.encode(problem, formula, x, guard)
    return _Encoded(formula.clauses, x, guards, formula.variables)


def capacity_shortfall(
    problem: Problem, constraints: Sequence[Constraint]
) -> Infeasible | None:
    """The counting argument a SAT search cannot make: the slots the coverage
    demands (k on call × slots) against the most the people can give (each
    the lesser of their cap and the slots they are not away for). A demand
    past it is infeasible whatever the order — answered here, naming the
    coverage and every cap and absence that bounds the capacity, instead of
    by a search that proves a pigeonhole one case at a time."""
    coverage = [c for c in constraints if isinstance(c, Coverage)]
    if not coverage:
        return None
    slots = len(problem.slots)
    demand = max(c.k for c in coverage) * slots
    bound: list[Constraint] = []
    capacity = 0
    for person in problem.people:
        caps = [
            c for c in constraints if isinstance(c, Cap) and c.person in (None, person)
        ]
        away = [
            c for c in constraints if isinstance(c, Unavailable) and c.person == person
        ]
        free = slots - len({i for c in away for i in c.slots})
        limit = min([free, *(c.c for c in caps)])
        if limit < slots:
            bound += [c for c in (*caps, *away) if c not in bound]
        capacity += limit
    if demand <= capacity:
        return None
    return Infeasible(
        (max(coverage, key=_coverage_k), *bound),
        (
            f"the coverage asks for {demand} person-slots; the people can give at "
            f"most {capacity}",
        ),
    )


def _coverage_k(coverage: Coverage) -> int:
    return coverage.k


def generate(
    problem: Problem,
    constraints: Sequence[Constraint],
    *,
    budget: ConflictBudget | None = None,
    explain: bool = True,
) -> Outcome:
    """A roster keeping every one of ``constraints``, or why none exists.

    The search takes half of what is left of ``budget`` (a fresh one of
    ``DEFAULT_CONFLICT_LIMIT`` when None), leaving the rest for minimising a
    conflict and for the caller's later solves. ``explain=False`` (a search
    step that needs only "is there a roster") answers an infeasible problem
    with the solver's core unminimised (``minimal`` False), spending nothing
    more.

    Raises:
        EncodingTooLarge: the formula would be too large to build.
    """
    spend = ConflictBudget(DEFAULT_CONFLICT_LIMIT) if budget is None else budget
    refused = tuple(reason for c in constraints for reason in c.presolve(problem))
    if refused:
        return Infeasible((), refused)
    short = capacity_shortfall(problem, constraints)
    if short is not None:
        return short
    encoded = encode(problem, constraints)
    answer = _solve(encoded.clauses, encoded.guards, spend, 2)
    if answer.status is SatStatus.UNKNOWN:
        return Undecided(spend.total)
    if answer.status is SatStatus.SAT:
        return Roster(
            tuple(
                tuple(p for p in problem.people if answer.value(encoded.x[(p, i)]))
                for i in range(len(problem.slots))
            )
        )
    index = {guard: n for n, guard in enumerate(encoded.guards)}
    core = [index[g] for g in answer.core]
    if not explain:
        return Infeasible(tuple(constraints[n] for n in sorted(core)), minimal=False)
    # Deletion-based minimisation: drop each, keep it out if the rest refute.
    # Each step gets an even share of what is left among the steps to come;
    # a step that runs out keeps its rule, and the conflict is not proven
    # minimal.
    kept = list(core)
    minimal = True
    for step, candidate in enumerate(core):
        trial = [g for g in kept if g != candidate]
        retry = _solve(
            encoded.clauses,
            [encoded.guards[n] for n in trial],
            spend,
            len(core) - step,
        )
        if retry.status is SatStatus.UNSAT:
            kept = trial
        elif retry.status is SatStatus.UNKNOWN:
            minimal = False
    return Infeasible(tuple(constraints[n] for n in sorted(kept)), minimal=minimal)


for _cls in (Roster, Infeasible, Undecided, _Encoded, ConflictBudget):
    pin_class(_cls)
del _cls

__all__ = [
    "MAX_ENCODED_LITERALS",
    "ConflictBudget",
    "EncodingTooLarge",
    "Infeasible",
    "Outcome",
    "Roster",
    "Undecided",
    "capacity_shortfall",
    "encode",
    "encoding_size",
    "generate",
]
