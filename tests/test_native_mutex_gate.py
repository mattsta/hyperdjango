"""Validation gate: no native lock is held across Python by a thread a
stop-the-world pause could wait on, in any native source.

On the free-threaded build a stop-the-world pause proceeds only once every
ATTACHED thread reaches a safe point. A thread that holds a native mutex while
it runs Python can stop at one with the mutex held; a second attached thread
blocked on that mutex never reaches one; the pause waits for it forever and
the whole process stops. ``scripts/test_native_mutex_no_python.py`` holds the
scanner and its reasoning; this gate holds every native source to its verdict
so a new site fails CI rather than a production pause.

Fix a finding by shape, not by annotation: resolve at module exec, publish with
a compare-and-swap, decide under the lock and run the Python after it, detach
before a lock held across a blocking wait, or — where the Python belongs under
the lock — take it with ``py.Mutex.lockDetaching`` at every site. The only way
to accept a site is an annotation on the lock line
(``// mutex-thread: native-only <why>`` or ``// python-under-lock: <why>``),
and the number of annotated lines may only shrink.
"""

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import test_native_mutex_no_python as scanner  # noqa: E402
from _treescan import shipped  # noqa: E402


def test_no_native_lock_is_held_across_python():
    """Every lock region in zig/src/**/*.zig is free of calls into Python."""
    found = scanner.scan_sources(scanner.native_sources())
    assert not found, (
        f"{len(found)} call(s) into Python while a native lock is held. "
        "`uv run python scripts/test_native_mutex_no_python.py --report-all` "
        "lists them; the module docstring there names the fix for each shape.\n"
        + scanner.format_findings(found)
    )


def test_accepted_sites_only_shrink():
    """An annotation accepts a site; the count of them may not grow."""
    accepted = scanner.accepted_sites(scanner.native_sources())
    assert len(accepted) <= scanner.ACCEPTED_SITES_MAX, (
        f"{len(accepted)} annotated lock line(s), past the ceiling of "
        f"{scanner.ACCEPTED_SITES_MAX}. Fix the site instead of accepting it.\n"
        + "\n".join(f"{a.path}:{a.line} {a.text}" for a in accepted)
    )


def test_the_scan_reaches_every_native_source():
    """The gate is over every native source, not a chosen few."""
    sources = scanner.native_sources()
    on_disk = sorted(shipped((_ROOT / "zig" / "src"), "*.zig"))
    assert len(sources) == len(on_disk) and len(sources) >= 80, (
        f"scanned {len(sources)} of {len(on_disk)} native sources"
    )
