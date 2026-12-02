"""Job tags as rows: each label a caller put on a job is one ``jorb_tag`` row.

A tag is a fact the database filters on ("jobs for customer acme"), so it is
rows of its own table rather than a field inside a JSON document: the key is
a column, and the value sits in the one typed column its ``kind`` names
(``text_value``, ``int_value``, ``float_value`` or ``bool_value``; a ``null``
tag sets none), the others NULL by CHECK. The kind is part of the tag, so the
string ``"1"``, the integer ``1``, the float ``1.0`` and ``True`` are four
different tags, and each comes back as exactly the value that went in.

Everything that turns a tag into SQL lives here, spelled once:

* :class:`TagColumns` -- tags as the typed arrays an enqueue statement
  unnests into rows, in the same statement as the job row;
* :func:`tag_insert_sql` -- that companion INSERT, for the single-row
  statements (plain, identified, debounced);
* :data:`SELECT_JOBS_WITH_TAGS` / :func:`tags_of` / :func:`job_with_tags` --
  the read: every job reader returns ``tags`` as the same key -> value
  mapping the caller enqueued;
* :func:`tags_filter_sql` -- "jobs carrying these tags", answered by
  ``jorb_tag_lookup_idx``.

Validation is :func:`hyperdjango.jobs.enqueue_rules.validate_tags`, the one
check for tags written and tags searched for.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final

from hyperdjango.enums import StrEnum

from .enqueue_rules import TagValue

#: One job row as the database driver returns it.
type JobRow = dict[str, Any]


class TagKind(StrEnum):
    """Which typed column of a ``jorb_tag`` row holds the tag's value."""

    TEXT = "text"
    INTEGER = "integer"
    FLOAT = "float"
    BOOLEAN = "boolean"
    #: the value is None: no value column is set
    NULL = "null"


#: The value columns of jorb_tag, in the order every statement here names them.
VALUE_COLUMNS: Final = ("text_value", "int_value", "float_value", "bool_value")

#: The columns one tag row is written as, after its job_id.
_ROW_COLUMNS: Final = ("key", "kind", *VALUE_COLUMNS)

#: The array type each of those binds as, position for position.
_ROW_ARRAYS: Final = ("text[]", "text[]", "text[]", "bigint[]", "float8[]", "boolean[]")

_INSERT_INTO: Final = f"INSERT INTO jorb_tag (job_id, {', '.join(_ROW_COLUMNS)})"


@dataclass(slots=True, init=False)
class TagColumns:
    """Tags as the typed arrays a statement unnests into ``jorb_tag`` rows:
    one entry per tag, the value in the array its kind names and NULL in the
    other three. ``jobs`` carries the number of the job (1-based) each tag
    belongs to, for a batch; a single-row statement does not bind it."""

    jobs: list[int]
    keys: list[str]
    kinds: list[str]
    text_values: list[str | None]
    int_values: list[int | None]
    float_values: list[float | None]
    bool_values: list[bool | None]

    def __init__(self) -> None:
        """Written out: one is built for every tagged enqueue, and a
        generated constructor reads closure cells."""
        self.jobs = []
        self.keys = []
        self.kinds = []
        self.text_values = []
        self.int_values = []
        self.float_values = []
        self.bool_values = []

    def add(self, job: int, tags: Mapping[str, TagValue]) -> None:
        """Job ``job``'s tags, already through ``validate_tags``."""
        # bounded: at most MAX_TAGS pairs, refused by validate_tags
        for key, value in tags.items():
            text: str | None = None
            integer: int | None = None
            real: float | None = None
            boolean: bool | None = None
            match value:
                case None:
                    kind = TagKind.NULL
                case bool():
                    kind, boolean = TagKind.BOOLEAN, value
                case int():
                    kind, integer = TagKind.INTEGER, value
                case float():
                    kind, real = TagKind.FLOAT, value
                case str():
                    kind, text = TagKind.TEXT, value
            self.jobs.append(job)
            self.keys.append(key)
            self.kinds.append(kind.value)
            self.text_values.append(text)
            self.int_values.append(integer)
            self.float_values.append(real)
            self.bool_values.append(boolean)

    def row_params(
        self,
    ) -> tuple[
        list[str],
        list[str],
        list[str | None],
        list[int | None],
        list[float | None],
        list[bool | None],
    ]:
        """The arrays :func:`tag_insert_sql` binds, in its parameter order."""
        return (
            self.keys,
            self.kinds,
            self.text_values,
            self.int_values,
            self.float_values,
            self.bool_values,
        )

    def batch_params(
        self,
    ) -> tuple[
        list[int],
        list[str],
        list[str],
        list[str | None],
        list[int | None],
        list[float | None],
        list[bool | None],
    ]:
        """The arrays :func:`batch_tag_insert_sql` binds, in its parameter order."""
        return (self.jobs, *self.row_params())


