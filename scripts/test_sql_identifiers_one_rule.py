"""SQL identifiers: one rule (``sqlident``), with its 63-byte bound everywhere.

# hyper-test: unit

Run: uv run hyper-test sql_identifiers_one_rule

Index DDL and the admin's FK queries checked identifiers with their own regex
and no length bound -- PostgreSQL silently truncates a 64-character index
column name to 63, so the index named a column nobody declared. Four other
sites kept lowercase-only copies for names compared with the catalog. Each now
calls ``sqlident.validate_identifier`` (``lowercase=True`` where the catalog
compares the folded name); this file holds each site to the bound and the
case rule, refused by name (``IdentifierError``).
"""

from collections.abc import Callable

from hyperdjango.hash_partition import HashPartition
from hyperdjango.models import Index, _generate_index_ddl
from hyperdjango.postgres import SearchSpec
from hyperdjango.schema_objects import SqlFunction, SqlView
from hyperdjango.sqlident import IdentifierError, validate_identifier
from hyperdjango.table_triggers import TableTrigger, change_token_trigger
from hyperdjango.testkit import check, finish, run_main

LONG = "c" * 64
EDGE = "c" * 63

type Built = str | HashPartition | TableTrigger | SqlFunction | SqlView | SearchSpec


def _refusal(build: Callable[[], Built]) -> str:
    try:
        build()
    except IdentifierError as exc:
        return str(exc)
    return ""


def test_the_rule() -> None:
    check(
        "63 bytes is an identifier",
        validate_identifier(EDGE, kind="column", source="t") == EDGE,
    )
    check(
        "64 is refused",
        "exceeds 63"
        in _refusal(lambda: validate_identifier(LONG, kind="column", source="t")),
    )
    check(
        "lowercase=True refuses an upper-case letter",
        "lowercase"
        in _refusal(
            lambda: validate_identifier(
                "Events", kind="view", source="t", lowercase=True
            )
        ),
    )
    check(
        "lowercase=True accepts a folded name",
        validate_identifier("events_v2", kind="view", source="t", lowercase=True)
        == "events_v2",
    )
    check(
        "a trailing newline is not an identifier",
        "not a bare identifier"
        in _refusal(lambda: validate_identifier("users\n", kind="table", source="t")),
    )


def test_every_site_holds_the_rule() -> None:
    sites = {
        "index DDL column (was unbounded)": lambda: _generate_index_ddl(
            "t", Index(fields=(LONG,))
        ),
        "index DDL table (was unbounded)": lambda: _generate_index_ddl(
            LONG, Index(fields=("a",))
        ),
        "hash partition field upper case": lambda: HashPartition(field="Id", count=4),
        "hash partition field too long": lambda: HashPartition(field=LONG, count=4),
        "change token column upper case": lambda: change_token_trigger("t", "Token"),
        "schema function name too long": lambda: SqlFunction(
            name=LONG, args=(), returns="integer", body="BEGIN RETURN 1; END;"
        ),
        "schema view name upper case": lambda: SqlView(name="Recent", query="SELECT 1"),
        "search config upper case": lambda: SearchSpec(
            fields=("title",), config="pg_catalog.English"
        ),
    }
    for label, build in sites.items():
        why = _refusal(build)
        check(f"{label}: refused by the one rule", bool(why), why or "accepted")
    check(
        "a 63-byte index column still renders",
        f'"{EDGE}"' in _generate_index_ddl("t", Index(fields=(EDGE,), name="ix_edge")),
    )
    check(
        "a qualified search config still parses",
        SearchSpec(fields=("title",), config="pg_catalog.english").config
        == "pg_catalog.english",
    )


def main() -> bool:
    test_the_rule()
    test_every_site_holds_the_rule()
    return finish()


if __name__ == "__main__":
    run_main(main)
