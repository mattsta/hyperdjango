"""Validation gate: no bundled service mints an API key itself.

Two services each wrote their own mint / list / revoke routes for a
``UserAPIKeyMixin`` model: ``Model.generate(user_id=request.user.id, ...)``
in a handler, the plaintext key put into a response dict by hand, a revoke
route of its own. Neither bounded a key's lifetime or how many keys an
account could hold, neither recorded a minting or a revocation, and a key
could mint another key that outlived its own revocation. The platform
answers all of that once (``hyperdjango.auth.key_routes``:
``mint_user_api_key`` and ``mount_user_api_key_routes``), and a service that
calls ``.generate(`` on its user-key model directly has stepped around it.

Organization keys (``OrgAPIKeyMixin``, and the platform's own
``hyperdjango.orgs.keys.OrgAPIKey``) had the same shape of copy: hyperai,
hyperticket and metering_api minted them with ``Model.generate(org_id=...,
created_by_user_id=...)`` in handlers and seeds, which checked no permission
inside the organization, wrote no audit record, and let a member's key mint an
unrestricted key. ``OrgService.create_api_key`` is the one minting authority
for them (the installer's ``/orgs/{slug}/keys`` routes call it), with
``revoke_api_key`` beside it.

A call is a hand-written mint when, anywhere under ``services/``, ``X.generate(``
is called on a name ``X`` that is a key model — a class deriving from either
mixin, defined in the same module or imported from the service module that
defines it, or the platform's ``OrgAPIKey`` imported from
``hyperdjango.orgs.keys``. Seeds included: a seed mints through the same
authority a route does.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: The mixins that make a model a key, by the kind of key they make.
_KEY_MIXINS: dict[str, str] = {"UserAPIKeyMixin": "user", "OrgAPIKeyMixin": "org"}

#: Key models the platform itself defines, by the module a service imports
#: them from, and their kind.
PLATFORM_KEY_MODELS: dict[str, dict[str, str]] = {
    "hyperdjango.orgs.keys": {"OrgAPIKey": "org"},
}


@dataclass(frozen=True, slots=True)
class Mint:
    """A direct ``generate`` call on a key model."""

    path: str
    line: int
    model: str
    kind: str


def _base_name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


def key_classes(tree: ast.Module) -> dict[str, str]:
    """The key models a module defines, with their kind."""
    found: dict[str, str] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ClassDef):
            continue
        for base in node.bases:
            kind = _KEY_MIXINS.get(_base_name(base))
            if kind is not None:
                found[node.name] = kind
    return found


def user_key_classes(tree: ast.Module) -> frozenset[str]:
    """The ``UserAPIKeyMixin`` models a module defines."""
    return frozenset(name for name, kind in key_classes(tree).items() if kind == "user")


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)


def _resolve(module: str, node: ast.ImportFrom) -> str:
    """The absolute module an ``ImportFrom`` in ``module`` names."""
    if node.level == 0:
        return node.module or ""
    package = module.split(".")[: -node.level]
    return ".".join([*package, *([node.module] if node.module else [])])


def mints_in(
    tree: ast.Module,
    path: str,
    module: str,
    defined: dict[str, dict[str, str]],
) -> list[Mint]:
    """Every ``generate`` call ``tree`` makes on a key model it can see."""
    visible = dict(defined.get(module, {}))
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            source = defined.get(_resolve(module, node), {})
            for alias in node.names:
                kind = source.get(alias.name)
                if kind is not None:
                    visible[alias.asname or alias.name] = kind
    return [
        Mint(
            path=path,
            line=node.lineno,
            model=node.func.value.id,
            kind=visible[node.func.value.id],
        )
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "generate"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id in visible
    ]


def _service_mints() -> list[Mint]:
    tracked = repo_files(REPO_ROOT)
    trees: dict[Path, ast.Module] = {}
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        trees[path] = ast.parse(source)
    defined = {_module_name(path): key_classes(tree) for path, tree in trees.items()}
    defined.update(PLATFORM_KEY_MODELS)
    found: list[Mint] = []
    for path, tree in trees.items():
        found.extend(
            mints_in(
                tree,
                path.relative_to(REPO_ROOT).as_posix(),
                _module_name(path),
                defined,
            )
        )
    return found


def test_no_service_mints_a_user_key_itself() -> None:
    offenders = [
        f"{m.path}:{m.line}: {m.model}.generate(...)"
        for m in _service_mints()
        if m.kind == "user"
    ]
    assert offenders == [], (
        "a service mints a user-owned API key through the platform: "
        "`mount_user_api_key_routes(app, model=..., prefix=..., guard=...)` for "
        "the routes, or `mint_user_api_key(model, user_id, ...)` "
        "(hyperdjango.auth.key_routes) — never `Model.generate(...)`:\n  "
        + "\n  ".join(offenders)
    )


def test_no_service_mints_an_org_key_itself() -> None:
    offenders = [
        f"{m.path}:{m.line}: {m.model}.generate(...)"
        for m in _service_mints()
        if m.kind == "org"
    ]
    assert offenders == [], (
        "a service mints an organization API key through the write authority: "
        "the installer's `/orgs/{slug}/keys` routes, or "
        "`orgs.create_api_key(actor, org, name=..., scopes=...)` and "
        "`orgs.revoke_api_key(actor, org, key_id)` — never `Model.generate(...)`:"
        "\n  " + "\n  ".join(offenders)
    )


def test_the_gate_sees_local_imported_and_platform_key_models() -> None:
    models = ast.parse(
        "class ApiKey(UserAPIKeyMixin, IDMixin, TimestampMixin, Model):\n"
        "    pass\n"
        "class OrgKey(OrgAPIKeyMixin, Model):\n"
        "    pass\n"
    )
    defined = {"services.svc.models": key_classes(models)}
    assert defined["services.svc.models"] == {"ApiKey": "user", "OrgKey": "org"}
    assert user_key_classes(models) == frozenset({"ApiKey"})
    defined.update(PLATFORM_KEY_MODELS)

    local = ast.parse(
        "class ApiKey(UserAPIKeyMixin, Model):\n"
        "    pass\n"
        "async def mint(request):\n"
        "    return await ApiKey.generate(user_id=request.user.id)\n"
    )
    defined["services.svc.app"] = key_classes(local)
    assert [
        (m.model, m.kind) for m in mints_in(local, "a.py", "services.svc.app", defined)
    ] == [("ApiKey", "user")]

    imported = ast.parse(
        "from hyperdjango.orgs.keys import OrgAPIKey\n"
        "from .models import ApiKey as Key, OrgKey\n"
        "async def mint(request):\n"
        "    await OrgKey.generate(org_id=1)\n"
        "    await OrgAPIKey.generate(org_id=1)\n"
        "    return await Key.generate(user_id=request.user.id)\n"
    )
    assert sorted(
        (m.model, m.kind)
        for m in mints_in(imported, "v.py", "services.svc.views", defined)
    ) == [("Key", "user"), ("OrgAPIKey", "org"), ("OrgKey", "org")]
