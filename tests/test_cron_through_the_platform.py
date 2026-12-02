"""Gate: a cron expression is evaluated by ``hyperdjango.jobs.cron`` only.

The in-process scheduler (``tasks.TaskScheduler``) translated cron by hand
into the ``scheduler`` library's cyclic/hourly/daily/weekly triggers, beside
the job engine's croniter-based ``jobs/cron.py``: ``30 */2 * * *`` lost its
minute, ``*/7`` drifted across the hour, ``5/10`` lost its offset, and a
monthly expression was refused -- one string, two schedules. ``jobs/cron.py``
is the platform's cron (``next_cron_run``, ``validate_cron``); the scheduler
asks it for every next instant.

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/``:

* importing ``croniter`` anywhere but ``hyperdjango/jobs/cron.py``;
* importing the ``scheduler`` library at all -- its engine is a second timer
  with its own clock, and its weekday value types are
  ``hyperdjango.civil.Weekday`` (``tasks.WeeklyAt``); the dependency is gone;
* a function whose name holds ``cron_to`` or ``parse_cron`` (a hand
  translation or parser of cron fields).
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_cron_through_the_platform"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")
_OWNER = "hyperdjango/jobs/cron.py"
_HAND_CRON = re.compile(r"cron_to|parse_cron")


def violations_in(source: str, label: str) -> list[str]:
    found: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "croniter" and label != _OWNER:
                    found.append(f"{label}:{node.lineno}: import croniter")
                if alias.name == "scheduler" or alias.name.startswith("scheduler."):
                    found.append(f"{label}:{node.lineno}: import {alias.name}")
        elif (
            isinstance(node, ast.ImportFrom)
            and node.module is not None
            and node.level == 0
        ):
            if node.module == "croniter" and label != _OWNER:
                found.append(f"{label}:{node.lineno}: from croniter import ...")
            if node.module == "scheduler" or node.module.startswith("scheduler."):
                found.append(f"{label}:{node.lineno}: from {node.module} import ...")
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if _HAND_CRON.search(node.name):
                found.append(f"{label}:{node.lineno}: def {node.name}")
    return found


def _scan() -> list[str]:
    out: list[str] = []
    for path in sorted(repo_files(REPO_ROOT)):
        rel = path.relative_to(REPO_ROOT).as_posix()
        if (
            path.suffix != ".py"
            or path.relative_to(REPO_ROOT).parts[0] not in SCANNED_ROOTS
            or exempt(path, GATE)
        ):
            continue
        text = read_source(path)
        if text is None:
            continue  # a file another test removed mid-scan
        out += violations_in(text, rel)
    return out


def test_cron_is_evaluated_only_by_the_platform_cron():
    offenders = _scan()
    assert not offenders, (
        "cron is hyperdjango.jobs.cron's (next_cron_run / validate_cron); the "
        "in-process scheduler asks it for every next instant:\n\n"
        + "\n".join(offenders)
    )


def test_the_detector_refuses_every_spelling():
    source = (
        "import croniter\n"
        "from croniter import croniter as c\n"
        "from scheduler import Scheduler\n"
        "import scheduler.threading.scheduler\n"
        "from scheduler.trigger import Monday\n"
        "def _cron_to_timing(expr):\n"
        "    return expr\n"
        "def parse_cron_fields(expr):\n"
        "    return expr\n"
    )
    assert violations_in(source, "hyperdjango/x.py") == [
        "hyperdjango/x.py:1: import croniter",
        "hyperdjango/x.py:2: from croniter import ...",
        "hyperdjango/x.py:3: from scheduler import ...",
        "hyperdjango/x.py:4: import scheduler.threading.scheduler",
        "hyperdjango/x.py:5: from scheduler.trigger import ...",
        "hyperdjango/x.py:6: def _cron_to_timing",
        "hyperdjango/x.py:8: def parse_cron_fields",
    ]
    assert violations_in("from croniter import croniter\n", _OWNER) == []
