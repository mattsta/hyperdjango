#!/usr/bin/env python3
# hyper-test: unit
"""The rostering catalog and generator (plan rows E3, E4).

What this proves:

* for every constraint kind, on every small problem Hypothesis draws (up to
  8 assignment variables, random night and weekend flags, random
  parameters), the CNF encoding accepts EXACTLY the assignments the
  reference checker accepts — each of the 2^n assignments is fixed by
  assumptions and solved, and SAT must equal "no violation";
* the generator's roster keeps every rule it was given (checked by the
  reference checkers, not by the encoding);
* an infeasible rule set is answered with a MINIMAL conflict: the rules
  named cannot all hold, and dropping any one of them leaves a roster; a
  rule no roster can meet on its own is refused in presolve, before search;
* the same problem gives the same roster;
* a schedule's horizon is cut at its handoffs in its zone (a fall-back day's
  night slot is 13 hours), night and weekend slots are flagged by local
  time, and a roster's runs are exact shifts (row E4);
* generated instances with known answers agree (a roster under streak and
  rest rules; infeasible when a cap is below the demand, the conflict being
  coverage and the cap) — their times recorded, never bounded;
* a request's cost is bounded: each constraint's closed-form ``size`` equals
  what its encoding adds (clauses, literals, variables — on every small
  problem Hypothesis draws and on medium ones that reach every branch of the
  counter); a problem past ``MAX_ENCODED_LITERALS`` is refused before a
  clause is built; every solve of a fair-roster, smallest-team or what-if
  search and of a minimisation draws on one ``ConflictBudget`` that is never
  overspent, and a search step that runs out of it ends the search
  undecided — never read as "no roster".

Peak RSS: 183 MB measured (the 84-slot generated instances).
"""

import itertools
import time
from dataclasses import dataclass, field
from datetime import date

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.clock import utc_now
from hyperdjango.sat import SatStatus, solve
from hyperdjango.testkit import check, finish, run_main
from services.hyperpager.rostering import generate as generate_module
from services.hyperpager.rostering.advise import (
    Fair,
    Team,
    compare,
    generate_fair,
    smallest_team,
)
from services.hyperpager.rostering.catalog import (
    Cap,
    Coverage,
    MaxStreak,
    Problem,
    RestAfterNights,
    Slot,
    SlotCap,
    TeamSize,
    Unavailable,
    WeekendCap,
)
from services.hyperpager.rostering.generate import (
    MAX_ENCODED_LITERALS,
    ConflictBudget,
    EncodingTooLarge,
    Infeasible,
    Roster,
    Undecided,
    encode,
    encoding_size,
    generate,
)
from services.hyperpager.rostering.schedule import shifts_of, slots_for

START = utc_now()


def problem(people: int, flags: list[tuple[bool, bool]]) -> Problem:
    return Problem(
        tuple(range(1, people + 1)),
        tuple(Slot(START, START, night=n, weekend=w) for n, w in flags),
    )


def accepts_exactly(constraint, prob: Problem) -> bool:
    """The encoding is SAT for an assignment exactly when check() finds nothing."""
    encoded = encode(prob, [constraint])
    keys = list(encoded.x)
    for values in itertools.product((False, True), repeat=len(keys)):
        works = dict(zip(keys, values, strict=True))
        fixed = [encoded.x[k] if works[k] else -encoded.x[k] for k in keys]
        sat = solve(encoded.clauses, [*encoded.guards, *fixed]).status is SatStatus.SAT
        if sat != (constraint.check(prob, works) == []):
            return False
    return True


shapes = st.integers(min_value=1, max_value=2).flatmap(
    lambda people: st.tuples(
        st.just(people),
        st.lists(
            st.tuples(st.booleans(), st.booleans()),
            min_size=1,
            max_size=8 // people,
        ),
    )
)


def kinds(people: int, slots: int):
    return st.one_of(
        st.integers(min_value=0, max_value=people).map(Coverage),
        st.integers(min_value=1, max_value=slots).map(MaxStreak),
        st.tuples(
            st.integers(min_value=1, max_value=slots),
            st.integers(min_value=0, max_value=slots),
        ).map(lambda rd: RestAfterNights(rd[0], rd[1])),
        st.integers(min_value=0, max_value=slots).map(WeekendCap),
        st.lists(st.integers(min_value=0, max_value=slots - 1), unique=True).map(
            lambda away: Unavailable(1, tuple(away))
        ),
        st.integers(min_value=0, max_value=slots).map(Cap),
        st.integers(min_value=0, max_value=slots).map(lambda c: Cap(c, person=1)),
        st.tuples(
            st.integers(min_value=0, max_value=slots),
            st.lists(st.integers(min_value=0, max_value=slots - 1), unique=True),
        ).map(lambda cs: SlotCap(cs[0], tuple(cs[1]))),
        st.integers(min_value=0, max_value=people).map(TeamSize),
    )


