#!/usr/bin/env python3
"""Every API form, command, flag, default and count the operator docs publish is
checked against the code that has to honour it.

`scripts/test_docs_name_drift.py` already proves that every name the prose puts
in backticks still resolves. A name resolving is not the same promise as a call
working: `logger.add(sink, backtrace=True, diagnose=True, catch=True)` names a
method that exists and raises `TypeError` on three arguments it never accepted,
and `hyper migrate --rollback` names a command that exists and a flag it never
declared. Both spellings passed every gate in the tree, on the two pages an
operator configures log shipping and runs migrations from.

What the published tree actually carried when this gate was written:

  * `logger.add(backtrace=, diagnose=, catch=)` — three parameters that do not
    exist, `enqueue=False  # (default)` where the default is `True`, and a
    `format=None` default that is `""`;
  * `ConsoleSink(stream="stderr")`, `JsonSink(path=, ensure_ascii=)`,
    `FileSink(encoding=, buffering=)`, `AsyncSink(sink=, buffer_size=)` — four
    sink constructors documented with fields the dataclasses do not declare,
    each shown being passed to `logger.add()`, which takes a stream, a path, a
    callable or `"json"` and would have wrapped the sink object as a file;
  * `await logger.complete()` on a synchronous method;
  * `hyper migrate --rollback` / `--target 0003` / a boolean `--fake` — three
    flags `migrate` does not declare (rollback is its own command, `--fake`
    takes a value), plus `hyper dbshell -- -c "…"` forwarded to psql by a
    command whose argv comes from the database URL alone;
  * `HyperApp(static_dir=)`, `StaticFilesMiddleware(static_dir=, gzip=)`,
    `LocMemCache(max_entries=)`, `DatabaseCache(table=)`,
    `PerformanceMiddleware(track_n_plus_1=, enable_dashboard=)`,
    `RateLimitMiddleware(window_seconds=)`, `app.mount_health(checks=)`,
    `app.run(unix_socket=)` — every one a `TypeError` on the first line an
    operator copies out of a deployment page;
  * `HYPER_ALLOWED_HOSTS` documented as defaulting to `"*"` where `DEFAULTS`
    carries `[]`, and "30 diagnostic checks across 7 categories" for 63 checks
    across 9, "22 Services" for 23, "92 documentation files" for 127.

So this gate judges four things, all of them computed rather than transcribed:

1. **Calls.** Every fenced Python block in the covered pages is parsed. Any call
   whose callee resolves — through that block's own imports, or through the
   platform `logger`, or through a `HyperApp` the block constructed — is bound
   against the real `inspect.signature`. A keyword the callable does not accept,
   or too many positional arguments, fails here, which is exactly the
   `TypeError` the reader would have got.
2. **Signature blocks.** A block tagged `<!-- doc-signature: dotted.path -->`
   documents a callable's parameters, so every literal default it shows must
   equal the real default. That is what catches `enqueue=False  # (default)`.
3. **Commands.** Every `hyper <command> [--flag]` in `docs/cli.md` is checked
   against the parser `cli.build_parser()` builds, walked live (a flag a
   helper such as `cliflags.add_json_flag` declares counts) — or, for a
   command an installed package registers through the `hyperdjango.commands`
   entry points (`hyper jobs doctor`), against the command registry and the
   options that command accepts (`commands.accepted_options`).
4. **Numbers.** Documented setting defaults are compared against `DEFAULTS`.
   A count a registry owns is refused outright anywhere in README or docs/ —
   the doctor's check count, the bundled services, the registered settings,
   the published pages: each drifted within a cycle while a gate compared it,
   because every addition broke a number in prose. The README names the
   doctor's categories instead (every registered one must appear), and the
   generated tables (`running-services.md`, `settings.md`, `doctor.md`) are
   where the full lists live.

A snippet that genuinely cannot be checked this way (pseudocode, a third-party
API, a deliberate counter-example) is opted out with an
`<!-- doc-example: illustrative — <reason> -->` comment immediately above it.
The reason is required: an unexplained opt-out is how a gate stops being one.

Nothing here executes a snippet. Binding a call against its signature raises
exactly where calling it would, and a gate that ran `logger.add()` or
`app.run()` for real would be a gate that opens sockets and files.

Peak RSS: 155 MB, measured by the runner — one process, no server, no database.

Usage:
    uv run hyper-test docs_examples_execute
    uv run python scripts/test_docs_examples_execute.py
"""

# hyper-test: unit

import annotationlib
import argparse
import ast
import importlib
import inspect
import re
import textwrap
from dataclasses import dataclass, field
from pathlib import Path

from _treescan import shipped  # scripts/ is this file's directory

