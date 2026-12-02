"""Validation gate: a service with HyperAdmin seeds the platform admin.

What was wrong. HyperAdmin is signed in to as the platform admin —
``ensure_admin_user()``, the ``hyper_users`` superuser whose password is
``HYPER_ADMIN_PASSWORD`` (or one generated and printed) — and ``hyper service
run`` prints that credential. bookstore_api created its "admin" with
``create_user("admin", seed_password("admin"), is_staff=True)`` instead: a
staff account on the seed password, not the superuser, so the printed admin
credential did not sign in and the account it did create was not one.
full_stack seeded no admin at all, only a staff demo user.

What this holds: every registered service that constructs ``HyperAdmin`` has
a seed, and that seed calls ``ensure_admin_user``; no seed creates a user
named ``admin`` through ``create_user``.
"""

# hyper-test-scans: services/*.py

import ast
import pathlib
import sys

import pytest

from hyperdjango.services_registry import SERVICES

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402


def _calls(tree: ast.AST, name: str) -> list[ast.Call]:
    found: list[ast.Call] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        called = (
            func.attr
            if isinstance(func, ast.Attribute)
            else func.id
            if isinstance(func, ast.Name)
            else ""
        )
        if called == name:
            found.append(node)
    return found


def _constructs_admin(directory: pathlib.Path) -> bool:
    tracked = repo_files(_ROOT)
    for path in shipped(directory, "*.py"):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is not None and _calls(
            ast.parse(source, filename=str(path)), "HyperAdmin"
        ):
            return True
    return False


@pytest.mark.parametrize("name", sorted(SERVICES))
def test_a_service_with_hyperadmin_seeds_the_platform_admin(name: str) -> None:
    service = SERVICES[name]
    if not _constructs_admin(service.directory):
        return
    assert service.seed_path is not None, f"{name} has HyperAdmin and no seed"
    module = _ROOT / (service.seed_path.split(":", 1)[0].replace(".", "/") + ".py")
    tree = ast.parse(module.read_text(), filename=str(module))
    assert _calls(tree, "ensure_admin_user"), (
        f"{module.relative_to(_ROOT)} never calls ensure_admin_user() — the "
        "account HyperAdmin is signed in to"
    )
    hand_made = [
        call.lineno
        for call in _calls(tree, "create_user")
        if call.args
        and isinstance(call.args[0], ast.Constant)
        and call.args[0].value == "admin"
    ]
    assert not hand_made, (
        f"{module.relative_to(_ROOT)}:{hand_made} creates 'admin' by hand — "
        "ensure_admin_user() is that account"
    )


def test_the_detector_reads_both_call_shapes() -> None:
    tree = ast.parse(
        "admin = HyperAdmin(app)\n"
        "await checker.ensure_admin_user()\n"
        'await checker.create_user("admin", pw, is_staff=True)\n'
    )
    assert len(_calls(tree, "HyperAdmin")) == 1
    assert len(_calls(tree, "ensure_admin_user")) == 1
    assert _calls(tree, "create_user")[0].args[0].value == "admin"
