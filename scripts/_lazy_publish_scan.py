"""The scan behind the native lazy-publish gate: every native source is read
for a global published by a plain store, or a flag claimed by compare-and-swap
whose losers return before the winner's work is done.

Shared by ``scripts/test_native_metric_first_use.py`` (which races each metric
family's first use and states the reasoning) and the gate
``tests/test_native_lazy_publish.py``. Pure text; it loads no extension.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from _treescan import read_source

ROOT = Path(__file__).resolve().parent.parent

# ── The shape, refused in every native source ───────────────────────────────

# A flag claimed by compare-and-swap (0→1 or false→true) whose losers return
# with nothing done. They go on as if the winner's work were finished, and it
# is not: that is the lost-count shape. A claim whose loser does its own work
# (builds its own value, as the TIMETZ zone table does) is a different shape
# and is not this.
_CLAIM = re.compile(
    r"cmpxchg(?:Strong|Weak)\((?:[^;]*?,)?\s*(?:0|false),\s*(?:1|true),[^;]*?\)\s*!=\s*null\)"
    r"\s*(?:return\s*;|\{\s*return\s*;\s*\})",
    re.DOTALL,
)

# A module-level optional pointer: the only kind of global a first caller can
# find null and publish.
_OPTIONAL_POINTER = re.compile(
    r"^(?:pub )?var (\w+): \?(?:\*|\[\*\])[\w.]+ = null;", re.MULTILINE
)

_FN = re.compile(r"^(?:pub )?(?:inline )?(?:export )?fn ")

# Plain stores to an optional-pointer global that are single-threaded by
# construction, outside the module-exec slot. Each names why no other thread
# can be reading or writing the global at the time of the store. Nothing else
# may join this list without the same kind of proof.
SINGLE_THREADED: dict[tuple[str, str], str] = {
    ("zig/src/server.zig", "py_interp"): (
        "written by server_run, which refuses re-entry by its own compare-and-swap, "
        "before it spawns any worker; spawning a thread orders the store before "
        "everything the worker reads"
    ),
    ("zig/src/test_lock_hold.zig", "held"): (
        "test-only; written and read only by the one thread that holds the lock, "
        "by the contract of _test_lock_hold/_test_lock_release_on"
    ),
    ("zig/src/websocket_server.zig", "test_write_conn"): (
        "test-only; written and read only by the thread driving _test_lock_hold "
        "and its release, one connection at a time"
    ),
}


@dataclass(frozen=True, slots=True)
class Site:
    path: str
    line: int
    shape: str
    text: str


def scan_source(rel: str, text: str) -> list[Site]:
    """Every claim-then-return and every unproven plain publish in one source."""
    found: list[Site] = []
    for m in _CLAIM.finditer(text):
        line_no = text.count("\n", 0, m.start()) + 1
        found.append(
            Site(rel, line_no, "claim-then-return", m.group(0).splitlines()[0].strip())
        )

    names = set(_OPTIONAL_POINTER.findall(text))
    if not names:
        return found
    lines = text.splitlines()
    in_test = False
    fn_start = 0
    for i, line in enumerate(lines):
        if line.startswith('test "'):
            in_test = True
        elif in_test and line.startswith("}"):
            in_test = False
            continue
        if _FN.match(line):
            fn_start = i
        if in_test:
            continue
        m = re.match(r"\s*(\w+) = ", line)
        if m is None or m.group(1) not in names:
            continue
        name = m.group(1)
        if any("// module-exec:" in above for above in lines[fn_start:i]):
            continue
        if (rel, name) in SINGLE_THREADED:
            continue
        found.append(Site(rel, i + 1, "plain-publish", line.strip()))
    return found


def native_sources() -> list[Path]:
    return sorted((ROOT / "zig" / "src").rglob("*.zig"))


def scan_all() -> list[Site]:
    found: list[Site] = []
    for path in native_sources():
        text = read_source(path)
        if text is None:
            continue
        found.extend(scan_source(str(path.relative_to(ROOT)), text))
    return found


def allowlisted_sites_exist() -> list[str]:
    """Allowlist entries that name a global no longer stored plainly (stale)."""
    stale: list[str] = []
    for rel, name in SINGLE_THREADED:
        text = read_source(ROOT / rel) or ""
        if not re.search(rf"^\s*{name} = ", text, re.MULTILINE):
            stale.append(f"{rel}: {name}")
    return stale
