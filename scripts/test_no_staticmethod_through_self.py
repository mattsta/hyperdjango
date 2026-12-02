#!/usr/bin/env python3
# hyper-test: unit
"""No staticmethod is reached through ``self`` or ``cls``, beyond the listed ones.

Run: uv run hyper-test no_staticmethod_through_self

What was wrong
--------------
A ``@staticmethod`` looked up through an instance (``self._helper(x)``) is a
non-overriding descriptor with no instance shadow, and CPython's specialiser
returns from that case without specialising (``Python/specialize.c:1294``,
``case NON_OVERRIDING``). The instruction stays a generic ``LOAD_ATTR``,
which on the free-threaded build runs ``PyObject_GetAttr`` and takes the
OWNER's per-object critical section. On an object every server thread shares
— the ``Database``, a middleware instance, a view set, the session store —
every such call serialises the process on that one object. The platform had
them in every query method, in the static-files middleware, in the session
store, in the REST pagination and throttle code, and in per-row helpers.

``scripts/test_attr_specialise_rules.py`` proves the interpreter rule
executably. This file is the source-level consequence: the helpers became
module-level functions (a global load specialises to ``LOAD_GLOBAL_MODULE``
and a module function is deferred-refcounted), and nothing may grow back.

What this proves
----------------
* An AST scan of every module under ``hyperdjango/`` (operator tooling and
  test infrastructure excluded) finds each class's staticmethods — its own
  and those it inherits from bases resolvable inside the package — and every
  call spelled ``self.X(``, ``cls.X(`` or ``type(self).X(`` on one of them.
  A site not on the inventory below fails here with its file and line.
* Every inventory entry names a real call site: an entry whose site was
  converted fails here until it leaves the list, so the list only shrinks.
* The inventory holds only class-creation-time or cold paths (each with its
  reason), plus the sites in two modules another work package owns this wave.

Measured peak RSS: 225 MB (one interpreter parsing every package module once).
"""

import ast
import pathlib
from dataclasses import dataclass, field

from hyperdjango.testkit import check, finish, run_main
from scripts._treescan import read_source

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"

#: Operator tooling and test infrastructure — never a request path.
_TOOLING_PREFIXES = (
    "hyperdjango/cli.py",
    "hyperdjango/migrations.py",
    "hyperdjango/benchmark.py",
    "hyperdjango/services_runner.py",
    "hyperdjango/test_runner.py",
    "hyperdjango/db_doctor.py",
    "hyperdjango/db_extensions.py",
    "hyperdjango/testing.py",
    "hyperdjango/db/",
    "hyperdjango/serving/",
    "hyperdjango/doctor/",
    "hyperdjango/testkit/",
)


@dataclass(slots=True, frozen=True)
class Standing:
    """One staticmethod call through ``self``/``cls`` that is allowed to stay.

    Keyed by (module, enclosing function, staticmethod name) so it survives
    line moves. ``reason`` says why the site is not a per-request read of a
    shared owner.
    """

    module: str
    function: str
    name: str
    reason: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.module, self.function, self.name)


_STARTUP = (
    "runs once per route while the native server is being started, never per request"
)
_CHAIN_BUILD = (
    "builds the middleware chain once when the stack is wrapped, never per request"
)
_COLLECTSTATIC = (
    "rewrites CSS url() references during collectstatic post-processing, "
    "an operator command, never a request"
)

#: The standing inventory. Only shrinks.
_STANDING: tuple[Standing, ...] = (
    Standing(
        "hyperdjango/admin/__init__.py",
        "register",
        "_check_config",
        "validates a ModelConfig once when a model is registered with the admin",
    ),
    Standing("hyperdjango/app.py", "_run_native", "_wrap_handler_for_zig", _STARTUP),
    Standing("hyperdjango/app.py", "_run_native", "_attach_body_schema", _STARTUP),
    Standing("hyperdjango/app.py", "_run_native", "_wrap_ws_handler_for_zig", _STARTUP),
    Standing(
        "hyperdjango/standalone_middleware.py", "wrap", "_make_next", _CHAIN_BUILD
    ),
    Standing(
        "hyperdjango/standalone_middleware.py",
        "_wrap_instrumented",
        "_make_timed_next",
        _CHAIN_BUILD,
    ),
    Standing(
        "hyperdjango/staticfiles.py",
        "_rewrite_css_urls",
        "get_ignored_blocks",
        _COLLECTSTATIC,
    ),
    Standing(
        "hyperdjango/staticfiles.py",
        "_rewrite_css_urls",
        "is_in_ignored_block",
        _COLLECTSTATIC,
    ),
    Standing(
        "hyperdjango/staticfiles.py",
        "_rewrite_css_urls",
        "_resolve_css_url",
        _COLLECTSTATIC,
    ),
)

