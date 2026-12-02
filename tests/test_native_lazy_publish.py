"""Validation gate: no native global is published by a plain store, and no flag
is claimed by compare-and-swap with losers that return before the work is done.

A metric registered on first use used to claim a flag by compare-and-swap and
let every losing thread return at once, while the winner was still
registering: a loser read the counter's pointer as null and dropped its count,
and where the pointer was stored and read plainly that was a data race as
well. ``scripts/_lazy_publish_scan.py`` holds the scanner; ``scripts/test_native_metric_first_use.py`` races
every such metric's first use and states the reasoning; this gate holds every
native source to the scanner's verdict so a new site fails CI.

Fix a finding by shape: register at module exec (and mark the function with a
``// module-exec:`` line), run a first-use registration under
``metrics.Once`` and publish its pointers with ``@atomicStore(.release)`` /
read them with ``@atomicLoad(.acquire)``, or publish a value by
compare-and-swap on the pointer itself. The only other acceptance is an entry
in ``SINGLE_THREADED`` naming why no other thread can touch the global at the
time of the store.
"""

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import _lazy_publish_scan as scanner  # noqa: E402
from _treescan import shipped  # noqa: E402


def test_no_native_global_is_published_lazily():
    """Every native source is free of claim-then-return and unproven plain publishes."""
    found = scanner.scan_all()
    assert not found, (
        f"{len(found)} lazily published native global(s). The docstring of "
        "scripts/test_native_metric_first_use.py names the fix for each shape.\n"
        + "\n".join(f"{s.path}:{s.line} [{s.shape}] {s.text}" for s in found)
    )


def test_single_threaded_allowlist_names_real_stores():
    """An allowlist entry that no longer names a plain store is removed, not kept."""
    stale = scanner.allowlisted_sites_exist()
    assert not stale, f"stale SINGLE_THREADED entries: {stale}"


def test_the_scan_reaches_every_native_source():
    """The gate is over every native source, not a chosen few."""
    sources = scanner.native_sources()
    on_disk = sorted(shipped((_ROOT / "zig" / "src"), "*.zig"))
    assert len(sources) == len(on_disk) and len(sources) >= 80, (
        f"scanned {len(sources)} of {len(on_disk)} native sources"
    )
