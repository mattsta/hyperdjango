#!/usr/bin/env python3
"""Operator, admin and REST listings read a bounded number of rows.

What was wrong. Every listing an operator or a client can open read its whole
table and trimmed afterwards, if at all. A REST viewset with no
``pagination_class`` (the default) answered ``GET /items/`` with every row of
the model; a ``ListView`` with ``per_page = 0`` did the same. The admin's
inline block loaded every child of the parent (``SELECT * … WHERE fk = $1``,
no LIMIT), though ``InlineConfig.max_num`` existed to cap it. The RBAC audit
reader loaded every audit row and sliced the first fifty in Python.
``dumpdata`` read every row of every table into one list and then built one
JSON string of all of them, and ``hyper dumpdata --natural-key -o FILE``
printed "Dumped to FILE" without writing the file at all. The status timeline
returned every entity holding a status in one list, kept a second, unused
authority on what "active" means, recorded every mixin-written event under
tenant 0, and ``cleanup(days)`` deleted history an escalation rule was still
counting. Separately, hyperticket's SLA, auto-close and retention sweeps were
documented as scheduled and scheduled by nothing.

Why it mattered. Each read's cost was the table's size, which only grows: one
large tenant turns an operator page, a dump or a list endpoint into a request
that spends the process's memory. A listing cut short without saying so is
worse than one refused — the caller cannot tell it from the whole.

What the fix is. ``REQUEST_MAX_LIMIT`` is the platform's one ceiling on the
rows a read may return. ``QuerySet.all_within(cap)`` reads ``cap + 1`` rows
and refuses a listing past ``cap`` by name (``ListingTooLargeError``, 500:
the view must be paginated, which is the server's to fix); the native REST
path reads with ``LIMIT cap`` and asks whether a row lies past it only when
the body is long enough to hold ``cap`` rows. Pagination classes cap their
configured sizes at the ceiling. The admin inline reads at most ``max_num``
(capped by the ceiling) and says when there are more. The audit reader's
LIMIT is SQL's. ``dumpdata`` streams through ``aiterator`` into a writer that
emits the same text ``json.dumps`` did, into a file that appears only once
complete. The timeline pages entities by keyset, keeps what the longest
escalation window counts, records a mixin's event in the entity's tenant,
and has one activeness authority. Hyperticket's sweeps are schedules on its
maintenance job queue, rows in ``jorb_schedule`` fired once per tick.

What this proves, by outcome:
  * an unpaginated REST list (Python path and native JSON path) answers every
    row at the ceiling and refuses one row past it with a 500, never a
    shortened list; a paginated one whose configured page size is above the
    ceiling returns a ceiling-sized page instead of refusing the client;
  * ``all_within`` returns a complete listing, honours the queryset's own
    smaller slice, and raises naming the listing and the ceiling;
  * the admin inline shows ``max_num`` rows and flags that more exist;
  * the activity trail reader returns exactly the newest ``limit`` events;
  * ``write_dump`` emits byte-for-byte what ``json.dumps(records)`` did at
    every indent, across fetch chunks; a dump round-trips through
    ``loaddata``; a dump that fails leaves no file behind; and the CLI's
    ``--natural-key --output`` writes the file it reports;
  * ``holders`` walks every holder exactly once by keyset batches (one held
    through two events too) and refuses a batch over the ceiling; ``cleanup(0)`` keeps an ended event an
    escalation window still counts and deletes one past it; the mixin records
    an event in the tenant its declaration names or its row-scope column;
  * hyperticket declares each sweep under a fixed name; two processes'
    declarations are the same one row per schedule, and each sweep fired
    runs to completion (once per tick across schedulers is the engine's,
    held by the job engine's ``pyjobby_tests/test_interval_schedules.py``).

Measured peak RSS: ~200 MB (one hyperticket ``hyper setup``, small tables).

# hyper-test: db_isolated
"""

# hyper-test-scans: scratch

import asyncio
import contextlib
import io
import json
import pathlib
import tempfile
from dataclasses import dataclass
from datetime import timedelta

from hyperdjango import HyperApp, cli
from hyperdjango.admin import HyperAdmin
from hyperdjango.admin import _recent_activity as recent_activity
from hyperdjango.admin.fields import InlineConfig
from hyperdjango.audit import EntityRef, record_activity
from hyperdjango.database import Database, set_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.fixtures import (
    _stream_to_path,
    dumpdata,
    loaddata,
    write_dump,
)
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.limits import max_limit
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.query import ListingTooLargeError
from hyperdjango.rest import (
    AllowAny,
    APIRouter,
    ModelSerializer,
    ModelViewSet,
    PageNumberPagination,
)
from hyperdjango.retention import SWEEP_JOB_NAME
from hyperdjango.tenancy import TenantMixin
from hyperdjango.testing import TestClient
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.timeline import (
    EscalationEngine,
    EscalationRule,
    StatusTimelineMixin,
    TimelineManager,
    escalation_horizon,
    register_timeline_entity,
)
from services.hyperticket.tasks.schedule import SWEEPS, declare_schedules

