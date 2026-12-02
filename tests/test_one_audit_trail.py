"""Gate: one record of who did what -- ``hyperdjango.audit.ActivityEvent``.

The platform kept four trails of "who did what": the activity trail
(``ActivityEvent``), the admin's change log (``AuditLogEntry`` in
``hyper_audit_log``, written by ``AuditLog``), the RBAC trail
(``RBACAuditEntry`` in ``hyper_rbac_audit``, written by ``RBACauditLog``) and
the job engine's operator actor as free text. They differed in how they named
the actor (a foreign key and a ``via`` against bare text and a user id with no
key), in tenant scoping and in the target's key type, so "what did user 42 do"
was four queries with three actor shapes. The admin and the permission
checker (and the organization service through it) now record through
:func:`~hyperdjango.audit.record_activity` / ``record_activities``, and the two
tables are gone. (The job engine's ``jorb_history`` stays its own per-job
state history -- in the engine's database -- and already records an
``audit.Actor``.)

Held here, over the shipped tree (``hyperdjango/`` and ``services/``):

* no model but ``ActivityEvent`` is an audit trail: a model (a class with a
  ``Meta.table``) whose class name or table names an audit is refused, and so
  is a class named like a parallel trail's writer (``*AuditLog``,
  ``*AuditEntry``, ``*AuditTrail`` -- a serializer of the one trail's rows is
  a read shape, not a trail);
* no module writes an audit row but the one writer: an ``ActivityEvent(...)``
  construction outside ``hyperdjango/audit.py``, the trail's authority handle
  (``authority_objects(ActivityEvent, ...)``) outside the modules its
  ``Meta.write_authority`` names, a widening of that authority, and SQL that
  inserts, updates or deletes ``hyper_activity_events`` outside those modules
  are each refused;
* ``ActivityEvent.Meta.write_authority`` names exactly the writer and the
  retention verbs.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

from hyperdjango.audit import ActivityEvent

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")
TRAIL = "ActivityEvent"
TABLE = "hyper_activity_events"
WRITER = "hyperdjango/audit.py"
#: The modules ActivityEvent.Meta.write_authority names, as paths.
AUTHORITY = frozenset({"hyperdjango/audit.py", "hyperdjango/retention.py"})

_AUDIT_NAME = re.compile(r"audit", re.IGNORECASE)
_WRITER_NAME = re.compile(r"audit(log|entry|trail)", re.IGNORECASE)
_TABLE_WRITE = re.compile(
    rf"\b(insert\s+into|update|delete\s+from)\s+\"?{TABLE}\b", re.IGNORECASE
)


def _meta_table(node: ast.ClassDef) -> str | None:
    """The ``Meta.table`` a model class declares, or None (not a model)."""
    for item in node.body:
        if isinstance(item, ast.ClassDef) and item.name == "Meta":
            for stmt in item.body:
                if (
                    isinstance(stmt, ast.Assign)
                    and any(
                        isinstance(t, ast.Name) and t.id == "table"
                        for t in stmt.targets
                    )
                    and isinstance(stmt.value, ast.Constant)
                    and isinstance(stmt.value.value, str)
                ):
                    return stmt.value.value
    return None


def _call_name(node: ast.Call) -> str | None:
    func = node.func
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return None


def _first_arg_is_trail(node: ast.Call) -> bool:
    return bool(node.args) and (
        (isinstance(node.args[0], ast.Name) and node.args[0].id == TRAIL)
        or (isinstance(node.args[0], ast.Attribute) and node.args[0].attr == TRAIL)
    )


def trail_models(source: str, filename: str) -> list[str]:
    """Models (and writer classes) shaped like a second audit trail."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    found: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef) or node.name == TRAIL:
            continue
        table = _meta_table(node)
        if table is not None and (
            _AUDIT_NAME.search(node.name) or _AUDIT_NAME.search(table)
        ):
            found.append(f"{node.lineno}: model {node.name} (table {table!r})")
        elif _WRITER_NAME.search(node.name) and not node.name.endswith("Serializer"):
            found.append(f"{node.lineno}: class {node.name}")
    return found


