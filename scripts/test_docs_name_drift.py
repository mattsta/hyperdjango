"""Every code name the published documentation quotes still exists.

Documentation goes stale in one specific, mechanical way: the code is renamed,
deleted or moved, and the prose that names it is not. The reader does not find
out at build time or at import time — they find out when the example they
copied raises ``AttributeError``, or when the setting they exported does
nothing because the name lost its underscore three releases ago. Every such
sentence is a promise the platform no longer keeps, and nothing in the tree
noticed: ``docs/`` is text, and text compiles.

This gate makes the documentation's own backticks checkable. Three spellings
carry a hard promise, and only those three are checked:

* a dotted name rooted at ``hyperdjango.`` — ``hyperdjango.orgs.OrgService``,
  ``hyperdjango.ttlcache.TTLCache`` — must import and resolve;
* ``Class.member`` where the package defines that class — ``Require.org_role``,
  ``OrgService.set_plan`` — must be carried by some class of that name;
* an ``UPPER_SNAKE_CASE`` name — ``ORG_ENFORCE_QUOTAS``, ``MAX_BODY_SIZE`` —
  must be a declared setting (in any of its three spellings) or a constant the
  source tree binds or reads.

Anything else in a backtick — a bare method name, an SQL keyword, a header, a
shell fragment — is prose about code rather than a resolvable name. A gate that
guessed at those would report ``len()``, ``ts_rank()`` and ``rgba()`` and be
turned off within a week.

A fourth spelling is checked everywhere on the page, fenced blocks included: a
metric series name, ``hyperdjango_<something>``. A dashboard query and an
alerting rule are copied verbatim, and a series that was never registered gives
the reader an empty panel rather than an error — the most expensive way for
documentation to be wrong, because a graph at zero looks like a system at rest.
The registered set is the exposition's HELP lines after importing the package,
unioned with the series names the source spells as literals on both sides of the
native boundary — because a pool's health gauges and the native server's three
are registered on first use rather than at import.

What it caught when it was written, across the published tree: a guard
requirement the design document promised and the code never registered, which
two services had hand-rolled around; three module constants deleted with the
code that held them; ``Require.has_perm()`` for a requirement that is spelled
``permission``; ``FormSet.factory()`` for a class that has only a constructor;
and ``RATE_LIMIT_MAX_REQUESTS`` for a setting named ``RATE_LIMIT_REQUESTS``.

Run: uv run hyper-test docs_name_drift
"""

# hyper-test: unit

import ast
import importlib
import pkgutil
import re
from dataclasses import dataclass
from pathlib import Path

from _treescan import shipped

import hyperdjango
from hyperdjango.conf import DEFAULTS, SETTING_DEFINITIONS
from hyperdjango.jobs.config import environment_keys as jobs_environment_keys
from hyperdjango.orgs.guard import register_org_requirements
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_ROOT = REPO_ROOT / "docs"
PACKAGE_ROOT = REPO_ROOT / "hyperdjango"

# ``docs/internal/`` is gitignored planning material, not published documentation.
SKIPPED_DIRS = frozenset({"internal"})

_FENCE = re.compile(r"^\s*(```|~~~)")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
_DOTTED = re.compile(r"^hyperdjango(?:\.[A-Za-z_][A-Za-z0-9_]*)+$")
_UPPER_SNAKE = re.compile(r"^[A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+$")
_CLASS_MEMBER = re.compile(r"^([A-Z][A-Za-z0-9]*)\.([a-z_][A-Za-z0-9_]*)$")
_ZIG_LITERAL = re.compile(r'"([A-Z][A-Z0-9]*(?:_[A-Z0-9]+)+)"')
# A Prometheus series this platform publishes. Both halves of the platform use
# the same prefix, so one pattern finds every one of them.
_METRIC_SERIES = re.compile(r"\bhyperdjango_[a-z0-9]+(?:_[a-z0-9]+)+\b")
_SOURCE_METRIC_LITERAL = re.compile(r'"(hyperdjango_[a-z0-9]+(?:_[a-z0-9]+)+)"')

# Names that fit the series pattern and are not series: the test database the
# documentation tells a reader to create, and the package's own distribution
# name where a command line spells it with an underscore.
METRIC_NON_SERIES = frozenset(
    {
        "hyperdjango_test",
    }
)
_EXAMPLE_CLASS = re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)")

# A systemd unit is named the way a Python module is. These four suffixes are
# the unit kinds the deployment documentation names; none is an import.
UNIT_SUFFIXES = frozenset({"target", "service", "socket", "timer"})