def tag_columns(tags: Mapping[str, TagValue]) -> TagColumns:
    """One job's tags as the arrays a single-row statement binds."""
    columns = TagColumns()
    columns.add(1, tags)
    return columns


def _unnest(first_param: int, arrays: tuple[str, ...]) -> str:
    return ", ".join(f"${n}::{array}" for n, array in enumerate(arrays, first_param))


def tag_insert_sql(job: str, first_param: int) -> str:
    """The INSERT writing one job's tag rows, for a statement's CTE.

    ``job`` names the CTE (or table) whose single ``id`` is the job the tags
    belong to -- the job row the same statement inserts, so the job and its
    tags commit together or not at all. The six arrays are bound from
    ``$first_param`` on, as :meth:`TagColumns.row_params` gives them. An
    untagged job binds empty arrays and writes no rows."""
    return f"""{_INSERT_INTO}
        SELECT {job}.id, {", ".join(f"t.{c}" for c in _ROW_COLUMNS)}
          FROM {job},
               UNNEST({_unnest(first_param, _ROW_ARRAYS)})
                 AS t({", ".join(_ROW_COLUMNS)})"""


def batch_tag_insert_sql(jobs: str, first_param: int) -> str:
    """The INSERT writing a batch's tag rows: ``jobs`` names the CTE holding
    each job's ``id`` beside its ``ord`` (its 1-based number in the batch),
    and the seven arrays bound from ``$first_param`` are
    :meth:`TagColumns.batch_params`."""
    return f"""{_INSERT_INTO}
        SELECT {jobs}.id, {", ".join(f"t.{c}" for c in _ROW_COLUMNS)}
          FROM UNNEST({_unnest(first_param, ("int[]", *_ROW_ARRAYS))})
                 AS t(ord, {", ".join(_ROW_COLUMNS)})
          JOIN {jobs} ON {jobs}.ord = t.ord"""


# =========================================================================
# Reading tags back
# =========================================================================

#: The array columns a job read carries its tags in, from TAGS_LATERAL.
TAG_ARRAY_COLUMNS: Final = (
    "tag_keys",
    "tag_kinds",
    "tag_text_values",
    "tag_int_values",
    "tag_float_values",
    "tag_bool_values",
)

_AGGREGATES: Final = ", ".join(
    f"array_agg(t.{source} ORDER BY t.key) AS {target}"
    for source, target in zip(
        ("key", "kind::text", *VALUE_COLUMNS), TAG_ARRAY_COLUMNS, strict=True
    )
)

#: Each job's tags as one array per column, in key order, joined beside the
#: row it belongs to: a primary-key range read of jorb_tag per job, and NULL
#: arrays (no rows to aggregate) for an untagged one. Needs the job table
#: in scope as ``jorb``.
TAGS_LATERAL: Final = f"""
    LEFT JOIN LATERAL (
        SELECT {_AGGREGATES}
          FROM jorb_tag t
         WHERE t.job_id = jorb.id
    ) AS jorb_tagset ON TRUE"""

#: ``SELECT * FROM jorb`` with each job's tags beside it: every reader that
#: hands a caller job rows starts here and finishes the row with
#: :func:`job_with_tags` (or :func:`tags_of`). The WHERE and ORDER BY that
#: follow name jorb's columns unqualified, as they would on the bare table.
SELECT_JOBS_WITH_TAGS: Final = f"SELECT jorb.*, jorb_tagset.* FROM jorb {TAGS_LATERAL}"