import hyperdjango.doctor  # noqa: F401  — registers every built-in doctor check
from hyperdjango.cli import build_parser
from hyperdjango.commands import (
    accepted_options,
    discover_entry_point_commands,
    group_help,
    resolve_command,
)
from hyperdjango.conf import DEFAULTS
from hyperdjango.doctor._registry import get_all_categories, get_checks
from hyperdjango.logging import logger
from hyperdjango.testkit import check, finish, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCS_ROOT = REPO_ROOT / "docs"

#: The pages this gate covers. Every one of them is an operator surface whose
#: examples are copied verbatim into a deployment.
COVERED_DOCS: tuple[str, ...] = (
    "README.md",
    "docs/logging.md",
    "docs/cli.md",
    "docs/deployment.md",
    "docs/deployment-guide.md",
    "docs/tuning.md",
    "docs/telemetry.md",
    "docs/running-services.md",
    # The page a service author copies its handlers from: auth, staff and
    # request-body patterns are copied verbatim into services.
    "docs/patterns.md",
    "docs/openapi.md",
    # The operator pages for metrics, scale-out and the reference deployment:
    # their wiring (mount_metrics, mount_health, multi-database configure) is
    # copied into production as written.
    "docs/metrics.md",
    "docs/production-scaling.md",
    "docs/reference-architecture.md",
    "docs/runbooks.md",
    # The job engine's application page: its complete example (a JobQueue,
    # schedules, Job.web, the roles seed) is copied into applications as
    # written, and pyjobby_tests/test_jobs_page_example.py executes it.
    "docs/jobs.md",
    # The platform subsystems HyperPager runs on: each page's examples (a
    # channel plugin, a call kind, a feed producer, an SNS endpoint, a
    # deadline kind, the webhook verbs) are copied into applications and
    # plugins as written.
    "docs/messaging.md",
    "docs/outcalls.md",
    "docs/changefeed.md",
    "docs/sns.md",
    "docs/deadlines.md",
    "docs/webhooks.md",
    # The pages a static setup is copied from: `HyperApp(static_dir=)` and
    # `StaticFilesMiddleware(static_dir=, gzip=)` were published on them,
    # parameters that do not exist.
    "docs/routing.md",
    "docs/static-files.md",
    "docs/performance.md",
)

#: A route registered for ``/metrics`` by hand (``app.get("/metrics")``,
#: ``app.route("/metrics")``, ``router.add("GET", "/metrics", ...)``): an
#: ungated exposition. The one way is ``app.mount_metrics(handler)``.
_HAND_METRICS_ROUTE = re.compile(
    r"\.(?:get|route|add|api_route)\(\s*(?:[\"']GET[\"']\s*,\s*)?[\"']/metrics[\"']"
)

_FENCE_OPEN = re.compile(r"^\s*```(\w*)\s*$")
_FENCE_CLOSE = re.compile(r"^\s*```\s*$")
_ILLUSTRATIVE = re.compile(
    r"<!--\s*doc-example:\s*illustrative\s*(?:—|-|:)?\s*(.*?)-->"
)
_SIGNATURE_TAG = re.compile(r"<!--\s*doc-signature:\s*([A-Za-z_][\w.]*)\s*-->")

#: `hyper <command>` occurrences to check, and the long flags on that line.
_HYPER_INVOCATION = re.compile(r"\bhyper\s+([a-z][\w-]*(?:\s+[a-z][\w-]*)?)([^\n`]*)")
_LONG_FLAG = re.compile(r"(?<![\w-])--([a-z][\w-]*)")

#: A hard-coded doctor check count — "64 diagnostic checks", "30 doctor
#: checks", "64 checks across …". The registry is the one authority for it.
_DOCTOR_COUNT = re.compile(
    r"\b\d+ (?:diagnostic |doctor )checks\b|\b\d+ checks across\b"
)
#: The other counts that drifted in prose — bundled services ("22 services",
#: "17 production-ready apps"), registered settings ("150 configurable
#: settings") and published pages ("137 documentation files"). Each had a
#: registry and was still wrong within a cycle; the registry (or the
#: generated table) is the one place the number lives.
_REGISTRY_COUNT = re.compile(
    r"\b\d[\d,]* (?:bundled |production-ready )?(?:services|apps)\b"
    r"|\b\d[\d,]* configurable settings\b"
    r"|\b\d[\d,]* documentation files\b",
    re.IGNORECASE,
)
#: The README's diagnostics line, which names the categories.
_DOCTOR_CATEGORIES = re.compile(r"grouped in categories — ([^\n]+?) —")


@dataclass(frozen=True, slots=True)
class Snippet:
    """One fenced block, with where it came from and how it is annotated."""

    doc: str
    line: int
    language: str
    body: str
    illustrative_reason: str | None
    signature_target: str | None

    @property
    def where(self) -> str:
        return f"{self.doc}:{self.line}"


