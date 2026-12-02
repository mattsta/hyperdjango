"""Validation gate: every HyperApp middleware class declares its ordering fact.

Middleware ordering used to be folklore. The platform hard-errored on exactly
one rule and every other constraint lived in a comment, a doc page, or nowhere:
2 of 29 middleware classes declared any ordering fact, two documentation pages
stated OPPOSITE orders, and eight of eleven shipped services installed a rate
limiter outside the authentication that names its buckets.

The fix is a declaration every class makes — ``middleware_order``, a
``MiddlewareOrder(after=..., before=..., reason=...)`` naming the capability
markers it must sit inside or outside of — which ``MiddlewareStack.validate()``
enforces at boot. A class with no constraint declares that too, with the reason
it has none, so "this one may go anywhere" is a statement somebody made rather
than a gap nobody noticed.

This gate finds every HyperApp middleware class by its protocol (a class whose
``async def __call__`` takes ``self``, the request, and the next callable) and
fails when one does not declare ``middleware_order`` in its own class body, or
declares it without a reason. WAIVERS is empty: every middleware in the package
states its fact. It stays as the ONE place a deliberate exception would be
recorded, with its reason, so a NEW undeclared middleware cannot slip in
silently.
"""

import ast
import pathlib
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"

# Middleware classes that do not yet declare a fact, and why. Each entry is
# (dotted module path, class name) -> reason. Reviewed; a new undeclared
# middleware NOT listed here fails this gate.
WAIVERS: dict[tuple[str, str], str] = {}

# Django-protocol middleware: constructed with get_response and called with a
# Django HttpRequest, never installed through HyperApp.use(), so the HyperApp
# stack validator never sees them.
_EXCLUDED_DIRS = {"serving"}


def _is_hyperapp_middleware(node: ast.ClassDef) -> bool:
    """Whether a class implements the HyperApp middleware protocol.

    The protocol IS the signature: ``async def __call__(self, request, next)``.
    Keying the gate off it rather than off a naming convention means a
    middleware called something else is still covered, and a helper class that
    happens to end in "Middleware" is not.
    """
    for item in node.body:
        if not isinstance(item, ast.AsyncFunctionDef) or item.name != "__call__":
            continue
        args = item.args
        positional = args.posonlyargs + args.args
        if len(positional) == 3 and args.vararg is None:
            return True
    return False


def _declares_order(node: ast.ClassDef) -> str | None:
    """The reason text of this class body's own ``middleware_order``, if any.

    Returns None when the class body does not declare one; the empty string
    when it declares one without a reason.
    """
    for item in node.body:
        target = None
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            target = item.target.id
        elif (
            isinstance(item, ast.Assign)
            and len(item.targets) == 1
            and isinstance(item.targets[0], ast.Name)
        ):
            target = item.targets[0].id
        if target != "middleware_order" or item.value is None:
            continue
        for kw in getattr(item.value, "keywords", []):
            if kw.arg != "reason":
                continue
            return ast.unparse(kw.value)
        return ""
    return None


def _module_path(path: pathlib.Path) -> str:
    rel = path.relative_to(_ROOT).with_suffix("")
    parts = list(rel.parts)
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts)


def _middleware_classes() -> list[tuple[str, str, ast.ClassDef]]:
    found: list[tuple[str, str, ast.ClassDef]] = []
    for path in shipped(_PACKAGE, "*.py"):
        if _EXCLUDED_DIRS & set(path.relative_to(_PACKAGE).parts[:-1]):
            continue
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ClassDef) and _is_hyperapp_middleware(node):
                found.append((_module_path(path), node.name, node))
    return found


def test_gate_finds_the_middleware_it_is_meant_to_check():
    """A gate that matches nothing passes vacuously; assert it sees the stack."""
    names = {(mod, name) for mod, name, _ in _middleware_classes()}
    for expected in (
        ("hyperdjango.standalone_middleware", "CORSMiddleware"),
        ("hyperdjango.standalone_middleware", "VersionMiddleware"),
        ("hyperdjango.ratelimit", "RateLimitMiddleware"),
        ("hyperdjango.auth.sessions", "SessionAuth"),
        ("hyperdjango.auth.api_keys", "APIKeyAuth"),
        ("hyperdjango.telemetry.middleware", "TelemetryMiddleware"),
    ):
        assert expected in names, (
            f"the middleware detector no longer sees {expected[1]} in "
            f"{expected[0]} — the protocol check drifted and this gate is "
            f"passing on an empty set"
        )


def test_every_middleware_declares_its_ordering_fact():
    missing: list[str] = []
    reasonless: list[str] = []
    for module, name, node in _middleware_classes():
        if (module, name) in WAIVERS:
            continue
        reason = _declares_order(node)
        if reason is None:
            missing.append(f"{module}.{name}")
        elif not reason:
            reasonless.append(f"{module}.{name}")

    assert not missing, (
        "these middleware classes declare no middleware_order, so where they "
        "may sit in a stack is unstated and unenforceable: "
        + ", ".join(sorted(missing))
        + ". Add `middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder("
        "after=..., before=..., reason=...)` to the class body — with both sets "
        "empty and a reason when the middleware genuinely has no requirement."
    )
    assert not reasonless, (
        "these middleware classes declare an ordering fact with no reason, so "
        "the startup refusal cannot say what breaks: " + ", ".join(sorted(reasonless))
    )


def test_waivers_still_name_real_middleware():
    """A waiver for a class that no longer exists hides the next real gap."""
    present = {(mod, name) for mod, name, _ in _middleware_classes()}
    stale = [f"{mod}.{name}" for (mod, name) in WAIVERS if (mod, name) not in present]
    assert not stale, (
        "these WAIVERS name middleware that no longer exists (or moved); "
        "remove or update them: " + ", ".join(sorted(stale))
    )
