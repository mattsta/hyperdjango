#!/usr/bin/env python3
"""Every table the platform ships already matches the model it came from.

``hyper setup`` builds a table from ``generate_ddl_for_model``. ``makemigrations``
compares that live table against ``ModelExtractor`` + ``SchemaDiffer``. If those
two disagree about any column of any model, the difference becomes an operation
in a generated migration — and it is an operation that does not converge, because
applying it changes a table that was never going to match a belief derived a
second way. Run twice, it is emitted twice. The destructive ones (``ALTER COLUMN
... TYPE``, ``DROP COLUMN``, ``ALTER COLUMN ... SET DEFAULT`` with a value the
column's enum cannot parse) are emitted twice as well.

Per-model unit tests catch the shapes someone thought to write down. This one
catches the rest, because it asks the whole shipped surface at once: every
concrete model in the framework and in every bundled service is CREATEd by the
same code ``hyper setup`` runs, the live schema is read back, and the diff
against the models must be EMPTY. Any operation at all is a defect in one of
the two generators, and the failure names the table, the column and the
operation.

The surface is diffed as it is deployed: one service per process. A service's
app module is a composition root -- hyperticket and hyperpager each install
messaging on their own queue at import, and one process refuses a second --
so the platform's own models are created and diffed here, in this file's
schema, and each service in a child process of its own (this file, run with
``--service <name> --search-path <path>``) in a schema of its own, which diffs
the tables its import registered: its models, and any platform module only it
pulls in. Every service's result is named in one run, whichever fail.

This is the gate that keeps ``makemigrations`` honest for every model at once:
a new declaration shape that only one of the generators understands fails here
the day it is added, rather than the day someone runs ``makemigrations`` on a
production schema.

When it was written the surface diffed at 63 columns across 20 tables — enum
defaults spelled as the member's repr, custom-field column types ignored,
``max_length`` narrowing a TEXT column to VARCHAR, PEP 563 string annotations
read as TEXT, and every STI child column read as a column to DROP.

Row triggers a model's Meta declares — ``Meta.counters``, ``Meta.append_only``,
``Meta.change_token`` — were emitted only by ``generate_ddl_for_model``: the
migration system neither introspected nor diffed them, so a database brought
forward by migrations had no counters at all, silently, while ``hyper setup``
gave them. Models with each declaration are part of the surface here, and the
cases after the surface diff prove the migration system owns them: the
extracted schema and the live table carry the same trigger names; a removed
counter diffs to exactly one DropTableTrigger and an added one to exactly one
AddTableTrigger; a schema carrying the triggers an earlier release installed
migrates to the current ones with nothing left over, after which each child
write moves each count exactly once, the append-only table still refuses an
UPDATE and the change token still turns over; and ``hyper setup`` plus its
repair bring the same old shape to the same result.
"""

# hyper-test: db_isolated
# hyper-test-timeout: 420
# Creating every table the platform ships is the work this gate is, and there
# is no smaller version of it that still answers the question. Measured at 3 s
# on a quiet machine and 106 s inside the full parallel suite, against the
# category's 180 s ceiling — 1.7x headroom on THIS machine is not headroom on a
# slower or busier one, and a ceiling this file trips reports as "did not
# complete", which is the same unhelpful non-answer the skip it replaced gave.
# Since every service is diffed in a process of its own (SERVICE_CONCURRENCY at
# once, each creating the platform's tables beside its own): 19 s quiet,
# measured peak RSS 1028 MB for this process and its service processes.

import asyncio
import contextlib
import importlib
import json
import os
import pathlib
import secrets
import sys
from dataclasses import dataclass, replace

# Some bundled services build their signing engines at import time and refuse a
# missing or too-short secret. This file reads their MODEL definitions and
# nothing else, so a throwaway secret is exactly right; skipping those services
# instead would leave part of the shipped surface ungated. A secret already
# configured strongly enough is left alone.
for _secret in (
    "HYPER_SESSION_SECRET",
    "HYPER_SECRET_KEY",
    "HYPER_ADMIN_SECRET",
    "HYPER_CSRF_SECRET",
):
    if len(os.environ.get(_secret, "")) < 32:
        os.environ[_secret] = secrets.token_urlsafe(48)

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "services"))

