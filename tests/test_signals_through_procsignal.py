"""Gate: one module signals processes -- ``hyperdjango/procsignal.py``.

The ownership rule (signal only an unreaped child held as a ``Popen``, or a
recorded process whose identity is re-read immediately before the signal)
lived in ``testkit/procsignal.py`` while shipped code signalled by bare pid:
``jobs/procs.terminate`` ran ``os.killpg(os.getpgid(proc.pid), …)`` with no
``poll()`` proof, including after ``daemon()`` had reaped a child that died at
startup -- a reaped pid reused as another session leader's would have taken
that whole group down. Seven pyjobby test sites, the services runner, the
launcher's pid-file stop, the mesh launcher and the HTTP benchmark fixture did
the same by hand.

The rule now lives in :mod:`hyperdjango.procsignal`, the platform's owner, and
every sender calls it. Refused everywhere else in the repository: a call to
``os.kill`` or ``os.killpg``, and importing either name from ``os``. A child a
caller holds as a ``Popen`` is signalled with ``Popen.send_signal`` (which
sends nothing after a reap); a process signalling itself uses
``procsignal.signal_this_process`` (process-directed; ``signal.raise_signal``
is thread-directed and misses a main thread blocked in a wait).
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services", "scripts", "tests", "benchmarks")
OWNER = "hyperdjango/procsignal.py"
_REFUSED = frozenset({"kill", "killpg"})


def _sites(source: str, filename: str) -> list[int]:
    try:
        tree = ast.parse(source, filename=filename)
    except SyntaxError:
        return []
    found: list[int] = []
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.Attribute)
            and node.attr in _REFUSED
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
        ) or (
            isinstance(node, ast.ImportFrom)
            and node.module == "os"
            and any(alias.name in _REFUSED for alias in node.names)
        ):
            found.append(node.lineno)
    return found


def test_only_procsignal_signals_a_process() -> None:
    offenders: list[str] = []
    for root in _ROOTS:
        for path in shipped(REPO_ROOT / root, "*.py"):
            rel = path.relative_to(REPO_ROOT).as_posix()
            if rel == OWNER:
                continue
            source = read_source(path)
            if source is None:
                continue
            offenders.extend(f"{rel}:{line}" for line in _sites(source, rel))
    assert not offenders, (
        "os.kill / os.killpg outside hyperdjango/procsignal.py -- signal through "
        "its owned-child, recorded-identity and signal_this_process helpers (or "
        "Popen.send_signal):\n  " + "\n  ".join(offenders)
    )


def test_the_owner_is_where_the_signals_are() -> None:
    source = read_source(REPO_ROOT / OWNER)
    assert source is not None
    assert _sites(source, OWNER), "the gate's owner no longer signals: move OWNER"


def test_the_detector_sees_both_spellings() -> None:
    assert _sites("import os\nos.killpg(1, 9)\n", "probe.py") == [2]
    assert _sites("from os import kill\n", "probe.py") == [1]
    assert _sites("proc.send_signal(9)\n", "probe.py") == []
