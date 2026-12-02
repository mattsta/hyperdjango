"""A filter compared against ``F()`` arithmetic binds its values as ``$1..$n``.

What was wrong: ``lookups._render_expression_rhs`` rendered a composite
right-hand side (``F("reorder") + 1``) with ``value.as_sql(SENTINEL_IDX)``.
``Expression.as_sql`` takes the number of parameters already placed and numbers
its first one ``offset + 1``, so the value came out as ``$900001`` — while the
loop that turns sentinel markers into ``{}`` placeholders looked for
``$900000``. Nothing matched, the marker stayed in the template, and the
WHERE tree compiled to ``"stock" > ("reorder" + $900001)`` with one bind value:
PostgreSQL refuses the statement (there is no parameter 900001). Every
``filter()``/``exclude()``/``Q`` comparing a column to F() arithmetic that
carries a value failed; a bare ``F("col")`` has no value and was unaffected.

The fix passes ``SENTINEL_IDX - 1``, the same "parameters already placed"
convention ``resolve_lookup`` uses (``param_idx - 1``).

What this proves: the SQL the ORM compiles for filter, Q and exclude over
``F() + value`` and ``value - F()`` carries ``$1``/``$2`` in the right places
with the values in the matching order, and no sentinel number survives.
Each literal carries the operand cast the query compiler gives a value beside
a column in arithmetic (an int fitting 32 bits is ``::INTEGER``), since the
driver sends parameters untyped and the server would otherwise infer the
value's type from its neighbour.

Run: uv run hyper-test filter_expression_rhs_placeholders
"""

# hyper-test: unit

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import F, Field, Model, Q
from hyperdjango.testkit import check, finish, run_main


class RhsStock(TimestampMixin, Model):
    class Meta:
        table = "rhs_placeholder_stock"

    id: int = Field(primary_key=True, auto=True)
    stock: int = Field(default=0)
    reorder: int = Field(default=0)


def test_filter_binds_expression_value() -> None:
    compiled = RhsStock.objects.filter(stock__gt=F("reorder") + 1).to_sql()
    check(
        "filter(stock__gt=F + 1) numbers its value $1",
        '"stock" > ("reorder" + $1::INTEGER)' in compiled.sql
        and compiled.params == [1],
        f"{compiled.sql} {compiled.params}",
    )
    check("no sentinel marker survives", "$9000" not in compiled.sql, compiled.sql)


def test_q_and_exclude_bind_expression_values() -> None:
    compiled = RhsStock.objects.filter(
        Q(stock__lte=10 - F("reorder")) & Q(reorder__gte=F("stock") * 2)
    ).to_sql()
    check(
        "Q with two F-arithmetic sides numbers $1 then $2",
        '"stock" <= ($1::INTEGER - "reorder")' in compiled.sql
        and '"reorder" >= ("stock" * $2::INTEGER)' in compiled.sql
        and compiled.params == [10, 2],
        f"{compiled.sql} {compiled.params}",
    )
    excluded = RhsStock.objects.exclude(stock__gt=F("reorder") + 5).to_sql()
    check(
        "exclude(stock__gt=F + 5) numbers its value $1",
        'NOT ("stock" > ("reorder" + $1::INTEGER))' in excluded.sql
        and excluded.params == [5],
        f"{excluded.sql} {excluded.params}",
    )


def test_bare_f_is_unchanged() -> None:
    compiled = RhsStock.objects.filter(stock__gt=F("reorder")).to_sql()
    check(
        "a bare F() is a column reference with no parameter",
        '"stock" > "reorder"' in compiled.sql and compiled.params == [],
        f"{compiled.sql} {compiled.params}",
    )


def main() -> bool:
    test_filter_binds_expression_value()
    test_q_and_exclude_bind_expression_values()
    test_bare_f_is_unchanged()
    return finish()


if __name__ == "__main__":
    run_main(main)