@dataclass(slots=True)
class Failure:
    """One checkable claim the code does not honour."""

    where: str
    claim: str
    detail: str


@dataclass(slots=True)
class DocSet:
    """Every snippet in the covered pages, parsed once."""

    snippets: list[Snippet] = field(default_factory=list)
    texts: dict[str, str] = field(default_factory=dict)


def collect_snippets() -> DocSet:
    """Parse every fenced block out of the covered pages."""
    docs = DocSet()
    for rel in COVERED_DOCS:
        path = REPO_ROOT / rel
        text = path.read_text(encoding="utf-8")
        docs.texts[rel] = text
        lines = text.splitlines()
        index = 0
        while index < len(lines):
            opened = _FENCE_OPEN.match(lines[index])
            if opened is None:
                index += 1
                continue
            language = opened.group(1)
            start = index + 1
            end = start
            while end < len(lines) and _FENCE_CLOSE.match(lines[end]) is None:
                end += 1
            preamble = "\n".join(lines[max(0, index - 3) : index])
            illustrative = _ILLUSTRATIVE.search(preamble)
            signature = _SIGNATURE_TAG.search(preamble)
            docs.snippets.append(
                Snippet(
                    doc=rel,
                    line=index + 1,
                    language=language,
                    # A block nested in a list item is indented with it; the
                    # code is what is left after that indentation.
                    body=textwrap.dedent("\n".join(lines[start:end])),
                    illustrative_reason=(
                        illustrative.group(1).strip() if illustrative else None
                    ),
                    signature_target=signature.group(1) if signature else None,
                )
            )
            index = end + 1
    return docs


# ── 1. Every documented call binds against the real signature ────────────────


def _resolve_attribute_chain(node: ast.AST) -> list[str] | None:
    """`a.b.c` → ['a', 'b', 'c']; anything else → None."""
    parts: list[str] = []
    current = node
    while isinstance(current, ast.Attribute):
        parts.append(current.attr)
        current = current.value
    if not isinstance(current, ast.Name):
        return None
    parts.append(current.id)
    parts.reverse()
    return parts


@dataclass(frozen=True, slots=True)
class SnippetImports:
    """What a snippet's `hyperdjango` imports bound, and what they did not.

    `missing` holds the ones the module does not export. An import that fails is
    the same defect as a call that does not bind — it is the first line the
    reader runs — and it used to be dropped silently, which also took the name
    out of everything downstream that could have judged it.
    """

    roots: dict[str, object] = field(default_factory=dict)
    missing: tuple[str, ...] = ()


def _import_roots(tree: ast.Module) -> SnippetImports:
    """Map every name a snippet imports from `hyperdjango` to the real object."""
    roots: dict[str, object] = {}
    missing: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if not module.startswith("hyperdjango"):
                continue
            imported = importlib.import_module(module)
            for alias in node.names:
                name = alias.asname or alias.name
                # dynamic-attr: the name is read out of the documentation's own
                # import statement, so it cannot be spelled statically here —
                # resolving it IS the check (a name the module lost fails).
                resolved = getattr(imported, alias.name, None)
                if resolved is None:
                    missing.append(f"{module}.{alias.name}")
                    continue
                roots[name] = resolved
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if not alias.name.startswith("hyperdjango"):
                    continue
                name = alias.asname or alias.name.split(".")[0]
                roots[name] = importlib.import_module(
                    alias.name if alias.asname else alias.name.split(".")[0]
                )
    return SnippetImports(roots=roots, missing=tuple(missing))


def _hyperapp_instances(
    tree: ast.Module, roots: dict[str, object]
) -> dict[str, object]:
    """Names bound to a `HyperApp(...)` call, so `app.method(...)` is checkable."""
    bound: dict[str, object] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Assign) or not isinstance(node.value, ast.Call):
            continue
        callee = _resolve_attribute_chain(node.value.func)
        if callee is None or callee[-1] != "HyperApp":
            continue
        app_class = roots.get(callee[0])
        if app_class is None:
            continue
        for target in node.targets:
            if isinstance(target, ast.Name):
                bound[target.id] = app_class
    return bound


@dataclass(frozen=True, slots=True)
class CallTarget:
    """What a documented call's callee turned out to be.

    ``target`` is the real callable, when the whole path resolved to one.
    ``missing`` is the dotted prefix that does not exist — the case this gate
    used to treat as nothing to say, which is how three pages went on
    documenting a method nobody ever wrote. ``uninspectable`` marks a path that
    exists but cannot be bound here (a field only instances carry, reached
    through the class), which is a limit of the technique and not a finding.
    """

    target: object | None = None
    drops_self: bool = False
    missing: str = ""
    uninspectable: bool = False


