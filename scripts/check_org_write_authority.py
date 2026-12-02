#!/usr/bin/env python
"""Enforcement gate: organization, membership, invitation, subscription and
role rows — and the organization layer's lifecycle on the status timeline —
have one writer each.

The organizational layer's headline guarantee is that ``OrgService`` is the only
thing that writes a membership. Everything the layer promises rests on it: seat
limits are checked there, the default-membership transition happens there, the
metering accounts are opened there, the audit line is written there, and the
session enrichment that every request path reads is rebuilt from what it wrote.
A second writer does not fail loudly — it produces a membership row that is
individually well-formed and collectively wrong: a member over the seat cap, a
user with two default organizations, a member with no meter account.

The same argument holds for the role table. ``PermissionChecker`` is the one
writer of ``hyper_user_groups`` because the role-tree walk, the scope rules and
the permission cache invalidation all live with it.

Five shapes of bypass are reported:

  * constructing an authority model (``Membership(...)``) — a row object exists
    only to be saved, so the construction is the write;
  * a write verb on its manager or queryset (``Membership.objects.create(...)``,
    ``Membership.objects.filter(...).delete()``);
  * ``.save()`` / ``.delete()`` on a local bound to an authority model earlier
    in the same function;
  * an ``INSERT``/``UPDATE``/``DELETE`` naming an authority table in SQL text;
  * a status-timeline write of the organization layer's own lifecycle —
    ``set_status``/``clear_status`` with a category the layer declares or on a
    row bound to an organization or membership, and the timeline manager's
    ``add_event``/``end_status`` naming the layer's entity — which is
    ``OrgService``'s, with the generation bump, key-cache drop, signal and
    audit row that make it take effect.

Name resolution is by import, not by spelling: a service's own
``TeamMembership`` and ``hyperdjango.channels.Subscription`` are different
classes that happen to share a word, and only a name actually imported from the
organizations package counts.

A deliberate bypass proves itself:

    # authority-write: <why this must not go through the authority>

which is what the schema tests use — asserting that the DATABASE refuses a
second default membership requires writing the row the authority would never
write.

Run: uv run python scripts/check_org_write_authority.py [paths...]
Default paths: hyperdjango/ services/ scripts/
"""

# hyper-test-scans: hyperdjango/*.py services/*.py scripts/*.py

from __future__ import annotations

import ast
import pathlib
import pathlib as _pathlib
import re
import sys
import sys as _sys
from dataclasses import dataclass, field

from _slop_markers import has_marker

# The gate is also run through runpy from the repository root, where its own
# directory is not on the import path; the shared reader lives beside it.
_sys.path.insert(0, str(_pathlib.Path(__file__).resolve().parent))
from _treescan import read_source, tree_files  # noqa: E402

MARKER_NAME = "authority-write"

# Model name -> the module path prefix it must have been imported from, so a
# same-named class elsewhere in the tree is not mistaken for this one.
_AUTHORITY_MODELS = {
    "Organization": "hyperdjango.orgs",
    "Membership": "hyperdjango.orgs",
    "OrgInvite": "hyperdjango.orgs",
    "SubscriptionPeriod": "hyperdjango.orgs",
}

# Table -> the one file allowed to write it, relative to the repository root.
_AUTHORITY_TABLES = {
    "hyper_organizations": "hyperdjango/orgs/service.py",
    "hyper_memberships": "hyperdjango/orgs/service.py",
    "hyper_org_invites": "hyperdjango/orgs/service.py",
    "hyper_subscription_periods": "hyperdjango/orgs/plans.py",
    "hyper_user_groups": "hyperdjango/auth/permissions.py",
}

# The status-timeline writes of the organization layer's own lifecycle: an
# organization's deactivation, suspension and scheduled deletion, and a
# member's suspension. The service writes each with its generation bump, its
# key-cache drop, its signal and its audit row in one transaction; a timeline
# write anywhere else takes an organization out of (or back into) service with
# none of them. Recognised two ways: the instance verbs with a category the
# layer declares (``org.set_status(LIFECYCLE, ...)``) or on a row bound to an
# organization or membership, and the timeline manager's verbs naming the
# layer's entity (``timeline.add_event(ORG_ENTITY, ...)`` or its literal).
_STATUS_VERBS = frozenset({"set_status", "clear_status"})
_TIMELINE_VERBS = frozenset({"add_event", "end_status"})
_ORG_CATEGORIES = frozenset({"LIFECYCLE", "SUSPENSION"})
_ORG_ENTITIES = frozenset({"ORG_ENTITY", "MEMBERSHIP_ENTITY"})
_ORG_ENTITY_LITERALS = frozenset({"organization", "membership"})
_STATUS_ROW_MODELS = frozenset({"Organization", "Membership"})
_ORG_CONSTANTS = _ORG_CATEGORIES | _ORG_ENTITIES

