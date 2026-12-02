"""Gate: a field or parameter never restates a setting's default the same file reads.

``MailConfig`` carried ``host="localhost"`` and
``default_from="webmaster@localhost"`` beside a ``from_settings`` path reading
``EMAIL_HOST`` and ``DEFAULT_FROM_EMAIL``; ``OrgPolicy.header`` was
``"x-org-id"`` beside ``get_setting("ORG_HEADER")``; the session stores
defaulted ``max_age`` to a day against ``SESSION_COOKIE_AGE_SECONDS``' two
weeks. Right only while the copies agreed, and a class constructed directly
ignored the setting. Each now reads the setting (``None`` = read it, or a
``default_factory`` that does).

Refused in ``hyperdjango/`` (not ``conf.py``, not ``testkit/``): a class field
or a function parameter whose literal default equals the default of a setting
that the SAME file reads with ``get_setting("NAME")``, when the default is
distinctive (a string of six or more characters, or an int of at least 1000
that is not a round power of two or ten). A coincidence the file names on
purpose goes in ``_COINCIDENCES`` with why; a copy another plan row owns goes
in ``_OPEN`` with the row.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

from hyperdjango.conf import SETTING_DEFINITIONS  # noqa: E402

_READ = re.compile(r"""get_setting\(\s*["']([A-Z][A-Z0-9_]*)["']""")
_ROUND = frozenset(
    {1000, 1024, 2048, 4096, 8192, 10000, 16384, 65536, 100000, 1000000, 3600}
)

#: Copies another unification row owns, by ``path:line-independent key``.
_OPEN: dict[str, str] = {}

#: Equal by value, not a copy of the setting, with why.
_COINCIDENCES: dict[str, str] = {}


def _distinctive(value: object) -> bool:
    if isinstance(value, bool):
        return False
    if isinstance(value, str):
        return len(value) >= 6 and not value.startswith("<")
    if isinstance(value, int):
        return value >= 1000 and value not in _ROUND
    return False


def _setting_defaults() -> dict[tuple[type, str | int], list[str]]:
    by_value: dict[tuple[type, str | int], list[str]] = {}
    for name, definition in SETTING_DEFINITIONS.items():
        value = definition.default
        if _distinctive(value) and isinstance(value, (str, int)):
            by_value.setdefault((type(value), value), []).append(name)
    return by_value


def copies_in(
    source: str, label: str, by_value: dict[tuple[type, str | int], list[str]]
) -> list[str]:
    read = set(_READ.findall(source))
    if not read:
        return []
    tree = ast.parse(source, filename=label)
    found: list[str] = []

    def hit(key: str, value: object, lineno: int) -> None:
        if not (_distinctive(value) and isinstance(value, (str, int))):
            return
        names = [n for n in by_value.get((type(value), value), []) if n in read]
        if names and f"{label}:{key}" not in _OPEN | _COINCIDENCES:
            found.append(f"{label}:{lineno}: {key}={value!r} restates {names}")

    for node in ast.walk(tree):
        if isinstance(node, ast.ClassDef):
            for item in node.body:
                if (
                    isinstance(item, ast.AnnAssign)
                    and isinstance(item.target, ast.Name)
                    and isinstance(item.value, ast.Constant)
                ):
                    hit(f"{node.name}.{item.target.id}", item.value.value, item.lineno)
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            args = node.args
            positional = args.posonlyargs + args.args
            pairs = list(
                zip(positional[len(positional) - len(args.defaults) :], args.defaults)
            )
            pairs += [
                (a, d)
                for a, d in zip(args.kwonlyargs, args.kw_defaults)
                if d is not None
            ]
            for arg, default in pairs:
                if isinstance(default, ast.Constant):
                    hit(f"{node.name}({arg.arg})", default.value, default.lineno)
    return found


def _scan() -> list[str]:
    by_value = _setting_defaults()
    out: list[str] = []
    for path in sorted(shipped(REPO_ROOT / "hyperdjango", "*.py")):
        relative = str(path.relative_to(REPO_ROOT))
        if relative == "hyperdjango/conf.py" or "/testkit/" in relative:
            continue
        source = read_source(path)
        if source is None:
            continue
        out += copies_in(source, relative, by_value)
    return out


def test_the_gate_finds_a_restated_default() -> None:
    by_value = {(str, "x-org-id"): ["ORG_HEADER"]}
    planted = (
        "from dataclasses import dataclass\n"
        "@dataclass\n"
        "class P:\n"
        '    header: str = "x-org-id"\n'
        'def build():\n    return get_setting("ORG_HEADER")\n'
    )
    assert copies_in(planted, "a.py", by_value)
    unread = planted.replace('get_setting("ORG_HEADER")', "None")
    assert not copies_in(unread, "b.py", by_value), "a file that never reads it"
    param = 'def f(header="x-org-id"):\n    return get_setting("ORG_HEADER")\n'
    assert copies_in(param, "c.py", by_value)


def test_no_setting_default_is_restated() -> None:
    found = _scan()
    assert not found, (
        f"{len(found)} default(s) restating a setting the same file reads. "
        "Default the field to None (read the setting) or to a "
        "default_factory that reads it:\n" + "\n".join(found)
    )


def test_every_open_entry_still_names_a_copy() -> None:
    by_value = _setting_defaults()
    stale = []
    for key in _OPEN:
        path = key.split(":", 1)[0]
        source = read_source(REPO_ROOT / path) or ""
        saved = dict(_OPEN)
        _OPEN.clear()
        try:
            hits = copies_in(source, path, by_value)
        finally:
            _OPEN.update(saved)
        if not any(key.split(":", 1)[1] in h for h in hits):
            stale.append(key)
    assert not stale, "entries whose copy is gone -- remove them:\n" + "\n".join(stale)