def _declares(owner: object, name: str) -> bool:
    """Whether `name` is something `owner` has, including only on its instances.

    A dataclass field with no class-level default is not an attribute of the
    class, so a call documented through a field would look absent when the path
    is walked from the class. The annotations are the record that it was
    declared, which is as much as can be known without constructing anything.
    """
    if not inspect.isclass(owner):
        return False
    for klass in inspect.getmro(owner):
        # dynamic-attr: the annotation table is the only record of a field that
        # exists on instances alone; there is no attribute here to read.
        annotations = getattr(klass, "__annotations__", {})
        if name in annotations:
            return True
    return False


def _callable_for(
    parts: list[str], roots: dict[str, object], apps: dict[str, object]
) -> CallTarget | None:
    """What a documented call names, or None when the head is not ours to judge.

    A name this gate cannot identify — a local variable, a third-party object —
    answers None, and nothing is claimed about it. A name it CAN identify is
    answered fully, including the answer "that attribute does not exist", which
    is the `AttributeError` the reader gets on the first line they copy.
    """
    head = parts[0]
    drops_self = False
    if head in apps:
        current = apps[head]
        drops_self = True
    elif head == "logger":
        current = logger
    elif head in roots:
        current = roots[head]
    else:
        return None
    walked = [head]
    for part in parts[1:]:
        if isinstance(current, property):
            # A property read off a CLASS is the property object, not what an
            # instance would return, and what it returns is not knowable from
            # here. `app.db.query_one(...)` is a documented call through one.
            return CallTarget(uninspectable=True)
        # dynamic-attr: the attribute path comes from the documentation being
        # graded; walking it with a literal name is impossible by construction.
        nxt = getattr(current, part, None)
        if nxt is None:
            if _declares(current, part):
                return CallTarget(uninspectable=True)
            return CallTarget(missing=".".join([*walked, part]))
        walked.append(part)
        if inspect.isclass(current) and not inspect.isclass(nxt):
            drops_self = True
        current = nxt
    if not callable(current):
        return CallTarget(uninspectable=True)
    return CallTarget(target=current, drops_self=drops_self)


def _signature_of(target: object, drops_self: bool) -> inspect.Signature | None:
    """The signature a documented call has to satisfy, or None when unreadable."""
    try:
        # A TYPE_CHECKING-only annotation cannot be evaluated at runtime, and a
        # signature is about parameters, not types — so read the names without
        # resolving the annotations.
        signature = inspect.signature(
            target, annotation_format=annotationlib.Format.STRING
        )
    except TypeError, ValueError, NameError:
        return None
    if drops_self and inspect.isfunction(target):
        parameters = list(signature.parameters.values())
        if parameters and parameters[0].name in ("self", "cls"):
            signature = signature.replace(parameters=parameters[1:])
    return signature


def _bind_failure(signature: inspect.Signature, call: ast.Call) -> str | None:
    """The TypeError a reader would get from this documented call, if any."""
    positional = [inspect.Parameter.empty] * len(call.args)
    if any(isinstance(a, ast.Starred) for a in call.args):
        return None
    keywords: dict[str, object] = {}
    for keyword in call.keywords:
        if keyword.arg is None:  # **kwargs — nothing to check
            return None
        keywords[keyword.arg] = inspect.Parameter.empty
    try:
        signature.bind(*positional, **keywords)
    except TypeError as exc:
        return str(exc)
    return None


def check_documented_calls(docs: DocSet) -> list[Failure]:
    """Every documented call is one the real callable accepts."""
    failures: list[Failure] = []
    for snippet in docs.snippets:
        if snippet.language != "python" or snippet.illustrative_reason is not None:
            continue
        try:
            tree = ast.parse(snippet.body)
        except SyntaxError as exc:
            failures.append(
                Failure(snippet.where, "snippet parses as Python", f"{exc}")
            )
            continue
        imports = _import_roots(tree)
        for dotted in imports.missing:
            failures.append(
                Failure(
                    snippet.where,
                    f"`{dotted}` is a name the code exports",
                    "the snippet's own import line raises ImportError",
                )
            )
        roots = imports.roots
        apps = _hyperapp_instances(tree, roots)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            parts = _resolve_attribute_chain(node.func)
            if parts is None:
                continue
            resolved = _callable_for(parts, roots, apps)
            if resolved is None or resolved.uninspectable:
                continue
            if resolved.missing:
                failures.append(
                    Failure(
                        snippet.where,
                        f"{'.'.join(parts)}(...) names something that exists",
                        f"{resolved.missing} does not exist — the first line a "
                        "reader copies raises AttributeError",
                    )
                )
                continue
            signature = _signature_of(resolved.target, resolved.drops_self)
            if signature is None:
                continue
            message = _bind_failure(signature, node)
            if message is not None:
                failures.append(
                    Failure(
                        snippet.where,
                        f"{'.'.join(parts)}(...) is a call the code accepts",
                        f"{message} — real signature {signature}",
                    )
                )
    return failures


