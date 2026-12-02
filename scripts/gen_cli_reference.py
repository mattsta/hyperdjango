"""Render ``hyper``'s command reference in docs/cli.md from the live parser.

``hyper`` has two sources of commands: the built-in verbs it parses with
argparse (:func:`hyperdjango.cli.build_parser`) and the ``@command`` registry
(:mod:`hyperdjango.commands`), whose platform groups
(``PLATFORM_COMMAND_GROUPS``: ``jobs``, ``orgs``, ...) are imported for the
listing. A hand-kept table of either drifted -- a verb named that was never
registered, verbs registered that no list named -- so the overview table and
the per-group command lists in docs/cli.md are marked regions rendered from
both here, and ``tests/test_cli_reference_is_generated.py`` fails when the
page and the code disagree.

Usage:
    uv run python scripts/gen_cli_reference.py            # print the regions
    uv run python scripts/gen_cli_reference.py --write    # rewrite the doc
    uv run python scripts/gen_cli_reference.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass

from _generated_block import REPO_ROOT, GeneratedBlock, run_generator

from hyperdjango.cli import build_parser
from hyperdjango.commands import (
    PLATFORM_COMMAND_GROUPS,
    CommandDefinition,
    command_module_failures,
    discover_entry_point_commands,
    list_commands,
)

DOC_PATH = REPO_ROOT / "docs" / "cli.md"
REGENERATE = "uv run python scripts/gen_cli_reference.py --write"


@dataclass(frozen=True, slots=True)
class BuiltinVerb:
    """One leaf of the built-in parser: its words and its help line."""

    path: str
    help: str


def _subparsers(node: argparse.ArgumentParser) -> argparse._SubParsersAction | None:
    """``node``'s subcommand action, if it has one. argparse keeps subcommands
    only on its private action list, so the walk reads that list."""
    for action in node._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return None


def builtin_verbs() -> tuple[BuiltinVerb, ...]:
    """Every leaf command path of the built-in parser, in declaration order,
    with the help its ``add_parser`` gave it."""
    parser, _owned = build_parser()
    verbs: list[BuiltinVerb] = []

    def walk(node: argparse.ArgumentParser, path: str) -> None:
        action = _subparsers(node)
        if action is None:
            return
        helps = {choice.dest: choice.help or "" for choice in action._choices_actions}
        for name, child in action.choices.items():
            child_path = f"{path} {name}".strip()
            if _subparsers(child) is None:
                verbs.append(BuiltinVerb(child_path, helps[name]))
            else:
                walk(child, child_path)

    walk(parser, "")
    return tuple(verbs)


def group_commands() -> dict[str, tuple[CommandDefinition, ...]]:
    """Each platform command group's registered commands, by name."""
    discover_entry_point_commands()
    failed = command_module_failures()
    if failed:
        raise SystemExit(
            "command modules failed to import, so the reference would be incomplete: "
            + "; ".join(f"{f.module}: {f.reason}" for f in failed)
        )
    registered = list_commands()
    return {
        word: tuple(
            sorted(
                (c for c in registered if c.name.split()[0] == word),
                key=lambda c: c.name,
            )
        )
        for word in PLATFORM_COMMAND_GROUPS
    }


def _cell(text: str) -> str:
    return " ".join(text.split()).replace("|", "\\|")


def _summary(cmd: CommandDefinition) -> str:
    """A command's first help paragraph, on one line."""
    paragraph = (cmd.help or "").strip().split("\n\n")[0]
    return _cell(paragraph)


def render_overview() -> str:
    """One row per built-in verb, then one per platform command group."""
    lines = ["| Command | Description |", "| ------- | ----------- |"]
    lines.extend(
        f"| `hyper {verb.path}` | {_cell(verb.help)} |" for verb in builtin_verbs()
    )
    lines.extend(
        f"| `hyper {word}` | {_cell(group.help)} ([its commands](#commands-{word})) |"
        for word, group in PLATFORM_COMMAND_GROUPS.items()
    )
    return "\n".join(lines)


def render_groups() -> str:
    """Each platform command group's commands, with their first help paragraph."""
    lines: list[str] = []
    for word, commands in group_commands().items():
        lines.extend(
            [
                f"### `hyper {word}` {{ #commands-{word} }}",
                "",
                _cell(PLATFORM_COMMAND_GROUPS[word].help) + ".",
                "",
                "| Command | Description |",
                "| ------- | ----------- |",
            ]
        )
        lines.extend(f"| `hyper {c.name}` | {_summary(c)} |" for c in commands)
        lines.append("")
    return "\n".join(lines).rstrip("\n")


BLOCKS: tuple[GeneratedBlock, ...] = (
    GeneratedBlock(
        path=DOC_PATH,
        name="cli commands overview",
        render=render_overview,
        regenerate=REGENERATE,
    ),
    GeneratedBlock(
        path=DOC_PATH,
        name="cli command groups",
        render=render_groups,
        regenerate=REGENERATE,
    ),
)


if __name__ == "__main__":
    raise SystemExit(run_generator(BLOCKS, __doc__ or ""))
