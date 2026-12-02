"""App fixture for the native stream-close test. Not a showcase app.

``GET /tick`` streams a chunk every 20 ms, forever. On its first step the
generator finds the native server's pull that drives it (the one object that
references the generator, found through ``gc.get_referrers``) and parks it in
a reference cycle — a self-referencing list nothing else holds — with the
cyclic collector off in this process. A stream whose close waited for the
pull to be RELEASED would then never close: only the collector could free
the cycle, and it is off. The chunk loop's explicit ``close()`` does not
care who else holds the pull.

``GET /stats`` answers how many streams started, parked their pull, and ran
their ``finally`` (``closed``) — which proves the close reached the
generator, and how long after the client left it took is the caller's poll.
"""

import asyncio
import gc
import threading
import weakref
from collections.abc import AsyncIterator
from dataclasses import dataclass, field

from hyperdjango import HyperApp, Request, Response
from hyperdjango.app import _NativeStreamPull

app = HyperApp(title="stream-close-fixture")

# The collector is off for the whole process: a pull in a cycle stays alive
# unless something other than its release closes its stream.
gc.disable()


@dataclass(slots=True)
class Counts:
    lock: threading.Lock = field(default_factory=threading.Lock)
    started: int = 0
    parked: int = 0
    closed: int = 0


COUNTS = Counts()


@dataclass(slots=True, eq=False)
class Cycle:
    """A pull, held by a node that holds itself — reachable from nothing
    else once the generator drops its local, freed only by the collector."""

    pull: _NativeStreamPull
    me: Cycle | None = None


@dataclass(slots=True)
class Self:
    """The generator's weak reference to itself (set after it is made)."""

    gen: weakref.ref[AsyncIterator[bytes]] | None = None


def _park(me: AsyncIterator[bytes]) -> bool:
    for holder in gc.get_referrers(me):
        if type(holder) is _NativeStreamPull:
            cycle = Cycle(holder)
            cycle.me = cycle
            return True
    return False


async def _ticker(me: Self) -> AsyncIterator[bytes]:
    with COUNTS.lock:
        COUNTS.started += 1
    try:
        gen = None if me.gen is None else me.gen()
        if gen is not None and _park(gen):
            with COUNTS.lock:
                COUNTS.parked += 1
        del gen
        n = 0
        while True:
            yield f"tick {n}\n".encode()
            n += 1
            await asyncio.sleep(0.02)
    finally:
        with COUNTS.lock:
            COUNTS.closed += 1


@app.get("/tick")
async def tick(request: Request) -> Response:
    me = Self()
    gen = _ticker(me)
    me.gen = weakref.ref(gen)
    return Response.stream(gen)


@app.get("/stats")
async def stats(request: Request) -> Response:
    with COUNTS.lock:
        answer = {
            "started": COUNTS.started,
            "parked": COUNTS.parked,
            "closed": COUNTS.closed,
        }
    return Response.json(answer)


app.mount_health()
