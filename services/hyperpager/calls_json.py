"""An outbound call as the HTTP surfaces answer it — runbook calls, chat
posts, ticket opens (rows C4, C13, C14): one shape, each surface adding its
own fields."""

import base64
from collections.abc import Sequence

from hyperdjango.database import Database
from hyperdjango.outcalls import (
    OutboundCall,
    OutboundCallAttempt,
    attempts_of,
    attempts_of_calls,
)
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core.coercion import format_datetime


def _shape(call: OutboundCall, attempts: list[OutboundCallAttempt]) -> JSONObject:
    return {
        "id": call.id,
        "source_id": call.source_id,
        "url": call.url,
        "state": call.state.value,
        "attempts": [
            {
                "n": a.n,
                "outcome": a.outcome.value,
                "status": a.status,
                "detail": a.detail,
                "duration_ms": a.duration_ms,
            }
            for a in attempts
        ],
        "response_status": call.response_status,
        "response_body_base64": base64.b64encode(call.response_body).decode("ascii"),
        "last_error": call.last_error,
        "settle_error": call.settle_error,
        "placed_at": format_datetime(call.created_at),
        "settled_at": None
        if call.settled_at is None
        else format_datetime(call.settled_at),
    }


async def outcalls_json(calls: Sequence[OutboundCall], db: Database) -> list[JSONValue]:
    """Each call, every attempt, and the answer (its body exactly, base64) —
    the attempts of all of them in one query."""
    attempts = await attempts_of_calls([c.id for c in calls], db=db)
    return [_shape(call, attempts[call.id]) for call in calls]


async def outcall_json(call: OutboundCall, db: Database) -> JSONObject:
    """One call as :func:`outcalls_json` answers it."""
    return _shape(call, await attempts_of(call.id, db=db))


__all__ = ["outcall_json", "outcalls_json"]
