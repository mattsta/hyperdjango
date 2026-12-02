"""
Adapter protocols — pluggable extension points for every major data flow.

Each protocol's hooks are run by the routes where their event happens —
every hook here has a caller (a hook nothing runs is an extension point that
silently does nothing). Pre hooks can modify input data or enrich the
context; post hooks observe the result and trigger side effects.
"""

from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from hyperdjango import Request
from hyperdjango.types import JSONValue

from ..models import Comment, Ticket
from ..services.search import TicketHit

#: A ticket's or comment's fields as an input carries them (a create body, a
#: change set, an export row, an action's parameters): JSON values by name.
type AdapterFields = dict[str, JSONValue]


@dataclass
class AdapterContext:
    """Passed to every adapter. Mutable — adapters annotate for downstream use."""

    tenant_id: int
    actor_type: str  # "agent", "customer", "system", "api"
    actor_id: int
    request: Request | None = None
    metadata: AdapterFields = field(default_factory=dict)


@runtime_checkable
class TicketAdapter(Protocol):
    """Protocol for ticket adapters: run by both create routes (the agent form
    and the customer portal) — ``on_create_pre`` may rewrite the title and
    description before the ticket is saved, ``on_create_post`` sees it saved."""

    async def on_create_pre(
        self, ctx: AdapterContext, data: AdapterFields
    ) -> AdapterFields: ...
    async def on_create_post(self, ctx: AdapterContext, ticket: Ticket) -> None: ...


@runtime_checkable
class CommentAdapter(Protocol):
    """Protocol for comment lifecycle adapters."""

    async def on_comment_pre(
        self, ctx: AdapterContext, ticket: Ticket, data: AdapterFields
    ) -> AdapterFields: ...
    async def on_comment_post(
        self, ctx: AdapterContext, ticket: Ticket, comment: Comment
    ) -> None: ...


@runtime_checkable
class SearchAdapter(Protocol):
    """Protocol for search enrichment adapters."""

    async def on_search_pre(self, ctx: AdapterContext, query: str) -> str: ...
    async def on_search_post(
        self, ctx: AdapterContext, query: str, results: list[TicketHit]
    ) -> list[TicketHit]: ...