# ── 2. A documented signature's defaults are the real defaults ───────────────


def check_signature_defaults(docs: DocSet) -> list[Failure]:
    """A block tagged `doc-signature` shows the parameters and defaults the code has."""
    failures: list[Failure] = []
    tagged = [s for s in docs.snippets if s.signature_target is not None]
    for snippet in tagged:
        dotted = snippet.signature_target
        module_path, _, attribute = dotted.rpartition(".")
        owner_path, _, owner_attr = module_path.rpartition(".")
        try:
            module = importlib.import_module(module_path)
            # dynamic-attr: the target is named by the documentation's own tag.
            target = getattr(module, attribute)
        except ImportError, AttributeError:
            try:
                module = importlib.import_module(owner_path)
                # dynamic-attr: same — the tag names owner and member.
                target = getattr(getattr(module, owner_attr), attribute)
            except (ImportError, AttributeError) as exc:
                failures.append(Failure(snippet.where, f"{dotted} resolves", str(exc)))
                continue
        signature = inspect.signature(
            target, annotation_format=annotationlib.Format.STRING
        )
        try:
            tree = ast.parse(snippet.body)
        except SyntaxError as exc:
            failures.append(Failure(snippet.where, "signature block parses", str(exc)))
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            for keyword in node.keywords:
                if keyword.arg is None:
                    continue
                parameter = signature.parameters.get(keyword.arg)
                if parameter is None:
                    failures.append(
                        Failure(
                            snippet.where,
                            f"{dotted} accepts {keyword.arg}=",
                            f"not a parameter; real signature {signature}",
                        )
                    )
                    continue
                try:
                    shown = ast.literal_eval(keyword.value)
                except ValueError, SyntaxError:
                    continue
                if parameter.default is inspect.Parameter.empty:
                    continue
                if shown != parameter.default:
                    failures.append(
                        Failure(
                            snippet.where,
                            f"{dotted}({keyword.arg}=) default is documented correctly",
                            f"doc shows {shown!r}, code has {parameter.default!r}",
                        )
                    )
    return failures


# ── 3. Documented commands and flags are the ones the parser declares ────────


@dataclass(frozen=True, slots=True)
class ParserSurface:
    """Every subcommand path the CLI declares, and the long flags each accepts."""

    flags: dict[str, frozenset[str]]

    def known(self, command: str) -> bool:
        return command in self.flags


def read_parser_surface() -> ParserSurface:
    """The argparse tree ``hyper`` builds (:func:`hyperdjango.cli.build_parser`),
    walked live: every command path and the long flags its parser accepts --
    a flag a helper declares (``cliflags.add_json_flag``) included.

    A subcommand also accepts its parent's flags only when argparse is asked
    to; the CLI never does, so each path stands alone. argparse keeps its
    subcommands only on its private action list, which this reader walks.
    """
    parser, _builtin = build_parser()
    flags: dict[str, frozenset[str]] = {}

    def walk(node: argparse.ArgumentParser, path: str) -> None:
        if path:
            flags[path] = frozenset(
                option[2:]
                for action in node._actions
                for option in action.option_strings
                if option.startswith("--")
            )
        for action in node._actions:
            if isinstance(action, argparse._SubParsersAction):
                for name, child in action.choices.items():
                    walk(child, f"{path} {name}".strip())

    walk(parser, "")
    return ParserSurface(flags=flags)


#: Flags the argparse machinery provides for every parser.
_BUILTIN_FLAGS = frozenset({"help"})

#: `hyper <word>` spellings in the prose that are not commands: a custom
#: `@command` the page is teaching the reader to write, and prose that happens
#: to follow the word.
_CUSTOM_COMMAND_EXAMPLES = frozenset(
    {"seed", "import-csv", "import_csv", "cleanup", "myapp", "mycommand"}
)


def _plugin_flag_failures(
    line_no: int, tokens: list[str], rest: str
) -> list[Failure] | None:
    """The failures of a documented ``hyper <tokens>`` that names a command
    (or group) an installed package registers through the
    ``hyperdjango.commands`` entry points, graded against what that command
    accepts; None when the words name no registered command or group."""
    resolved = resolve_command(tokens)
    if resolved is None:
        words = [t for t in tokens if not t.startswith("-")]
        if group_help(" ".join(words)) is not None:
            return []
        return None
    cmd, _ = resolved
    accepted = accepted_options(cmd)
    return [
        Failure(
            f"docs/cli.md:{line_no}",
            f"`hyper {cmd.name} --{flag}` is a flag that exists",
            f"accepted: {', '.join(sorted(accepted))}",
        )
        for flag in _LONG_FLAG.findall(rest)
        if flag not in accepted
    ]