import hyperdjango.admin  # noqa: E402, F401
import hyperdjango.auth.sessions  # noqa: E402, F401
import hyperdjango.auth.user  # noqa: E402, F401
import hyperdjango.cache  # noqa: E402, F401
import hyperdjango.idempotency.database  # noqa: E402, F401
import hyperdjango.metering  # noqa: E402, F401
import hyperdjango.orgs.api_keys  # noqa: E402, F401
import hyperdjango.orgs.models  # noqa: E402, F401
import hyperdjango.pool  # noqa: E402, F401
import hyperdjango.pricing  # noqa: E402, F401
import hyperdjango.ratelimit  # noqa: E402, F401
import hyperdjango.security  # noqa: E402, F401
import hyperdjango.slow_queries  # noqa: E402, F401
import hyperdjango.tenancy  # noqa: E402, F401
import hyperdjango.timeline  # noqa: E402, F401
import hyperdjango.webhooks  # noqa: E402, F401
from hyperdjango.counters import CounterCache, bind_counter  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.db.pgzig_connection import DatabaseError  # noqa: E402
from hyperdjango.expressions import Q  # noqa: E402
from hyperdjango.fixtures import _sort_by_dependencies  # noqa: E402
from hyperdjango.migrations import (  # noqa: E402
    AddTableTrigger,
    DatabaseIntrospector,
    DropTableTrigger,
    ModelExtractor,
    ModelSchema,
    Operation,
    SchemaDiffer,
    SchemaRepairer,
)
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import (  # noqa: E402
    Field,
    Model,
    _model_registry,
    create_extension,
    create_table_for_model,
    model_triggers,
)
from hyperdjango.table_triggers import drop_trigger_sql  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    MAX_IDENT,
    check,
    finish,
    isolated_database_locator,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field as read_field  # noqa: E402
from hyperdjango.testkit.reads import parse_json_object, strs  # noqa: E402

DB_URL = isolated_database_url()


# ── Models whose Meta declares row triggers ─────────────────────────────────
# Created with the shipped surface below, so the empty diff covers them; the
# trigger cases after it then take the database back to an older shape and
# migrate it forward.


class MdForum(TimestampMixin, Model):
    class Meta:
        table = "mdiff_forums"

    id: int = Field(primary_key=True, auto=True)
    post_count: int = Field(default=0)
    visible_count: int = Field(default=0)


class MdPost(TimestampMixin, Model):
    class Meta:
        table = "mdiff_posts"
        counters = (
            CounterCache(MdForum, "post_count", fk="forum_id"),
            CounterCache(
                MdForum, "visible_count", fk="forum_id", where=Q(is_hidden=False)
            ),
        )

    id: int = Field(primary_key=True, auto=True)
    forum_id: int | None = Field(default=None, foreign_key=MdForum)
    is_hidden: bool = Field(default=False)


class MdLedger(TimestampMixin, Model):
    class Meta:
        table = "mdiff_ledger"
        append_only = True

    id: int = Field(primary_key=True, auto=True)
    amount: int = Field(default=0)


class MdTokenRow(TimestampMixin, Model):
    class Meta:
        table = "mdiff_token_rows"
        change_token = "version"

    id: int = Field(primary_key=True, auto=True)
    version: str = Field(default="", editable=False)
    value: str = Field(default="")


_TRIGGER_MODELS: tuple[type[Model], ...] = (MdPost, MdLedger, MdTokenRow)

# Tables the framework owns but whose model module is not imported here would be
# reported as "in the database, not in the models" — there are none, because
# every framework model module is imported above. Nothing is exempted from the
# diff; an exemption list is how a gate like this stops meaning anything.

#: The tables this process registered before any service was imported: the
#: platform's own models and this file's trigger models.
_PLATFORM_TABLES: frozenset[str] = frozenset(_model_registry)