# The two environment spellings of a setting, documented in conf.py's
# resolution order. Stripped before the registry lookup so the env form of a
# real setting is checked against the setting, and an env form of nothing is
# still caught.
SETTING_ENV_PREFIXES = ("HYPERDJANGO_", "HYPER_")

# Upper-snake names that are deliberately NOT ours: environment variables owned
# by other tools, protocol and database vocabulary, and header names the docs
# spell in code style. Each is documentation about something outside this
# package, so there is nothing in the tree for it to drift from.
FOREIGN_UPPER_NAMES = frozenset(
    {
        # Standard library and operating system vocabulary
        "CERT_REQUIRED",
        "LOAD_GLOBAL",
        "MSG_DONTWAIT",
        "ROUND_HALF_EVEN",
        "ROUND_HALF_UP",
        "SIGHUP",
        "SIGINT",
        "SIGTERM",
        "SMTP_SSL",
        "SO_RCVTIMEO",
        "SO_REUSEPORT",
        "SO_SNDTIMEO",
        "STDDEV_POP",
        "STDDEV_SAMP",
        "TCP_NODELAY",
        "TIME_WAIT",
        "VAR_POP",
        "VAR_SAMP",
        # Other tools' environment and settings
        "DATABASE_URL",
        "DJANGO_SETTINGS_MODULE",
        "EMBEDDINGS_API_KEY",
        "OPENAI_API_KEY",
        # Django's own setting names, in the compatibility table that maps them
        # onto this platform's.
        "PASSWORD_HASHERS",
        "PGDATABASE",
        "PGHOST",
        "PGPASSWORD",
        "PGPORT",
        "PGUSER",
        "PYTHONPATH",
        # Names the documentation itself invents for an example: a reader's own
        # application constant, or one instance of a documented pattern
        # (``HYPER_SEED_PASSWORD_<USER>``, ``{PREFIX}_URL``).
        "BENCH_LABEL",
        "HYPERSECRET_CA_FILE",
        "HYPERSECRET_CLIENT_CERT",
        "HYPERSECRET_CLIENT_KEY",
        "HYPER_MY_APP_SECRET",
        "HYPER_SEED_PASSWORD_ALICE",
        "HYPER_SEED_PASSWORD_DEMO",
        "MYAPP_NAME",
        "MYAPP_THEME_PRIMARY",
        "SENSITIVE_FIELDS",
        "TEST_DATABASE_URL",
    }
)


# Members the metaclass installs on a CONCRETE subclass, so the base class the
# documentation names does not carry them and never will.
METACLASS_MEMBERS = frozenset({"Model.objects"})


@dataclass(slots=True, frozen=True)
class Mention:
    """One backticked name, and where a reader would have found it."""

    path: Path
    line: int
    text: str

    @property
    def where(self) -> str:
        return f"{self.path.relative_to(REPO_ROOT)}:{self.line}"


@dataclass(slots=True, frozen=True)
class Drift:
    """A mention that does not resolve, with the reason it does not."""

    mention: Mention
    reason: str


def published_docs() -> list[Path]:
    """Every published markdown file, newest-first order irrelevant."""
    return sorted(
        path
        for path in shipped(DOCS_ROOT, "*.md")
        if not SKIPPED_DIRS & set(path.relative_to(DOCS_ROOT).parts[:-1])
    )


def read_document(path: Path) -> tuple[list[Mention], frozenset[str]]:
    """The backticked spans outside fenced blocks, and the classes inside them.

    Fenced blocks are example programs: they name parameters, locals and
    third-party symbols, and holding them to the same standard would make this
    gate a source of noise rather than of truth. They are read for one thing —
    the classes the example DEFINES. A page that builds its own ``Session`` on
    a platform mixin then writes ``Session.from_signed_token(...)`` about the
    reader's class, not about anything this package could rename.
    """
    mentions: list[Mention] = []
    local_classes: set[str] = set()
    in_fence = False
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        if _FENCE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            declaration = _EXAMPLE_CLASS.match(line)
            if declaration is not None:
                local_classes.add(declaration.group(1))
            continue
        for match in _INLINE_CODE.finditer(line):
            mentions.append(Mention(path, number, match.group(1)))
    return mentions, frozenset(local_classes)


def _normalize(text: str) -> str:
    """Strip the call — arguments and all — and the punctuation a sentence adds.

    ``OrgService.check_limit(org, feature, current)`` is a claim about
    ``check_limit``; the argument list is prose about how to call it, and a
    signature that drifts is a different (unenforceable) question from a name
    that no longer exists.
    """
    candidate = text.strip()
    open_paren = candidate.find("(")
    if open_paren > 0 and candidate.endswith(")"):
        candidate = candidate[:open_paren]
    return candidate.rstrip(".,:;")