def check_documented_commands(docs: DocSet) -> list[Failure]:
    """Every `hyper <command> --flag` in docs/cli.md is one the parser declares,
    or one an installed package's ``hyperdjango.commands`` entry point
    registers (``hyper jobs doctor``)."""
    surface = read_parser_surface()
    discover_entry_point_commands()
    failures: list[Failure] = []
    text = docs.texts["docs/cli.md"]
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in _HYPER_INVOCATION.finditer(line):
            words = match.group(1).split()
            if words[0] in _CUSTOM_COMMAND_EXAMPLES:
                continue
            if not surface.known(words[0]):
                plugin = _plugin_flag_failures(
                    line_no, (match.group(1) + match.group(2)).split(), match.group(2)
                )
                if plugin is not None:
                    failures.extend(plugin)
                    continue
            # Prefer the two-word path when the parser declares one, so
            # `hyper service run --port` is graded against `service run`
            # rather than against the group parser that owns no arguments.
            two_word = " ".join(words[:2]) if len(words) > 1 else ""
            if two_word and surface.known(two_word):
                command = two_word
            elif surface.known(words[0]):
                command = words[0]
            else:
                failures.append(
                    Failure(
                        f"docs/cli.md:{line_no}",
                        f"`hyper {words[0]}` is a command",
                        "no such subparser in cli.py",
                    )
                )
                continue
            accepted = surface.flags[command] | _BUILTIN_FLAGS
            for flag in _LONG_FLAG.findall(match.group(2)):
                if flag not in accepted:
                    failures.append(
                        Failure(
                            f"docs/cli.md:{line_no}",
                            f"`hyper {command} --{flag}` is a flag that exists",
                            f"accepted: {', '.join(sorted(accepted)) or '(none)'}",
                        )
                    )
    return failures


# ── 4. Documented defaults and counts are the computed ones ──────────────────

#: Settings tables spell `| `NAME` | type | `default` | description |`.
_SETTING_ROW = re.compile(
    r"^\|\s*`(?:HYPER_|HYPERDJANGO_)?([A-Z][A-Z0-9_]+)`\s*\|"
    r"\s*([\w\[\]| ]*)\s*\|\s*([^|]*?)\s*\|"
)

#: Setting names whose documented "default" is a described behaviour rather
#: than the literal value (an explicit "empty", "auto", "0 = unlimited" form),
#: or a value the deployment supplies. Each is prose about the default, not a
#: transcription of it.
_DEFAULT_PROSE_OK = frozenset(
    {
        "ALLOWED_HOSTS",
        "DATABASE_URL",
        "SECRET_KEY",
        "SESSION_SECRET",
        "STATIC_ROOT",
        "THREAD_POOL_SIZE",
        "POOL_SIZE",
        "POOL_MIN_SIZE",
        "HTTP_MAX_PENDING",
        "HTTP_REACTOR_COUNT",
        "SHARD_COUNT",
        "TRUSTED_PROXIES",
        "TELEMETRY_SINKS",
        "STATICFILES_DIRS",
    }
)


def _documented_default(cell: str) -> object | None:
    """The literal a settings-table default cell shows, or None when it is prose."""
    body = cell.strip()
    if body.startswith("`") and "`" in body[1:]:
        body = body[1 : body.index("`", 1)]
    else:
        return None
    try:
        return ast.literal_eval(body)
    except ValueError, SyntaxError:
        if body in ("true", "True"):
            return True
        if body in ("false", "False"):
            return False
        return None


def check_documented_defaults(docs: DocSet) -> list[Failure]:
    """Every default a settings table states equals the one in DEFAULTS."""
    failures: list[Failure] = []
    for rel, text in docs.texts.items():
        for line_no, line in enumerate(text.splitlines(), start=1):
            match = _SETTING_ROW.match(line)
            if match is None:
                continue
            name = match.group(1)
            if name not in DEFAULTS or name in _DEFAULT_PROSE_OK:
                continue
            shown = _documented_default(match.group(3))
            if shown is None:
                continue
            actual = DEFAULTS[name]
            if isinstance(actual, bool) != isinstance(shown, bool):
                continue
            if shown != actual:
                failures.append(
                    Failure(
                        f"{rel}:{line_no}",
                        f"{name} default is documented correctly",
                        f"doc shows {shown!r}, DEFAULTS has {actual!r}",
                    )
                )
    return failures


