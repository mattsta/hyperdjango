"""Validation gate: the organizations layer keeps one authority per concern.

Each check pins a unification decision that a later edit could quietly undo:

- membership, invitation, subscription and role rows are written by the one
  authority that owns them, everywhere in the tree;
- the hierarchical role walk exists once (``PermissionChecker``), so a second
  copy can never drift out of scope-awareness;
- metering account ids are built by the three builders in
  ``hyperdjango.metering`` and nowhere else;
- plans, limits and entitlements carry no price: money lives in
  ``hyperdjango.pricing`` and the dependency runs pricing -> metering only;
- the opt-in package is imported by core only at its declared touch points,
  so an application that never installs it pays nothing;
- product code reads the typed principal and user surfaces directly rather
  than probing them.

**What each check scans, and why.** Three of these are statements about the
whole tree: a second membership writer, a second role-tree walk or a
hand-built account id is drift wherever it appears, and the five services that
install the layer and the seeds that populate it are exactly where such a copy
gets written. Those scan ``hyperdjango/``, ``services/`` and ``scripts/``.
Three are statements about the SHAPE of the package itself — what the orgs
package may contain, what it may import, and where core may name it — and a
service is not subject to them: a service importing ``hyperdjango.pricing`` is
the supported way to price something. Those stay scoped to the package.
"""

import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PKG = _ROOT / "hyperdjango"
_ORGS = _PKG / "orgs"
_SERVICES = _ROOT / "services"
_SCRIPTS = _ROOT / "scripts"

sys.path.insert(0, str(_SCRIPTS))

import check_org_write_authority as write_gate  # noqa: E402
from _slop_markers import has_marker  # noqa: E402
from _treescan import read_source, shipped  # noqa: E402

# Everything an authority decision can be made in: the framework, the
# applications built on it, and the seeds and tests that populate them.
_TREE = (_PKG, _SERVICES, _SCRIPTS)

# Core modules allowed to name the organizations package: settings declare its
# knobs, the request carries the typed principal, and metering's account
# resolver documents the org account scheme it serves.
#
# The last three are operator tooling rather than the request path. `hyper
# doctor` reads the layer's tables and settings to say whether a deployment
# running it is configured correctly (the billing check compares the bound
# price list with the bound plan registry), and `hyper orgs` is the command-line way
# to operate it when the admin site is not reachable (the command registry,
# commands.py, names the module that declares its verbs as a string and imports
# it only for a command line that says `hyper orgs`). Both run in the CLI
# process, which already loads whatever it is asked about; no application
# imports either, so an application that never installs the layer still carries
# none of it, and the claim this gate protects — no runtime cost when
# uninstalled — is unaffected. That is why the exceptions are declared here
# rather than taken silently.
_ORG_TOUCH_POINTS = {
    _PKG / "conf.py",
    _PKG / "request.py",
    _PKG / "metering.py",
    _PKG / "doctor" / "_checks_orgs.py",
    _PKG / "doctor" / "_checks_billing.py",
    _PKG / "commands.py",
}

# An assertion that spells out the account-id format independently is how the
# format is pinned: it has to be written twice, once by the builder and once by
# the test, or the test proves only that the builder agrees with itself.
_ACCOUNT_ID_MARKER = "account-id-format"


def _sources(*roots: pathlib.Path):
    for root in roots:
        for path in sorted(shipped(root, "*.py")):
            # A scratch file another test wrote and removed mid-scan yields
            # nothing; it was never part of the tree this gate judges.
            text = read_source(path)
            if text is not None:
                yield path, text


def _rel(path: pathlib.Path) -> str:
    return str(path.relative_to(_ROOT))


def test_membership_rows_have_one_writer():
    """The layer's headline guarantee, over the whole tree.

    ``OrgService`` checks the seat limit, moves the default membership, opens
    the meter accounts and writes the audit line; a row written past it is
    individually well-formed and collectively wrong. The rule itself, its
    justified-bypass marker and its detector live in
    ``scripts/check_org_write_authority.py`` and
    ``scripts/test_check_org_write_authority.py``.
    """
    violations = [
        f"{_rel(path)}:{v.lineno}: {v}"
        for root in _TREE
        for path in sorted(shipped(root, "*.py"))
        for v in write_gate.check_file(path, _ROOT)
    ]
    assert not violations, (
        f"{len(violations)} write(s) bypassing the authority that owns the row. "
        "Memberships, invitations and subscriptions are written by OrgService; "
        "role grants by PermissionChecker. Route the write through the "
        "authority, or annotate a deliberate bypass `# authority-write: <why>`:"
        "\n  " + "\n  ".join(violations)
    )


def test_role_tree_walk_defined_once():
    hits = [
        _rel(p)
        for p, text in _sources(*_TREE)
        if "WITH RECURSIVE role_tree" in text and p.name != "query.py"
    ]
    assert hits == ["hyperdjango/auth/permissions.py"], (
        "the role-tree CTE must live only in PermissionChecker; found in: "
        + ", ".join(hits)
    )