#: How many services are diffed at once, each in a process of its own.
SERVICE_CONCURRENCY = 4
#: How long one service's process may take: its imports, every table it needs
#: created in its schema, two reads of the catalog.
SERVICE_TIMEOUT_S = 300.0
#: The line a service's process answers with, followed by its JSON result.
_RESULT_MARK = "MIGRATION-DIFF-SERVICE "


@dataclass(frozen=True, slots=True)
class SurfaceDiff:
    """One process's diff of the models it owns: what would not import, what
    could not be created, and the operations each of two reads found."""

    import_failures: tuple[str, ...]
    create_failures: tuple[str, ...]
    models: int
    ops: tuple[str, ...]
    ops_again: tuple[str, ...]

    @staticmethod
    def unanswered(why: str) -> SurfaceDiff:
        """A process that gave no result: reported where an import failure is."""
        return SurfaceDiff((why,), (), 0, (), ())

    def to_json(self) -> str:
        return json.dumps(
            {
                "import_failures": list(self.import_failures),
                "create_failures": list(self.create_failures),
                "models": self.models,
                "ops": list(self.ops),
                "ops_again": list(self.ops_again),
            }
        )

    @staticmethod
    def from_json(text: str) -> SurfaceDiff:
        body = parse_json_object(text)
        return SurfaceDiff(
            tuple(strs(body, "import_failures")),
            tuple(strs(body, "create_failures")),
            read_field(body, "models", int),
            tuple(strs(body, "ops")),
            tuple(strs(body, "ops_again")),
        )


def _service_modules(service: str) -> list[str]:
    """``service``'s model-defining modules, by canonical path (the registry's
    app_path form, services.<name>.app): the short form reads ``<name>`` off
    the services/ directory, and a service named like the library it fronts
    (pyjobby) would then shadow that library. Both ``models.py`` and
    ``app.py``, because services split that either way."""
    folder = ROOT / "services" / service
    return [
        f"services.{service}.{module}"
        for module in ("models", "app")
        if (folder / f"{module}.py").exists()
    ]


def _services() -> list[str]:
    """Every bundled service, walked rather than listed so a new one is
    covered the day it is added."""
    return [
        service.name
        for service in sorted((ROOT / "services").iterdir())
        if service.is_dir()
        and not service.name.startswith("_")
        and _service_modules(service.name)
    ]


def _import_service(service: str) -> list[str]:
    """Import ``service``'s model definitions. Returns what failed."""
    failures: list[str] = []
    for name in _service_modules(service):
        try:
            importlib.import_module(name)
        except Exception as exc:  # noqa: BLE001
            # blind-except: a module that cannot be imported is REPORTED as a
            # gap in coverage (the caller fails on a non-empty list); the point
            # is to name every one of them in a single run rather than to stop
            # at the first.
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
    return failures


async def _create_every_table(db: Database) -> list[str]:
    """Run the CREATE TABLE side of ``hyper setup`` for every registered model.

    Same functions the CLI's ``setup`` command calls, in the same FK-dependency
    order, so what lands in the database is what ``hyper setup`` would have put
    there. Returns the tables that could not be created.
    """
    for extension in ("vector", "pg_trgm"):
        # An extension the server does not have makes the models that need it
        # undiffable; those tables report as creation failures below instead.
        with contextlib.suppress(DatabaseError, RuntimeError):
            await create_extension(db, extension)

    failures: list[str] = []
    seen: set[str] = set()
    for model_cls in _sort_by_dependencies(list(_model_registry.values())):
        table = model_cls._meta.table
        if not table or table in seen:
            continue
        seen.add(table)
        try:
            await create_table_for_model(model_cls, db=db)
        except (DatabaseError, RuntimeError) as exc:
            failures.append(f"{table}: {exc}")
    return failures