@dataclass(frozen=True, slots=True)
class Counts:
    """Every count the documentation asserts, computed from the code."""

    doctor_checks: int
    doctor_categories: int

    @classmethod
    def compute(cls) -> Counts:
        categories = get_all_categories()
        return cls(
            doctor_checks=sum(len(get_checks(c)) for c in categories),
            doctor_categories=len(categories),
        )


def check_documented_counts(docs: DocSet) -> list[Failure]:
    """The counts README and the operator pages print are the computed ones."""
    counts = Counts.compute()
    failures: list[Failure] = []
    readme = docs.texts["README.md"]

    # The doctor's check count is not stated anywhere: it grows with every
    # check a package adds, and a number in prose was stale within a cycle
    # (the README said 64 while the registry held 67, and two tutorials still
    # said 30 across 7). The registry is the one authority; `hyper doctor`
    # prints it. What the prose may name is the categories, and those must be
    # every one the registry holds.
    for path in [REPO_ROOT / "README.md", *DOCS_ROOT.rglob("*.md")]:
        if "internal" in path.parts:
            continue
        rel = str(path.relative_to(REPO_ROOT))
        text = path.read_text(encoding="utf-8")
        for match in _DOCTOR_COUNT.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            failures.append(
                Failure(
                    f"{rel}:{line}",
                    "the doctor check count is not hard-coded",
                    f"{match.group(0)!r} — the registry holds "
                    f"{counts.doctor_checks}; name the categories instead",
                )
            )
        for match in _REGISTRY_COUNT.finditer(text):
            line = text.count("\n", 0, match.start()) + 1
            failures.append(
                Failure(
                    f"{rel}:{line}",
                    "a registry count is not hard-coded",
                    f"{match.group(0)!r} — link the generated table "
                    "(running-services.md, settings.md) instead of a number",
                )
            )
    doctor_line = _DOCTOR_CATEGORIES.search(readme)
    if doctor_line is None:
        failures.append(
            Failure("README.md", "the doctor categories are stated", "phrase not found")
        )
    else:
        listed = doctor_line.group(1)
        missing_here = sorted(
            c for c in get_all_categories() if not re.search(rf"\b{c}\b", listed)
        )
        if missing_here:
            failures.append(
                Failure(
                    "README.md",
                    "every doctor category is named in the diagnostics line",
                    f"missing: {', '.join(missing_here)} "
                    f"(registry has {counts.doctor_categories})",
                )
            )

    every_category = set(get_all_categories())
    guide = docs.texts["docs/deployment-guide.md"]
    missing = sorted(c for c in every_category if f"| {c}" not in guide)
    if missing:
        failures.append(
            Failure(
                "docs/deployment-guide.md",
                "every doctor category is listed",
                f"missing: {', '.join(missing)}",
            )
        )
    return failures


# ── 4b. /metrics is mounted, never routed by hand ───────────────────────────


def _published_pages() -> list[Path]:
    """Every page the site publishes or a reader opens: README, docs/ (not
    internal/), and the service docs the site mirrors."""
    pages = [REPO_ROOT / "README.md"]
    pages.extend(p for p in shipped(DOCS_ROOT, "*.md") if "internal" not in p.parts)
    services = REPO_ROOT / "services"
    pages.extend(
        p
        for p in shipped(services, "*.md")
        if p.name in ("README.md", "OPERATIONS.md") and p.parent.parent == services
    )
    pages.extend(shipped(services / "pyjobby" / "docs", "*.md"))
    return pages


def find_hand_mounted_metrics(text: str) -> list[int]:
    """Line numbers of fenced code in ``text`` that routes ``/metrics`` by hand."""
    lines: list[int] = []
    fenced = False
    for number, line in enumerate(text.splitlines(), start=1):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            continue
        if fenced and _HAND_METRICS_ROUTE.search(line):
            lines.append(number)
    return lines


def check_metrics_are_mounted() -> list[Failure]:
    """No published example serves ``/metrics`` outside ``app.mount_metrics``.

    Nine examples once did (``app.get("/metrics")(handler)``), the metrics
    quick start among them, and every copy of it exposed a deployment's metric
    names and traffic shape to anyone; ``hyper doctor``'s
    ``security/metrics_ungated`` FAILs such a route on a running server, and
    this keeps the docs from teaching it."""
    failures: list[Failure] = []
    for path in _published_pages():
        rel = str(path.relative_to(REPO_ROOT))
        for line in find_hand_mounted_metrics(path.read_text(encoding="utf-8")):
            failures.append(
                Failure(
                    f"{rel}:{line}",
                    "/metrics is served through app.mount_metrics",
                    "a hand-registered /metrics route is ungated",
                )
            )
    return failures


