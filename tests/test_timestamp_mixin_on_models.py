"""Validation gate: every concrete Model carries ``TimestampMixin``.

CLAUDE.md states the convention as "TimestampMixin on ALL models. Every Model
subclass must use TimestampMixin. No exceptions." Nothing enforced it, and
nineteen concrete models did not — including the seven RBAC junctions, which are
exactly the rows a compliance audit asks about: when was this permission
granted, and when was the grant last touched. Neither question was answerable
from the database, because the columns holding the answers did not exist.

The rule is only worth having if it is true, so this gate makes it so. A model
that genuinely should not carry the mixin belongs in ``WAIVERS`` with a reason,
which turns "no exceptions" into a list somebody signed for. A waiver that is no
longer needed fails too, so the list cannot rot into a place fixes go to hide.

The mixin may arrive through an abstract parent — ``hyperdjango.metering``
declares one so its batched raw writers get database-side stamps — so the base
chain is followed within each file rather than matching on the direct bases,
and an abstract platform base that carries it (``ProfileMixin``) counts where a
service subclasses it from another file.
"""

from __future__ import annotations

import ast
import pathlib
import sys
from dataclasses import dataclass, field
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import shipped  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_ROOTS = (_ROOT / "hyperdjango", _ROOT / "services")

_MIXIN = "TimestampMixin"
_MODEL_BASES = frozenset({"Model", _MIXIN})

# "<path>:<ClassName>" -> why this model is exempt. Keep it short and keep it
# true: the test below fails if a waived model has since gained the mixin.
WAIVERS: dict[str, str] = {
    # Declares its own created_at with a database default and is append-only, so
    # it answers "when was this charge written" already; the pricing layer owns
    # whether the second column belongs on it. Delete this line when it does.
}


@dataclass(slots=True)
class ModelClass:
    """One class statement, reduced to what the convention cares about."""

    name: str
    lineno: int
    bases: tuple[str, ...]
    abstract: bool


@dataclass(slots=True)
class FileModels:
    """Every class in one file, so a local base chain can be followed."""

    path: pathlib.Path
    by_name: dict[str, ModelClass] = field(default_factory=dict)
    order: list[ModelClass] = field(default_factory=list)


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def _classes(path: pathlib.Path) -> FileModels:
    models = FileModels(path=path)
    try:
        tree = ast.parse(path.read_text(encoding="utf-8"))
    except SyntaxError:
        return models
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        body = ast.get_source_segment(path.read_text(encoding="utf-8"), node) or ""
        entry = ModelClass(
            name=node.name,
            lineno=node.lineno,
            bases=tuple(_base_name(b) for b in node.bases),
            abstract="abstract = True" in body,
        )
        models.by_name[node.name] = entry
        models.order.append(entry)
    return models


def _reaches(models: FileModels, entry: ModelClass, targets: frozenset[str]) -> bool:
    """Whether ``entry``'s base chain reaches any of ``targets`` within the file."""
    seen: set[str] = set()
    stack = list(entry.bases)
    while stack:
        name = stack.pop()
        if name in targets:
            return True
        if name in seen:
            continue
        seen.add(name)
        parent = models.by_name.get(name)
        if parent is not None:
            stack.extend(parent.bases)
    return False


def _platform_timestamped_bases() -> frozenset[str]:
    """The platform's abstract model bases that bring the mixin.

    A service subclasses them across a file boundary — ``ProfileMixin`` is
    declared in ``hyperdjango.auth.profiles`` and used in every service with a
    profile — so the in-file base chain alone would call such a model bare.
    """
    names: set[str] = set()
    for path in sorted(shipped((_ROOT / "hyperdjango"), "*.py")):
        if "__pycache__" in path.parts:
            continue
        models = _classes(path)
        for entry in models.order:
            if entry.abstract and _reaches(models, entry, frozenset({_MIXIN})):
                names.add(entry.name)
    return frozenset(names)


def _concrete_models() -> list[tuple[str, bool]]:
    """Every concrete model in the tree, with whether it carries the mixin."""
    timestamped = frozenset({_MIXIN}) | _platform_timestamped_bases()
    model_bases = _MODEL_BASES | timestamped
    found: list[tuple[str, bool]] = []
    for root in _ROOTS:
        for path in sorted(shipped(root, "*.py")):
            if "__pycache__" in path.parts:
                continue
            models = _classes(path)
            for entry in models.order:
                if entry.abstract:
                    continue
                if not _reaches(models, entry, model_bases):
                    continue
                key = f"{path.relative_to(_ROOT)}:{entry.name}"
                found.append((key, _reaches(models, entry, timestamped)))
    return found


def test_every_concrete_model_carries_timestamp_mixin():
    models = _concrete_models()
    assert models, "the scan found no models at all — the walk is broken"

    missing = [key for key, has in models if not has and key not in WAIVERS]
    assert not missing, (
        "every concrete Model must carry TimestampMixin (directly or through an "
        "abstract parent), or hold a reasoned entry in WAIVERS. Missing:\n  "
        + "\n  ".join(missing)
    )


def test_no_waiver_outlives_its_reason():
    models = dict(_concrete_models())
    stale = [key for key in WAIVERS if models.get(key, False)]
    assert not stale, (
        "these models carry TimestampMixin now, so their waivers are untrue and "
        "should be deleted:\n  " + "\n  ".join(stale)
    )
    unknown = [key for key in WAIVERS if key not in models]
    assert not unknown, (
        "these waivers name models that no longer exist:\n  " + "\n  ".join(unknown)
    )
