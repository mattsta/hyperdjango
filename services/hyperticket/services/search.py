"""
Search service — tickets and comments, each through its model's ``Meta.search``.

A ticket's search document is its title (weight A) and description, with a
fuzzy part on the title (``SearchSpec(trigram=("title",))``): a misspelt word
still finds the ticket whose title holds the word. A comment's document is its
body. ``hyper setup`` creates each spec's indexes from the same declaration
``QuerySet.search()`` renders its match from, so every search here is served
by an index.
"""

from dataclasses import dataclass

from ..models import Comment, Ticket


@dataclass(frozen=True, slots=True)
class TicketHit:
    """A ticket matching a search: what the results page shows."""

    id: int
    ticket_number: str
    title: str
    snippet: str
    rank: float


@dataclass(frozen=True, slots=True)
class CommentHit:
    """A comment matching a search, with the number of its ticket."""

    id: int
    ticket_id: int
    ticket_number: str
    body_snippet: str
    author_type: str
    created_at: str


async def search_tickets(
    query: str,
    tenant_id: int,
    limit: int = 25,
) -> list[TicketHit]:
    """The tenant's current, live tickets matching ``query``, best first.

    Matches the full-text document or a title word similar to the search
    text; ``rank`` is ``ts_rank`` plus that similarity (see ``SearchSpec``).
    """
    text = query.strip() if query else ""
    if not text:
        return []

    tickets = await (
        Ticket.objects.filter(tenant_id=tenant_id, is_deleted=False, is_current=True)
        .search(text)
        .order_by("-rank", "-id")
        .limit(limit)
        .all()
    )

    results: list[TicketHit] = []
    for t in tickets:
        desc = t.description or ""
        snippet = desc[:200] + "..." if len(desc) > 200 else desc
        results.append(
            TicketHit(
                id=t.id,
                ticket_number=t.ticket_number,
                title=t.title,
                snippet=snippet,
                rank=float(t.rank),
            )
        )
    return results


async def search_comments(
    query: str,
    tenant_id: int,
    limit: int = 10,
) -> list[CommentHit]:
    """The tenant's live comments whose body matches ``query``, newest first,
    each with the number of the ticket it is on."""
    text = query.strip() if query else ""
    if not text:
        return []

    comments = await (
        Comment.objects.filter(tenant_id=tenant_id, is_deleted=False)
        .search(text, rank=None)
        .join_related(ticket="ticket_id")
        .order_by("-created_at", "-id")
        .limit(limit)
        .all()
    )

    return [
        CommentHit(
            id=c.id,
            ticket_id=c.ticket_id,
            ticket_number=c.ticket.ticket_number,
            body_snippet=(c.body or "")[:200],
            author_type=c.author_type.value,
            created_at=str(c.created_at),
        )
        for c in comments
    ]