def trail_writes(source: str, filename: str) -> list[str]:
    """Writes of the trail that do not go through its one writer."""
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    owner = filename == WRITER
    authority = filename in AUTHORITY
    found: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            name = _call_name(node)
            if name == TRAIL and not owner:
                found.append(f"{node.lineno}: {TRAIL}(...) built outside {WRITER}")
            elif (
                name == "authority_objects"
                and _first_arg_is_trail(node)
                and not authority
            ):
                found.append(f"{node.lineno}: authority_objects({TRAIL}, ...)")
            elif name == "extend_write_authority" and _first_arg_is_trail(node):
                found.append(f"{node.lineno}: extend_write_authority({TRAIL}, ...)")
        elif (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and not authority
            and _TABLE_WRITE.search(node.value)
        ):
            found.append(f"{node.lineno}: SQL writes {TABLE}")
    return found


def _scan(detector) -> list[str]:
    offenders: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            source = read_source(path)
            if source is None:
                continue
            offenders.extend(f"{rel}:{site}" for site in detector(source, rel))
    return offenders


def test_no_second_audit_trail() -> None:
    offenders = _scan(trail_models)
    assert not offenders, (
        "a second audit trail -- record through hyperdjango.audit.record_activity "
        "(the one trail, ActivityEvent) instead of keeping a table or writer "
        "beside it:\n  " + "\n  ".join(offenders)
    )


def test_only_the_writer_writes_the_trail() -> None:
    offenders = _scan(trail_writes)
    assert not offenders, (
        "a write of the activity trail outside its one writer -- call "
        "hyperdjango.audit.record_activity / record_activities:\n  "
        + "\n  ".join(offenders)
    )


def test_the_trail_declares_its_writer() -> None:
    authority = ActivityEvent._meta.write_authority
    assert authority is not None and authority.whole_table
    assert set(authority.services) == {"hyperdjango.audit", "hyperdjango.retention"}, (
        authority.services
    )


def test_the_owner_is_where_the_writes_are() -> None:
    source = read_source(REPO_ROOT / WRITER)
    assert source is not None
    assert "ActivityEvent(" in source and "authority_objects(ActivityEvent" in source, (
        "the trail's writer no longer builds its rows: move WRITER"
    )


def test_the_detectors_see_each_shape() -> None:
    model = (
        "class AdminAuditLogEntry(Model):\n"
        "    class Meta:\n        table = 'admin_changes'\n"
    )
    assert trail_models(model, "x.py") == [
        "1: model AdminAuditLogEntry (table 'admin_changes')"
    ]
    by_table = "class Changes(Model):\n    class Meta:\n        table = 'x_audit'\n"
    assert trail_models(by_table, "x.py") == ["1: model Changes (table 'x_audit')"]
    assert trail_models("class RBACauditLog:\n    pass\n", "x.py") == [
        "1: class RBACauditLog"
    ]
    assert trail_models("class AuditEntrySerializer:\n    pass\n", "x.py") == []
    assert (
        trail_models(
            "class ActivityEvent(Model):\n    class Meta:\n        table = 'audit'\n",
            "x.py",
        )
        == []
    )
    assert trail_writes("ActivityEvent(verb='x')\n", "hyperdjango/admin/x.py") == [
        "1: ActivityEvent(...) built outside hyperdjango/audit.py"
    ]
    assert trail_writes("ActivityEvent(verb='x')\n", WRITER) == []
    assert trail_writes(
        "authority_objects(ActivityEvent, mod)\n", "hyperdjango/x.py"
    ) == ["1: authority_objects(ActivityEvent, ...)"]
    assert (
        trail_writes(
            "authority_objects(ActivityEvent, mod)\n", "hyperdjango/retention.py"
        )
        == []
    )
    assert trail_writes(
        "extend_write_authority(ActivityEvent, Svc)\n", "hyperdjango/x.py"
    ) == ["1: extend_write_authority(ActivityEvent, ...)"]
    assert trail_writes(
        "q = 'INSERT INTO hyper_activity_events (verb) VALUES ($1)'\n", "s/app.py"
    ) == ["1: SQL writes hyper_activity_events"]
    assert (
        trail_writes("q = 'SELECT verb FROM hyper_activity_events'\n", "s/app.py") == []
    )