#: The helpers this file was written for, one per converted module. Each is a
#: module-level function now; a staticmethod of the same name growing back on
#: its class — reached through self or not — fails the last check.
_CONVERTED: tuple[tuple[str, str], ...] = (
    ("hyperdjango/database.py", "_prep_args"),
    ("hyperdjango/database.py", "_record_query_stats"),
    ("hyperdjango/database.py", "_compose_execute_wrapper"),
    ("hyperdjango/database.py", "_run_db_settled"),
    ("hyperdjango/rest.py", "_splice_results"),
    ("hyperdjango/keyset.py", "apply_keyset"),
    ("hyperdjango/keyset.py", "order_tokens"),
    ("hyperdjango/rest.py", "_parse_rate"),
    ("hyperdjango/auth/sessions.py", "_is_reserved"),
    ("hyperdjango/auth/sessions.py", "_request_user_id"),
    ("hyperdjango/staticfiles.py", "_parse_byte_range"),
    ("hyperdjango/staticfiles.py", "_accepts_gzip"),
    ("hyperdjango/staticfiles.py", "_is_hashed_filename"),
    ("hyperdjango/ratelimit.py", "_path_matches"),
    ("hyperdjango/channels.py", "_unwrap_payload"),
    ("hyperdjango/security.py", "_row_to_dict"),
    ("hyperdjango/middleware/validation.py", "_format_errors"),
    ("hyperdjango/public_id.py", "_needs_public_id"),
    ("hyperdjango/signing.py", "_needs_token"),
    ("hyperdjango/metering.py", "_aggregate_from_totals"),
    ("hyperdjango/validation/model_validation.py", "_convert_dhi_errors_to_django"),
    ("hyperdjango/models.py", "_resolve_value"),
    ("hyperdjango/models.py", "_format_vector"),
)

_INVENTORY: frozenset[tuple[str, str, str]] = frozenset(s.key for s in _STANDING)


@dataclass(slots=True)
class ClassInfo:
    """A class's own staticmethods and the base names it was written with."""

    module: str
    name: str
    statics: frozenset[str]
    bases: tuple[str, ...]
    node: ast.ClassDef


@dataclass(slots=True)
class ModuleInfo:
    """Top-level classes of one module and the names it imports from the package."""

    rel: str
    dotted: str
    tree: ast.Module
    classes: dict[str, ClassInfo] = field(default_factory=dict)
    imports: dict[str, tuple[str, str]] = field(default_factory=dict)


@dataclass(slots=True, frozen=True)
class Site:
    """One call of a staticmethod reached through ``self``/``cls``."""

    module: str
    line: int
    function: str
    name: str

    @property
    def key(self) -> tuple[str, str, str]:
        return (self.module, self.function, self.name)


def _is_staticmethod(node: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    return any(
        isinstance(d, ast.Name) and d.id == "staticmethod" for d in node.decorator_list
    )


def _class_statics(node: ast.ClassDef) -> frozenset[str]:
    """Names the class body binds to a staticmethod: decorated, or assigned.

    ``name = staticmethod(fn)`` is how a converted helper keeps its old
    spelling for external callers; reaching it through ``self`` is the same
    unspecialisable read, so it counts.
    """
    names: set[str] = set()
    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _is_staticmethod(item):
                names.add(item.name)
        elif (
            isinstance(item, ast.Assign)
            and isinstance(item.value, ast.Call)
            and isinstance(item.value.func, ast.Name)
            and item.value.func.id == "staticmethod"
        ):
            names.update(t.id for t in item.targets if isinstance(t, ast.Name))
    return frozenset(names)


def _base_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Subscript):
        return _base_name(node.value)
    return None


def _dotted(rel: str) -> str:
    parts = rel[:-3].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _load(rel: str, source: str) -> ModuleInfo:
    tree = ast.parse(source)
    info = ModuleInfo(rel=rel, dotted=_dotted(rel), tree=tree)
    package = (
        info.dotted if rel.endswith("__init__.py") else info.dotted.rsplit(".", 1)[0]
    )
    for node in tree.body:
        if isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if node.level:
                anchor = package.split(".")
                anchor = anchor[: len(anchor) - (node.level - 1)]
                base = ".".join([*anchor, base]) if base else ".".join(anchor)
            if not base.startswith("hyperdjango"):
                continue
            for alias in node.names:
                info.imports[alias.asname or alias.name] = (base, alias.name)
    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            statics = _class_statics(node)
            bases = tuple(n for n in (_base_name(b) for b in node.bases) if n)
            info.classes.setdefault(
                node.name, ClassInfo(rel, node.name, statics, bases, node)
            )
    return info


