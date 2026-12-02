"""Gate: a platform command group has one help, and it lists no verbs.

``hyper jobs`` carried two help strings: ``PLATFORM_COMMAND_GROUPS['jobs']``
(what ``hyper --help`` shows without importing the job engine) and the
``command_group('jobs', ...)`` the engine registers (what ``hyper jobs
--help`` shows), each a partial hand list of the group's verbs -- and so did
``orgs``, ``idempotency`` and the dead-letter groups. The registry entry is
now the one help: ``command_group`` takes it for a platform group and refuses
a different one. It says what the group is; ``hyper <group> --help`` lists
the verbs from the registry.

Proven by the condition: after every platform group is imported, each
group's registered help IS its entry's; a second help is refused; and no
entry names more than one of its group's own verbs.
"""

from __future__ import annotations

import re

import pytest

from hyperdjango.commands import (
    PLATFORM_COMMAND_GROUPS,
    command_group,
    discover_entry_point_commands,
    group_help,
    list_commands,
)

_WORD = re.compile(r"[a-z][a-z-]*")


def _verbs(group: str) -> set[str]:
    """The words right under ``group`` in the registered command names."""
    return {
        c.name.split()[1]
        for c in list_commands()
        if c.name.split()[0] == group and len(c.name.split()) > 1
    }


def test_each_platform_group_has_its_entrys_help() -> None:
    discover_entry_point_commands()
    for word, entry in PLATFORM_COMMAND_GROUPS.items():
        shown = group_help(word)
        assert shown is not None, f"`hyper {word}` has no commands"
        assert f"  {entry.help}" in shown.splitlines(), (word, shown[:300])


def test_no_entry_lists_its_verbs() -> None:
    discover_entry_point_commands()
    for word, entry in PLATFORM_COMMAND_GROUPS.items():
        named = set(_WORD.findall(entry.help.lower())) & _verbs(word)
        assert len(named) < 2, (
            f"PLATFORM_COMMAND_GROUPS[{word!r}].help names its verbs "
            f"{sorted(named)}: say what the group is; `hyper {word} --help` "
            "lists them"
        )


def test_a_second_help_is_refused() -> None:
    with pytest.raises(ValueError, match="platform group"):
        command_group("jobs", "a second help, listing workers, queues and jobs")
