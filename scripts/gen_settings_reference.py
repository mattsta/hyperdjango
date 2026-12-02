"""Render the complete settings reference in docs/settings.md from the registry.

``hyperdjango.conf.SETTING_DEFINITIONS`` is the one declaration of every
platform setting: its type, default, range, choices, whether ``none`` (no
limit) is a value, and what it means. A hand-maintained copy of those facts
drifted -- a hundred registered settings had no entry, and a retired one was
still documented as required in production -- so the reference is generated,
between HTML comment markers, and ``tests/test_settings_reference_is_generated.py``
fails when the doc and the registry disagree.

Settings are grouped by the ``# ── <Group> ──`` comment that heads their block
in ``hyperdjango/conf.py``; a setting a platform module declares at import with
``register_setting`` is grouped under that module. Within a group the order is
alphabetical.

Usage:
    uv run python scripts/gen_settings_reference.py            # print the reference
    uv run python scripts/gen_settings_reference.py --write    # rewrite the doc
    uv run python scripts/gen_settings_reference.py --check    # exit 1 if stale
"""

from __future__ import annotations

import argparse
import ast
import importlib
import re
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT))

from hyperdjango import conf  # noqa: E402

DOC_PATH = REPO_ROOT / "docs" / "settings.md"
CONF_PATH = REPO_ROOT / "hyperdjango" / "conf.py"
BEGIN = "<!-- BEGIN generated settings reference -->"
END = "<!-- END generated settings reference -->"

#: Platform modules that declare settings at import (``register_setting``),
#: in the order they are imported. A setting one of them adds is grouped under
#: the module's name.
REGISTERING_MODULES: tuple[str, ...] = ("hyperdjango.jws", "hyperdjango.messaging")

_SECTION_RE = re.compile(r"^\s*# ── (?P<name>[^─]+?) ──\s*$")


@dataclass(frozen=True, slots=True)
class Entry:
    """One setting's rendered facts."""

    name: str
    group: str
    type_name: str
    default: str
    allowed: str
    description: str

    def render(self) -> str:
        return (
            f"| `{self.name}` | {self.type_name} | {self.default} | "
            f"{self.allowed} | {self.description} |"
        )


def _conf_groups() -> dict[str, str]:
    """Setting name -> the ``# ── Group ──`` comment heading its block in conf.py."""
    source = CONF_PATH.read_text(encoding="utf-8")
    lines = source.splitlines()
    sections: list[tuple[int, str]] = [
        (number, match.group("name"))
        for number, line in enumerate(lines, start=1)
        if (match := _SECTION_RE.match(line))
    ]
    groups: dict[str, str] = {}
    for node in ast.parse(source).body:
        target = (
            node.target
            if isinstance(node, ast.AnnAssign)
            else node.targets[0]
            if isinstance(node, ast.Assign) and len(node.targets) == 1
            else None
        )
        if not (isinstance(target, ast.Name) and target.id == "SETTING_DEFINITIONS"):
            continue
        assert isinstance(node.value, ast.Dict)
        for key in node.value.keys:
            assert isinstance(key, ast.Constant) and isinstance(key.value, str)
            heading = "Other"
            for number, name in sections:
                if number > key.lineno:
                    break
                heading = name
            groups[key.value] = heading
    return groups


def _all_groups() -> dict[str, str]:
    """Every platform setting -> its group, after the registering modules load."""
    groups = _conf_groups()
    for module in REGISTERING_MODULES:
        before = set(conf.SETTING_DEFINITIONS)
        importlib.import_module(module)
        for name in set(conf.SETTING_DEFINITIONS) - before:
            groups[name] = f"`{module}`"
    # A module imported earlier (by conf's own imports) has already registered:
    # its names are still owed a group.
    for name in conf.SETTING_DEFINITIONS:
        groups.setdefault(name, "Other")
    return groups


def _cell(text: str) -> str:
    """Table-safe text: one line, pipes escaped."""
    return " ".join(text.split()).replace("|", "\\|")


def _literal(value: object) -> str:
    """A default as the reader would write it, in code formatting."""
    if value is None:
        return "`none`"
    if isinstance(value, bool):
        return f"`{value}`"
    if isinstance(value, str):
        if value.startswith("<") and value.endswith(">"):
            # A placeholder such as "<random per session>": prose, not a value.
            return _cell(value.strip("<>"))
        return '`""`' if value == "" else f"`{_cell(value)}`"
    if isinstance(value, (list, tuple, frozenset, set)):
        items = sorted(value) if isinstance(value, (frozenset, set)) else list(value)
        return f"`{_cell(repr(items))}`"
    if isinstance(value, dict):
        return "`{}`" if not value else f"`{_cell(repr(value))}`"
    return f"`{_cell(repr(value))}`"


