"""What a platform subsystem holds a job queue as.

The notification email, the change feed, webhooks, outbound calls, messages
and the retention sweep each keep the queue they were installed on
(:class:`hyperdjango.jobs.queue.JobQueue`) and use only this much of it.
Declared here, beside the subsystems rather than in the job engine, so a
module that keeps a queue in a dataclass field does not load the engine (its
worker runtime and its models) when it is imported: a dataclass reads its
fields' annotations as the class is made, and naming the engine's class
there would import it.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping, Sequence
from typing import Protocol

from hyperdjango.database import Database
from hyperdjango.types import JSONValue


class Queue(Protocol):
    """A named job queue on a database (``JobQueue`` is the one there is)."""

    db: Database
    name: str

    async def enqueue(
        self,
        job_class: type,
        *,
        after_commit: bool = True,
        using: Database | None = None,
        **options: JSONValue,
    ) -> int: ...

    async def enqueue_many(
        self,
        job_class: type,
        calls: Sequence[Mapping[str, JSONValue]],
        *,
        after_commit: bool = True,
        using: Database | None = None,
        **options: JSONValue,
    ) -> list[int]: ...

    def schedule(
        self,
        target: type | Callable[..., Awaitable[JSONValue]],
        *,
        cron: str | None = None,
        every_seconds: float | None = None,
        name: str | None = None,
        kwargs: Mapping[str, JSONValue] | None = None,
        description: str | None = None,
    ) -> str: ...

    def on_idle(
        self, name: str, job: Callable[[], Awaitable[None]], *, every_seconds: float
    ) -> None: ...


__all__ = ["Queue"]
