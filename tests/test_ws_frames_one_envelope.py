"""Gate: every WebSocket frame goes through the platform's one envelope.

A server frame was spelled three ways: ``{"type": ...}`` (channels, the
service client, hypermanager), ``{"event": ..., "data": ..., "timestamp":
ISO}`` read by ``action`` (the job engine's live feed), and errors as
``{"type": "error", "detail"}``, ``{"type": "error", "message"}``,
``{"event": "error", "data": {"message"}}`` or ``{"error": ...}``, with
timestamps an epoch float, ISO text or ``str(datetime)``. A client keyed on
``type`` never saw a live-feed event; one reading ``detail`` showed nothing
for a guard refusal.

The envelope is ``hyperdjango.channels``': ``ws_frame(kind, **fields)``
(``{"type": kind, ...}``), ``error_frame(detail)`` and ``frame_time(moment)``
(ISO 8601). The gate, over ``hyperdjango/`` and ``services/`` (test trees
aside): no dict literal is handed to a socket sender (``send_json``,
``send_to_client``, ``broadcast_event``) outside ``channels.py``; no
``{"type": "error"}`` literal outside ``channels.py``; no frame dict literal
keyed ``event`` beside ``data`` in a module that sends frames.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

from hyperdjango.channels import error_frame, frame_time, ws_frame
from hyperdjango.clock import utc_now

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

TREES = ("hyperdjango", "services")

#: The envelope's owner, the one module that writes frames as literals.
OWNER = "hyperdjango/channels.py"

#: Calls that put a frame on a socket (or a socket's outbox).
SENDERS: frozenset[str] = frozenset({"send_json", "send_to_client", "broadcast_event"})

#: Trees that are tests, not producers: a test double replays raw frames.
TEST_PARTS: frozenset[str] = frozenset({"pyjobby_tests", "testkit"})


def _producers() -> list[tuple[str, ast.Module]]:
    found: list[tuple[str, ast.Module]] = []
    for tree in TREES:
        for path in shipped(ROOT / tree, "*.py"):
            rel = path.relative_to(ROOT).as_posix()
            if rel == OWNER or TEST_PARTS & set(path.parts):
                continue
            source = read_source(path)
            if source is None:
                continue
            found.append((rel, ast.parse(source, filename=rel)))
    return found


PRODUCERS = _producers()


def _keys(node: ast.Dict) -> set[str]:
    return {
        key.value
        for key in node.keys
        if isinstance(key, ast.Constant) and isinstance(key.value, str)
    }


def _callee(node: ast.Call) -> str:
    func = node.func
    if isinstance(func, ast.Attribute):
        return func.attr
    if isinstance(func, ast.Name):
        return func.id
    return ""


def _sends_frames(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and _callee(node) in SENDERS
        for node in ast.walk(tree)
    )


def test_no_frame_literal_is_handed_to_a_socket() -> None:
    offenders: list[str] = []
    for rel, tree in PRODUCERS:
        for node in ast.walk(tree):
            if not (isinstance(node, ast.Call) and _callee(node) in SENDERS):
                continue
            for arg in node.args:
                if isinstance(arg, (ast.Dict, ast.DictComp)):
                    offenders.append(f"{rel}:{arg.lineno}")
    assert not offenders, (
        "a WebSocket frame built as a dict literal; build it with "
        "hyperdjango.channels.ws_frame()/error_frame(): " + ", ".join(offenders)
    )


def test_no_error_frame_is_written_by_hand() -> None:
    offenders: list[str] = []
    for rel, tree in PRODUCERS:
        for node in ast.walk(tree):
            if not isinstance(node, ast.Dict):
                continue
            for key, value in zip(node.keys, node.values, strict=True):
                if (
                    isinstance(key, ast.Constant)
                    and key.value == "type"
                    and isinstance(value, ast.Constant)
                    and value.value == "error"
                ):
                    offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        '{"type": "error"} written by hand; use hyperdjango.channels.error_frame: '
        + ", ".join(offenders)
    )


def test_no_event_envelope_in_a_frame_sender() -> None:
    offenders: list[str] = []
    for rel, tree in PRODUCERS:
        if not _sends_frames(tree):
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.Dict) and {"event", "data"} <= _keys(node):
                offenders.append(f"{rel}:{node.lineno}")
    assert not offenders, (
        'a {"event", "data"} frame beside a socket sender; frames are '
        '{"type", ...} (hyperdjango.channels.ws_frame): ' + ", ".join(offenders)
    )


def test_the_envelope() -> None:
    assert ws_frame("wake", head=3) == {"type": "wake", "head": 3}
    assert error_frame("no") == {"type": "error", "detail": "no"}
    moment = utc_now()
    assert frame_time(moment) == moment.isoformat()


def test_the_envelope_refuses_what_it_cannot_carry() -> None:
    refused = False
    try:
        ws_frame("x", type="y")
    except TypeError:
        refused = True
    assert refused, "a second type was accepted"
    refused = False
    try:
        frame_time(utc_now().replace(tzinfo=None))
    except ValueError:
        refused = True
    assert refused, "a naive datetime was accepted as an instant"