# The rule and its detector. Both name the tables and plant the write shapes
# they are about, in string literals, which is exactly what the text scan below
# looks for — so scanning them would report the gate as its own violation.
_RULE_FILES = {
    "scripts/check_org_write_authority.py",
    "scripts/test_check_org_write_authority.py",
}

# Files permitted to write authority MODELS. Membership and OrgInvite rows are
# OrgService's alone; the plan module writes the subscription periods that bind
# an organization to a plan (OrgService authorizes and calls it).
_MODEL_AUTHORITY_FILES = {
    "hyperdjango/orgs/service.py",
    "hyperdjango/orgs/plans.py",
}

# Manager/queryset methods that write.
_WRITE_VERBS = frozenset(
    {
        "create",
        "acreate",
        "bulk_create",
        "bulk_update",
        "delete",
        "adelete",
        "get_or_create",
        "update",
        "update_or_create",
        "save",
        # The interval-ledger verbs a SubscriptionPeriod is written with.
        "open",
        "close",
        "replace",
    }
)

# Instance methods that write the row a variable holds.
_INSTANCE_WRITE_VERBS = frozenset({"save", "delete", "asave", "adelete"})

_SQL_WRITE = re.compile(
    r"\b(?P<verb>INSERT\s+INTO|UPDATE|DELETE\s+FROM)\s+(?P<table>"
    + "|".join(sorted(_AUTHORITY_TABLES))
    + r")\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class Violation:
    """One write that did not go through the authority that owns the row."""

    lineno: int
    reason: str
    source: str

    def __str__(self) -> str:
        return f"{self.reason} — {self.source}"


@dataclass(slots=True)
class _Imports:
    """Which local names in one module refer to the authority models."""

    names: dict[str, str] = field(default_factory=dict)
    modules: set[str] = field(default_factory=set)
    # Local name -> the organization-layer status constant it was imported as.
    constants: dict[str, str] = field(default_factory=dict)

    def model_for_name(self, name: str) -> str | None:
        """The authority model a bare local name refers to, if any."""
        return self.names.get(name)

    def constant_for(self, node: ast.expr) -> str | None:
        """The organization status constant ``node`` names, if any: a name
        imported from the layer, or ``<layer module>.<CONSTANT>``."""
        if isinstance(node, ast.Name):
            return self.constants.get(node.id)
        if isinstance(node, ast.Attribute) and node.attr in _ORG_CONSTANTS:
            root = _dotted(node.value)
            if root is not None and root in self.modules:
                return node.attr
        return None

    def model_for_attribute(self, value: ast.expr, attr: str) -> str | None:
        """The authority model ``<module>.<attr>`` refers to, if any."""
        root = _dotted(value)
        if root is None or root not in self.modules:
            return None
        return attr if attr in _AUTHORITY_MODELS else None


def _dotted(node: ast.expr) -> str | None:
    """``a.b.c`` as a string, or None when the expression is not a dotted name."""
    parts: list[str] = []
    current: ast.expr = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    return ".".join(reversed(parts))


def _collect_imports(tree: ast.Module) -> _Imports:
    """Resolve which local names in this module are the authority models."""
    imports = _Imports()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            for alias in node.names:
                origin = _AUTHORITY_MODELS.get(alias.name)
                if origin is not None and module.startswith(origin):
                    imports.names[alias.asname or alias.name] = alias.name
                if alias.name in _ORG_CONSTANTS and module.startswith(
                    "hyperdjango.orgs"
                ):
                    imports.constants[alias.asname or alias.name] = alias.name
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.startswith("hyperdjango.orgs"):
                    imports.modules.add(alias.asname or alias.name)
    return imports


def _chain_root_model(node: ast.expr, imports: _Imports) -> str | None:
    """The authority model at the root of an attribute chain, if any.

    ``Membership.objects.filter(x=1).delete`` roots at ``Membership``; the
    intervening calls are unwrapped so a chained queryset write is seen.
    """
    current: ast.expr = node
    while True:
        if isinstance(current, ast.Attribute):
            model = imports.model_for_attribute(current.value, current.attr)
            if model is not None:
                return model
            current = current.value
            continue
        if isinstance(current, ast.Call):
            current = current.func
            continue
        if isinstance(current, ast.Await):
            current = current.value
            continue
        if isinstance(current, ast.Name):
            return imports.model_for_name(current.id)
        return None


def _bound_authority_names(tree: ast.Module, imports: _Imports) -> dict[str, str]:
    """Locals assigned from an authority model, as ``name -> model``.

    ``m = await Membership.objects.filter(...).first()`` binds ``m`` to a
    membership row, which makes a later ``await m.save()`` a membership write.
    Name reuse across functions only ever widens the set, which is the safe
    direction for a gate: a false positive is answered with one marker.
    """
    bound: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign):
            continue
        model = _chain_root_model(node.value, imports)
        if model is None:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                bound[target.id] = model
    return bound


