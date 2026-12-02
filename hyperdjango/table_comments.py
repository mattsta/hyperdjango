"""A table's documentation in the database, declared on its model.

``Meta.comment`` is the table's ``COMMENT ON TABLE``, and a field's
``Field(description=...)`` is its column's ``COMMENT ON COLUMN``. It is the
same text the model's JSON schema and the OpenAPI document show, so a column
is documented once and an operator reading ``\\d+`` in psql sees what the API
reader sees. A schema that is documented only in source makes an operator at
a psql prompt in an incident read code to learn what ``run_epoch`` means.

``hyper setup`` writes the comments with the table. Re-run against a live
table, its one statement reads the catalog first and comments only what
differs. COMMENT takes a SHARE UPDATE EXCLUSIVE lock, and this way an
unchanged table is not locked at all. The schema repair and the migration
differ bring a live table's comments to the model, and the doctor's drift
checks report the ones that differ.

A comment the model declares is the model's. A table or column whose model
declares none keeps whatever comment it has: documentation an operator wrote
on a table the model says nothing about is not erased.
"""

from __future__ import annotations

from dataclasses import dataclass

from hyperdjango.constraints import render_sql_literal
from hyperdjango.sqlident import qi

#: Dollar-quote tag of the guarded comment block.
_DDL_TAG = "$hyper_comment_ddl$"


def validate_comment(text: str, where: str) -> str:
    """``text`` as a comment, or a refusal naming ``where``. Checked at
    runtime too: a ``Meta`` attribute holds whatever was written there."""
    if not isinstance(text, str):
        raise TypeError(f"{where} is a str, got {type(text).__name__}: {text!r}")
    if not text.strip():
        raise ValueError(f"{where} is empty; leave it unset instead")
    if _DDL_TAG in text:
        raise ValueError(f"{where} may not contain {_DDL_TAG!r}")
    if "\x00" in text:
        raise ValueError(f"{where} may not contain a NUL character")
    return text


@dataclass(frozen=True, slots=True)
class CommentDrift:
    """The comments a live table must be given to match its model."""

    table: str
    table_comment: str | None
    column_comments: frozendict[str, str]

    @property
    def empty(self) -> bool:
        return self.table_comment is None and not self.column_comments

    def statements(self) -> tuple[str, ...]:
        """One ``COMMENT ON`` statement per comment to set."""
        out: list[str] = []
        if self.table_comment is not None:
            out.append(
                f"COMMENT ON TABLE {qi(self.table)} IS "
                f"{render_sql_literal(self.table_comment)}"
            )
        out.extend(
            f"COMMENT ON COLUMN {qi(self.table)}.{qi(column)} IS "
            f"{render_sql_literal(text)}"
            for column, text in self.column_comments.items()
        )
        return tuple(out)

    def describe(self) -> str:
        parts = ["table comment"] if self.table_comment is not None else []
        parts += [f"comment on {column}" for column in self.column_comments]
        return f"Set {', '.join(parts)} of {self.table}"


@dataclass(frozen=True, slots=True)
class TableComments:
    """Every comment a model declares for its table."""

    table: str
    table_comment: str | None
    column_comments: frozendict[str, str]

    def drift(
        self, live_table: str | None, live_columns: frozendict[str, str | None]
    ) -> CommentDrift:
        """What differs from the live comments. A column the table does not
        have is left out: the column is the repair's to add first."""
        table_comment = (
            self.table_comment
            if self.table_comment is not None and self.table_comment != live_table
            else None
        )
        columns = {
            column: text
            for column, text in self.column_comments.items()
            if column in live_columns and live_columns[column] != text
        }
        return CommentDrift(
            table=self.table,
            table_comment=table_comment,
            column_comments=frozendict(columns),
        )

    def create_sql(self) -> str:
        """Comment the existing table; a no-op on one already commented so.

        One statement that reads each comment before it writes it, so
        ``hyper setup`` re-run on a live table takes no lock for a comment
        that is already there.
        """
        table_lit = render_sql_literal(qi(self.table))
        lines = [f"DO {_DDL_TAG}", "BEGIN"]
        if self.table_comment is not None:
            text = render_sql_literal(self.table_comment)
            lines += [
                f"    IF obj_description(to_regclass({table_lit}), 'pg_class') "
                f"IS DISTINCT FROM {text} THEN",
                f"        COMMENT ON TABLE {qi(self.table)} IS {text};",
                "    END IF;",
            ]
        for column, comment in self.column_comments.items():
            text = render_sql_literal(comment)
            column_lit = render_sql_literal(column)
            # A column the table does not have yet (the repair adds it after
            # this block runs) is skipped, not commented into an error;
            # setup_schema comments it once the repair has added it.
            lines += [
                "    IF EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = "
                f"to_regclass({table_lit}) AND attname = {column_lit} AND NOT attisdropped) "
                "AND col_description(to_regclass("
                f"{table_lit}), (SELECT attnum FROM pg_attribute WHERE attrelid = "
                f"to_regclass({table_lit}) AND attname = {column_lit})) "
                f"IS DISTINCT FROM {text} THEN",
                f"        COMMENT ON COLUMN {qi(self.table)}.{qi(column)} IS {text};",
                "    END IF;",
            ]
        lines += ["END", _DDL_TAG]
        return "\n".join(lines)


__all__ = [
    "CommentDrift",
    "TableComments",
    "validate_comment",
]
