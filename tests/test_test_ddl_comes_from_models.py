"""Gate: a test builds a model's table from the model, never by hand.

What was wrong. Fifty test files declared a model and then wrote its table as
a ``CREATE TABLE`` string -- testing the ORM against a schema the model does
not build (``EditProduct.price: float`` infers NOT NULL; the hand-written
``price FLOAT DEFAULT 0.0`` was nullable).
``tests/test_platform_ddl_comes_from_models.py`` held the rule for
``hyperdjango/`` and ``services/`` only.

What this holds. In ``scripts/``, ``tests/`` and the services' test trees, a
literal that begins ``CREATE [UNLOGGED] TABLE <t>`` where ``<t>`` is the table
of a model declared in the same file fails: build it with
``create_table_for_model`` / ``testkit.hyper_setup``. The scanner and its
fixer are ``scripts/check_test_ddl.py`` (``--report``, ``--fix FILE``). A
file whose subject IS a hand-written table for a model it declares (a legacy
schema the repair or the differ reads) is named in ``HAND_DDL`` with why;
a file not converted yet is in ``UNDER_CONVERSION``, which only shrinks.
"""

import ast
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from check_test_ddl import (  # noqa: E402
    created_tables,
    hand_written_model_tables,
    model_tables,
)

#: Files whose subject is hand-written DDL for a model they declare, with why.
HAND_DDL: dict[str, str] = {
    "scripts/test_enum_columns.py": "the enum column as an earlier release "
    "created it (TEXT), which the schema repair must convert",
    "scripts/test_sequence_columns.py": "the list column as an earlier release "
    "created it (TEXT), which the schema repair must convert",
    "scripts/test_setup_round_trips.py": "a table that exists without the column "
    "its index is over, so setup's batch fails and must name the statement",
    "scripts/test_migrations.py": "database introspection reads a schema built "
    "by hand; two model versions share the table for the differ",
    "scripts/test_tenant_scoped_foreign_keys.py": "the tables as a release "
    "before tenant-scoped keys created them, which the repair must bring to "
    "the model or refuse by name",
}

#: Files still writing a declared model's table by hand, to be converted;
#: the list only shrinks.
UNDER_CONVERSION: frozenset[str] = frozenset()


def test_a_test_builds_its_models_tables_from_the_models() -> None:
    found = hand_written_model_tables()
    offenders = [
        f"{rel}:{hit}"
        for rel, hits in sorted(found.items())
        if rel not in HAND_DDL and rel not in UNDER_CONVERSION
        for hit in hits
    ]
    assert not offenders, (
        "a model's table is built from the model (create_table_for_model / "
        "testkit.hyper_setup), not a CREATE TABLE string "
        "(scripts/check_test_ddl.py --fix converts the common shape):\n"
        + "\n".join(offenders)
    )


def test_the_lists_are_live() -> None:
    found = set(hand_written_model_tables())
    stale = (set(HAND_DDL) | UNDER_CONVERSION) - found
    assert not stale, f"no longer writes its model's DDL by hand: {sorted(stale)}"


def test_the_detector() -> None:
    tree = ast.parse(
        "class Widget(Model):\n"
        "    class Meta:\n"
        "        table = 'gadgets'\n"
        "class Plain(TimestampMixin, Model):\n"
        "    pass\n"
        'a = "CREATE TABLE IF NOT EXISTS gadgets (id int)"\n'
        'b = f"CREATE TABLE plains (x {T})"\n'
        'c = "CREATE TABLE other (id int)"\n'
    )
    tables = model_tables(tree)
    assert tables == {"gadgets": "Widget", "plains": "Plain"}
    assert [(line, t) for line, t in created_tables(tree) if t in tables] == [
        (6, "gadgets"),
        (7, "plains"),
    ]