def _first_argument(node: ast.Call, keyword: str) -> ast.expr | None:
    """The call's first positional argument, or the keyword standing for it."""
    if node.args:
        return node.args[0]
    for kw in node.keywords:
        if kw.arg == keyword:
            return kw.value
    return None


def _status_write(
    node: ast.Call, func: ast.Attribute, imports: _Imports, bound: dict[str, str]
) -> str | None:
    """Why this call writes the organization layer's status timeline, if it does."""
    if func.attr in _STATUS_VERBS:
        category = _first_argument(node, "category")
        named = imports.constant_for(category) if category is not None else None
        if named in _ORG_CATEGORIES:
            return (
                f"….{func.attr}({named}, ...) writes the organization layer's "
                "status timeline outside its write authority"
            )
        if isinstance(func.value, ast.Name):
            model = bound.get(func.value.id)
            if model in _STATUS_ROW_MODELS:
                return (
                    f"{func.value.id}.{func.attr}() writes a {model}'s status "
                    "timeline outside its write authority"
                )
        return None
    if func.attr in _TIMELINE_VERBS:
        entity = _first_argument(node, "entity_type")
        if entity is None:
            return None
        named = imports.constant_for(entity)
        literal = (
            entity.value
            if isinstance(entity, ast.Constant) and isinstance(entity.value, str)
            else None
        )
        if named in _ORG_ENTITIES or literal in _ORG_ENTITY_LITERALS:
            return (
                f"….{func.attr}({named or repr(literal)}, ...) writes the "
                "organization layer's status timeline outside its write authority"
            )
    return None


def _model_violations(
    tree: ast.Module, lines: list[str], imports: _Imports
) -> list[Violation]:
    """Every authority-model write in one parsed module."""
    bound = _bound_authority_names(tree, imports)
    hits: list[Violation] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        reason: str | None = None

        if isinstance(func, ast.Name):
            model = imports.model_for_name(func.id)
            if model is not None:
                reason = f"{model}(...) constructs a row outside its write authority"
        elif isinstance(func, ast.Attribute):
            if func.attr in _WRITE_VERBS:
                model = _chain_root_model(func.value, imports)
                if model is not None:
                    reason = (
                        f"{model}.…{func.attr}() writes outside its write authority"
                    )
            if (
                reason is None
                and func.attr in _INSTANCE_WRITE_VERBS
                and isinstance(func.value, ast.Name)
            ):
                model = bound.get(func.value.id)
                if model is not None:
                    reason = (
                        f"{func.value.id}.{func.attr}() writes a {model} row "
                        "outside its write authority"
                    )
            if reason is None:
                reason = _status_write(node, func, imports, bound)

        if reason is None:
            continue
        start = node.lineno
        end = node.end_lineno or start
        if has_marker(lines, start, end, MARKER_NAME):
            continue
        hits.append(Violation(start, reason, lines[start - 1].strip()))
    return hits