async def _diff_owned(db: Database, owned: frozenset[str]) -> SurfaceDiff:
    """Create every registered model's table in ``db``'s schema and diff the
    ``owned`` tables against their models, twice."""
    create_failures = await _create_every_table(db)
    schemas = [s for s in ModelExtractor.extract_all() if s.table in owned]
    reads: list[tuple[str, ...]] = []
    for _ in range(2):
        # The second read: an operation that appears only on it would be one
        # this run had already applied.
        snapshot = await DatabaseIntrospector.introspect(db, only_tables=owned)
        reads.append(
            tuple(
                sorted(op.description() for op in SchemaDiffer.diff(schemas, snapshot))
            )
        )
    return SurfaceDiff((), tuple(create_failures), len(schemas), reads[0], reads[1])


def _check_surface(what: str, found: SurfaceDiff) -> None:
    check(
        f"{what}: its models import",
        not found.import_failures,
        "; ".join(found.import_failures),
    )
    check(
        f"{what}: every model's table can be created",
        not found.create_failures,
        "; ".join(found.create_failures),
    )
    check(
        f"{what}: a freshly created schema has nothing to migrate",
        not found.ops,
        f"{len(found.ops)} pending operation(s): " + "; ".join(found.ops[:40]),
    )
    check(
        f"{what}: and it is still empty when asked a second time",
        not found.ops_again,
        f"{len(found.ops_again)} operation(s): " + "; ".join(found.ops_again[:40]),
    )


def _service_schema(own: str, service: str) -> str:
    """The schema ``service``'s process creates its tables in: this file's
    schema with the service's name, within PostgreSQL's identifier limit."""
    return f"{own}_{service}"[:MAX_IDENT]


async def _diff_service(
    service: str, own_path: str, admin: Database, slots: asyncio.Semaphore
) -> SurfaceDiff:
    """Run ``service``'s diff in a process of its own, in a schema of its own
    (a service app is a composition root: hyperticket and hyperpager each
    install messaging on their own queue at import, which one process
    refuses twice, as one deployment would)."""
    own, *rest = own_path.split(",")
    schema = _service_schema(own, service)
    search_path = ",".join([schema, *rest])
    async with slots:
        await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
        await admin.execute(f"CREATE SCHEMA {schema}")
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                __file__,
                "--service",
                service,
                "--search-path",
                search_path,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT,
            )
            try:
                out, _ = await asyncio.wait_for(proc.communicate(), SERVICE_TIMEOUT_S)
            except TimeoutError:
                proc.kill()
                await proc.wait()
                return SurfaceDiff.unanswered(
                    f"services.{service}: no answer in {SERVICE_TIMEOUT_S:g}s"
                )
        finally:
            await admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
    text = out.decode("utf-8", errors="replace")
    for line in reversed(text.splitlines()):
        if line.startswith(_RESULT_MARK):
            return SurfaceDiff.from_json(line.removeprefix(_RESULT_MARK))
    return SurfaceDiff.unanswered(
        f"services.{service}: exited {proc.returncode} with no result: {text[-1500:]}"
    )


async def _service_process(service: str, search_path: str) -> None:
    """A service's process: import it, create every table it needs in its
    own schema, and diff the tables its import registered (its own models and
    any platform module only it pulls in); print the result."""
    import_failures = _import_service(service)
    owned = frozenset(_model_registry) - _PLATFORM_TABLES
    db = Database(DB_URL, max_size=2, search_path=search_path)
    await db.connect()
    set_db(db)
    try:
        found = await _diff_owned(db, owned)
    finally:
        await db.disconnect()
    found = replace(found, import_failures=tuple(import_failures))
    print(_RESULT_MARK + found.to_json(), flush=True)


async def test_shipped_models_have_no_pending_migration(db: Database) -> None:
    print("\n=== Model/table diff across the shipped surface ===")
    platform = await _diff_owned(db, _PLATFORM_TABLES)
    _check_surface("the platform", platform)

    # One service per process, as one deployment runs one: every service's
    # result is named in this run, whichever fail. A service may own no table
    # (hello, benchmark_app, live_config); the surface as a whole may not be
    # a handful.
    own_path = isolated_database_locator().search_path
    slots = asyncio.Semaphore(SERVICE_CONCURRENCY)
    services = _services()
    found = await asyncio.gather(
        *(_diff_service(service, own_path, db, slots) for service in services)
    )
    for service, result in zip(services, found, strict=True):
        _check_surface(f"services.{service}", result)
    diffed = platform.models + sum(result.models for result in found)
    check(
        "the shipped surface is more than a handful of models",
        diffed >= 100,
        f"only {diffed} tables diffed — did the imports above fail?",
    )


