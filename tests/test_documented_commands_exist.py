"""Gate: every ``hyper ...`` command the documentation names exists.

What was wrong. Lists of ``hyper`` verbs were kept by hand, and pages named
commands that were never registered: the job engine's command-line module
named a ``metrics`` verb, two migration pages taught ``hyper db drift``, and
the command-group tutorial declared its example group as ``jobs`` -- the job
engine's own group, so none of its commands could run. An operator learns
that only when the command is refused. The command reference in docs/cli.md
is now generated from the parser and the registry
(``scripts/gen_cli_reference.py``); this holds every other page to the same
sources.

What this holds: in every published Markdown page -- docs/ (not the
gitignored docs/internal/), the top-level pages and every page under
services/ -- each ``hyper <words>`` written as code (an inline code span or a
line of a fenced block) names a command ``hyper`` runs:

* a built-in verb of :func:`hyperdjango.cli.build_parser`, and, where that
  verb has subcommands, one of them (``hyper db verify``), word by word;
* or an ``@command`` path of the registry (:func:`resolve_command`) -- the
  platform's groups, and the command modules the bundled services ship
  (``services/<name>/commands.py``, which a deployment names in
  ``COMMANDS``) -- or a group of them (``hyper jobs queues``).

The words are read up to the first that is not a plain lowercase word -- a
flag, a placeholder (``<id>``), a value -- so ``hyper jobs <verb>`` is the
group ``jobs`` and ``hyper jobs jobs why 1234`` the command ``jobs jobs why``.
Flags are graded for docs/cli.md by ``scripts/test_docs_examples_execute.py``.

A page that teaches the reader to write a command of their own names one
that does not exist here. Those are read from the page itself: every command
an ``@command`` in one of its Python blocks declares is taught by that page.
:data:`NAMED_NOT_DECLARED` is the rest, each with why.
"""

import argparse
import ast
import importlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import shipped  # noqa: E402

from hyperdjango.cli import build_parser  # noqa: E402
from hyperdjango.commands import (  # noqa: E402
    command_module_failures,
    discover_entry_point_commands,
    group_help,
    resolve_command,
)

#: (page, first word) a page names as a command it neither runs nor declares
#: -> why that is right.
NAMED_NOT_DECLARED: dict[tuple[str, str], str] = {
    ("docs/commands.md", "mycommand"): (
        "the Django comparison table: `manage.py mycommand` becomes "
        "`hyper mycommand`, a placeholder for the reader's own command"
    ),
}

_FENCE = re.compile(r"^\s*(```|~~~)\s*(\w*)")
_INLINE_CODE = re.compile(r"`([^`\n]+)`")
#: ``hyper`` as a command word: at the start of the code, or after whitespace,
#: a path separator, a shell prompt, an assignment or an opening quote/paren.
_INVOCATION = re.compile(r"(?:^|(?<=[\s/$=(\"']))hyper[ \t]+([^|;&#`)\n]+)")
_WORD = re.compile(r"[a-z][a-z0-9_-]*\Z")


@dataclass(frozen=True, slots=True)
class Mention:
    """One ``hyper <words>`` written as code on a page."""

    page: str
    line: int
    tokens: tuple[str, ...]

    @property
    def where(self) -> str:
        return f"{self.page}:{self.line}"


@dataclass(frozen=True, slots=True)
class Page:
    """A published page: its ``hyper`` mentions and the commands it teaches."""

    rel: str
    mentions: tuple[Mention, ...]
    taught: frozenset[str]


def published_pages() -> list[Path]:
    pages = [
        *(
            p
            for p in shipped(REPO_ROOT / "docs", "*.md")
            if "internal" not in p.relative_to(REPO_ROOT).parts
        ),
        *(p for p in shipped(REPO_ROOT, "*.md") if p.parent == REPO_ROOT),
        *shipped(REPO_ROOT / "services", "*.md"),
    ]
    return sorted(set(pages))


def service_command_modules() -> tuple[str, ...]:
    """The command modules the bundled services ship."""
    services = REPO_ROOT / "services"
    return tuple(
        f"services.{path.parent.name}.commands"
        for path in shipped(services, "commands.py")
        if path.parent.parent == services
    )


def _declared_commands(source: str) -> set[str]:
    """The first word of every command an ``@command`` in ``source`` declares:
    its ``name=`` (or first positional string), else the function's name."""
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return set()
    words: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        for decorator in node.decorator_list:
            if not (
                isinstance(decorator, ast.Call)
                and isinstance(decorator.func, ast.Name)
                and decorator.func.id == "command"
            ):
                continue
            name = node.name
            spelled = [
                kw.value for kw in decorator.keywords if kw.arg == "name"
            ] or decorator.args[:1]
            if spelled and isinstance(spelled[0], ast.Constant):
                name = str(spelled[0].value)
            words.add(name.split()[0])
    return words