def test_account_ids_built_once():
    pattern = re.compile(r"""f?["']org:\{|f?["']user:\{[^}]*\}:org:""")
    # Rate-limit bucket keys use the same prefixes in their own namespace and
    # are not account ids; the rate limiter is the one module exempt here.
    exempt = {_PKG / "metering.py", _PKG / "ratelimit.py"}
    hits = []
    for p, text in _sources(*_TREE):
        if p in exempt:
            continue
        lines = text.splitlines()
        # A literal usually sits inside a multi-line call, so the window a
        # marker may occupy is the whole statement that contains it — the same
        # rule the write-authority checker uses for SQL inside an argument
        # list, and for the same reason: the alternative is a comment wedged
        # between an open parenthesis and its first argument.
        spans = write_gate.statement_spans(text)
        for i, line in enumerate(lines, 1):
            if not pattern.search(line):
                continue
            start, end = write_gate.enclosing_span(spans, i)
            if has_marker(lines, start, end, _ACCOUNT_ID_MARKER):
                continue
            hits.append(f"{_rel(p)}:{i}")
    assert not hits, (
        "metering account ids are built only by org_account/member_account/"
        "user_account in hyperdjango.metering. A test asserting the wire "
        "format may spell it out with `# account-id-format: <why>`; everything "
        "else calls the builder. Literals found at: " + ", ".join(hits)
    )


def test_account_ids_are_injectively_joined():
    """The three builders length-prefix their components instead of joining
    them by hand.

    An account id is the primary key of a shared table and the parent link a
    quota walk follows. Every component is an integer id today, so a hand-rolled
    f-string is injective by luck; the day one becomes a slug or an external
    reference, two identities collide on one key and the blast radius is
    billing. This pins the encoder so that cannot be undone quietly.
    """
    text = (_PKG / "metering.py").read_text(encoding="utf-8")
    # `.` spans newlines so the header and its docstring are skipped, but the
    # returned expression is matched with an explicit non-newline class: a
    # greedy dot there would swallow the rest of the file in one match.
    bodies = re.findall(
        r"^def (org_account|member_account|user_account)\(.*?^    return ([^\n]+)$",
        text,
        re.MULTILINE | re.DOTALL,
    )
    names = [name for name, _ in bodies]
    assert names == ["org_account", "member_account", "user_account"], (
        f"expected the three account-id builders in order, found {names}"
    )
    for name, body in bodies:
        assert body.startswith("injective_join("), (
            f"{name} must build its id with "
            f"hyperdjango.keybuilder.injective_join, not by hand; found: {body}"
        )


def test_orgs_package_carries_no_price():
    forbidden = re.compile(r"\b(cents|price_|_price|currency|amount_)\w*\s*[:=]")
    hits = [
        f"{_rel(p)}:{i}"
        for p, text in _sources(_ORGS)
        for i, line in enumerate(text.splitlines(), 1)
        if forbidden.search(line) and not line.lstrip().startswith("#")
    ]
    assert not hits, (
        "plans, limits and subscriptions carry no price fields; pricing is "
        "hyperdjango.pricing. Found at: " + ", ".join(hits)
    )


def test_orgs_never_imports_pricing():
    imports = re.compile(
        r"^\s*(from\s+hyperdjango\.pricing\b|import\s+hyperdjango\.pricing\b)",
        re.MULTILINE,
    )
    hits = [_rel(p) for p, text in _sources(_ORGS) if imports.search(text)]
    assert not hits, (
        "the dependency direction is pricing -> metering, never orgs -> pricing: "
        + ", ".join(hits)
    )


def test_core_names_orgs_only_at_touch_points():
    pattern = re.compile(r"hyperdjango\.orgs\b")
    hits = [
        _rel(p)
        for p, text in _sources(_PKG)
        if not p.is_relative_to(_ORGS)
        and p not in _ORG_TOUCH_POINTS
        and pattern.search(text)
    ]
    assert not hits, (
        "core modules may name hyperdjango.orgs only at the declared touch "
        "points (conf, request, metering); found in: " + ", ".join(hits)
    )


def test_no_attribute_probing_on_principal_or_user():
    """Product code reads the typed surfaces; it does not ask whether they exist.

    ``scripts/check_dynamic_attr.py`` covers ``getattr``/``setattr`` across the
    package with a stricter rule, but puts ``hasattr`` out of scope, and
    ``hasattr(request, "api_principal")`` is the exact probe this layer's typed
    request surface exists to make unnecessary. Scanned over the package and
    the services built on it — a test double legitimately probes the object it
    is standing in for, so ``scripts/`` is not subject to this one.
    """
    pattern = re.compile(r"\b(hasattr|getattr)\(\s*(request|user|principal)\b")
    roots = [_ORGS, _SERVICES]
    hits = [
        f"{_rel(p)}:{i}"
        for p, text in _sources(*roots)
        for i, line in enumerate(text.splitlines(), 1)
        if pattern.search(line)
    ]
    hits += [
        f"{_rel(_PKG / name)}:{i}"
        for name in ("metering.py", "ratelimit.py")
        for i, line in enumerate(
            (_PKG / name).read_text(encoding="utf-8").splitlines(), 1
        )
        if pattern.search(line)
    ]
    assert not hits, (
        "request.api_principal and the user org surface are typed; read them "
        "directly. Probing found at: " + ", ".join(hits)
    )