def _inherited_statics(
    cls: ClassInfo,
    module: ModuleInfo,
    by_dotted: dict[str, ModuleInfo],
    seen: set[tuple[str, str]],
) -> frozenset[str]:
    key = (module.dotted, cls.name)
    if key in seen:
        return frozenset()
    seen.add(key)
    found: set[str] = set(cls.statics)
    for base in cls.bases:
        target_mod = module
        target_name = base
        if base in module.imports:
            dotted, target_name = module.imports[base]
            if dotted not in by_dotted:
                continue
            target_mod = by_dotted[dotted]
        base_cls = target_mod.classes.get(target_name)
        if base_cls is None or base_cls is cls:
            continue
        found |= _inherited_statics(base_cls, target_mod, by_dotted, seen)
    return frozenset(found)


def _receiver_matches(value: ast.expr) -> bool:
    if isinstance(value, ast.Name) and value.id in ("self", "cls"):
        return True
    return (
        isinstance(value, ast.Call)
        and isinstance(value.func, ast.Name)
        and value.func.id == "type"
        and len(value.args) == 1
        and isinstance(value.args[0], ast.Name)
        and value.args[0].id == "self"
    )


def _sites_in_class(
    rel: str, node: ast.ClassDef, statics: frozenset[str]
) -> list[Site]:
    sites: list[Site] = []

    def visit(n: ast.AST, owner: str) -> None:
        for child in ast.iter_child_nodes(n):
            if isinstance(child, ast.ClassDef):
                continue
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                visit(child, owner or child.name)
                continue
            if (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in statics
                and _receiver_matches(child.func.value)
            ):
                sites.append(Site(rel, child.lineno, owner, child.func.attr))
            visit(child, owner)

    for item in node.body:
        if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
            visit(item, item.name)
    return sites


def scan() -> list[Site]:
    modules: list[ModuleInfo] = []
    for path in sorted(_PACKAGE.rglob("*.py")):
        rel = str(path.relative_to(_ROOT))
        source = read_source(path)
        if source is None:
            continue
        modules.append(_load(rel, source))
    by_dotted = {m.dotted: m for m in modules}
    sites: list[Site] = []
    for module in modules:
        if module.rel.startswith(_TOOLING_PREFIXES):
            continue
        for node in ast.walk(module.tree):
            if not isinstance(node, ast.ClassDef):
                continue
            cls = module.classes[node.name]
            if cls.node is not node:
                cls = ClassInfo(
                    module.rel,
                    node.name,
                    _class_statics(node),
                    tuple(n for n in (_base_name(b) for b in node.bases) if n),
                    node,
                )
            statics = _inherited_statics(cls, module, by_dotted, set())
            if statics:
                sites.extend(_sites_in_class(module.rel, node, statics))
    return sites


def check_inventory() -> None:
    sites = scan()
    new = [
        f"{s.module}:{s.line} {s.function} -> {s.name}"
        for s in sites
        if s.key not in _INVENTORY
    ]
    check(
        "no staticmethod is reached through self/cls outside the standing inventory",
        not new,
        ", ".join(new),
    )
    seen = {s.key for s in sites}
    retired = sorted(f"{m}:{f}:{n}" for m, f, n in _INVENTORY - seen)
    check(
        "every inventory entry still names a real call site",
        not retired,
        ", ".join(retired),
    )


def check_converted_helpers_are_module_functions() -> None:
    """Each converted helper is a top-level function and no class binds it."""
    for rel, name in _CONVERTED:
        source = read_source(_ROOT / rel)
        if source is None:
            check(f"{rel} exists", False)
            continue
        tree = ast.parse(source)
        top_level = any(
            isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef)) and n.name == name
            for n in tree.body
        )
        on_a_class = sorted(
            n.name
            for n in ast.walk(tree)
            if isinstance(n, ast.ClassDef) and name in _class_statics(n)
        )
        check(
            f"{rel}: {name} is a module-level function, not a staticmethod",
            top_level and not on_a_class,
            f"top-level={top_level} staticmethod on {on_a_class}",
        )


def main() -> bool:
    check_inventory()
    check_converted_helpers_are_module_functions()
    return finish()


if __name__ == "__main__":
    run_main(main)
