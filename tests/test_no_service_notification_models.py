"""Validation gate: no bundled service keeps its own notification tables.

A forum kept an inbox (``hn_notifications``) and a help desk kept channel
preferences (``ht_notification_preferences``): each held half of one feature,
neither used the other's half, and the platform had a third copy in one
process's memory. ``hyperdjango.notifications`` is the feature now — the
``Notification`` inbox, the per-user per-kind ``NotificationPreference`` and
``notify()`` — and both services send through it.

This gate holds services to that. Under ``services/`` it refuses a class whose
name contains ``Notification`` and whose ``Meta.table`` it declares, or any
class declaring a ``Meta.table`` whose name contains ``notification`` — a
model, whatever it is called, that stores notifications or their preferences
beside the platform's.

The allowlist is empty and stays that way.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"


@dataclass(frozen=True, slots=True)
class Copy:
    """One model under ``services/`` that stores notifications itself."""

    path: str
    line: int
    what: str


def _meta_table(node: ast.ClassDef) -> str | None:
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


def copies_in(source: str, path: str) -> list[Copy]:
    """Every notification model ``source`` declares."""
    found: list[Copy] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.ClassDef):
            continue
        table = _meta_table(node)
        if table is None:
            continue
        if "notification" in table.lower():
            found.append(Copy(path, node.lineno, f"table {table!r} ({node.name})"))
        elif "notification" in node.name.lower():
            found.append(Copy(path, node.lineno, f"model {node.name} ({table!r})"))
    return found


def _service_copies() -> list[Copy]:
    tracked = repo_files(REPO_ROOT)
    found: list[Copy] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(copies_in(source, path.relative_to(SERVICES).as_posix()))
    return found


def test_no_service_keeps_notification_tables() -> None:
    offenders = [f"services/{c.path}:{c.line}: {c.what}" for c in _service_copies()]
    assert offenders == [], (
        "a service sends notifications through hyperdjango.notifications "
        "(register_kind + notify, the platform inbox and preferences), never "
        "a table of its own:\n  " + "\n  ".join(offenders)
    )


def test_the_gate_sees_each_shape() -> None:
    source = (
        "class Notification(TimestampMixin, Model):\n"
        "    class Meta:\n"
        "        table = 'hn_inbox'\n"
        "    id: int = Field(primary_key=True)\n"
        "class Pref(TimestampMixin, Model):\n"
        "    class Meta:\n"
        "        table = 'ht_notification_preferences'\n"
        "    id: int = Field(primary_key=True)\n"
    )
    whats = sorted(c.what for c in copies_in(source, "x.py"))
    assert whats == [
        "model Notification ('hn_inbox')",
        "table 'ht_notification_preferences' (Pref)",
    ], whats
    clean = (
        "from hyperdjango.notifications import NotificationKind, register_kind\n"
        "REPLY = register_kind(NotificationKind('forum.reply', 'Replies'))\n"
        "class NotificationSettingsBody(BaseModel):\n"
        "    kind: str\n"
    )
    assert copies_in(clean, "y.py") == []