# ── 5. An opt-out states a reason ────────────────────────────────────────────


def check_optouts_state_a_reason(docs: DocSet) -> list[Failure]:
    """`doc-example: illustrative` without a reason is an unexplained hole."""
    return [
        Failure(s.where, "an illustrative opt-out states why", "reason is empty")
        for s in docs.snippets
        if s.illustrative_reason is not None and not s.illustrative_reason
    ]


def _synthetic(body: str) -> DocSet:
    """One snippet, as if a page carried it — for grading the grader."""
    return DocSet(
        snippets=[
            Snippet(
                doc="<fixture>",
                line=1,
                language="python",
                body=body,
                illustrative_reason=None,
                signature_target=None,
            )
        ]
    )


def check_the_gate_sees_a_name_that_does_not_exist() -> None:
    """The gate's own hole, closed and kept closed.

    Calls whose callee did not RESOLVE were skipped: an attribute nobody ever
    wrote, and an import of a name a module does not export, both produced no
    finding at all. Three pages went on documenting `logger.add_stdlib_bridge`
    on that basis, a method that has never existed — and the first line a reader
    copied raised AttributeError while every gate in the tree stayed green.

    Grading it with synthetic snippets keeps the answer about the CHECK rather
    than about today's documentation, which is now correct and would report
    nothing either way.
    """
    absent_method = check_documented_calls(
        _synthetic("from hyperdjango.logging import logger\nlogger.no_such_method()\n")
    )
    check(
        "a call to a method that does not exist is a finding",
        len(absent_method) == 1 and "does not exist" in absent_method[0].detail,
        str(absent_method),
    )

    absent_import = check_documented_calls(
        _synthetic("from hyperdjango.logging import no_such_name\nno_such_name()\n")
    )
    check(
        "an import of a name the module does not export is a finding",
        len(absent_import) == 1 and "ImportError" in absent_import[0].detail,
        str(absent_import),
    )

    real = check_documented_calls(
        _synthetic("from hyperdjango.logging import logger\nlogger.info('x')\n")
    )
    check("a call that works is not a finding", not real, str(real))

    through_property = check_documented_calls(
        _synthetic(
            "from hyperdjango import HyperApp\n"
            'app = HyperApp(title="t")\n'
            'app.db.query_one("SELECT 1")\n'
        )
    )
    check(
        "a call through a property is not judged from the class",
        not through_property,
        str(through_property),
    )


def _report(name: str, failures: list[Failure]) -> None:
    """One line per failure, all of them.

    This used to print the first eight and a count. A documentation gate is read
    by someone about to fix what it found, and eight of nineteen means two more
    runs of a gate that takes a minute — so every line is printed, and the
    runner's transcript keeps them.
    """
    detail = "".join(f"\n      {f.where}: {f.claim} — {f.detail}" for f in failures)
    check(name, not failures, detail)


def main() -> bool:
    docs = collect_snippets()
    check(
        "the covered pages were all read",
        len(docs.texts) == len(COVERED_DOCS),
        f"read {sorted(docs.texts)}",
    )
    check(
        "the pages carry Python examples to check",
        sum(1 for s in docs.snippets if s.language == "python") > 50,
        f"{sum(1 for s in docs.snippets if s.language == 'python')} python blocks",
    )

    _report(
        "every documented call binds against the real signature",
        check_documented_calls(docs),
    )
    _report(
        "every documented signature default is the real default",
        check_signature_defaults(docs),
    )
    _report(
        "every documented hyper command and flag exists",
        check_documented_commands(docs),
    )
    _report(
        "every documented setting default equals DEFAULTS",
        check_documented_defaults(docs),
    )
    _report("every documented count is the computed one", check_documented_counts(docs))
    _report(
        "every illustrative opt-out states a reason", check_optouts_state_a_reason(docs)
    )

    _report(
        "every published /metrics is mounted, not routed", check_metrics_are_mounted()
    )
    check(
        "a hand-routed /metrics in a fenced block is a finding",
        find_hand_mounted_metrics(
            '```python\napp.get("/metrics")(handler)\nrouter.add("GET", "/metrics", h)\n```\n'
        )
        == [2, 3]
        and find_hand_mounted_metrics("```python\napp.mount_metrics(handler)\n```\n")
        == [],
    )

    check_the_gate_sees_a_name_that_does_not_exist()

    surface = read_parser_surface()
    check(
        "the CLI parser surface was read from cli.build_parser()",
        surface.known("migrate") and surface.known("service install"),
        f"{len(surface.flags)} command paths",
    )
    check(
        "migrate does not declare --rollback",
        "rollback" not in surface.flags["migrate"],
        f"migrate flags: {sorted(surface.flags['migrate'])}",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
