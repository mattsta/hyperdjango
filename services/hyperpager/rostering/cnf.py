"""A CNF formula under construction (plan row E3), for ``hyperdjango.sat``.

Variables are numbered from 1 as they are asked for; a clause is a list of
non-zero literals. Every constraint's clauses are GUARDED by a selector
literal ``g``: the clause ``C`` is added as ``¬g ∨ C``, so assuming ``g``
turns the constraint on, and a refutation's core of assumptions names the
constraints in conflict.

Cardinality is Sinz's sequential counter ("Towards an Optimal CNF Encoding
of Boolean Cardinality Constraints", CP 2005): at most ``k`` of ``n``
literals in O(n·k) clauses and auxiliary variables, arc-consistent under
unit propagation. "At least k of n" is "at most n−k of their negations".

:class:`Size` counts what an encoding WILL hold without building it — the
clause, literal (guards included) and auxiliary-variable counts of
:meth:`Formula.add` / :meth:`Formula.at_most` / :meth:`Formula.at_least` /
:meth:`Formula.exactly`, in closed form (``clause_size``, ``at_most_size``,
``at_least_size``, ``exactly_size``) — so a generator can refuse a problem
whose formula would be too large before it allocates a clause of it.
"""

from collections.abc import Sequence
from dataclasses import dataclass, field

from hyperdjango.immortal import pin_class


@dataclass(slots=True)
class Formula:
    """The clauses so far and the next free variable."""

    clauses: list[list[int]] = field(default_factory=list)
    variables: int = 0

    def new_var(self) -> int:
        self.variables += 1
        return self.variables

    def add(self, clause: Sequence[int], guard: int) -> None:
        """``clause``, active while ``guard`` is assumed."""
        self.clauses.append([-guard, *clause])

    def at_most(self, literals: Sequence[int], k: int, guard: int) -> None:
        """At most ``k`` of ``literals`` true (Sinz's sequential counter)."""
        n = len(literals)
        if k >= n:
            return
        if k == 0:
            for lit in literals:
                self.add([-lit], guard)
            return
        # s[i][j]: at least j+1 of the first i+1 literals are true.
        s = [[self.new_var() for _ in range(k)] for _ in range(n - 1)]
        self.add([-literals[0], s[0][0]], guard)
        for j in range(1, k):
            self.add([-s[0][j]], guard)
        for i in range(1, n - 1):
            self.add([-literals[i], s[i][0]], guard)
            self.add([-s[i - 1][0], s[i][0]], guard)
            for j in range(1, k):
                self.add([-literals[i], -s[i - 1][j - 1], s[i][j]], guard)
                self.add([-s[i - 1][j], s[i][j]], guard)
            self.add([-literals[i], -s[i - 1][k - 1]], guard)
        self.add([-literals[n - 1], -s[n - 2][k - 1]], guard)

    def at_least(self, literals: Sequence[int], k: int, guard: int) -> None:
        """At least ``k`` of ``literals`` true."""
        if k <= 0:
            return
        if k > len(literals):
            self.add([], guard)
            return
        self.at_most([-lit for lit in literals], len(literals) - k, guard)

    def exactly(self, literals: Sequence[int], k: int, guard: int) -> None:
        self.at_least(literals, k, guard)
        self.at_most(literals, k, guard)


@dataclass(frozen=True, slots=True)
class Size:
    """What an encoding holds: clauses, literals (each clause's guard
    included) and the variables it asks for."""

    clauses: int = 0
    literals: int = 0
    variables: int = 0

    def __add__(self, other: Size) -> Size:
        return Size(
            self.clauses + other.clauses,
            self.literals + other.literals,
            self.variables + other.variables,
        )

    def times(self, count: int) -> Size:
        """``count`` copies of this encoding."""
        return Size(self.clauses * count, self.literals * count, self.variables * count)


NOTHING = Size()


def clause_size(width: int, count: int = 1) -> Size:
    """``count`` guarded clauses of ``width`` literals each (:meth:`Formula.add`)."""
    return Size(count, count * (width + 1), 0)


def at_most_size(n: int, k: int) -> Size:
    """What :meth:`Formula.at_most` adds for ``k`` of ``n`` literals."""
    if k >= n:
        return NOTHING
    if k == 0:
        return clause_size(1, n)
    # n ≥ 2 here (1 ≤ k < n). The first literal, the k−1 registers it cannot
    # reach, the n−2 middle literals (two width-2 clauses, k−1 pairs of a
    # width-3 and a width-2 clause, the width-2 overflow), the last literal.
    middle = clause_size(2, 3) + (clause_size(3) + clause_size(2)).times(k - 1)
    return (
        clause_size(2)
        + clause_size(1, k - 1)
        + middle.times(n - 2)
        + clause_size(2)
        + Size(variables=k * (n - 1))
    )


def at_least_size(n: int, k: int) -> Size:
    """What :meth:`Formula.at_least` adds for ``k`` of ``n`` literals."""
    if k <= 0:
        return NOTHING
    if k > n:
        return clause_size(0)
    return at_most_size(n, n - k)


def exactly_size(n: int, k: int) -> Size:
    """What :meth:`Formula.exactly` adds for ``k`` of ``n`` literals."""
    return at_least_size(n, k) + at_most_size(n, k)


pin_class(Formula)
pin_class(Size)

__all__ = [
    "NOTHING",
    "Formula",
    "Size",
    "at_least_size",
    "at_most_size",
    "clause_size",
    "exactly_size",
]