def _bound(value: int | float) -> str:
    """A range bound as written: an integer whole, a float as Python prints it."""
    return str(value) if isinstance(value, int) else repr(value)


def _allowed(defn: conf.SettingDefinition) -> str:
    parts: list[str] = []
    if defn.choices:
        parts.append(" · ".join(f"`{choice}`" for choice in sorted(defn.choices)))
    if defn.min_value is not None and defn.max_value is not None:
        parts.append(f"{_bound(defn.min_value)} – {_bound(defn.max_value)}")
    elif defn.min_value is not None:
        parts.append(f"≥ {_bound(defn.min_value)}")
    elif defn.max_value is not None:
        parts.append(f"≤ {_bound(defn.max_value)}")
    if (defn.min_value is not None or defn.max_value is not None) and (
        defn.out_of_range == "clamp"
    ):
        parts.append("outside: clamped")
    if defn.nullable:
        parts.append("`none` = no limit")
    if defn.required:
        parts.append("required in production")
    return "; ".join(parts) if parts else "—"


def entries() -> tuple[Entry, ...]:
    groups = _all_groups()
    rendered: list[Entry] = []
    for name, defn in conf.SETTING_DEFINITIONS.items():
        rendered.append(
            Entry(
                name=name,
                group=groups[name],
                type_name=f"`{defn.type.__name__}`",
                default=_literal(defn.default),
                allowed=_allowed(defn),
                description=_cell(defn.description) or "—",
            )
        )
    return tuple(rendered)


def _group_order(all_entries: tuple[Entry, ...]) -> list[str]:
    """Groups in the order conf.py first declares them; module groups last."""
    order: list[str] = []
    for entry in all_entries:
        if entry.group not in order:
            order.append(entry.group)
    return sorted(
        order, key=lambda g: (g.startswith("`") or g == "Other", order.index(g))
    )


def render_reference() -> str:
    all_entries = entries()
    lines = [
        BEGIN,
        "<!-- regenerate: uv run python scripts/gen_settings_reference.py --write -->",
        "",
        "Every platform setting the registry declares, generated from",
        "`hyperdjango.conf.SETTING_DEFINITIONS`. The environment spelling of any",
        "setting is `HYPER_<NAME>`; the Django spelling is `HYPERDJANGO_<NAME>`;",
        "a `.env` file takes the bare `<NAME>`. **Allowed** is the declared range",
        "or choices (a value outside a range is refused and the default applies,",
        "unless the entry says it is clamped); `none` = no limit marks a setting",
        "whose no-limit value is `None` (written `none` in text).",
    ]
    for group in _group_order(all_entries):
        members = sorted(
            (e for e in all_entries if e.group == group), key=lambda e: e.name
        )
        lines.extend(
            [
                "",
                f"### {group}",
                "",
                "| Setting | Type | Default | Allowed | Description |",
                "| ------- | ---- | ------- | ------- | ----------- |",
            ]
        )
        lines.extend(entry.render() for entry in members)
    lines.extend(["", END])
    return "\n".join(lines)


def splice(doc: str, reference: str) -> str:
    """Replace the marked region of ``doc`` with ``reference``."""
    start = doc.find(BEGIN)
    end = doc.find(END)
    if start == -1 or end == -1:
        raise SystemExit(
            f"markers not found in {DOC_PATH} — expected {BEGIN} ... {END}"
        )
    return doc[:start] + reference + doc[end + len(END) :]


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--write", action="store_true", help="rewrite the doc in place")
    parser.add_argument("--check", action="store_true", help="fail if the doc is stale")
    args = parser.parse_args()

    reference = render_reference()
    if not (args.write or args.check):
        print(reference)
        return 0
    doc = DOC_PATH.read_text(encoding="utf-8")
    updated = splice(doc, reference)
    if args.check:
        if updated != doc:
            print(
                f"{DOC_PATH} is out of date with the settings registry — "
                "run: uv run python scripts/gen_settings_reference.py --write",
                file=sys.stderr,
            )
            return 1
        print(f"{DOC_PATH}: settings reference matches the registry")
        return 0
    DOC_PATH.write_text(updated, encoding="utf-8")
    print(f"{DOC_PATH}: settings reference regenerated from the registry")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
