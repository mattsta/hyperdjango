"""Gate: a name ending ``_at`` holds an instant, never a monotonic reading.

``tasks.TaskInfo``/``TaskResult``/``DeadLetter``/``CircuitBreakerState``
carried ``time.monotonic()`` readings in ``enqueued_at``, ``started_at``,
``finished_at``, ``failed_at`` and ``opened_at``, and ``services/task_queue``
served them as such: ``started_at: 81234.56`` beside the service's own
``TaskLog.started_at`` (an ISO instant), which a client renders as
1970-01-01. One shape per clock now, named by its clock:

* ``*_at`` -- an aware ``datetime``, an instant read off ``hyperdjango.clock``
  (or the database's ``now()``);
* ``*_monotonic`` (``*_monotonic_ns``) -- a ``time.monotonic()`` reading kept
  for a duration or a deadline in this process, never on the wire;
* ``*_unix`` -- float seconds since the epoch, where a backend's clock is a
  ``time.time()``-shaped number (a cache entry's expiry, a log file's
  rotation instant).

Refused, by syntax tree, in every Python file shipped under ``hyperdjango/``
and ``services/``: a name or attribute ending ``_at`` that is

* bound to an expression reading ``time.monotonic()`` / ``monotonic_ns()`` /
  ``perf_counter()`` (assignment or keyword argument), or
* annotated ``float`` or ``int`` (a number that is not a datetime).

The exemption list below is empty and stays empty.
"""

from __future__ import annotations

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files  # noqa: E402
from _under_conversion import exempt  # noqa: E402

GATE = "test_instants_named_at"
SCANNED_ROOTS: tuple[str, ...] = ("hyperdjango", "services")

#: ``(module, name)`` -> why that ``*_at`` is a number. Empty: every
#: monotonic deadline is ``*_monotonic``, every epoch-seconds float ``*_unix``,
#: and the presence, connection and token instants are datetimes. It stays
#: empty.
_ALLOWED: dict[tuple[str, str], str] = {}

_MONOTONIC_CALLS = frozenset(
    {"monotonic", "monotonic_ns", "perf_counter", "perf_counter_ns"}
)


@dataclass(frozen=True, slots=True)
class NumberAt:
    """One refused ``*_at``: where, which name, and why."""

    line: int
    name: str
    what: str


def _target_name(node: ast.expr) -> str | None:
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.Attribute):
        return node.attr
    return None


def _reads_monotonic(value: ast.expr) -> bool:
    for node in ast.walk(value):
        if isinstance(node, ast.Call):
            func = node.func
            name = (
                func.attr
                if isinstance(func, ast.Attribute)
                else (func.id if isinstance(func, ast.Name) else "")
            )
            if name in _MONOTONIC_CALLS:
                return True
    return False


def _is_number_annotation(annotation: ast.expr) -> bool:
    names = {n.id for n in ast.walk(annotation) if isinstance(n, ast.Name)}
    return bool(names & {"float", "int"}) and not (names & {"datetime"})


def numbers_named_at(source: str) -> list[NumberAt]:
    found: list[NumberAt] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.AnnAssign):
            name = _target_name(node.target)
            if name is not None and name.endswith("_at"):
                if _is_number_annotation(node.annotation):
                    found.append(NumberAt(node.lineno, name, "annotated as a number"))
                elif node.value is not None and _reads_monotonic(node.value):
                    found.append(NumberAt(node.lineno, name, "a monotonic reading"))
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                name = _target_name(target)
                if (
                    name is not None
                    and name.endswith("_at")
                    and _reads_monotonic(node.value)
                ):
                    found.append(NumberAt(node.lineno, name, "a monotonic reading"))
        elif isinstance(node, ast.keyword):
            if (
                node.arg is not None
                and node.arg.endswith("_at")
                and _reads_monotonic(node.value)
            ):
                found.append(
                    NumberAt(node.value.lineno, node.arg, "a monotonic reading")
                )
    return found


def _scanned() -> list[str]:
    return sorted(
        path.relative_to(REPO_ROOT).as_posix()
        for path in repo_files(REPO_ROOT)
        if path.suffix == ".py"
        and path.relative_to(REPO_ROOT).parts[0] in SCANNED_ROOTS
        and not exempt(path, GATE)
    )


def _module_numbers(rel: str) -> list[NumberAt]:
    text = read_source(REPO_ROOT / rel)
    if text is None:
        return []  # a file another test removed mid-scan
    return numbers_named_at(text)


def test_every_name_ending_at_is_an_instant():
    offenders = [
        f"{rel}:{found.line} {found.name}: {found.what}"
        for rel in _scanned()
        for found in _module_numbers(rel)
        if (rel, found.name) not in _ALLOWED
    ]
    assert not offenders, (
        "a *_at is an instant (an aware datetime off hyperdjango.clock); a "
        "monotonic reading for a duration is *_monotonic:\n\n" + "\n".join(offenders)
    )


def test_the_allowlist_only_shrinks():
    stale = [
        f"{rel} {name}"
        for rel, name in _ALLOWED
        if not any(found.name == name for found in _module_numbers(rel))
    ]
    assert not stale, f"no longer a number -- drop them from _ALLOWED: {stale}"


def test_every_allowlist_entry_carries_a_reason():
    thin = [key for key, why in _ALLOWED.items() if len(why.split()) < 12]
    assert not thin, f"an exemption needs a reason: {thin}"


def test_the_detector_refuses_every_spelling():
    source = (
        "import time\n"
        "from dataclasses import dataclass, field\n"
        "@dataclass\n"
        "class R:\n"
        "    started_at: float | None = None\n"
        "    enqueued_at: float = field(default_factory=time.monotonic)\n"
        "    finished_at: datetime | None = None\n"
        "def f(r):\n"
        "    r.failed_at = time.monotonic() - 1\n"
        "    g(opened_at=time.monotonic())\n"
        "    started_monotonic = time.monotonic()\n"
    )
    assert [(f.line, f.name, f.what) for f in numbers_named_at(source)] == [
        (5, "started_at", "annotated as a number"),
        (6, "enqueued_at", "annotated as a number"),
        (9, "failed_at", "a monotonic reading"),
        (10, "opened_at", "a monotonic reading"),
    ]
