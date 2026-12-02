"""Gate: services deliver channel messages through ``ChannelBridge``, not by hand.

A channel or live-query subscriber callback runs on whichever thread
published, and a WebSocket belongs to one event loop, so every service that
pushed messages to a socket built its own crossing. One did it with a
``queue.Queue`` and ``await asyncio.to_thread(queue.get)``, parking an OS
thread in the default executor for every open socket for its whole life; the
others hand-rolled ``loop.call_soon_threadsafe`` into an ``asyncio.Queue``,
each with its own silent overflow drop and no metric. The platform's
``channels.ChannelBridge`` (with ``ws_pump``) is that crossing, once: bounded,
counted, cooperative, and closed with the socket.

The scan walks every module under ``services/`` and refuses two shapes: a
``call_soon_threadsafe`` call, and ``asyncio.to_thread(<x>.get)`` — a thread
parked on a blocking queue read. There is no allowlist: a WebSocket is
pumped with ``ws_pump``, a Server-Sent Events stream iterates the bridge, a
consumer that replays a snapshot first calls ``resume_after``, a stream of
wake-up hints coalesces with ``Overflow.SUPERSEDE``, a producer thread
with no event loop publishes with ``Channel.publish_from_thread``, and a
single flag-and-wake (a stop asked for from a signal handler) sets the
loop's event with ``threadstart.set_on_loop``.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_SERVICES = REPO_ROOT / "services"


def _is_to_thread_get(node: ast.Call) -> bool:
    func = node.func
    if not (isinstance(func, ast.Attribute) and func.attr == "to_thread"):
        return False
    if not node.args:
        return False
    target = node.args[0]
    return isinstance(target, ast.Attribute) and target.attr == "get"


def _bridge_sites(source: str) -> list[int]:
    """Line numbers of every hand-built thread crossing in ``source``."""
    sites: list[int] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr == "call_soon_threadsafe"
            or _is_to_thread_get(node)
        ):
            sites.append(node.lineno)
    return sites


def _scan() -> dict[str, list[int]]:
    found: dict[str, list[int]] = {}
    for path in sorted(shipped(_SERVICES, "*.py")):
        source = read_source(path)
        if source is None:
            continue
        sites = _bridge_sites(source)
        if sites:
            found[path.relative_to(_SERVICES).as_posix()] = sites
    return found


def test_the_scan_recognises_both_shapes() -> None:
    source = (
        "loop.call_soon_threadsafe(put, msg)\n"
        "msg = await asyncio.to_thread(tq.get)\n"
        "rows = await asyncio.to_thread(load, 3)\n"
    )
    assert _bridge_sites(source) == [1, 2]


def test_no_service_hand_builds_a_channel_bridge() -> None:
    offenders = [
        f"services/{name}:{line}"
        for name, lines in sorted(_scan().items())
        for line in lines
    ]
    assert offenders == [], (
        "deliver channel and live-query messages through "
        "hyperdjango.channels.ChannelBridge (and ws_pump for a WebSocket) "
        "instead of crossing threads by hand:\n" + "\n".join(offenders)
    )