def read_page(path: Path) -> Page:
    rel = str(path.relative_to(REPO_ROOT))
    mentions: list[Mention] = []
    taught: set[str] = set()
    fence: list[str] | None = None
    language = ""
    for line_no, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        opened = _FENCE.match(line)
        if opened:
            if fence is None:
                fence, language = [], opened.group(2)
            else:
                if language == "python":
                    taught |= _declared_commands("\n".join(fence))
                fence = None
            continue
        if fence is not None:
            fence.append(line)
            code = [line]
        else:
            code = _INLINE_CODE.findall(line)
        for span in code:
            for match in _INVOCATION.finditer(span):
                tokens = tuple(t.strip("\"'") for t in match.group(1).split())
                if tokens and _WORD.match(tokens[0]):
                    mentions.append(Mention(rel, line_no, tokens))
    return Page(rel, tuple(mentions), frozenset(taught))


def _subparsers(node: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    """``node``'s subcommand action; argparse keeps it only on its private
    action list."""
    for action in node._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def _leading_words(tokens: tuple[str, ...]) -> list[str]:
    words: list[str] = []
    for token in tokens:
        if not _WORD.match(token):
            break
        words.append(token)
    return words


def builtin_problem(parser: argparse.ArgumentParser, words: list[str]) -> str | None:
    """Why ``hyper <words>`` names no built-in command, or None when it does."""
    node = parser
    path: list[str] = []
    for word in words:
        action = _subparsers(node)
        if action is None:
            return None
        if word not in action.choices:
            known = ", ".join(sorted(action.choices))
            return (
                f"`hyper {' '.join([*path, word])}` is not a command "
                f"(`hyper {' '.join(path)}` has: {known})"
            )
        node = action.choices[word]
        path.append(word)
    return None


def registry_problem(tokens: tuple[str, ...]) -> str | None:
    """Why ``hyper <tokens>`` names no registered command or group, or None."""
    if resolve_command(list(tokens)) is not None:
        return None
    words = _leading_words(tokens)
    for size in range(len(words), 0, -1):
        prefix = " ".join(words[:size])
        if group_help(prefix) is not None:
            if size == len(words):
                return None
            return (
                f"`hyper {' '.join(words[: size + 1])}` is not a command "
                f"of `hyper {prefix}`"
            )
    return f"`hyper {words[0]}` is not a command"


def test_every_documented_command_exists() -> None:
    parser, builtins = build_parser()
    discover_entry_point_commands()
    for module in service_command_modules():
        importlib.import_module(module)
    assert not command_module_failures(), command_module_failures()
    problems: list[str] = []
    allowed_seen: set[tuple[str, str]] = set()
    for path in published_pages():
        page = read_page(path)
        for mention in page.mentions:
            first = mention.tokens[0]
            if first in page.taught:
                continue
            if (page.rel, first) in NAMED_NOT_DECLARED:
                allowed_seen.add((page.rel, first))
                continue
            if first in builtins:
                problem = builtin_problem(parser, _leading_words(mention.tokens))
            else:
                problem = registry_problem(mention.tokens)
            if problem is not None:
                problems.append(f"{mention.where}: {problem}")
    assert not problems, "documented commands that do not exist:\n" + "\n".join(
        problems
    )
    stale = sorted(set(NAMED_NOT_DECLARED) - allowed_seen)
    assert not stale, f"NAMED_NOT_DECLARED entries no page names any more: {stale}"


def test_a_page_teaches_the_commands_its_python_declares() -> None:
    declared = _declared_commands(
        '@command(name="reports purge")\ndef a(): ...\n'
        '@command("seed")\nasync def b(): ...\n'
        "@command(help='x')\nasync def import_csv(): ...\n"
    )
    assert declared == {"reports", "seed", "import_csv"}


def test_a_command_that_does_not_exist_is_found() -> None:
    parser, _builtins = build_parser()
    discover_entry_point_commands()
    assert builtin_problem(parser, ["db", "drift"]) is not None
    assert builtin_problem(parser, ["db", "verify"]) is None
    assert registry_problem(("jobs", "metrics")) is not None
    assert registry_problem(("jobs", "queues")) is None
    assert registry_problem(("jobs", "jobs", "why", "1234")) is None
