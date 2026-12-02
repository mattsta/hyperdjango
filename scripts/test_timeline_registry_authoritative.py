# hyper-test: db_isolated
"""The timeline registry is the authority: an undeclared entity type is refused.

What was wrong. The timeline keeps a registry of each entity type's declared
categories and statuses (a ``StatusTimelineMixin`` ``TimelineConfig`` or
``register_timeline_entity``), and its writer — ``TimelineManager.add_event``
/ ``end_status`` and ``EscalationEngine.add_rule`` — refused a category or
status the declaration lacked. An entity type nothing declared was waved
through: ``validate_timeline_write`` returned when it found no declaration. A
misspelt type (``"usr"``) wrote a ban no reader asks about, and any caller
could fill the table with categories no declaration describes.

What the fix is. ``validate_timeline_write`` refuses an undeclared entity
type by name, listing the declared ones.

What this proves, against a real database: ``add_event`` and ``end_status``
on an undeclared type raise naming it and write nothing; an escalation rule
for one is refused at registration; the same calls on a declared type still
write. And every entity type the shipped code writes or reads — the literal
first argument of each ``add_event``/``end_status``/``add_rule``/``active_status``
call and each
``entity_type = '...'`` / ``entity_type="..."`` literal in ``hyperdjango/`` and
``services/`` — is declared once the framework and the bundled services'
models are imported, so the refusal cannot turn a shipped write into an error.

Run: uv run hyper-test timeline_registry_authoritative
"""

import ast
import asyncio
import pathlib
import re
from datetime import timedelta

from _treescan import shipped

import hyperdjango.orgs.models  # noqa: F401  — declares the organization entity types
import hyperdjango.tenancy  # noqa: F401  — declares the tenant entity type
import services.hypernews.models  # noqa: F401  — declares user and forum
import services.hyperticket.models  # noqa: F401  — declares ticket
from hyperdjango.database import Database, set_db
from hyperdjango.models import create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.timeline import (
    _TIMELINE_REGISTRY,
    EscalationEngine,
    EscalationRule,
    StatusEvent,
    TimelineManager,
    register_timeline_entity,
)

DB_URL = isolated_database_url()
ROOT = pathlib.Path(__file__).resolve().parent.parent

register_timeline_entity("trg_widget", {"moderation": ["banned", "muted"]})

#: The timeline's writers — and ``active_status``, the condition a query reads
#: a status through — with how many positional arguments a call of each
#: carries at least (entity type first). ``span.add_event("name")`` — the
#: tracing API's verb of the same name — carries one and is not a timeline write.
WRITER_CALLS: dict[str, int] = {
    "add_event": 4,
    "end_status": 3,
    "add_rule": 2,
    "active_status": 2,
}
SQL_LITERAL = re.compile(r"entity_type\s*=\s*'([a-z_]+)'")


def shipped_entity_types() -> dict[str, list[str]]:
    """Every literal entity type the shipped code names, with where."""
    found: dict[str, list[str]] = {}
    for top in ("hyperdjango", "services"):
        for path in sorted(shipped((ROOT / top), "*.py")):
            source = path.read_text(encoding="utf-8")
            if not any(word in source for word in ("entity_type", *WRITER_CALLS)):
                continue
            where = str(path.relative_to(ROOT))
            for name in SQL_LITERAL.findall(source):
                found.setdefault(name, []).append(where)
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Call):
                    func = node.func
                    if isinstance(func, ast.Attribute):
                        called = func.attr
                    elif isinstance(func, ast.Name):
                        called = func.id
                    else:
                        called = None
                    if (
                        called in WRITER_CALLS
                        and len(node.args) >= WRITER_CALLS[called]
                        and isinstance(node.args[0], ast.Constant)
                        and isinstance(node.args[0].value, str)
                    ):
                        found.setdefault(node.args[0].value, []).append(where)
                    for kw in node.keywords:
                        if (
                            kw.arg == "entity_type"
                            and isinstance(kw.value, ast.Constant)
                            and isinstance(kw.value.value, str)
                        ):
                            found.setdefault(kw.value.value, []).append(where)
    return found


async def count(db: Database, entity_type: str) -> int:
    return await db.query_val(
        "SELECT count(*) FROM hyper_status_events WHERE entity_type = $1",
        entity_type,
    )


async def refused(coro) -> ValueError | None:
    try:
        await coro
    except ValueError as exc:
        return exc
    return None


async def run_tests() -> None:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(StatusEvent, db=db, drop=True)
        tl = TimelineManager()

        print("\n── an undeclared entity type is refused by every writer ──")
        exc = await refused(tl.add_event("trg_gizmo", 1, "moderation", "banned", db=db))
        check(
            "add_event on an undeclared type raises naming it",
            exc is not None and "trg_gizmo" in str(exc) and "not declared" in str(exc),
            repr(exc),
        )
        check(
            "and writes nothing",
            await count(db, "trg_gizmo") == 0,
        )
        exc = await refused(tl.end_status("trg_gizmo", 1, "moderation", db=db))
        check(
            "end_status on an undeclared type raises naming it",
            exc is not None and "trg_gizmo" in str(exc),
            repr(exc),
        )
        try:
            EscalationEngine().add_rule(
                "trg_gizmo",
                EscalationRule(
                    trigger_status="warned",
                    threshold=2,
                    window=timedelta(days=1),
                    consequence_category="moderation",
                    consequence_status="banned",
                ),
            )
            rule_exc: ValueError | None = None
        except ValueError as caught:
            rule_exc = caught
        check(
            "an escalation rule for an undeclared type is refused at registration",
            rule_exc is not None and "trg_gizmo" in str(rule_exc),
            repr(rule_exc),
        )

        print("\n── a declared entity type still writes ──")
        event = await tl.add_event("trg_widget", 1, "moderation", "banned", db=db)
        check(
            "add_event on a declared type records the event",
            event.id is not None and await count(db, "trg_widget") == 1,
        )
        ended = await tl.end_status("trg_widget", 1, "moderation", db=db)
        check("end_status on a declared type ends it", ended is True, f"{ended}")

        print("\n── every entity type the shipped code names is declared ──")
        shipped = shipped_entity_types()
        check(
            "the scan finds the shipped entity types",
            {"user", "forum"} <= shipped.keys(),
            f"{sorted(shipped)}",
        )
        for name, places in sorted(shipped.items()):
            check(
                f"{name!r} is declared",
                name in _TIMELINE_REGISTRY,
                f"named in {sorted(set(places))}",
            )
    finally:
        await db.disconnect()


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
