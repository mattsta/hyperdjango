"""A serving process freezes its booted heap out of later collections, once.

The free-threaded collector scans the whole tracked heap on every automatic
collection, stopping every thread; a booted application's heap is mostly
objects that live for the process. ``hyperdjango.gcpolicy.freeze_boot_heap``
(called by the native server and the ASGI lifespan once startup completes)
collects, then ``gc.freeze()``s, so later collections skip them — measured
11.65 ms -> 3.03 ms per full collection with ``services/bookstore_api``
booted. What this proves, by condition:

* garbage the boot left is COLLECTED by the freeze, not frozen forever (a
  cycle unreachable before the call is dead after it);
* the objects alive at the call are frozen (``gc.get_freeze_count()``);
* a second call (an in-process restart) freezes nothing more;
* ``GC_FREEZE_AFTER_BOOT`` off freezes nothing (in a fresh interpreter: a
  freeze is permanent for a process);
* every later collection is observed (the callback is installed once).

# hyper-test: unit
"""

import gc
import json
import os
import subprocess
import sys
import weakref
from pathlib import Path

from hyperdjango.gcpolicy import _on_collection, freeze_boot_heap
from hyperdjango.testkit import check, finish, run_main

_PROBE = Path(__file__).resolve().parent / "_gc_freeze_probe.py"


class _Node:
    """A cyclic container: only the cyclic collector can free one."""

    def __init__(self) -> None:
        self.peer: _Node | None = None


def _boot_garbage() -> weakref.ref[_Node]:
    first, second = _Node(), _Node()
    first.peer, second.peer = second, first
    return weakref.ref(first)


def test_freeze_collects_then_freezes() -> None:
    gc.disable()
    try:
        orphan = _boot_garbage()
        check("the boot's cycle is unreachable but not yet freed", orphan() is not None)
        kept = _Node()
        first = freeze_boot_heap()
    finally:
        gc.enable()
    check("the boot's garbage was collected, not frozen", orphan() is None)
    check(
        "the live heap is frozen",
        not first.disabled and not first.already_frozen and first.frozen_objects > 0,
        first,
    )
    check("an object alive at the call is untouched", kept.peer is None)
    again = freeze_boot_heap()
    check(
        "a second boot in the process freezes nothing more",
        again.already_frozen and again.frozen_objects == first.frozen_objects,
        again,
    )
    check(
        "the collection observer is installed exactly once",
        gc.callbacks.count(_on_collection) == 1,
        gc.callbacks,
    )


def _probe(env_value: str) -> dict[str, int | bool]:
    env = {**os.environ, "HYPER_GC_FREEZE_AFTER_BOOT": env_value}
    done = subprocess.run(
        [sys.executable, str(_PROBE)],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
        env=env,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])


def test_the_setting_turns_it_off() -> None:
    off = _probe("false")
    check(
        "GC_FREEZE_AFTER_BOOT off: nothing frozen",
        off == {"frozen_objects": 0, "already_frozen": False, "disabled": True},
        off,
    )
    on = _probe("true")
    check("on, in a fresh process: the heap is frozen", on["frozen_objects"] > 0, on)


def main() -> bool:
    test_freeze_collects_then_freezes()
    test_the_setting_turns_it_off()
    return finish()


if __name__ == "__main__":
    run_main(main)
