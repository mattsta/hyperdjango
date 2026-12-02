"""The database an isolated test is allowed to use.

A ``db_isolated`` file declares that it needs a database of its own: it creates
tables, drops them, inserts rows at known primary keys and counts what it finds.
The runner honours that by minting one database per file and handing it over in
``DATABASE_URL``.

What the files themselves said was ``os.environ.get("DATABASE_URL",
"postgres://localhost/hyperdjango_test")`` — the SHARED development database as
a silent fallback. Under the runner that default never fires. Run the same file
directly, or in a shell whose ``DATABASE_URL`` still points at the shared
database, and it fires every time; the file declares isolation and gets none,
and nothing says so.

Two such runs at once destroy each other, thoroughly and confusingly. Each one's
``create_table_for_model(..., drop=True)`` drops the other's table mid-test;
each one's fixture row lands at a primary key the other is already asserting on;
each one's unique-constraint inserts collide with rows it never wrote. The
failures land in whichever run happens to be reading at the time, which is never
the one that caused them — and they read as a code regression, because the code
is the only thing that looks different from a passing run.

:func:`isolated_database_url` is that declaration enforced. It returns the
locator the runner provided, and refuses two things instead of proceeding: no
locator at all, and a locator naming the shared database. Both mean the same
thing — this process was not given a database of its own — and the message says
how to get one.

A file that needs a SECOND database — a replica, a tenant, an analytics store,
anything whose point is that two databases differ — asks the runner for it with
a ``# hyper-test-databases: <alias>`` marker and reads it back through
``isolated_database_url(alias="<alias>")``. Creating it inside the test instead
is what the marker exists to stop: a test's own ``CREATE DATABASE`` is issued
while the runner's provisioning batch is still running, so it joins the back of
a queue hundreds of creations long and the file spends its budget waiting for a
database rather than testing anything. The file that did this was the slowest
in the whole suite.
"""

from __future__ import annotations

import os
from urllib.parse import urlparse

from hyperdjango.conf import DatabaseLocator, split_search_path

#: Databases that belong to everyone, and therefore to no isolated test. The
#: development database the documentation tells a reader to create, and the
#: Django-integration one.
SHARED_DATABASES = frozenset({"hyperdjango_test", "hyperdjango_django_test"})

_HOW = (
    "Run this file through the test runner — `uv run hyper-test <name>` — "
    "which mints a database per file and passes it in DATABASE_URL, or export "
    "DATABASE_URL naming a database this run may drop tables in."
)

#: Environment variable the runner sets per alias declared in
#: ``# hyper-test-databases:``. Kept in step with the runner's own constant.
EXTRA_DB_URL_ENV_PREFIX = "HYPER_TEST_DB_URL_"


def database_name(url: str) -> str:
    """The database a PostgreSQL URL names, without its query string."""
    return urlparse(url).path.lstrip("/").split("?", 1)[0]


def isolated_database_url(alias: str = "") -> str:
    """The per-run database this test may create and drop tables in.

    With no ``alias``, the file's own database — the one the runner passes in
    ``DATABASE_URL``. With an ``alias``, one of the EXTRA databases the file
    declared with ``# hyper-test-databases: <alias>``; the runner creates it in
    the same batch, so it is ready before the file starts and is dropped with
    everything else when the run ends.

    Raises ``RuntimeError`` when the process was not given the database it
    asked for, rather than falling back to one other runs are using.
    """
    if alias:
        return _extra_database_url(alias)
    # env-boundary: the suite-local locator the runner hands each isolated file,
    # not a framework configuration read.
    url = os.environ.get("DATABASE_URL", "").strip()
    if not url:
        raise RuntimeError(
            f"this test needs a database of its own and DATABASE_URL names none. {_HOW}"
        )
    name = database_name(url)
    if name in SHARED_DATABASES:
        raise RuntimeError(
            f"DATABASE_URL names {name!r}, which is shared. This test drops and "
            "recreates its tables, so running it there corrupts whatever else "
            f"is using that database — and is corrupted by it. {_HOW}"
        )
    return url


def _extra_database_url(alias: str) -> str:
    """One of the extra databases this file declared, by alias.

    Refuses rather than inventing a name: a test that reaches here without the
    runner having provisioned the alias would otherwise go on to point a pool
    at a database that does not exist, and fail at connect with an error about
    PostgreSQL instead of about its own missing declaration.
    """
    normalized = alias.strip().lower()
    if not normalized:
        raise ValueError("a database alias cannot be empty")
    # env-boundary: the suite-local locator the runner hands each declared
    # alias, not a framework configuration read.
    url = os.environ.get(f"{EXTRA_DB_URL_ENV_PREFIX}{normalized.upper()}", "").strip()
    if not url:
        raise RuntimeError(
            f"this test asked for a database aliased {normalized!r} and the run "
            f"provided none. Declare it with a "
            f"'# hyper-test-databases: {normalized}' marker and run this file "
            f"through the test runner — `uv run hyper-test <name>` — which "
            f"creates it in the same batch as every other database the run "
            f"needs, so it costs nothing on this file's critical path."
        )
    name = database_name(url)
    if name in SHARED_DATABASES:
        raise RuntimeError(
            f"the database aliased {normalized!r} is {name!r}, which is shared. "
            "This test creates and drops tables in it, so running it there "
            "corrupts whatever else is using that database — and is corrupted "
            "by it."
        )
    return url


def isolated_database_locator(alias: str = "") -> DatabaseLocator:
    """This file's locator, split into the URL and the schema it resolves in.

    :func:`isolated_database_url` returns one string in libpq's spelling —
    ``postgres://…/hd_run_1234?options=-csearch_path%3Dt17%2Cpublic`` — because
    that is the form every client understands, the native pool included:
    ``_db_configure`` reads ``options`` off the URL and sends its
    ``-c search_path`` as a startup parameter. The split is for callers that
    need the schema as a value — to key a pool, to name it in a message, to pass
    it as ``_db_configure``'s explicit argument, which wins over the URL's.
    """
    return split_search_path(isolated_database_url(alias))