# env-boundary: the suite-local database locator every db_isolated file
# resolves, not a framework configuration read.
DB_URL = isolated_database_url()

CAP = 5


class BrItem(TimestampMixin, Model):
    class Meta:
        table = "br_items"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


class BrItemSerializer(ModelSerializer):
    class Meta:
        model = BrItem
        fields = ["id", "name"]


class NativeItems(ModelViewSet):
    serializer_class = BrItemSerializer
    model = BrItem
    permission_classes = (AllowAny,)
    ordering = ("id",)


class PythonItems(NativeItems):
    use_native_json = False


class BigPage(PageNumberPagination):
    page_size = 50
    max_page_size = 50


class PagedItems(PythonItems):
    pagination_class = BigPage


class BrParent(TimestampMixin, Model):
    class Meta:
        table = "br_parents"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)


class BrChild(TimestampMixin, Model):
    class Meta:
        table = "br_children"

    id: int = Field(primary_key=True, auto=True)
    parent_id: int = Field(foreign_key=BrParent, on_delete="CASCADE")
    title: str = Field(max_length=100)


class BrEmpty(TimestampMixin, Model):
    class Meta:
        table = "br_empty"

    id: int = Field(primary_key=True, auto=True)


class BrProbe(StatusTimelineMixin, TimestampMixin, Model):
    """A timeline entity whose events belong to the tenant ``org_ref`` names."""

    class TimelineConfig:
        entity_type = "br_probe"
        tenant_field = "org_ref"
        categories = {"moderation": ["banned", "warned"]}

    class Meta:
        table = "br_probes"

    id: int = Field(primary_key=True, auto=True)
    org_ref: int = Field(default=0)


class BrScopedProbe(StatusTimelineMixin, TenantMixin, TimestampMixin, Model):
    """A tenant-scoped timeline entity: its row-scope column is its tenant."""

    class TimelineConfig:
        entity_type = "br_scoped_probe"
        categories = {"moderation": ["banned"]}

    class Meta:
        table = "br_scoped_probes"

    id: int = Field(primary_key=True, auto=True)


def build_app() -> HyperApp:
    app = HyperApp(title="bounded-reads", debug=False)
    router = APIRouter(prefix="/api")
    router.register("native", NativeItems, basename="native")
    router.register("python", PythonItems, basename="python")
    router.register("paged", PagedItems, basename="paged")
    router.mount(app.router, namespace="api")
    return app


# ── REST ───────────────────────────────────────────────────────────────────


async def test_rest_listings(client: TestClient) -> None:
    print("\n── unpaginated REST listings ──")
    for i in range(CAP):
        await BrItem.objects.create(name=f"item-{i}")
    with override_setting("REQUEST_MAX_LIMIT", CAP):
        for path in ("native", "python"):
            full = client.get(f"/api/{path}/")
            body = full.json() if full.status == 200 else None
            check(
                f"{path}: at the ceiling every row comes back",
                full.status == 200 and isinstance(body, list) and len(body) == CAP,
                f"status {full.status} body {body!r}",
            )
        await BrItem.objects.create(name="one-past")
        for path in ("native", "python"):
            over = client.get(f"/api/{path}/")
            check(
                f"{path}: one row past the ceiling is refused, not shortened",
                over.status == 500 and not isinstance(over.json(), list),
                f"status {over.status}",
            )
        paged = client.get("/api/paged/")
        page = paged.json() if paged.status == 200 else {}
        check(
            "a configured page size above the ceiling is capped, not refused",
            paged.status == 200 and len(page.get("results", [])) == CAP,
            f"status {paged.status} body {page!r}",
        )

    print("\n── all_within ──")
    rows = await BrItem.objects.order_by("id").all_within(CAP + 1, what="items")
    check("all_within returns the complete listing", len(rows) == CAP + 1)
    sliced = await BrItem.objects.order_by("id").limit(2).all_within(CAP, what="x")
    check("a queryset's own smaller slice is honoured", len(sliced) == 2)
    try:
        await BrItem.objects.all_within(CAP, what="the items listing")
        check("past the cap all_within refuses", False)
    except ListingTooLargeError as exc:
        check(
            "past the cap all_within refuses, naming the listing and the ceiling",
            "the items listing" in str(exc) and str(CAP) in str(exc),
            str(exc),
        )


# ── admin inline ───────────────────────────────────────────────────────────


