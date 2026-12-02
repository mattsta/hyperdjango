#!/usr/bin/env python3
# hyper-test: unit
"""The SAT solver (``hyperdjango.sat``, the vendored CaDiCaL) — plan row E2.

What this proves:

* on every small formula Hypothesis draws (≤ 8 variables, ≤ 24 clauses,
  assumptions over them), the answer agrees with exhaustive enumeration: SAT
  exactly when some assignment satisfies every clause and every assumption,
  the model then satisfies them all, and an UNSAT core is a subset of the
  assumptions under which the clauses are still unsatisfiable;
* the answer is deterministic (one input, one model);
* a conflict limit too small for a hard formula (the pigeonhole of 9 into 8)
  answers UNKNOWN, a sufficient one UNSAT — never a guess;
* hostile input is refused by name and never read as another clause: a 0
  literal, a variable past 2^22, an int past the machine word, a bool or a
  str literal, a container that is not a list, a clause past 2^16 literals,
  a conflict limit outside 1..2^31-1;
* eight threads solve at once, each its own answer (the solve releases the
  GIL; nothing is shared between calls).

Peak RSS: 884 MB measured (the highest-variable case: a solver and a model
of 2^22 variables — the bound itself, proved one-over by its refusal).
"""

import itertools

from hyperdjango._hyperdjango_native import _sat_solve
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.sat import SatStatus, solve
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.threadstart import platform_thread

MAX_VARS = 1 << 22


def satisfied(clauses: list[list[int]], assignment: dict[int, bool]) -> bool:
    return all(
        any(assignment[abs(lit)] == (lit > 0) for lit in clause) for clause in clauses
    )


def brute_force(
    clauses: list[list[int]], assumptions: list[int], variables: int
) -> bool:
    for values in itertools.product((False, True), repeat=variables):
        assignment = {v + 1: values[v] for v in range(variables)}
        if satisfied(clauses, assignment) and all(
            assignment[abs(a)] == (a > 0) for a in assumptions
        ):
            return True
    return False


def pigeonhole(holes: int) -> list[list[int]]:
    """holes + 1 pigeons into ``holes`` holes: unsatisfiable, and hard."""
    pigeons = holes + 1

    def var(p: int, h: int) -> int:
        return p * holes + h + 1

    clauses = [[var(p, h) for h in range(holes)] for p in range(pigeons)]
    for h in range(holes):
        for p, q in itertools.combinations(range(pigeons), 2):
            clauses.append([-var(p, h), -var(q, h)])
    return clauses


literals = st.integers(min_value=1, max_value=8).flatmap(
    lambda v: st.sampled_from((v, -v))
)
formulas = st.tuples(
    st.lists(st.lists(literals, min_size=1, max_size=4), max_size=24),
    st.lists(literals, max_size=4),
)


def test_agrees_with_enumeration() -> None:
    print("\n── Agreement with exhaustive enumeration ──")
    seen = {"sat": 0, "unsat": 0}

    @given(formulas)
    @settings(
        max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow]
    )
    def agree(formula: tuple[list[list[int]], list[int]]) -> None:
        clauses, assumptions = formula
        result = solve(clauses, assumptions)
        expected = brute_force(clauses, assumptions, 8)
        assert result.status is (SatStatus.SAT if expected else SatStatus.UNSAT), (
            formula
        )
        if result.status is SatStatus.SAT:
            seen["sat"] += 1
            assignment = {abs(lit): lit > 0 for lit in result.model}
            assignment |= {v: True for v in range(1, 9) if v not in assignment}
            assert satisfied(clauses, assignment), (formula, result)
            assert all(assignment[abs(a)] == (a > 0) for a in assumptions), (
                formula,
                result,
            )
        else:
            seen["unsat"] += 1
            assert set(result.core) <= set(assumptions), (formula, result)
            assert not brute_force(clauses, list(result.core), 8), (formula, result)

    agree()
    check(
        "every drawn formula: SAT exactly when enumeration finds one, the model "
        "satisfies, the core alone still refutes",
        seen["sat"] > 0 and seen["unsat"] > 0,
        repr(seen),
    )


