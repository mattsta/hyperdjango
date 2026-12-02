"""Validation gate: services sign people in through the platform's one path.

Fourteen bundled services wrote their own register / login / logout /
password-change handlers out of the same platform calls, each with a different
subset right: two had no brute-force lockout, most counted a failure after the
password check (so racing guesses all passed a check none had counted), one
looked an email up first and answered an unknown address without verifying
anything (a timing oracle for "does this address have an account"), one of
fourteen wrote ``LOGIN_FAILED``, and three kept a password length rule beside
the configured policy — after the policy had been declared the only one.
``hyperdjango.auth.signin`` is the path now: ``sign_in`` / ``sign_out`` /
``register`` / ``change_own_password`` and ``mount_account_routes``.

Four rules, over every module under ``services/``:

1. **No hand-built sign-in.** A call to ``.authenticate(``,
   ``.verify_credentials(``, ``verify_password(``, ``.login(`` /
   ``.login_async(`` / ``.issue_session(`` on a session authority, or the
   lockout verbs (``is_login_blocked``, ``record_failed_login``,
   ``aadmit_login_attempt``, …) is a service doing by hand what ``sign_in``
   does. The allowlist names the services still being migrated, by file; it
   only shrinks — a listed file that no longer makes such a call fails.
2. **The configured policy is the only password rule.** ``len(<password>)``
   and ``min_length=`` above 1 on a field named like a password are refused
   everywhere under ``services/``, without exception: presence
   (``min_length=1``) is a body's business, strength is the policy's.
3. **A profile is a ProfileMixin.** A model that declares ``user_id`` as a
   unique foreign key to ``User`` (or a ``OneToOneField(User)``) is a profile
   written by hand; ``hyperdjango.auth.profiles.ProfileMixin`` declares that
   key. Allowlisted by file like rule 1, and only shrinks.
4. **A page's request context comes from the context processors.** A
   ``"csrf_token"`` key built into a template context by hand is the context
   ``app.render(..., request=request)`` already merges (with the user,
   ``is_staff`` and the flash messages). Allowlisted by file, only shrinks.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: Method calls that are a piece of the sign-in path.
_SIGN_IN_METHODS = frozenset(
    {
        "authenticate",
        "verify_credentials",
        "login",
        "login_async",
        "issue_session",
        "is_login_blocked",
        "ais_login_blocked",
        "record_failed_login",
        "arecord_failed_login",
        "aadmit_login_attempt",
        "clear_login_attempts",
        "aclear_login_attempts",
    }
)

#: Plain function calls that are a piece of the sign-in path.
_SIGN_IN_FUNCTIONS = frozenset({"verify_password"})

#: services/<path> → why it still signs people in by hand. Only shrinks.
SIGN_IN_PENDING: dict[str, str] = {}

#: services/<path> → why it declares a profile key by hand. Only shrinks.
PROFILE_PENDING: dict[str, str] = {}


#: services/<path> → why it builds a page's request context by hand. Only shrinks.
CONTEXT_PENDING: dict[str, str] = {}


@dataclass(frozen=True, slots=True)
class Site:
    """One offending line."""

    path: str
    line: int
    what: str


def _is_password_name(name: str) -> bool:
    return "password" in name.lower()


def _named(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return ""


class _Scan(ast.NodeVisitor):
    def __init__(self, path: str):
        self.path = path
        self.sign_in: list[Site] = []
        self.length_rules: list[Site] = []
        self.profiles: list[Site] = []
        self.contexts: list[Site] = []

    def visit_Dict(self, node: ast.Dict) -> None:
        for key in node.keys:
            if isinstance(key, ast.Constant) and key.value == "csrf_token":
                self.contexts.append(Site(self.path, key.lineno, '"csrf_token": key'))
        self.generic_visit(node)

    def visit_Subscript(self, node: ast.Subscript) -> None:
        index = node.slice
        if (
            isinstance(node.ctx, ast.Store)
            and isinstance(index, ast.Constant)
            and index.value == "csrf_token"
        ):
            self.contexts.append(Site(self.path, node.lineno, '["csrf_token"] ='))
        self.generic_visit(node)

    def visit_Call(self, node: ast.Call) -> None:
        func = node.func
        if isinstance(func, ast.Attribute) and func.attr in _SIGN_IN_METHODS:
            # ``.login(`` is also a test client's; a service module has none.
            self.sign_in.append(Site(self.path, node.lineno, f".{func.attr}("))
        elif isinstance(func, ast.Name) and func.id in _SIGN_IN_FUNCTIONS:
            self.sign_in.append(Site(self.path, node.lineno, f"{func.id}("))
        if (
            isinstance(func, ast.Name)
            and func.id == "len"
            and len(node.args) == 1
            and _is_password_name(_named(node.args[0]))
        ):
            self.length_rules.append(
                Site(self.path, node.lineno, f"len({_named(node.args[0])})")
            )
        self.generic_visit(node)

    def visit_AnnAssign(self, node: ast.AnnAssign) -> None:
        target = node.target
        value = node.value
        if isinstance(target, ast.Name) and isinstance(value, ast.Call):
            keywords = {k.arg: k.value for k in value.keywords if k.arg}
            if _is_password_name(target.id):
                bound = keywords.get("min_length")
                if (
                    isinstance(bound, ast.Constant)
                    and isinstance(bound.value, int)
                    and bound.value > 1
                ):
                    self.length_rules.append(
                        Site(self.path, node.lineno, f"{target.id} min_length")
                    )
            if target.id == "user_id":
                fk = keywords.get("foreign_key")
                unique = keywords.get("unique")
                one_to_one = _named(value.func) == "OneToOneField"
                to_user = (fk is not None and _named(fk) == "User") or (
                    one_to_one and value.args and _named(value.args[0]) == "User"
                )
                is_unique = one_to_one or (
                    isinstance(unique, ast.Constant) and unique.value is True
                )
                if to_user and is_unique:
                    self.profiles.append(
                        Site(self.path, node.lineno, "user_id unique FK to User")
                    )
        self.generic_visit(node)


def _scan() -> list[_Scan]:
    scans: list[_Scan] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        source = read_source(path)
        if source is None:
            continue
        rel = path.relative_to(SERVICES).as_posix()
        scan = _Scan(rel)
        scan.visit(ast.parse(source, filename=str(path)))
        scans.append(scan)
    return scans


def _format(sites: list[Site]) -> str:
    return "\n".join(f"  services/{s.path}:{s.line} {s.what}" for s in sites)


def test_services_sign_in_through_the_platform_path():
    offenders = [
        site
        for scan in _scan()
        for site in scan.sign_in
        if scan.path not in SIGN_IN_PENDING
    ]
    assert not offenders, (
        "a service signs people in by hand — use hyperdjango.auth.signin "
        "(sign_in / sign_out / register / mount_account_routes):\n" + _format(offenders)
    )


def test_no_password_length_rule_beside_the_policy():
    offenders = [site for scan in _scan() for site in scan.length_rules]
    assert not offenders, (
        "a password length rule beside the configured policy (the validators "
        "create_user / change_password run are the only password rule):\n"
        + _format(offenders)
    )


def test_profiles_are_profile_mixins():
    offenders = [
        site
        for scan in _scan()
        for site in scan.profiles
        if scan.path not in PROFILE_PENDING
    ]
    assert not offenders, (
        "a profile keyed to User by hand — subclass "
        "hyperdjango.auth.profiles.ProfileMixin:\n" + _format(offenders)
    )


def test_page_context_comes_from_the_processors():
    offenders = [
        site
        for scan in _scan()
        for site in scan.contexts
        if scan.path not in CONTEXT_PENDING
    ]
    assert not offenders, (
        "a page context built by hand — app.render(template, ctx, "
        "request=request) merges the CSRF token, user, is_staff and messages:\n"
        + _format(offenders)
    )


def test_allowlists_only_shrink():
    scans = {scan.path: scan for scan in _scan()}
    stale = (
        sorted(
            path
            for path in SIGN_IN_PENDING
            if path not in scans or not scans[path].sign_in
        )
        + sorted(
            path
            for path in PROFILE_PENDING
            if path not in scans or not scans[path].profiles
        )
        + sorted(
            path
            for path in CONTEXT_PENDING
            if path not in scans or not scans[path].contexts
        )
    )
    assert not stale, f"allowlist entries with nothing left to migrate: {stale}"