def statement_spans(source: str) -> list[tuple[int, int]]:
    """``(first, last)`` line of every statement in ``source``, widest first.

    Public because the marker window it defines is the right one for any
    line-level rule about a literal that lives inside a call: the statement
    that issues it, not the line the regex happened to match.
    """
    try:
        return _statement_spans(ast.parse(source))
    except SyntaxError:
        return []


def enclosing_span(spans: list[tuple[int, int]], lineno: int) -> tuple[int, int]:
    """The narrowest statement containing ``lineno``, or the line itself."""
    found = (lineno, lineno)
    for start, end in spans:
        if start <= lineno <= end:
            found = (start, end)
    return found


def _statement_spans(tree: ast.Module) -> list[tuple[int, int]]:
    """``(first, last)`` line of every statement, innermost last.

    A SQL literal sits inside a call's argument list, so the window a marker
    may occupy is the whole statement that issues it — otherwise the only
    place a marker could go is between an opening parenthesis and its first
    argument, which nobody would write.
    """
    spans = [
        (node.lineno, node.end_lineno or node.lineno)
        for node in ast.walk(tree)
        if isinstance(node, ast.stmt)
    ]
    return sorted(spans, key=lambda span: span[1] - span[0], reverse=True)


def _sql_violations(
    source: str, lines: list[str], rel: str, spans: list[tuple[int, int]]
) -> list[Violation]:
    """Every SQL statement naming an authority table in a write."""
    hits: list[Violation] = []
    for match in _SQL_WRITE.finditer(source):
        table = match.group("table").lower()
        if _AUTHORITY_TABLES[table] == rel:
            continue
        lineno = source.count("\n", 0, match.start()) + 1
        start, end = lineno, lineno
        for span_start, span_end in spans:
            if span_start <= lineno <= span_end:
                start, end = span_start, span_end
        if has_marker(lines, start, end, MARKER_NAME):
            continue
        verb = " ".join(match.group("verb").upper().split())
        hits.append(
            Violation(
                lineno,
                f"{verb} {table} outside {_AUTHORITY_TABLES[table]}",
                lines[lineno - 1].strip(),
            )
        )
    return hits


def check_source(source: str, rel: str) -> list[Violation]:
    """The rule itself, over text, so it can be exercised without a file.

    ``rel`` is the path the source would have relative to the repository root;
    it is what decides whether this file IS the authority for a table.
    """
    if rel in _RULE_FILES:
        return []
    lines = source.splitlines()
    hits: list[Violation] = []
    try:
        tree = ast.parse(source)
    except SyntaxError as exc:
        return [Violation(exc.lineno or 0, "syntax error", exc.msg or "")]
    if rel not in _MODEL_AUTHORITY_FILES:
        imports = _collect_imports(tree)
        hits += _model_violations(tree, lines, imports)
    hits += _sql_violations(source, lines, rel, _statement_spans(tree))
    return sorted(hits, key=lambda v: v.lineno)


def check_file(path: pathlib.Path, root: pathlib.Path | None = None) -> list[Violation]:
    """Report every authority bypass in ``path``."""
    base = root or pathlib.Path.cwd()
    try:
        rel = str(path.resolve().relative_to(base.resolve()))
    except ValueError:
        rel = path.name
    source = read_source(path)
    if source is None:
        return []
    return check_source(source, rel)


def main(argv: list[str]) -> int:
    roots = [pathlib.Path(p) for p in argv[1:]] or [
        pathlib.Path("hyperdjango"),
        pathlib.Path("services"),
        pathlib.Path("scripts"),
    ]
    base = pathlib.Path.cwd()
    files: list[pathlib.Path] = []
    for root in roots:
        if root.is_dir():
            files.extend(sorted(tree_files(root, "*.py")))
        elif root.suffix == ".py":
            files.append(root)

    total = 0
    for path in files:
        for violation in check_file(path, base):
            print(f"{path}:{violation.lineno}: {violation}")
            total += 1

    if total:
        print(
            f"\nFAILED: {total} write(s) that bypass the authority owning the row.\n"
            "Memberships, invitations and subscriptions are written by\n"
            "OrgService; role grants by PermissionChecker. Route the write\n"
            "through the authority, or — where the point IS to write what the\n"
            "authority never would, such as asserting a database constraint —\n"
            "annotate it `# authority-write: <why>`.",
            file=sys.stderr,
        )
        return 1
    print(f"OK: no authority bypasses in {len(files)} file(s).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
