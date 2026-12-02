"""Gate: a zone NAME becomes a ``ZoneInfo`` only through ``civil.zone_info``.

``civil.zone_info`` resolves a name once per process, pins the zone (every
local reading stores a reference to it, from every thread), and refuses an
unknown name with ``ValueError`` -- including the ``OSError`` a key naming a
tzdata DIRECTORY ("America") raises where the key reaches the filesystem. The
job engine's ``cron.resolve_timezone`` built a fresh, unpinned ``ZoneInfo``
per call and let that ``OSError`` out of a schedule's evaluation, breaking its
own "one exception type" contract; the RFC 9557 suffix parser in
``validation/core/coercion.py`` was a third construction site.

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/``: a call ``ZoneInfo(...)`` / ``zoneinfo.ZoneInfo(...)`` /
``ZoneInfo.no_cache(...)`` anywhere but ``hyperdjango/civil.py``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_zone_names_through_civil"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")
_OWNER = "hyperdjango/civil.py"


def zone_constructions(source: str) -> list[int]:
    """The line of every ``ZoneInfo`` construction in ``source``."""
    found: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Name)
            and func.id == "ZoneInfo"
            or isinstance(func, ast.Attribute)
            and (
                func.attr == "ZoneInfo"
                or (
                    func.attr in ("no_cache", "from_file")
                    and isinstance(func.value, (ast.Name, ast.Attribute))
                    and (
                        func.value.id
                        if isinstance(func.value, ast.Name)
                        else func.value.attr
                    )
                    == "ZoneInfo"
                )
            )
        ):
            found.append(node.lineno)
    return found


def _scanned() -> list[str]:
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in repo_files(REPO_ROOT)
        if path.suffix == ".py"
        and path.relative_to(REPO_ROOT).parts[0] in SCANNED_ROOTS
        and path.relative_to(REPO_ROOT).as_posix() != _OWNER
        and not exempt(path, GATE)
    )


def test_no_zone_is_built_outside_civil():
    offenders: list[str] = []
    for rel in _scanned():
        text = read_source(REPO_ROOT / rel)
        if text is None:
            continue  # a file another test removed mid-scan
        offenders += [f"{rel}:{line}" for line in zone_constructions(text)]
    assert not offenders, (
        "a zone name is resolved by hyperdjango.civil.zone_info (pinned, one "
        "refusal type):\n\n" + "\n".join(offenders)
    )


def test_the_detector_refuses_every_spelling():
    source = (
        '"""ZoneInfo("UTC") in a docstring is prose."""\n'
        "import zoneinfo\n"
        "from zoneinfo import ZoneInfo\n"
        "def a(name):\n"
        "    ZoneInfo(name)\n"
        "    zoneinfo.ZoneInfo(name)\n"
        "    ZoneInfo.no_cache(name)\n"
        "    isinstance(name, ZoneInfo)\n"
    )
    assert zone_constructions(source) == [5, 6, 7]