def resolve_dotted(name: str) -> str:
    """Return "" when ``name`` resolves, else why it does not.

    The split between module path and attribute path is not knowable up front
    (``hyperdjango.orgs.OrgService`` and ``hyperdjango.orgs.models`` look the
    same), so the longest importable prefix is found first and the remainder is
    walked as attributes.
    """
    parts = name.split(".")
    module = None
    depth = 0
    for index in range(len(parts), 0, -1):
        try:
            module = importlib.import_module(".".join(parts[:index]))
        except ImportError:
            continue
        depth = index
        break
    if module is None:
        return "no importable module prefix"
    current: object = module
    for attribute in parts[depth:]:
        # dynamic-attr: the documentation names arbitrary symbols by string;
        # resolving one is the whole point of this gate, and there is no static
        # spelling of a name that only exists in prose.
        if not hasattr(current, attribute):
            return f"{'.'.join(parts[:depth])} has no attribute {attribute!r}"
        # dynamic-attr: walking the rest of a dotted name the prose supplied.
        current = getattr(current, attribute)
        depth += 1
    return ""


def class_index() -> dict[str, tuple[str, ...]]:
    """Every top-level class in the package, by name, to the modules defining it.

    Read with ``ast`` so nothing is imported until a documented name actually
    asks about it. Nested classes (a model's ``Meta``, a key model's
    ``TokenConfig``) are deliberately absent: they are declared by the reader's
    own code, so the package cannot answer for them.
    """
    index: dict[str, list[str]] = {}
    for path in sorted(shipped(PACKAGE_ROOT, "*.py")):
        try:
            tree = ast.parse(path.read_text())
        except SyntaxError:
            continue
        relative = path.relative_to(PACKAGE_ROOT.parent).with_suffix("")
        parts = list(relative.parts)
        if parts[-1] == "__init__":
            parts.pop()
        module = ".".join(parts)
        for node in tree.body:
            if isinstance(node, ast.ClassDef):
                index.setdefault(node.name, []).append(module)
    return {name: tuple(modules) for name, modules in index.items()}


def resolve_class_member(class_name: str, member: str, modules: tuple[str, ...]) -> str:
    """Return "" when some platform class of this name carries ``member``.

    A dataclass field with no default is not an attribute of its class, so the
    annotations and the field map count as carrying it: ``TenantMiddleware``
    genuinely has a ``resolve_tenant``, it just has no class-level value.
    """
    for module_name in modules:
        try:
            module = importlib.import_module(module_name)
        except ImportError:
            continue
        # dynamic-attr: both the class and the member are strings the prose
        # chose; the gate exists precisely to resolve names it cannot spell.
        owner = getattr(module, class_name, None)
        if owner is None:
            continue
        if hasattr(owner, member):
            return ""
        # dynamic-attr: a class object carries these two only sometimes, and
        # the class itself was named by a string, so neither can be spelled.
        if member in getattr(owner, "__annotations__", {}):
            return ""
        # dynamic-attr: same, for the dataclass field map.
        if member in getattr(owner, "__dataclass_fields__", {}):
            return ""
    return f"no {class_name} in the package has {member!r}"


def constant_universe() -> frozenset[str]:
    """Every UPPER_SNAKE name the source tree binds or reads.

    Two spellings carry the promise. A name BOUND as a constant
    (``ORG_PERMISSIONS = ...``) is one; a name READ as a string
    (``os.environ.get("HYPER_LOAD_TEST")``, or the same literal in Zig) is the
    other, and an environment knob only ever exists in the second form.
    Comments are not a spelling: Python is read with ``ast`` and Zig by its
    quoted strings, so a name that survives only in prose does not rescue
    itself.
    """
    found: set[str] = set()
    for root in (PACKAGE_ROOT, REPO_ROOT / "scripts", REPO_ROOT / "services"):
        for path in shipped(root, "*.py"):
            try:
                tree = ast.parse(path.read_text())
            except SyntaxError, UnicodeDecodeError:
                continue
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if _UPPER_SNAKE.match(node.value):
                        found.add(node.value)
                    continue
                targets: list[ast.expr] = []
                if isinstance(node, ast.Assign):
                    targets = list(node.targets)
                elif isinstance(node, ast.AnnAssign):
                    targets = [node.target]
                for target in targets:
                    if isinstance(target, ast.Name) and _UPPER_SNAKE.match(target.id):
                        found.add(target.id)
    for path in shipped((REPO_ROOT / "zig" / "src"), "*.zig"):
        found.update(_ZIG_LITERAL.findall(path.read_text()))
    return frozenset(found)