def test_determinism_and_limits() -> None:
    print("\n── Determinism and the conflict limit ──")
    formula = [[1, 2, 3], [-1, -2], [-2, -3], [2, 4], [-4, 5]]
    check(
        "one input, one model",
        solve(formula).model == solve(formula).model,
    )
    hard = pigeonhole(8)
    check(
        "a conflict limit too small for the pigeonhole of 9 into 8 answers UNKNOWN",
        solve(hard, conflict_limit=1).status is SatStatus.UNKNOWN,
    )
    check(
        "…and a sufficient one UNSAT",
        solve(hard, conflict_limit=10_000_000).status is SatStatus.UNSAT,
    )
    empty = solve([[]])
    check(
        "an empty clause is UNSAT with an empty core",
        empty.status is SatStatus.UNSAT and empty.core == (),
    )
    model = solve([[1], [-2]])
    check(
        "the model reads variable by variable",
        model.value(1) is True and model.value(2) is False,
    )


def refused(call, kind: type[Exception]) -> bool:
    try:
        call()
    except kind:
        return True
    return False


def test_hostile_input() -> None:
    print("\n── Hostile input is refused by name ──")
    cases = {
        "a 0 literal": (lambda: _sat_solve([[1, 0, 2]], [], 10), ValueError),
        "a variable past 2^22": (
            lambda: _sat_solve([[MAX_VARS + 1]], [], 10),
            ValueError,
        ),
        "an int past the word": (lambda: _sat_solve([[2**80]], [], 10), ValueError),
        "a bool literal": (lambda: _sat_solve([[True]], [], 10), TypeError),
        "a str literal": (lambda: _sat_solve([["1"]], [], 10), TypeError),
        "clauses not a list": (lambda: _sat_solve(((1,),), [], 10), TypeError),
        "a clause not a list": (lambda: _sat_solve([(1, 2)], [], 10), TypeError),
        "assumptions not a list": (lambda: _sat_solve([[1]], (1,), 10), TypeError),
        "a 0 assumption": (lambda: _sat_solve([[1]], [0], 10), ValueError),
        "a clause past 2^16 literals": (
            lambda: _sat_solve([list(range(1, (1 << 16) + 2))], [], 10),
            ValueError,
        ),
        "a conflict limit of 0": (lambda: _sat_solve([[1]], [], 0), ValueError),
        "a negative conflict limit": (lambda: _sat_solve([[1]], [], -5), ValueError),
        "a conflict limit past 2^31-1": (
            lambda: _sat_solve([[1]], [], 2**31),
            ValueError,
        ),
    }
    found = {name: refused(call, kind) for name, (call, kind) in cases.items()}
    check(
        "refused: " + ", ".join(cases),
        all(found.values()),
        repr({k: v for k, v in found.items() if not v}),
    )
    edge = solve([[MAX_VARS]])
    check(
        "the highest variable is accepted",
        edge.status is SatStatus.SAT
        and len(edge.model) == MAX_VARS
        and edge.value(MAX_VARS),
    )


def test_threads() -> None:
    print("\n── Eight threads solve at once ──")
    results: dict[int, SatStatus] = {}

    def worker(index: int) -> None:
        formula = pigeonhole(6) if index % 2 else [[1, 2], [-1], [index + 3]]
        results[index] = solve(formula, conflict_limit=10_000_000).status

    def bound(index: int):
        def run() -> None:
            worker(index)

        return run

    threads = [platform_thread(bound(i), name=f"sat-{i}") for i in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(
        "each thread its own answer: the pigeonholes UNSAT, the others SAT",
        all(
            results[i] is (SatStatus.UNSAT if i % 2 else SatStatus.SAT)
            for i in range(8)
        ),
        repr(results),
    )


def main() -> bool:
    test_agrees_with_enumeration()
    test_determinism_and_limits()
    test_hostile_input()
    test_threads()
    return finish()


if __name__ == "__main__":
    run_main(main)