def tags_of(row: JobRow) -> dict[str, TagValue]:
    """A job's tags from the arrays :data:`TAGS_LATERAL` read: the key ->
    value mapping the caller enqueued, ``{}`` for an untagged job."""
    keys: list[str] | None = row["tag_keys"]
    if keys is None:
        return {}
    tags: dict[str, TagValue] = {}
    # bounded: one job's tags, at most MAX_TAGS rows
    for key, kind, text, integer, real, boolean in zip(
        keys,
        row["tag_kinds"],
        row["tag_text_values"],
        row["tag_int_values"],
        row["tag_float_values"],
        row["tag_bool_values"],
        strict=True,
    ):
        match TagKind(kind):
            case TagKind.TEXT if text is not None:
                tags[key] = text
            case TagKind.INTEGER if integer is not None:
                tags[key] = integer
            case TagKind.FLOAT if real is not None:
                tags[key] = real
            case TagKind.BOOLEAN if boolean is not None:
                tags[key] = boolean
            case TagKind.NULL:
                tags[key] = None
            case _:
                raise ValueError(
                    f"jorb_tag row {key!r}: kind {kind!r} with no value in its column"
                )
    return tags


def job_with_tags(row: JobRow) -> JobRow:
    """A :data:`SELECT_JOBS_WITH_TAGS` row as the job dict callers get: the
    jorb columns, and ``tags`` in place of the arrays they were read as."""
    job = {key: value for key, value in row.items() if key not in TAG_ARRAY_COLUMNS}
    job["tags"] = tags_of(row)
    return job


# =========================================================================
# Filtering by tags
# =========================================================================


def tags_filter_sql(
    tags: Mapping[str, TagValue], first_param: int
) -> tuple[str, list[TagValue]]:
    """The WHERE fragment for "job carries ALL of these tags", and its binds.

    One EXISTS per tag, each a probe of ``jorb_tag_lookup_idx`` (key, kind,
    text_value, int_value, float_value, bool_value, job_id). The kind is a
    LITERAL and the value columns before the one the kind names are
    restated ``IS NULL`` -- which the CHECK makes true of every row of that
    kind -- so every condition is on a leading column of the index and the
    probe is one contiguous range, never a scan that filters. Extra tags on
    a job do not disqualify it. Needs the job table in scope as ``jorb``;
    ``tags`` must have been through ``validate_tags``. The binds start at
    ``$first_param``: the key, then the value (none for a ``None`` tag).

    Shared by JobClient.search_jobs and AdminAPI.list_jobs so the two cannot
    drift into one being indexed and the other not.
    """
    clauses: list[str] = []
    binds: list[TagValue] = []
    n = first_param
    # bounded: at most MAX_TAGS pairs, refused by validate_tags
    for key, value in tags.items():
        match value:
            case None:
                kind, column, cast = TagKind.NULL, None, ""
            case bool():
                kind, column, cast = TagKind.BOOLEAN, "bool_value", "boolean"
            case int():
                kind, column, cast = TagKind.INTEGER, "int_value", "bigint"
            case float():
                kind, column, cast = TagKind.FLOAT, "float_value", "float8"
            case str():
                kind, column, cast = TagKind.TEXT, "text_value", "text"
        conditions = ["t.job_id = jorb.id", f"t.key = ${n}::text", f"t.kind = '{kind}'"]
        binds.append(key)
        n += 1
        if column is not None:
            conditions.extend(
                f"t.{earlier} IS NULL"
                for earlier in VALUE_COLUMNS[: VALUE_COLUMNS.index(column)]
            )
            conditions.append(f"t.{column} = ${n}::{cast}")
            binds.append(value)
            n += 1
        clauses.append(
            f"EXISTS (SELECT 1 FROM jorb_tag t WHERE {' AND '.join(conditions)})"
        )
    return " AND ".join(clauses), binds


__all__ = [
    "SELECT_JOBS_WITH_TAGS",
    "TAGS_LATERAL",
    "TAG_ARRAY_COLUMNS",
    "VALUE_COLUMNS",
    "JobRow",
    "TagColumns",
    "TagKind",
    "batch_tag_insert_sql",
    "job_with_tags",
    "tag_columns",
    "tag_insert_sql",
    "tags_filter_sql",
    "tags_of",
]