async def _live_triggers(db: Database, table: str) -> list[str]:
    snapshot = await DatabaseIntrospector.introspect(db, only_tables=frozenset({table}))
    return snapshot.tables[table].triggers


def _described(ops: list[Operation]) -> list[str]:
    return sorted(op.description() for op in ops)


async def _counts(db: Database, forum_id: int) -> tuple[int, int]:
    row = await db.query_one(
        "SELECT post_count, visible_count FROM mdiff_forums WHERE id = $1", forum_id
    )
    return row["post_count"], row["visible_count"]


async def test_declared_triggers_are_in_the_schema_and_the_diff(
    schemas: list[ModelSchema], db: Database
) -> None:
    """A model's counters, append-only guard and change token are part of what
    the diff compares, and a freshly set-up table carries exactly those."""
    print("\n=== Meta-declared row triggers ===")
    by_table = {s.table: s for s in schemas}
    for model in _TRIGGER_MODELS:
        table = model._meta.table
        declared = sorted(t.name for t in by_table[table].triggers)
        check(
            f"{table}: the extracted schema carries the model's triggers",
            declared == sorted(t.name for t in model_triggers(model)) and declared,
            f"{declared}",
        )
        live = await _live_triggers(db, table)
        check(
            f"{table}: hyper setup's table carries exactly those triggers",
            sorted(live) == declared,
            f"live {live}, declared {declared}",
        )


async def test_a_removed_counter_is_a_drop(
    schemas: list[ModelSchema], db: Database
) -> None:
    """The model stops declaring the conditional counter: makemigrations emits
    one DropTableTrigger naming it, and nothing else."""
    removed = model_triggers(MdPost)[1]
    kept = model_triggers(MdPost)[:1]
    narrowed = [
        replace(s, triggers=kept) if s.table == "mdiff_posts" else s for s in schemas
    ]
    ops = SchemaDiffer.diff(narrowed, await DatabaseIntrospector.introspect(db))
    check(
        "a removed counter diffs to one DropTableTrigger naming its trigger",
        len(ops) == 1
        and isinstance(ops[0], DropTableTrigger)
        and ops[0].name == removed.name
        and ops[0].table == "mdiff_posts",
        _described(ops),
    )


async def test_an_added_counter_is_an_add(
    schemas: list[ModelSchema], db: Database
) -> None:
    """A database set up before the model declared its counter has no trigger:
    makemigrations emits one AddTableTrigger, applying it leaves nothing to
    migrate, and the counter keeps counting."""
    added = model_triggers(MdPost)[0]
    await db.execute(drop_trigger_sql("mdiff_posts", added.name))
    ops = SchemaDiffer.diff(schemas, await DatabaseIntrospector.introspect(db))
    check(
        "a counter the table lacks diffs to one AddTableTrigger for it",
        len(ops) == 1
        and isinstance(ops[0], AddTableTrigger)
        and ops[0].trigger.name == added.name,
        _described(ops),
    )
    for op in ops:
        await db.execute(op.up_sql())
    after = SchemaDiffer.diff(schemas, await DatabaseIntrospector.introspect(db))
    check("after applying it nothing is left to migrate", not after, _described(after))


