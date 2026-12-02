"""A test that asks for its own database does not silently share one.

A ``db_isolated`` file declares that it needs a database to itself: it creates
tables, drops them, writes fixture rows at known primary keys and counts what it
finds. The runner honours that by handing each file tables of its own (a schema
in the database it leased for the run) and passing the locator in
``DATABASE_URL``.

What the files wrote was ``os.environ.get("DATABASE_URL",
"postgres://localhost/hyperdjango_test")`` — the shared development database, as
a silent default. Under the runner it never fires. Run the file directly, or in
a shell whose ``DATABASE_URL`` still points at the shared database, and it fires
every time: the file declares isolation and gets none, with nothing said.

Two such runs at once destroy each other. Each one's ``drop=True`` table
creation drops the other's table mid-test, each one's fixture lands at a primary
key the other is asserting on, and each one's unique inserts collide with rows it
never wrote. Reproduced here deliberately, two concurrent runs of the RBAC admin
suite on one database produced ten and seven failures respectively, in different
tests each time — and the failures read as a code regression, because the code is
the only thing that looks different from a passing run. That is what it cost:
the same symptom was twice mistaken for one.

``isolated_database_url()`` is the declaration enforced. It hands back the
locator the runner provided and refuses the two ways of not having one: no
locator at all, and a locator naming a shared database.

Run: uv run hyper-test isolated_database_locator
"""

# hyper-test: db_isolated

from __future__ import annotations

import os
from unittest.mock import patch

from hyperdjango.testkit import (
    SHARED_DATABASES,
    check,
    database_name,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.dbslots import SLOT_DB_NAME_RE


def test_this_file_is_running_on_a_database_of_its_own() -> None:
    """The outcome, asserted where it matters: right here, right now."""
    url = isolated_database_url()
    name = database_name(url)
    check(
        "the locator names a database, not an empty path",
        bool(name),
        f"url={url!r}",
    )
    check(
        "and it is not one of the shared databases",
        name not in SHARED_DATABASES,
        f"database={name!r}",
    )
    check(
        "it is a slot the runner leased for this run",
        SLOT_DB_NAME_RE.match(name) is not None,
        f"database={name!r} does not match the slot naming scheme",
    )


def test_a_missing_locator_is_refused() -> None:
    """No database of its own is not a reason to take everybody's."""
    refusal = ""
    url = ""
    with patch.dict(os.environ, {"DATABASE_URL": ""}):
        try:
            url = isolated_database_url()
        except RuntimeError as exc:
            refusal = str(exc)
    check(
        "an absent locator does not resolve to a database",
        url == "",
        f"it resolved to {url!r}",
    )
    check(
        "and the refusal says how to get one",
        "hyper-test" in refusal,
        f"refusal={refusal!r}",
    )


def test_a_shared_database_is_refused() -> None:
    """The exact value the old fallback used."""
    for shared in sorted(SHARED_DATABASES):
        refusal = ""
        url = ""
        # db-url-fixture: the shared database is the INPUT here — the check is
        # that isolated_database_url() refuses it. Nothing connects.
        with patch.dict(os.environ, {"DATABASE_URL": f"postgres://localhost/{shared}"}):
            try:
                url = isolated_database_url()
            except RuntimeError as exc:
                refusal = str(exc)
        check(
            f"{shared} is refused for an isolated test",
            url == "",
            f"it resolved to {url!r}",
        )
        check(
            f"and the refusal names {shared}",
            shared in refusal,
            f"refusal={refusal!r}",
        )


# db-url-fixture: a locator shaped like one the runner mints, so the
# accepting branch can be exercised without a database behind it.
def test_a_per_run_locator_is_accepted_whatever_it_carries() -> None:
    """A real runner locator, including the credentials and port it may carry."""
    minted = "postgres://runner:secret@127.0.0.1:5433/hd_t7_4242"
    with patch.dict(os.environ, {"DATABASE_URL": minted}):
        check(
            "a per-run locator is returned unchanged",
            isolated_database_url() == minted,
            f"got {isolated_database_url()!r}",
        )
        check(
            "and its database name is read past the credentials and port",
            database_name(minted) == "hd_t7_4242",
            f"got {database_name(minted)!r}",
        )


def main() -> bool:
    print("\n── this run ──")
    test_this_file_is_running_on_a_database_of_its_own()

    print("\n── and what the resolver refuses ──")
    test_a_missing_locator_is_refused()
    test_a_shared_database_is_refused()
    test_a_per_run_locator_is_accepted_whatever_it_carries()
    return finish()


if __name__ == "__main__":
    run_main(main)