def declared_settings() -> frozenset[str]:
    """Setting names the configuration layer answers for: the platform's
    settings, and the job engine's ``jobs.toml`` overrides (``JOBS_<KEY>``,
    ``JOBS_WORKER_<FIELD>``) -- variables its loader reads, computed from the
    config classes rather than spelled anywhere as a literal."""
    return (
        frozenset(DEFAULTS) | frozenset(SETTING_DEFINITIONS) | jobs_environment_keys()
    )


def registered_metric_series() -> frozenset[str]:
    """Every metric series name the platform actually registers.

    A metric is registered when the module that owns it is imported — the
    Counter/Gauge/Histogram constructors take a handle from the registry in
    their ``__post_init__`` — so importing the package answers the question
    completely for the Python side. The exposition's ``# HELP`` lines are read
    rather than the sample lines, because a series with no samples yet is still
    registered and is still a name the documentation may correctly quote.

    Importing is not the whole answer, though, because not every series is
    registered at import: a pool's health gauges are created the first time a
    heartbeat is wired, deliberately, since a health series that reads 0 for a
    process with no heartbeat would page someone. The native server's three are
    registered in Zig on the first worker thread. So the exposition is unioned
    with the names the SOURCE spells as string literals, on both sides of the
    boundary. A name that exists in neither is a name nothing can ever publish,
    which is the claim this gate makes.
    """
    for info in pkgutil.walk_packages(hyperdjango.__path__, "hyperdjango."):
        try:
            importlib.import_module(info.name)
        # blind-except: a module that cannot import in a bare process (the
        # Django-integration bridges need configured settings) registers
        # nothing here; the floor check below is what catches a collection
        # that has genuinely collapsed.
        except Exception:
            continue
    text = collect_prometheus_text().decode("utf-8")
    names = {
        line.split()[2] for line in text.splitlines() if line.startswith("# HELP ")
    }
    for path in shipped(PACKAGE_ROOT, "*.py"):
        names.update(_SOURCE_METRIC_LITERAL.findall(path.read_text()))
    for path in shipped((REPO_ROOT / "zig" / "src"), "*.zig"):
        names.update(_SOURCE_METRIC_LITERAL.findall(path.read_text()))
    return frozenset(names)


def _unknown_series(candidate: str, registered: frozenset[str]) -> bool:
    """True when no reading of the name is a registered series.

    A histogram is exposed as three series — ``_bucket``, ``_sum`` and
    ``_count`` — under one registered name, and a dashboard query names
    whichever it plots. A rate or a quantile over the base name is the same
    series. So the suffixes are stripped before the lookup rather than being
    listed as extra names.
    """
    if candidate in registered:
        return False
    for suffix in ("_bucket", "_sum", "_count"):
        if candidate.endswith(suffix) and candidate[: -len(suffix)] in registered:
            return False
    return True


def scan_metric_series(path: Path, registered: frozenset[str]) -> list[Drift]:
    """Metric series the page names that the platform does not register.

    Unlike the backtick rules above, this reads INSIDE fenced blocks too. A
    dashboard query, an alerting rule and a scrape excerpt are all copied
    verbatim by a reader, and a series name that was never registered produces
    a panel that is empty rather than an error — the most expensive way for
    documentation to be wrong, because the graph looks like a system at rest.
    """
    drifts: list[Drift] = []
    for number, line in enumerate(path.read_text().splitlines(), start=1):
        for candidate in _METRIC_SERIES.findall(line):
            if candidate in METRIC_NON_SERIES:
                continue
            if _unknown_series(candidate, registered):
                drifts.append(
                    Drift(
                        Mention(path, number, candidate),
                        "no module registers this metric series",
                    )
                )
    return drifts