# The DDL an earlier release installed for these declarations: a counter's
# trigger and function under the counter's bare identity, a shared append-only
# guard function under ``<table>_append_only``, and a shared change-token
# function under ``hyper_change_token``. The counter body is that release's.
def _legacy_counter_ddl(family: str) -> list[str]:
    return [
        f"CREATE OR REPLACE FUNCTION {family}() RETURNS trigger AS $legacy$\n"
        "BEGIN\n"
        "    IF TG_OP <> 'INSERT' AND OLD.forum_id IS NOT NULL THEN\n"
        "        UPDATE mdiff_forums SET post_count = post_count - 1"
        " WHERE id = OLD.forum_id;\n"
        "    END IF;\n"
        "    IF TG_OP <> 'DELETE' AND NEW.forum_id IS NOT NULL THEN\n"
        "        UPDATE mdiff_forums SET post_count = post_count + 1"
        " WHERE id = NEW.forum_id;\n"
        "    END IF;\n"
        "    RETURN NULL;\n"
        "END;\n"
        "$legacy$ LANGUAGE plpgsql",
        f"CREATE TRIGGER {family} AFTER INSERT OR DELETE OR UPDATE OF forum_id "
        f"ON mdiff_posts FOR EACH ROW EXECUTE FUNCTION {family}()",
    ]


_LEGACY_APPEND_ONLY = [
    "CREATE OR REPLACE FUNCTION hyper_append_only_guard() RETURNS trigger AS $$\n"
    "BEGIN\n"
    "    RAISE EXCEPTION 'append-only table %: % is not permitted', "
    "TG_TABLE_NAME, TG_OP USING ERRCODE = 'restrict_violation';\n"
    "END;\n"
    "$$ LANGUAGE plpgsql",
    "CREATE TRIGGER mdiff_ledger_append_only BEFORE UPDATE OR DELETE ON "
    "mdiff_ledger FOR EACH ROW EXECUTE FUNCTION hyper_append_only_guard()",
]

_LEGACY_CHANGE_TOKEN = [
    "CREATE OR REPLACE FUNCTION hyper_change_token_guard() RETURNS trigger AS $$\n"
    "BEGIN\n"
    "    NEW := jsonb_populate_record(NEW, jsonb_build_object(TG_ARGV[0], "
    "gen_random_uuid()::text));\n"
    "    RETURN NEW;\n"
    "END;\n"
    "$$ LANGUAGE plpgsql",
    "CREATE TRIGGER hyper_change_token BEFORE INSERT OR UPDATE ON "
    "mdiff_token_rows FOR EACH ROW EXECUTE FUNCTION "
    "hyper_change_token_guard('version')",
]


async def _to_the_legacy_shape(db: Database) -> None:
    """Every Meta trigger replaced by what the earlier release installed."""
    for model in _TRIGGER_MODELS:
        for trigger in model_triggers(model):
            await db.execute(drop_trigger_sql(trigger.table, trigger.name))
    for sql in (
        *_legacy_counter_ddl(bind_counter(MdPost, MdPost._meta.counters[0]).family),
        *_LEGACY_APPEND_ONLY,
        *_LEGACY_CHANGE_TOKEN,
    ):
        await db.execute(sql)


