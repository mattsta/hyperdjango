#!/usr/bin/env python3
"""A TwoTierCache over an async L2 never drops the L2 half of clear() or has().

What was wrong: ``TwoTierCache.clear()`` called ``self.l2.clear()`` without
looking at ``l2._is_async``. Over an async L2 (a ``DatabaseCache``) that call
returns a coroutine nobody awaits, so L1 was emptied while L2 — the copy every
other process reads — kept every entry, and the caller was told the cache was
cleared. ``has()`` had the same shape and a worse answer: the coroutine an
async L2 hands back is truthy, so every key missing from L1 read as present.
``get``/``set``/``delete`` already refused an async L2 and named their async
spelling; these two did not.

What the fix is: ``clear()`` and ``has()`` over an async L2 refuse, naming
``aclear()`` and ``ahas()``; ``ahas()`` exists and awaits the L2 answer;
``aclear()`` clears L2 before L1 and counts the operation.

This proves: sync ``clear()`` on an async L2 refuses and leaves both tiers as
they were; ``aclear()`` empties L2 and L1; sync ``has()`` on an async L2
refuses rather than answering True for a missing key; ``ahas()`` answers False
for a key absent from both tiers and True for one only L2 holds.

Measured peak RSS: ~75 MB.

# hyper-test: unit
"""

import asyncio
from dataclasses import dataclass, field

from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import TwoTierCache
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue

MISS = object()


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

    async def has(self, key: str) -> bool:
        return key in self.data

    async def clear(self) -> None:
        self.data.clear()


def main() -> bool:
    l2 = AsyncL2(data={"a": 1, "b": 2})
    cache = TwoTierCache(LocMemCache(), l2, l1_ttl=60)
    cache.l1.set("a", 1, 60)

    print("\n── clear ──")
    try:
        cache.clear()
        check("sync clear on an async L2 refuses", False)
    except RuntimeError as exc:
        check("sync clear on an async L2 refuses, naming aclear", "aclear" in str(exc))
    check("the refused clear left L2 as it was", l2.data == {"a": 1, "b": 2})
    check("…and L1 as it was", cache.l1.get("a", MISS) == 1)
    asyncio.run(cache.aclear())
    check("aclear emptied L2", l2.data == {})
    check("aclear emptied L1", cache.l1.get("a", MISS) is MISS)

    print("\n── has ──")
    l2.data["only-l2"] = 3
    try:
        answer = cache.has("missing")
        check("sync has on an async L2 refuses", False, repr(answer))
    except RuntimeError as exc:
        check("sync has on an async L2 refuses, naming ahas", "ahas" in str(exc))
    check(
        "ahas answers False for a key in neither tier",
        not asyncio.run(cache.ahas("missing")),
    )
    check(
        "ahas answers True for a key only L2 holds", asyncio.run(cache.ahas("only-l2"))
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
