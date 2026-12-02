"""Gate: a service ViewSet that can write states who may.

What was wrong. ``ViewSet.permission_classes`` defaults to ``(AllowAny,)``, so
a ``ModelViewSet`` that does not set it accepts a create, an update and a
delete from anybody. blog_platform's PostViewSet did exactly that: anonymous
callers could create, rewrite and delete posts, and read every draft.

What this holds: every class under ``services/`` that derives from a
write-capable ViewSet (``ModelViewSet``, ``BulkModelViewSet``, ``ViewSet``,
``GenericViewSet``) assigns ``permission_classes`` in its own body. A
read-only ``ReadOnlyModelViewSet`` serves no write and is not required to.
The rule is about stating the decision, not which class it is —
``ModelPermissionOrReadOnly`` for public content an editorial role writes,
``ModelPermission`` / ``IsAuthenticated`` / a composite elsewhere.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: Base classes whose subclasses serve writes.
_WRITE_CAPABLE = frozenset(
    {"ModelViewSet", "BulkModelViewSet", "ViewSet", "GenericViewSet"}
)


@dataclass(frozen=True, slots=True)
class Unstated:
    """A write-capable ViewSet that does not state its permissions."""

    path: str
    name: str
    line: int


def _base_names(node: ast.ClassDef) -> set[str]:
    names: set[str] = set()
    for base in node.bases:
        if isinstance(base, ast.Name):
            names.add(base.id)
        elif isinstance(base, ast.Attribute):
            names.add(base.attr)
    return names


def _states_permissions(node: ast.ClassDef) -> bool:
    for stmt in node.body:
        targets: list[ast.expr] = []
        if isinstance(stmt, ast.Assign):
            targets = list(stmt.targets)
        elif isinstance(stmt, ast.AnnAssign):
            targets = [stmt.target]
        if any(
            isinstance(t, ast.Name) and t.id == "permission_classes" for t in targets
        ):
            return True
    return False


def unstated_in(source: str, path: str) -> list[Unstated]:
    """Every write-capable ViewSet in ``source`` that does not state its
    ``permission_classes``."""
    return [
        Unstated(path=path, name=node.name, line=node.lineno)
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ClassDef)
        and _base_names(node) & _WRITE_CAPABLE
        and not _states_permissions(node)
    ]


def test_every_write_capable_viewset_states_its_permissions() -> None:
    tracked = repo_files(REPO_ROOT)
    offenders: list[str] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        offenders.extend(
            f"{u.path}:{u.line}: {u.name}" for u in unstated_in(source, rel)
        )
    assert offenders == [], (
        "a ViewSet that can write inherits permission_classes = (AllowAny,) — "
        "state who may write (ModelPermissionOrReadOnly, ModelPermission, "
        "IsAuthenticated, …):\n  " + "\n  ".join(offenders)
    )


def test_the_detector_fires() -> None:
    bare = "class P(ModelViewSet):\n    model = Post\n"
    stated = "class P(ModelViewSet):\n    permission_classes = (ModelPermission,)\n"
    annotated = (
        "class P(rest.BulkModelViewSet):\n"
        "    permission_classes: tuple = (IsAuthenticated,)\n"
    )
    read_only = "class P(ReadOnlyModelViewSet):\n    model = Post\n"
    assert [u.name for u in unstated_in(bare, "x.py")] == ["P"]
    assert unstated_in(stated, "x.py") == []
    assert unstated_in(annotated, "x.py") == []
    assert unstated_in(read_only, "x.py") == []