async def test_an_old_schema_migrates_to_counters_that_count(
    schemas: list[ModelSchema], db: Database
) -> None:
    """A database whose triggers an earlier release installed: the diff adds
    every current trigger and drops every old one, applied in one transaction;
    afterwards nothing is left to migrate and each child write moves each
    count exactly once — the old counter trigger is not left counting beside
    the new one."""
    await _to_the_legacy_shape(db)
    ops = SchemaDiffer.diff(schemas, await DatabaseIntrospector.introspect(db))
    adds = sorted(op.trigger.name for op in ops if isinstance(op, AddTableTrigger))
    drops = sorted(op.name for op in ops if isinstance(op, DropTableTrigger))
    want_adds = sorted(t.name for m in _TRIGGER_MODELS for t in model_triggers(m))
    want_drops = sorted(
        [
            bind_counter(MdPost, MdPost._meta.counters[0]).family,
            "hyper_change_token",
            "mdiff_ledger_append_only",
        ]
    )
    check(
        "the old schema diffs to every current trigger added",
        adds == want_adds,
        f"added {adds}, want {want_adds}",
    )
    check(
        "and every trigger the earlier release installed dropped",
        drops == want_drops and len(ops) == len(adds) + len(drops),
        _described(ops),
    )
    async with db.transaction():
        for op in ops:
            await db.execute(op.up_sql())
    after = SchemaDiffer.diff(schemas, await DatabaseIntrospector.introspect(db))
    check(
        "the migrated schema has nothing left to migrate", not after, _described(after)
    )

    forum = MdForum()
    await forum.save()
    start = await _counts(db, forum.id)
    post = MdPost(forum_id=forum.id)
    await post.save()
    check(
        "an insert moves each count by exactly one",
        await _counts(db, forum.id) == (start[0] + 1, start[1] + 1),
        f"{start} -> {await _counts(db, forum.id)}",
    )
    await MdPost.objects.filter(id=post.id).update(is_hidden=True)
    check(
        "hiding the post moves only the conditional count",
        await _counts(db, forum.id) == (start[0] + 1, start[1]),
        f"{await _counts(db, forum.id)}",
    )
    await MdPost.objects.filter(id=post.id).delete()
    check(
        "deleting it takes it off the unconditional count",
        await _counts(db, forum.id) == start,
        f"{await _counts(db, forum.id)}",
    )

    ledger = MdLedger(amount=5)
    await ledger.save()
    refused = ""
    try:
        await db.execute("UPDATE mdiff_ledger SET amount = 6 WHERE id = $1", ledger.id)
    except DatabaseError as exc:
        refused = str(exc)
    check(
        "the migrated append-only table still refuses an UPDATE",
        "append-only table mdiff_ledger" in refused,
        refused or "the UPDATE ran",
    )
    row = MdTokenRow(value="a")
    await row.save()
    before = await db.query_val(
        "SELECT version FROM mdiff_token_rows WHERE id = $1", row.id
    )
    await db.execute("UPDATE mdiff_token_rows SET value = 'b' WHERE id = $1", row.id)
    token = await db.query_val(
        "SELECT version FROM mdiff_token_rows WHERE id = $1", row.id
    )
    check(
        "the migrated change token is replaced on a raw UPDATE",
        bool(before) and bool(token) and token != before,
        f"{before!r} -> {token!r}",
    )


async def test_setup_and_repair_replace_the_old_shape(
    schemas: list[ModelSchema], db: Database
) -> None:
    """``hyper setup`` on the old shape: creating the tables installs the
    current triggers and drops their predecessors, and the repair it runs
    after leaves nothing — the same triggers the migration gives."""
    await _to_the_legacy_shape(db)
    for model in _TRIGGER_MODELS:
        await create_table_for_model(model, db=db)
    await SchemaRepairer.repair_all(db, list(_TRIGGER_MODELS))
    after = SchemaDiffer.diff(schemas, await DatabaseIntrospector.introspect(db))
    check(
        "setup and repair of the old shape leave nothing to migrate",
        not after,
        _described(after),
    )
    for model in _TRIGGER_MODELS:
        table = model._meta.table
        live = sorted(await _live_triggers(db, table))
        declared = sorted(t.name for t in model_triggers(model))
        check(
            f"{table}: setup leaves exactly the declared triggers",
            live == declared,
            f"live {live}, declared {declared}",
        )


async def run() -> int:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await test_shipped_models_have_no_pending_migration(db)
        schemas = ModelExtractor.extract_all()
        await test_declared_triggers_are_in_the_schema_and_the_diff(schemas, db)
        await test_a_removed_counter_is_a_drop(schemas, db)
        await test_an_added_counter_is_an_add(schemas, db)
        await test_an_old_schema_migrates_to_counters_that_count(schemas, db)
        await test_setup_and_repair_replace_the_old_shape(schemas, db)
    finally:
        await db.disconnect()
    return finish()


def main() -> int:
    return asyncio.run(run())


if __name__ == "__main__":
    if sys.argv[1:2] == ["--service"]:
        # A service's own process (see _diff_service): argv is
        # --service <name> --search-path <path>.
        asyncio.run(_service_process(sys.argv[2], sys.argv[4]))
    else:
        run_main(main)