def scan() -> list[Drift]:
    """Every published backtick that names something the tree does not have."""
    # The organization requirements are attached to ``Require`` by the same
    # call the installer makes, so the documented ``Require.org_member`` is
    # resolved the way an application would resolve it — and a requirement the
    # documentation invents is still missing afterwards.
    register_org_requirements()
    settings = declared_settings()
    constants = constant_universe()
    classes = class_index()
    series = registered_metric_series()
    drifts: list[Drift] = []
    for path in published_docs():
        drifts.extend(scan_metric_series(path, series))
        mentions, local_classes = read_document(path)
        for mention in mentions:
            candidate = _normalize(mention.text)
            if _DOTTED.match(candidate):
                if candidate.rsplit(".", 1)[-1] in UNIT_SUFFIXES:
                    continue
                reason = resolve_dotted(candidate)
                if reason:
                    drifts.append(Drift(mention, reason))
                continue
            member_match = _CLASS_MEMBER.match(candidate)
            if member_match is not None:
                class_name, member = member_match.groups()
                if candidate in METACLASS_MEMBERS or class_name in local_classes:
                    continue
                modules = classes.get(class_name)
                if modules is not None:
                    reason = resolve_class_member(class_name, member, modules)
                    if reason:
                        drifts.append(Drift(mention, reason))
                continue
            if _UPPER_SNAKE.match(candidate) and candidate not in FOREIGN_UPPER_NAMES:
                if _is_unknown_setting(candidate, settings, constants):
                    drifts.append(
                        Drift(mention, "neither a declared setting nor a constant")
                    )
    return drifts


def _is_unknown_setting(
    candidate: str, settings: frozenset[str], constants: frozenset[str]
) -> bool:
    """True when no spelling of the name is declared.

    A setting has three: its own, and the two environment prefixes. The
    documentation uses whichever the section is about — a table of native
    server knobs names them bare under a ``HYPER_``-prefixed heading — so all
    three are tried in both directions.
    """
    names = [candidate]
    for prefix in SETTING_ENV_PREFIXES:
        if candidate.startswith(prefix):
            names.append(candidate[len(prefix) :])
        else:
            names.append(prefix + candidate)
    return not any(name in settings or name in constants for name in names)


def test_every_documented_name_resolves(drifts: list[Drift]) -> None:
    detail = "\n".join(
        f"      {drift.mention.where}: `{drift.mention.text}` — {drift.reason}"
        for drift in drifts
    )
    check(
        "every hyperdjango.* name and setting the docs quote resolves",
        not drifts,
        f"{len(drifts)} stale name(s):\n{detail}" if drifts else "",
    )


def test_the_gate_reads_the_published_tree(docs: list[Path]) -> None:
    """A gate that scanned nothing would pass forever."""
    check(
        "the published documentation tree was scanned",
        len(docs) > 50,
        f"{len(docs)} markdown files",
    )
    check(
        "gitignored planning material is not scanned",
        all("internal" not in path.relative_to(DOCS_ROOT).parts[:-1] for path in docs),
    )


def test_the_matcher_accepts_and_rejects_the_right_shapes() -> None:
    """The two patterns are the gate's whole reach; pin what they cover."""
    check("a dotted platform name is checked", bool(_DOTTED.match("hyperdjango.orgs")))
    check(
        "a foreign dotted name is not",
        not _DOTTED.match("django.db.models"),
    )
    check("a setting name is checked", bool(_UPPER_SNAKE.match("ORG_ENFORCE_QUOTAS")))
    check(
        "a single upper word is not a setting name",
        not _UPPER_SNAKE.match("ACTIVE"),
    )
    check(
        "a real name resolves",
        resolve_dotted("hyperdjango.orgs.OrgService") == "",
    )
    check(
        "a deleted name does not",
        resolve_dotted("hyperdjango.orgs.OrgAPIKeyMixin.ensure_indexes") != "",
    )


def test_the_metric_registry_was_collected(series: frozenset[str]) -> None:
    """A collection that quietly returned nothing would pass this gate forever."""
    check(
        "the platform's registered metric series were collected",
        len(series) >= 60,
        f"{len(series)} series",
    )
    check(
        "including one the native server registers in Zig",
        "hyperdjango_native_responses_total" in series,
        f"{sorted(n for n in series if 'native' in n)}",
    )
    check(
        "a registered series is not reported stale",
        not _unknown_series("hyperdjango_http_requests_total", series),
    )
    check(
        "a histogram's exposition suffixes read as the series they belong to",
        not _unknown_series("hyperdjango_http_request_duration_seconds_bucket", series),
    )
    check(
        "an invented series is reported stale",
        _unknown_series("hyperdjango_pool_available", series),
    )


def main() -> bool:
    docs = published_docs()
    print("\n── the gate's own reach ──")
    test_the_gate_reads_the_published_tree(docs)
    test_the_matcher_accepts_and_rejects_the_right_shapes()
    test_the_metric_registry_was_collected(registered_metric_series())

    print("\n── documented names ──")
    test_every_documented_name_resolves(scan())
    return finish()


if __name__ == "__main__":
    run_main(main)
