"""SQL compilers of the pg.zig backend (``DatabaseOperations.compiler_module``).

The base compilers, with two PostgreSQL specifics: column aliases may not
carry a ``$`` (it would read as a positional parameter), and a multi-row
INSERT of literal values is sent as one ``UNNEST`` of per-column arrays, so
the statement has one parameter per column instead of one per value.
"""

from django.db.models.sql.compiler import (  # isort:skip
    SQLAggregateCompiler,
    SQLCompiler as BaseSQLCompiler,
    SQLDeleteCompiler,
    SQLInsertCompiler as BaseSQLInsertCompiler,
    SQLUpdateCompiler,
)

__all__ = [
    "SQLAggregateCompiler",
    "SQLCompiler",
    "SQLDeleteCompiler",
    "SQLInsertCompiler",
    "SQLUpdateCompiler",
]


class InsertUnnest(list):
    """The placeholder row of an UNNEST bulk insert.

    ``DatabaseOperations.bulk_insert_sql`` recognises it and emits
    ``SELECT * FROM UNNEST(...)`` instead of a VALUES list.
    """

    def __str__(self):
        return "UNNEST({})".format(", ".join(self))


class SQLCompiler(BaseSQLCompiler):
    def quote_name_unless_alias(self, name):
        if "$" in name:
            raise ValueError(
                "Dollar signs are not permitted in column aliases on PostgreSQL."
            )
        return super().quote_name_unless_alias(name)


class SQLInsertCompiler(BaseSQLInsertCompiler):
    def assemble_as_sql(self, fields, value_rows):
        # Bulk-insert literal values through UNNEST to reduce the time spent
        # planning the query. Every case below falls back to VALUES rows.
        if (
            # A single row has as many placeholders either way.
            len(value_rows) <= 1
            # No fields means DEFAULT VALUES rows.
            or any(field is None for field in fields)
            # A field's own placeholder may depend on each value, and UNNEST
            # needs one placeholder that fits every value of the column.
            # dynamic-attr: an optional Field hook Django's base compiler also probes by name
            or any(hasattr(field, "get_placeholder") for field in fields)
            # A field whose internal type has no plain column type here may
            # not be unnest'able (array and geometry types are known not to).
            or any(
                (field.target_field if field.is_relation else field).get_internal_type()
                not in self.connection.data_types
                for field in fields
            )
            # A compilable value cannot be an element of a literal array.
            # dynamic-attr: expressions are recognised by their as_sql method, as Django's base compiler does
            or any(any(hasattr(value, "as_sql") for value in row) for row in value_rows)
        ):
            return super().assemble_as_sql(fields, value_rows)
        # The type without its modifiers, so no value is truncated
        # (varchar[] rather than varchar(50)[]).
        db_types = [field.db_type(self.connection).split("(")[0] for field in fields]
        return InsertUnnest([f"(%s)::{db_type}[]" for db_type in db_types]), [
            list(map(list, zip(*value_rows)))
        ]
