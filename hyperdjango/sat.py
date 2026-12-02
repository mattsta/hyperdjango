"""SAT solving — the vendored CaDiCaL solver, in process.

    from hyperdjango.sat import SatStatus, solve

    # (x1 ∨ x2) ∧ ¬x1
    result = solve([[1, 2], [-1]])
    result.status            # SatStatus.SAT
    result.value(2)          # True

    # Why not: assume x1 and x2 under (¬x1 ∨ ¬x2)
    result = solve([[-1, -2]], assumptions=[1, 2, 3])
    result.status            # SatStatus.UNSAT
    result.core              # (1, 2) — the assumptions the refutation used

A formula is clauses in conjunctive normal form: each clause a sequence of
non-zero literals, ``v`` or ``-v`` for variable ``v ≥ 1``. ``assumptions``
are literals taken as true for this solve only; when the formula is
unsatisfiable under them, ``core`` is the subset the refutation used — the
way a generator names the rules in conflict (guard each rule's clauses with
a selector literal and assume the selectors). ``conflict_limit`` bounds the
search deterministically (one input, one answer, on every host): past it the
answer is ``UNKNOWN``, never a guess.

Every call is a fresh solver, and the solve runs with the GIL released, so
threads solve in parallel. Input is bounded — at most 2^22 variables and
clauses, 2^25 literals in all, 2^16 in one clause, 2^16 assumptions — and a
literal of 0, a variable past the bound or a non-int is refused by name
(``ValueError`` / ``TypeError``), never read as some other clause.
"""

from collections.abc import Sequence
from dataclasses import dataclass

from hyperdjango._hyperdjango_native import _sat_solve
from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class

DEFAULT_CONFLICT_LIMIT = 1_000_000
"""The conflicts a solve may spend unless the caller says otherwise."""


class SatStatus(Enum):
    """What a solve found."""

    SAT = 10
    UNSAT = 20
    UNKNOWN = 0


@dataclass(frozen=True, slots=True)
class SatResult:
    """A solve's answer.

    ``model`` (SAT): one literal per variable 1..n — ``v`` true, ``-v``
    false. ``core`` (UNSAT): the assumptions the refutation used, empty when
    the clauses alone are unsatisfiable. Both are empty for UNKNOWN.
    """

    status: SatStatus
    model: tuple[int, ...] = ()
    core: tuple[int, ...] = ()

    def value(self, variable: int) -> bool:
        """Whether ``variable`` is true in the model (SAT only).

        Raises:
            ValueError: no model (UNSAT or UNKNOWN), or a variable outside it.
        """
        if self.status is not SatStatus.SAT:
            raise ValueError(f"a {self.status.name} answer has no model")
        if not 1 <= variable <= len(self.model):
            raise ValueError(
                f"variable {variable} is not in the model 1..{len(self.model)}"
            )
        return self.model[variable - 1] > 0


def solve(
    clauses: Sequence[Sequence[int]],
    assumptions: Sequence[int] = (),
    *,
    conflict_limit: int = DEFAULT_CONFLICT_LIMIT,
) -> SatResult:
    """Solve ``clauses`` under ``assumptions`` (module docstring)."""
    status, literals = _sat_solve(
        [list(clause) for clause in clauses], list(assumptions), conflict_limit
    )
    found = SatStatus(status)
    if found is SatStatus.SAT:
        return SatResult(found, model=tuple(literals))
    if found is SatStatus.UNSAT:
        return SatResult(found, core=tuple(literals))
    return SatResult(found)


pin_class(SatResult)

__all__ = ["DEFAULT_CONFLICT_LIMIT", "SatResult", "SatStatus", "solve"]
