"""Time ranges over a row's own columns — one spelling for constraints and queries.

A row that holds a lifetime holds it as columns: a start, and an end that may
be unset (the thing is still open) or may be spread over several columns (a
status that ends when someone ends it OR when it expires, whichever comes
first). :class:`TsTzRange` names those columns once and renders the PostgreSQL
``tstzrange`` they describe, so the exclusion constraint that keeps two
lifetimes of one thing from overlapping (``hyperdjango.constraints.Exclude``)
and the query that asks which lifetime contains an instant
(``qs.filter(TsTzRange(...).contains(at))``) read the SAME expression. That is
also what lets the query use the constraint's GiST index: PostgreSQL matches an
index expression to a query expression by its structure.

The range is ``[start, end)`` by default — an instant equal to the end is
already outside, which is what makes a replacement that ends one interval at
``t`` and starts the next at ``t`` a hand-off rather than an overlap.

Two rules make the expression total, so a row can never make it raise:

* The end is the earliest of the end columns that is set; none set means the
  range is open (unbounded above).
* An end before the start is clamped to the start: the range is empty — the
  thing never held — rather than an error. A status recorded with an expiry
  already in the past is such a row, and it must neither fail to insert nor
  overlap anything.

Column names are validated as bare identifiers when the range is built and
checked against the model's columns where it is used (a constraint at class
creation, a filter when the filter is added), so no text reaches SQL that was
not a column name.
"""

from dataclasses import dataclass
from datetime import datetime

from hyperdjango.sqlident import qi, validate_identifier

__all__ = [
    "RangeCondition",
    "TsTzRange",
]

# The bound spellings tstzrange() accepts. Anything else is refused rather than
# interpolated: the bounds are written into SQL text.
_BOUNDS = frozenset({"[)", "[]", "(]", "()"})


@dataclass(frozen=True, slots=True)
class TsTzRange:
    """``tstzrange(start, <earliest set end>, bounds)`` over a row's columns.

    ``end`` is one column name or a tuple of them; the range ends at the
    earliest one that is set and is open when none is.
    """

    start: str
    end: str | tuple[str, ...]
    bounds: str = "[)"

    def __post_init__(self) -> None:
        validate_identifier(self.start, kind="column", source="TsTzRange")
        for column in self.end_columns:
            validate_identifier(column, kind="column", source="TsTzRange")
        if not self.end_columns:
            raise ValueError("TsTzRange: end must name at least one column")
        if self.bounds not in _BOUNDS:
            raise ValueError(
                f"TsTzRange: bounds {self.bounds!r} is not one of {sorted(_BOUNDS)}"
            )

    @property
    def end_columns(self) -> tuple[str, ...]:
        return (self.end,) if isinstance(self.end, str) else tuple(self.end)

    @property
    def columns(self) -> tuple[str, ...]:
        """Every column the range reads."""
        return (self.start, *self.end_columns)

    def sql(self, table: str | None = None) -> str:
        """The ``tstzrange(...)`` expression, columns optionally table-qualified."""

        def col(name: str) -> str:
            return f"{qi(table)}.{qi(name)}" if table else qi(name)

        start = col(self.start)
        ends = [col(name) for name in self.end_columns]
        if len(ends) == 1:
            earliest = ends[0]
            any_set = f"{earliest} IS NULL"
        else:
            earliest = f"LEAST({', '.join(ends)})"
            any_set = f"COALESCE({', '.join(ends)}) IS NULL"
        upper = f"CASE WHEN {any_set} THEN NULL ELSE GREATEST({start}, {earliest}) END"
        return f"tstzrange({start}, {upper}, '{self.bounds}')"

    def contains(self, at: datetime) -> RangeCondition:
        """The rows whose range contains the instant ``at``."""
        return RangeCondition(self, "@>", (at,))

    def overlaps(self, start: datetime | None, end: datetime | None) -> RangeCondition:
        """The rows whose range shares an instant with ``[start, end)``.

        ``None`` for either bound leaves that side unbounded.
        """
        return RangeCondition(self, "&&", (start, end))


@dataclass(frozen=True, slots=True)
class RangeCondition:
    """A WHERE condition over a :class:`TsTzRange`, given to ``filter()`` or
    ``exclude()`` as a positional argument."""

    span: TsTzRange
    operator: str
    values: tuple[datetime | None, ...]

    def __post_init__(self) -> None:
        if self.operator not in ("@>", "&&"):
            raise ValueError(f"range operator {self.operator!r} is not @> or &&")
        if self.operator == "@>" and self.values[0] is None:
            raise ValueError("contains() needs an instant, got None")
        for value in self.values:
            if value is None:
                continue
            if not isinstance(value, datetime):
                raise TypeError(
                    f"a range condition compares against datetimes, got "
                    f"{type(value).__name__}: {value!r}"
                )
            if value.tzinfo is None or value.utcoffset() is None:
                raise ValueError(
                    f"naive datetime {value!r} names no instant; give it a timezone"
                )

    def template(self, table: str) -> str:
        """The condition as a ``where_raw`` template (``{idx}`` per value)."""
        lhs = self.span.sql(table)
        if self.operator == "@>":
            return f"{lhs} @> {{idx}}::timestamptz"
        return f"{lhs} && tstzrange({{idx}}::timestamptz, {{idx}}::timestamptz, '[)')"