def test_encodings_accept_the_checkers_language() -> None:
    print("\n── Every encoding accepts exactly what its checker accepts ──")
    seen: set[str] = set()

    @given(shapes.flatmap(lambda s: st.tuples(st.just(s), kinds(s[0], len(s[1])))))
    @settings(
        max_examples=250, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    def agree(drawn) -> None:
        (people, flags), constraint = drawn
        seen.add(type(constraint).__name__)
        prob = problem(people, flags)
        assert accepts_exactly(constraint, prob), (constraint, prob)

    agree()
    check(
        "each kind's encoding is SAT for an assignment exactly when its "
        "reference checker finds no violation",
        seen
        >= {
            "SlotCap",
            "TeamSize",
            "Coverage",
            "MaxStreak",
            "RestAfterNights",
            "WeekendCap",
            "Unavailable",
            "Cap",
        },
        repr(sorted(seen)),
    )


def counted(prob: Problem, constraints) -> tuple[int, int, int]:
    """What ``encode`` actually built: clauses, literals, variables."""
    encoded = encode(prob, constraints)
    return (
        len(encoded.clauses),
        sum(len(c) for c in encoded.clauses),
        encoded.variables,
    )


def estimated(prob: Problem, constraints) -> tuple[int, int, int]:
    size = encoding_size(prob, constraints)
    return size.clauses, size.literals, size.variables


def test_sizes_are_exact() -> None:
    print("\n── A formula's size is known before it is built ──")

    @given(shapes.flatmap(lambda s: st.tuples(st.just(s), kinds(s[0], len(s[1])))))
    @settings(
        max_examples=250, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    def agree(drawn) -> None:
        (people, flags), constraint = drawn
        prob = problem(people, flags)
        assert estimated(prob, [constraint]) == counted(prob, [constraint]), (
            constraint,
            prob,
        )

    agree()
    medium = problem(7, [(i % 4 >= 2, (i // 6) % 7 >= 5) for i in range(40)])
    rules = [
        Coverage(3),
        MaxStreak(5),
        RestAfterNights(2, 3),
        WeekendCap(4),
        Unavailable(2, (0, 5, 9)),
        Cap(11),
        Cap(6, person=3),
        SlotCap(4, tuple(range(0, 40, 3))),
        TeamSize(5),
    ]
    check(
        "each kind's closed-form size is what its encoding adds — on every "
        "small problem drawn, and on a medium one reaching every branch of the "
        "counter (one constraint at a time and all together)",
        all(estimated(medium, [r]) == counted(medium, [r]) for r in rules)
        and estimated(medium, rules) == counted(medium, rules),
        repr([(r, estimated(medium, [r]), counted(medium, [r])) for r in rules]),
    )
    huge = problem(200, [(False, False)] * (56 * 24))
    refusal = ""
    try:
        generate(huge, [Coverage(100)])
    except EncodingTooLarge as exc:
        refusal = str(exc)
    check(
        f"200 people × 1344 slots under a coverage of 100 is refused before a "
        f"clause is built — past the {MAX_ENCODED_LITERALS}-literal ceiling, "
        "naming both",
        str(MAX_ENCODED_LITERALS) in refusal
        and encoding_size(huge, [Coverage(100)]).literals > 10**8,
        refusal,
    )
    capped = problem(200, [(False, False)] * 1344)
    refusal = ""
    try:
        encode(capped, [Cap(672)])
    except EncodingTooLarge as exc:
        refusal = str(exc)
    check("a cap of 672 over 1344 slots for 200 people: refused", refusal != "")


@dataclass(slots=True)
class Limits:
    """The conflict limit of every native solve made while installed."""

    granted: list[int] = field(default_factory=list)

    def solve(self, clauses, assumptions=(), *, conflict_limit: int):
        self.granted.append(conflict_limit)
        return solve(clauses, assumptions, conflict_limit=conflict_limit)


def recorded(run) -> tuple[object, list[int]]:
    """``run()``'s answer and the limits of the solves it made: the
    generator's one use of the solver is replaced by a recorder for the
    call (module attribute — the generator imports ``solve`` by name)."""
    limits = Limits()
    generate_module.solve = limits.solve
    try:
        return run(), limits.granted
    finally:
        generate_module.solve = solve


def test_budget() -> None:
    print("\n── One conflict budget per request ──")
    # Person 1 is away for slots 0..9, person 2 for 10..20, each slot its own
    # rule: the capacity is exactly the demand, so only a search refutes it
    # under a streak of one — and the core holds many guarded absences.
    two = problem(2, [(False, False)] * 21)
    away = [Unavailable(1, (i,)) for i in range(10)] + [
        Unavailable(2, (i,)) for i in range(10, 21)
    ]
    rules = [Coverage(1), MaxStreak(1), *away]
    budget = ConflictBudget(50_000)
    blocked, granted = recorded(lambda: generate(two, rules, budget=budget))
    check(
        "a minimisation over many guarded rules: every step's limit is drawn "
        "from the one budget, their sum never past it (each step used to get "
        "the whole limit again)",
        isinstance(blocked, Infeasible)
        and len(granted) > 3
        and sum(granted) <= budget.total
        and budget.spent <= budget.total,
        repr((blocked, granted, budget)),
    )
    week = problem(4, [(i % 3 == 2, i >= 15) for i in range(21)])
    plain = [Coverage(1), MaxStreak(2)]
    shared = ConflictBudget(100_000)
    _, compared = recorded(
        lambda: (
            smallest_team(week, plain, budget=shared.share(2)),
            compare(week, plain, [*plain, MaxStreak(1), Cap(5)], budget=shared),
        )
    )
    fair_budget = ConflictBudget(100_000)
    _, fair = recorded(lambda: generate_fair(week, plain, budget=fair_budget))
    check(
        "a smallest-team search, a what-if and a fair-roster search: the sum of "
        "every solve's limit is at most the request's budget",
        sum(compared) <= shared.total and sum(fair) <= fair_budget.total,
        repr((compared, fair)),
    )
    tiny = ConflictBudget(2)
    team = smallest_team(week, plain, budget=tiny)
    check(
        "a smallest-team search whose budget runs out is undecided — a step "
        "it could not run is never read as 'no roster' (which would answer "
        "the whole team)",
        isinstance(team, Undecided) and tiny.spent <= tiny.total,
        repr((team, tiny)),
    )
    # One conflict for the search, one left to spread over the core's steps:
    # all but the last get nothing and cannot run.
    starved = ConflictBudget(2)
    outcome = generate(two, rules, budget=starved)
    check(
        "a conflict whose minimisation ran out of budget still names rules "
        "that cannot all hold, and says it is not proven minimal (or the "
        "search itself is undecided)",
        (isinstance(outcome, Infeasible) and not outcome.minimal)
        or isinstance(outcome, Undecided),
        repr(outcome),
    )


def test_generator() -> None:
    print("\n── The generator ──")
    week = problem(
        3,
        [
            (i % 3 == 2, i >= 15) for i in range(21)
        ],  # three shifts a day, weekend last two days
    )
    rules = [Coverage(1), MaxStreak(2), RestAfterNights(1, 2), WeekendCap(3), Cap(8)]
    found = generate(week, rules)
    works = (
        {
            (p, i): p in found.on_call(i)
            for p in week.people
            for i in range(len(week.slots))
        }
        if isinstance(found, Roster)
        else {}
    )
    check(
        "a roster that keeps every rule, by the reference checkers",
        isinstance(found, Roster) and all(r.check(week, works) == [] for r in rules),
        repr(found),
    )
    check(
        "the same problem, the same roster",
        generate(week, rules) == found,
    )
    two = problem(2, [(False, False), (False, False)])
    conflict = generate(two, [Coverage(2), MaxStreak(1), WeekendCap(5)])
    named = conflict.conflict if isinstance(conflict, Infeasible) else ()
    minimal = all(
        isinstance(generate(two, [r for r in named if r is not dropped]), Roster)
        for dropped in named
    )
    check(
        "an infeasible set names a minimal conflict: everyone on both slots "
        "against a streak of one — the weekend cap is not in it, and dropping "
        "either named rule leaves a roster",
        isinstance(conflict, Infeasible)
        and {type(r).__name__ for r in named} == {"Coverage", "MaxStreak"}
        and minimal,
        repr(conflict),
    )
    refused = generate(two, [Coverage(3)])
    check(
        "a rule no roster can meet is refused in presolve, before search",
        isinstance(refused, Infeasible)
        and refused.conflict == ()
        and "only 2 people" in refused.presolve[0],
        repr(refused),
    )


def test_schedule_slots() -> None:
    print("\n── Slots cut from a schedule's handoffs (row E4) ──")
    # Europe/Berlin falls back on Sunday 2026-10-25: that day is 25 hours.
    slots = slots_for("Europe/Berlin", (480, 1200), date(2026, 10, 24), days=2)
    lengths = [(s.end - s.start).total_seconds() / 3600 for s in slots]
    check(
        "two local days of handoffs at 08:00 and 20:00 are four slots; the night "
        "slot across the fall-back is 13 hours, the others 12",
        lengths == [12.0, 13.0, 12.0, 12.0],
        repr(lengths),
    )
    check(
        "night slots are the ones covering 00:00–06:00 local; weekend slots "
        "start on a local Saturday or Sunday",
        [s.night for s in slots] == [False, True, False, True]
        and [s.weekend for s in slots] == [True, True, True, True],
        repr([(s.night, s.weekend) for s in slots]),
    )
    roster = Roster(((1,), (1,), (2,), (1,)))
    check(
        "a roster's runs are one shift per run of consecutive slots",
        [(s.user_id, s.start, s.end) for s in shifts_of(roster, slots)]
        == [
            (1, slots[0].start, slots[1].end),
            (2, slots[2].start, slots[2].end),
            (1, slots[3].start, slots[3].end),
        ],
    )
    refusals = []
    for bad in ((), (2000,), (-1,)):
        try:
            slots_for("UTC", bad, date(2026, 11, 2), days=1)
        except ValueError:
            refusals.append(bad)
    try:
        slots_for("UTC", (0,), date(2026, 11, 2), days=0)
    except ValueError:
        refusals.append("days")
    check(
        "no handoff, a minute outside the day, a zero horizon: refused",
        len(refusals) == 4,
    )


def test_bench() -> None:
    """Generated instances with known answers: a team of n covering three
    shifts a day for four weeks under a streak and a rest rule is a roster;
    the same with a per-person cap below the demand is infeasible. Times are
    recorded, never bounded."""
    print("\n── Generated instances (times recorded) ──")
    for people in (4, 6, 8):
        prob = problem(people, [(i % 3 == 2, (i // 3) % 7 >= 5) for i in range(84)])
        feasible = [
            Coverage(1),
            MaxStreak(2),
            RestAfterNights(1, 2),
            Cap(84 // people + 3),
        ]
        starved = [Coverage(1), Cap(84 // people - 1)]
        started = time.perf_counter()
        sat = generate(prob, feasible)
        unsat = generate(prob, starved)
        took = time.perf_counter() - started
        check(
            f"{people} people, 84 slots: a roster under the rules, infeasible when the "
            f"cap is below the demand ({took * 1000:.0f} ms both)",
            isinstance(sat, Roster)
            and isinstance(unsat, Infeasible)
            and {type(r).__name__ for r in unsat.conflict} == {"Coverage", "Cap"},
            repr((type(sat).__name__, type(unsat).__name__)),
        )


def best_by_enumeration(prob: Problem, rules, measure) -> int | None:
    """The smallest ``measure`` over every assignment keeping ``rules``."""
    keys = [(p, i) for p in prob.people for i in range(len(prob.slots))]
    best = None
    for values in itertools.product((False, True), repeat=len(keys)):
        works = dict(zip(keys, values, strict=True))
        if all(r.check(prob, works) == [] for r in rules):
            value = measure(works)
            best = value if best is None else min(best, value)
    return best


def test_fair_and_team() -> None:
    print("\n── Fair rosters and the smallest team (rows E5, E6) ──")
    prob = problem(3, [(True, False), (False, False), (True, False), (True, False)])
    rules = [Coverage(1), MaxStreak(2)]
    nights = [i for i, s in enumerate(prob.slots) if s.night]

    def max_nights(works) -> int:
        return max(sum(works[(p, i)] for i in nights) for p in prob.people)

    def team(works) -> int:
        return sum(
            any(works[(p, i)] for i in range(len(prob.slots))) for p in prob.people
        )

    fair = generate_fair(prob, rules, budget=ConflictBudget(100_000))
    smallest = smallest_team(prob, rules, budget=ConflictBudget(100_000))
    check(
        "the fair roster's largest night share is the least any rule-keeping "
        "assignment has (exhaustive enumeration), and it keeps the rules",
        isinstance(fair, Fair)
        and fair.max_nights == best_by_enumeration(prob, rules, max_nights),
        repr(fair),
    )
    check(
        "the smallest team is the fewest people any rule-keeping assignment uses",
        isinstance(smallest, Team)
        and smallest.size == best_by_enumeration(prob, rules, team),
        repr(smallest),
    )
    loose, tight = compare(
        prob, rules, [*rules, Cap(1)], budget=ConflictBudget(100_000)
    )
    check(
        "a what-if: the rules as they are can hold; capped at one slot each, "
        "three people cannot cover four slots — the conflict named",
        loose.feasible and not tight.feasible and "cap" in tight.conflict,
        repr((loose, tight)),
    )


def main() -> bool:
    test_encodings_accept_the_checkers_language()
    test_generator()
    test_fair_and_team()
    test_sizes_are_exact()
    test_budget()
    test_schedule_slots()
    test_bench()
    return finish()


if __name__ == "__main__":
    run_main(main)
