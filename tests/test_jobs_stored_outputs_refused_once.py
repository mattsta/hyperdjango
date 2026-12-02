"""Gate: every output the job worker stores is refused the one way.

A job's result that cannot be stored as JSON is ``ResultRefused`` and the job
is dead-lettered once (a re-run would produce the same value). A durable
step's output, an event's value and a mailbox message were bound through
``jsonb_param`` directly, whose plain ``ValueError`` inside the task took the
RETRY path: the step's side effects ran again up to ``max_attempts`` times,
each attempt refused the same way. ``dxe.stored_json`` / ``nullable_jsonb``
are now the one binder of a stored output, and raise ``ResultRefused``
naming what was refused.

Refused: a ``jsonb_param(...)`` call in the worker (``jobs/pj.py``); the
binders themselves must raise ``ResultRefused``.
"""

from __future__ import annotations

import ast
from datetime import UTC, datetime
from pathlib import Path

import pytest

from hyperdjango.jobs import dxe
from hyperdjango.jobs.stored_results import ResultRefused

ROOT = Path(__file__).resolve().parent.parent
WORKER = ROOT / "hyperdjango" / "jobs" / "pj.py"


def test_the_worker_binds_stored_outputs_through_dxe() -> None:
    tree = ast.parse(WORKER.read_text(encoding="utf-8"))
    direct = [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "jsonb_param"
    ]
    assert not direct, (
        "the worker stores a value through dxe.stored_json / nullable_jsonb "
        f"(ResultRefused, dead-lettered once), never jsonb_param: lines {direct}"
    )


def test_the_binders_refuse_with_result_refused() -> None:
    instant = datetime(2026, 11, 1, tzinfo=UTC)
    with pytest.raises(ResultRefused, match="step 'when'"):
        dxe.nullable_jsonb(instant, "step 'when''s output")
    with pytest.raises(ResultRefused, match="event 'k'"):
        dxe.stored_json({"at": instant}, "event 'k''s value")
    assert dxe.nullable_jsonb(None) is None
