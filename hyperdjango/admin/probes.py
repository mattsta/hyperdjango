"""Schema probes for the admin's optional features, and the errors they mean.

The admin asks the database a few questions whose honest answer can be "no":
which label column an FK target has, whether the audit table is there. Each of those used to catch every
exception, so a database outage answered them the same way as a missing
column — and one answer, the label column, was then cached for the life of the
process.

The predicates below name the PostgreSQL failures that ARE a "no", by the
SQLSTATE the driver attaches to every typed error — the same contract
``hyperdjango.db.pgzig_connection.is_undefined_table`` uses. Anything they do
not name propagates.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from hyperdjango.db.pgzig_connection import DatabaseError

# SQLSTATE 42703 undefined_column.
_UNDEFINED_COLUMN = "42703"

# The label probe compares a candidate to '', which a non-text column (integer,
# uuid, boolean, json, array) cannot be compared to: 22P02
# invalid_text_representation ('' is not an integer / a malformed array
# literal) or 42883 undefined_function (no such operator).
_TYPE_MISMATCH = frozenset({"22P02", "42883"})

# SQLSTATE 42501 insufficient_privilege.
_PERMISSION_DENIED = "42501"


def is_undefined_column(exc: BaseException) -> bool:
    """The statement named a column the relation does not have (42703)."""
    return isinstance(exc, DatabaseError) and exc.sqlstate == _UNDEFINED_COLUMN


def is_type_mismatch(exc: BaseException) -> bool:
    """A value or operator did not fit the column's type (22P02 / 42883)."""
    return isinstance(exc, DatabaseError) and exc.sqlstate in _TYPE_MISMATCH


def is_permission_denied(exc: BaseException) -> bool:
    """The connected role lacks the privilege the statement needs (42501)."""
    return isinstance(exc, DatabaseError) and exc.sqlstate == _PERMISSION_DENIED


type _Row = dict[str, str | int | float | bool | None]


class _QueryOne(Protocol):
    """The one method a label probe needs: a SELECT returning a row or None."""

    async def query_one(self, sql: str) -> _Row | None: ...


@dataclass(frozen=True, slots=True)
class LabelColumnProbe:
    """The label column chosen for a table, and whether it may be cached.

    ``stable`` is True only when the choice was decided by the table's SCHEMA:
    every candidate before the chosen one was rejected because the column does
    not exist (or cannot be compared as text). A candidate passed over because
    the table held no usable row at that moment is a fact about the data, which
    changes, so that answer is used for this render and asked again next time.
    """

    column: str
    stable: bool


async def probe_label_column(
    db: _QueryOne,
    table: str,
    candidates: tuple[str, ...],
    fallback: str,
    *,
    require_row: bool,
    require_text: bool,
) -> LabelColumnProbe:
    """Find the first candidate column of ``table`` usable as a display label.

    ``require_row`` asks for a candidate that holds at least one row;
    ``require_text`` additionally asks for a non-NULL, non-empty value, which a
    non-text column answers with a type-mismatch error (so it is passed over,
    as a schema fact). Only "column does not exist" and, under
    ``require_text``, a type mismatch mean "not this candidate"; any other
    failure — an outage, a missing table, a permission error — propagates, so
    nothing is decided (or cached) from a failure that says nothing about the
    schema.
    """
    stable = True
    for candidate in candidates:
        where = (
            f" WHERE {candidate} IS NOT NULL AND {candidate} != ''"
            if require_text
            else ""
        )
        try:
            row = await db.query_one(f"SELECT {candidate} FROM {table}{where} LIMIT 1")
        except DatabaseError as exc:
            if is_undefined_column(exc) or (require_text and is_type_mismatch(exc)):
                continue
            raise
        if row is not None or not require_row:
            return LabelColumnProbe(candidate, stable)
        stable = False
    return LabelColumnProbe(fallback, stable)