async def test_admin_inline(db: Database) -> None:
    print("\n── admin inline ──")
    parent = await BrParent.objects.create(name="p")
    for i in range(3):
        await BrChild.objects.create(parent_id=parent.id, title=f"c{i}")
    app = HyperApp(title="bounded-inline")
    admin = HyperAdmin(app, prefix="/bri")
    config = admin.register(
        BrParent,
        list_display=["name"],
        inlines=[InlineConfig(model_class=BrChild, fields=["title"], max_num=2)],
    )
    app._db = db
    ctx = (await admin._build_inline_context(config, parent_pk=parent.id))[0]
    check(
        "the inline shows max_num rows",
        [r["pk"] for r in ctx["rows"]] == [1, 2],
        repr([r["pk"] for r in ctx["rows"]]),
    )
    check("and says more exist", ctx["truncated"] is True and ctx["shown_cap"] == 2)
    config.inlines[0].max_num = None
    whole = (await admin._build_inline_context(config, parent_pk=parent.id))[0]
    check(
        "with no max_num every child under the ceiling shows, unflagged",
        len(whole["rows"]) == 3 and whole["truncated"] is False,
    )


# ── RBAC audit ─────────────────────────────────────────────────────────────


async def test_rbac_audit(db: Database) -> None:
    print("\n── activity trail reader ──")
    for i in range(8):
        await record_activity("grant", EntityRef("group", i), db=db)
    recent = await recent_activity(db, 3)
    check(
        "the admin's activity reader returns exactly the newest limit events",
        [e.target_id for e in recent] == ["7", "6", "5"],
        repr([e.target_id for e in recent]),
    )


# ── fixtures ───────────────────────────────────────────────────────────────


@dataclass(slots=True)
class DumpArgs:
    """The argparse namespace ``hyper dumpdata`` hands cmd_dumpdata."""

    database: str
    models: list[str]
    output: str | None
    indent: int
    natural_key: list[str] | None


async def test_fixtures() -> None:
    print("\n── streaming dumpdata ──")
    records = json.loads(await dumpdata([BrItem]))
    check("the dump holds every row", len(records) == CAP + 1)
    for indent in (2, 0, None):
        out = io.StringIO()
        written = await write_dump([BrItem], out, indent=indent, chunk_size=2)
        check(
            f"indent={indent}: streamed across chunks, byte-identical to json.dumps",
            written == CAP + 1
            and out.getvalue()
            == json.dumps(records, indent=indent, ensure_ascii=False),
        )
    empty = io.StringIO()
    await write_dump([BrEmpty], empty)
    check("an empty table dumps as the empty array", empty.getvalue() == "[]")

    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "items.json"
        returned = await dumpdata([BrItem], output_path=str(path))
        check("dumpdata to a path returns the path", returned == str(path.resolve()))
        await BrItem.objects.filter(id__gte=1).delete()
        result = await loaddata(str(path))
        again = json.loads(await dumpdata([BrItem]))
        check(
            "the streamed file round-trips through loaddata",
            result.created + result.updated == CAP + 1
            and not result.errors
            and again == records,
            repr(result),
        )

        async def fails(out) -> int:
            out.write("[")
            raise RuntimeError("the database went away mid-dump")

        target = pathlib.Path(folder) / "broken.json"
        with contextlib.suppress(RuntimeError):
            await _stream_to_path(str(target), fails)
        check(
            "a dump that fails leaves no file, partial or final",
            not target.exists() and list(pathlib.Path(folder).iterdir()) == [path],
            repr(list(pathlib.Path(folder).iterdir())),
        )


def test_cli_natural_key_output() -> None:
    print("\n── hyper dumpdata --natural-key --output ──")
    with tempfile.TemporaryDirectory() as folder:
        path = pathlib.Path(folder) / "natural.json"
        cli.cmd_dumpdata(DumpArgs(DB_URL, ["br_items"], str(path), 2, ["name"]))
        written = json.loads(path.read_text()) if path.exists() else []
        check(
            "the file it reports is written, one natural-key record per row",
            len(written) == CAP + 1
            and all(r["natural_key_fields"] == ["name"] for r in written),
            f"{len(written)} records",
        )


# ── timeline ───────────────────────────────────────────────────────────────


