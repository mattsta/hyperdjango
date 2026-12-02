#!/usr/bin/env python3
"""A TwoTierCache get never puts back into L1 a value a write replaced.

What was wrong: ``TwoTierCache.get`` on an L1 miss reads L2 and then copies
what it read into L1. ``delete`` removed the key from L1 first and L2 second,
and ``set`` wrote L2 then L1, with nothing tying the promotion to either: a
get that read the old value from L2 just before a delete (or an overwrite)
finished its copy after the write's L1 step, so the deleted or replaced value
went back into L1 and this process served it for ``l1_ttl`` after the write
had returned. Separately, ``delete()`` on an async L2 (a ``DatabaseCache``)
called the L2 delete without awaiting it: L1 forgot the key while every other
process kept being served the value from L2.

What the fix is: every write does L2, then bumps a write epoch, then L1; a
get reads the epoch before its L2 read and promotes only if it is unchanged.
``delete()`` on an async L2 refuses, naming ``adelete()``, which awaits it.

This proves, with the get held inside its L2 read while the write runs: after
a delete the key is absent from L1 (the old value is not promoted), after a
set L1 holds the new value, a get with no concurrent write still promotes;
``adelete`` removes the key from an async L2 and from L1, and ``delete`` on an
async L2 refuses instead of dropping the L2 delete.

Measured peak RSS: ~75 MB.

# hyper-test: unit
"""

import asyncio
import threading
from dataclasses import dataclass, field

from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import TwoTierCache
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue

MISS = object()


@dataclass(slots=True)
class HeldL2:
    """A sync L2 whose get can be held after it has read its value."""

    data: dict[str, JSONValue] = field(default_factory=dict)
    hold: threading.Event | None = None
    reading: threading.Event = field(default_factory=threading.Event)
    _is_async: bool = False
    is_process_shared: bool = True

    def get(self, key: str, default: object = None) -> object:
        value = self.data.get(key, default)
        if self.hold is not None:
            self.reading.set()
            self.hold.wait(timeout=30)
        return value

    def set(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        self.data[key] = value

    def delete(self, key: str) -> bool:
        return self.data.pop(key, MISS) is not MISS

    def has(self, key: str) -> bool:
        return key in self.data

    def clear(self) -> None:
        self.data.clear()


@dataclass(slots=True)
class AsyncL2:
    data: dict[str, JSONValue] = field(default_factory=dict)
    _is_async: bool = True
    is_process_shared: bool = True

    async def get(self, key: str, default: object = None) -> object:
        return self.data.get(key, default)

    async def set(self, key: str, value: JSONValue, ttl: int | None = None) -> None:
        self.data[key] = value

    async def delete(self, key: str) -> bool:
        return self.data.pop(key, MISS) is not MISS


def _race(write: str) -> tuple[object, object]:
    """Hold a get inside its L2 read, run ``write``, release; return L1 and the get's answer."""
    l2 = HeldL2(data={"k": "old"})
    cache = TwoTierCache(LocMemCache(), l2, l1_ttl=60)
    l2.hold = threading.Event()
    answer: list[object] = []
    reader = threading.Thread(target=lambda: answer.append(cache.get("k")))
    reader.start()
    l2.reading.wait(timeout=30)
    if write == "delete":
        cache.delete("k")
    else:
        cache.set("k", "new")
    l2.hold.set()
    reader.join(timeout=30)
    return cache.l1.get("k", MISS), answer[0] if answer else MISS


def test_races() -> None:
    print("\n── a get racing a write ──")
    l1, got = _race("delete")
    check("the get answered what it read", got == "old", repr(got))
    check("after a delete, L1 does not hold the deleted value", l1 is MISS, repr(l1))
    l1, _ = _race("set")
    check("after a set, L1 holds the new value", l1 == "new", repr(l1))

    l2 = HeldL2(data={"k": "v"})
    cache = TwoTierCache(LocMemCache(), l2, l1_ttl=60)
    check("an uncontended get answers from L2", cache.get("k") == "v")
    check("and promotes into L1", cache.l1.get("k", MISS) == "v")


def test_async_l2_delete() -> None:
    print("\n── deleting through an async L2 ──")
    l2 = AsyncL2(data={"k": "v"})
    cache = TwoTierCache(LocMemCache(), l2, l1_ttl=60)
    cache.l1.set("k", "v", 60)
    try:
        cache.delete("k")
        check("sync delete on an async L2 refuses", False)
    except RuntimeError as exc:
        check(
            "sync delete on an async L2 refuses, naming adelete", "adelete" in str(exc)
        )
    check("the refused delete left L2 as it was", l2.data.get("k") == "v")
    removed = asyncio.run(cache.adelete("k"))
    check("adelete reports the removal", removed is True)
    check("adelete removed the key from L2", "k" not in l2.data)
    check("adelete removed the key from L1", cache.l1.get("k", MISS) is MISS)


def main() -> bool:
    test_races()
    test_async_l2_delete()
    return finish()


if __name__ == "__main__":
    run_main(main)
