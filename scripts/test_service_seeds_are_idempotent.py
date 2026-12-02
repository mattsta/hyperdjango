"""Every bundled service's seed is idempotent: seeding a seeded database changes nothing.

What was wrong. ``hyper service run`` seeds on EVERY launch: it drops and
recreates the schema only on a service's first run (or ``--fresh``), and from
then on runs ``hyper setup --seed`` against the database the last run left.
Every test and gate seeds with ``--drop``, so nothing ever ran a seed twice: a
seed that inserted its rows unconditionally (blog_platform's did — authors,
categories with unique slugs, posts) failed the second launch of the service,
or doubled its demo data, and the suite stayed green.

What this holds. For every registered service with a seed, against a database
of its own schema: ``hyper setup --drop --seed`` (a first launch), then
``hyper setup --seed`` without ``--drop`` twice (every later launch), and the
row count and largest id of every table after each of the later two — equal,
table by table. A difference names the tables that grew, shrank, or had their
rows deleted and written again (a count alone hid that: semantic_search's seed
cleared every article on a short count and wrote the set again).

Why the second and third runs, not the first and second: a first run can leave
state the next boot completes from what the seed wrote. marketplace's seed runs
inside the application's lifespan, whose startup declares the usage meter's
dimensions from the metric catalog as it stands — empty before the seed
creates it — so a fresh setup holds one dimension and every boot after it
twenty. That is the boot catching up, once. What a launch must never do is
change anything on a database a previous launch already set up and booted: the second and third runs are
exactly that, and anything that grows on every run (rows inserted
unconditionally, an audit row per re-asked grant) differs between them.

One table grows with every BOOT, by design, and is left out: the job engine's worker
registry. A service that runs its queue's workers in-process
(``hyperdjango.jobs.embed``) starts them in the lifespan the seed runs inside, and
each worker registers a row that stays after it stops (operators read the
retired ones; retention removes them). That counts boots, not seed rows.

Nothing else is left out, the job tables included. A seed's boot runs no
scheduler, no monitor and no idle job: ``hyper setup`` runs the seed under
``hyperdjango.provisioning``, and an embedded fleet started there asks for no
housekeeping. It once did, and what a run wrote depended on the minute it ran:
a schedule that came due while a boot was up fired (hyperticket's job row,
once, under a full suite), and its job ran in that boot -- a marketplace boot
that crossed a minute folded the analytics rollups (``mkt_perf_rollups`` 0 ->
9 rows, three watermark cursors written). The idle jobs went on running after
that: marketplace's price-move fold is due two seconds after the app imports,
and a boot that outlived that on a slow host wrote its watermark
(``hyper_watermarks`` 0 -> 1 on a CI runner, never on a fast host). The job
tables, their history and the schedule log are compared like every other
table, so a firing in a seed run, or a seed that enqueues a job on every run,
fails here.

Measured: about 170 s and 0.36 GB peak RSS for the 21 seeded services, one
at a time in the exclusive lane (each re-provisions the shared schema).

    uv run hyper-test service_seeds_are_idempotent
"""

# hyper-test: db_isolated
# hyper-test-concurrency: exclusive
# hyper-test-timeout: 900

import asyncio
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _service_env import service_env  # noqa: E402
from e2e_helper import hyper_setup  # noqa: E402

from hyperdjango.database import Database  # noqa: E402
from hyperdjango.jobs.models import (
    WorkerRegistration,
)  # noqa: E402
from hyperdjango.services_registry import SERVICES  # noqa: E402
from hyperdjango.sqlident import qi  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)

DB_URL = isolated_database_url()

#: The ordinary and partitioned tables of the connection's own schema.
_TABLES = (
    "SELECT c.relname FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = current_schema() AND c.relkind IN ('r', 'p') "
    "ORDER BY c.relname"
)


#: The tables of the schema whose key is an integer ``id`` column: their
#: largest id moves when a row is deleted and written again, which a row count
#: does not see.
_INTEGER_ID_TABLES = (
    "SELECT table_name FROM information_schema.columns "
    "WHERE table_schema = current_schema() AND column_name = 'id' "
    "AND data_type IN ('smallint', 'integer', 'bigint')"
)


@dataclass(frozen=True, slots=True)
class TableState:
    """What a later seed must leave as it found it: the rows, and the largest
    id (None for a table with no integer id). A seed that deletes its rows and
    writes them again keeps the count and moves the id."""

    rows: int
    max_id: int | None


async def _table_states() -> dict[str, TableState]:
    """Every table of the schema, its exact row count and largest id."""
    db = Database(DB_URL, max_size=1)
    await db.connect()
    try:
        names = [row["relname"] for row in await db.query(_TABLES)]
        with_id = {row["table_name"] for row in await db.query(_INTEGER_ID_TABLES)}
        states: dict[str, TableState] = {}
        for name in names:
            rows = int(await db.query_val(f"SELECT count(*) FROM {qi(name)}"))
            max_id = (
                await db.query_val(f"SELECT max(id) FROM {qi(name)}")
                if name in with_id
                else None
            )
            states[name] = TableState(rows=rows, max_id=max_id)
        return states
    finally:
        await db.disconnect()


_EMPTY = TableState(rows=0, max_id=None)

#: Tables a boot writes to on every start (see the module docstring), by the
#: model that owns each: the worker registry.
_BOOT_REGISTRIES: frozenset[str] = frozenset({WorkerRegistration._meta.table})


def _differences(
    first: dict[str, TableState], second: dict[str, TableState]
) -> list[str]:
    changed: list[str] = []
    for table in sorted((first.keys() | second.keys()) - _BOOT_REGISTRIES):
        before, after = first.get(table, _EMPTY), second.get(table, _EMPTY)
        if before.rows != after.rows:
            changed.append(f"{table}: {before.rows} -> {after.rows} rows")
        elif before.max_id != after.max_id:
            changed.append(
                f"{table}: rows rewritten (largest id {before.max_id} -> {after.max_id})"
            )
    return changed


def main() -> bool:
    print("\n── every seeded service, seeded twice ──")
    for name in sorted(SERVICES):
        service = SERVICES[name]
        if not service.needs_database or service.seed_path is None:
            continue
        env = service_env(service, DB_URL)
        hyper_setup(service.app_path, seed=service.seed_path, drop=True, env=env)
        hyper_setup(service.app_path, seed=service.seed_path, drop=False, env=env)
        first = asyncio.run(_table_states())
        hyper_setup(service.app_path, seed=service.seed_path, drop=False, env=env)
        second = asyncio.run(_table_states())
        changed = _differences(first, second)
        rows = sum(state.rows for state in first.values())
        check(
            f"{name}: a later seed changes no table ({rows} rows)",
            rows > 0 and not changed,
            "; ".join(changed) if changed else "the first seed wrote no rows",
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