async def test_timeline(db: Database) -> None:
    print("\n── timeline ──")
    tl = TimelineManager()
    register_timeline_entity(
        "br_ent", {"moderation": ["banned", "warned"], "appeal": ["banned"]}
    )
    for entity_id in range(1, 6):
        await tl.add_event("br_ent", entity_id, "moderation", "banned")
    # Entity 2 holds the status through a second event, which in (entity_id,
    # id) order lands on the boundary of the first two-event batch.
    await tl.add_event("br_ent", 2, "appeal", "banned")
    seen = [entity async for entity in tl.holders("br_ent", "banned", batch=2)]
    check(
        "holders walks every holder once, in order, by keyset batches — an "
        "entity held through two events across a batch boundary included",
        seen == [1, 2, 3, 4, 5],
        f"{seen}",
    )
    try:
        [
            entity
            async for entity in tl.holders("br_ent", "banned", batch=max_limit() + 1)
        ]
        check("a page size over the ceiling is refused", False)
    except HTTPException as exc:
        check("a page size over the ceiling is refused", exc.status_code == 400)

    engine = EscalationEngine()
    engine.add_rule(
        "br_ent",
        EscalationRule(
            trigger_status="warned",
            threshold=3,
            window=timedelta(days=30),
            consequence_category="moderation",
            consequence_status="banned",
        ),
    )
    check(
        "the rule's window is the escalation horizon",
        escalation_horizon() >= timedelta(days=30),
    )
    await db.execute("DELETE FROM hyper_status_events WHERE entity_type = 'br_ent'")
    insert = (
        "INSERT INTO hyper_status_events (entity_type, entity_id, category, status, "
        "started_at, ended_at, reason, end_reason, detail, tenant_id, created_at, "
        "updated_at) VALUES ('br_ent', $1, 'moderation', 'warned', "
        "now() - make_interval(days => $2), now() - make_interval(days => $3), "
        "'', '', '{}'::jsonb, 0, now(), now())"
    )
    await db.execute(insert, 101, 2, 1)
    await db.execute(insert, 102, 40, 35)
    await tl.cleanup(days=0)
    kept = {
        row["entity_id"]
        for row in await db.query(
            "SELECT entity_id FROM hyper_status_events WHERE entity_type = 'br_ent'"
        )
    }
    check(
        "cleanup(0) keeps an ended warning the window still counts, drops an older one",
        kept == {101},
        repr(kept),
    )

    probe = BrProbe(id=7, org_ref=42)
    event = await probe.set_status("moderation", "warned")
    check("the mixin records the event in its declared tenant", event.tenant_id == 42)
    scoped = BrScopedProbe(id=8, tenant_id=9)
    event = await scoped.set_status("moderation", "banned")
    check("a row-scoped entity's event carries its tenant", event.tenant_id == 9)
    event = await probe.set_status("moderation", "banned", tenant_id=5)
    check("an explicit tenant_id still wins", event.tenant_id == 5)


# ── hyperticket schedule ───────────────────────────────────────────────────


async def test_hyperticket_schedule(db: Database) -> None:
    print("\n── hyperticket sweeps ──")
    # Two server processes' declarations of the same queue. Their schedulers
    # stay off: fire_schedule drives each tick here.
    queues = [
        JobQueue(
            db,
            name="hyperticket.maintenance",
            workers=1,
            poll_interval_seconds=0.1,
            scheduler_interval_seconds=None,
        )
        for _ in range(2)
    ]
    for queue in queues:
        declare_schedules(queue)
    # The helpdesk's sweeps, and the platform's one retention sweep beside them.
    names = {sweep.name for sweep in SWEEPS} | {SWEEP_JOB_NAME}
    first = await queues[0].sync_schedules()
    second = await queues[1].sync_schedules()
    check(
        "every sweep is a schedule under its fixed name",
        set(first.created) == names,
        repr(first),
    )
    check(
        "a second process's declaration is the same rows",
        set(second.unchanged) == names and not second.created and not second.updated,
        repr(second),
    )
    rows = await db.query_val(
        "SELECT count(*) FROM jorb_schedule WHERE queue = $1", "hyperticket.maintenance"
    )
    check("one row per schedule", rows == len(names), repr(rows))
    queues[0].start()
    try:
        for sweep in SWEEPS:
            job_id = await queues[0].fire_schedule(sweep.name)
            outcome = await queues[0].client.wait_for_result(job_id, timeout=60)
            check(
                f"{sweep.name}: the run completed",
                isinstance(outcome, int),
                repr(outcome),
            )
    finally:
        await asyncio.to_thread(queues[0].stop, 15)


async def setup_tables(db: Database) -> None:
    for model in (BrItem, BrParent, BrChild, BrEmpty):
        await create_table_for_model(model, db=db, drop=True)


def main() -> bool:
    hyper_setup("services.hyperticket.app:app")
    db = Database(DB_URL, max_size=8)
    asyncio.run(db.connect())
    set_db(db)
    asyncio.run(setup_tables(db))
    client = TestClient(build_app())
    asyncio.run(test_rest_listings(client))
    asyncio.run(test_admin_inline(db))
    asyncio.run(test_rbac_audit(db))
    asyncio.run(test_fixtures())
    asyncio.run(test_timeline(db))
    asyncio.run(test_hyperticket_schedule(db))
    test_cli_natural_key_output()
    set_db(db)
    asyncio.run(db.disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
