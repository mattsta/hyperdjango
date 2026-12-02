"""
Adapter Registry — global and per-tenant adapter management.

Thread-safe registry for pluggable adapters at every entry point.
Adapters are called in registration order. Errors in one adapter
don't prevent others from running (error isolation).
"""

import threading

from hyperdjango.logging import logger

from ..models import Comment, Ticket
from ..services.search import TicketHit
from .protocols import (
    AdapterContext,
    AdapterFields,
    CommentAdapter,
    SearchAdapter,
    TicketAdapter,
)


class AdapterRegistry:
    """Global registry of adapters. Thread-safe. Supports per-tenant overrides."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        # Global adapters (tenant_id=None) + per-tenant (tenant_id=int)
        self._ticket: dict[int | None, list[TicketAdapter]] = {}
        self._comment: dict[int | None, list[CommentAdapter]] = {}
        self._search: dict[int | None, list[SearchAdapter]] = {}

    def register_ticket_adapter(
        self, adapter: TicketAdapter, tenant_id: int | None = None
    ) -> None:
        with self._lock:
            self._ticket.setdefault(tenant_id, []).append(adapter)

    def register_comment_adapter(
        self, adapter: CommentAdapter, tenant_id: int | None = None
    ) -> None:
        with self._lock:
            self._comment.setdefault(tenant_id, []).append(adapter)

    def register_search_adapter(
        self, adapter: SearchAdapter, tenant_id: int | None = None
    ) -> None:
        with self._lock:
            self._search.setdefault(tenant_id, []).append(adapter)

    def _get_adapters[A](
        self, registry: dict[int | None, list[A]], tenant_id: int
    ) -> list[A]:
        """Get global + tenant-specific adapters in registration order."""
        result = list(registry.get(None, []))
        result.extend(registry.get(tenant_id, []))
        return result

    # ── Ticket hooks ──────────────────────────────────────────
    #
    # Two kinds of hook, two rules. A hook that SHAPES what is written or
    # returned (the pre-hooks, and the search post-hook that shapes the
    # results a caller sees) fails closed: its exception propagates and the
    # operation fails — a moderation or redaction adapter that broke must not
    # let the unshaped text through. A hook that ACTS after the write is done
    # (create/comment post-hooks) is isolated: one adapter's failure is logged
    # with its traceback and the other adapters still run.

    async def run_ticket_create_pre(
        self, ctx: AdapterContext, data: AdapterFields
    ) -> AdapterFields:
        for adapter in self._get_adapters(self._ticket, ctx.tenant_id):
            data = await adapter.on_create_pre(ctx, data)
        return data

    async def run_ticket_create_post(self, ctx: AdapterContext, ticket: Ticket) -> None:
        for adapter in self._get_adapters(self._ticket, ctx.tenant_id):
            try:
                await adapter.on_create_post(ctx, ticket)
            # blind-except: a post-write side effect of one adapter must not fail
            # the committed request or stop the other adapters (logged, traced).
            except Exception:
                logger.exception(
                    "Adapter {a} on_create_post failed", a=type(adapter).__name__
                )

    # ── Comment hooks ─────────────────────────────────────────

    async def run_comment_pre(
        self, ctx: AdapterContext, ticket: Ticket, data: AdapterFields
    ) -> AdapterFields:
        for adapter in self._get_adapters(self._comment, ctx.tenant_id):
            data = await adapter.on_comment_pre(ctx, ticket, data)
        return data

    async def run_comment_post(
        self, ctx: AdapterContext, ticket: Ticket, comment: Comment
    ) -> None:
        for adapter in self._get_adapters(self._comment, ctx.tenant_id):
            try:
                await adapter.on_comment_post(ctx, ticket, comment)
            # blind-except: a post-write side effect of one adapter must not fail
            # the committed request or stop the other adapters (logged, traced).
            except Exception:
                logger.exception(
                    "Adapter {a} on_comment_post failed", a=type(adapter).__name__
                )

    # ── Search hooks ──────────────────────────────────────────

    async def run_search_pre(self, ctx: AdapterContext, query: str) -> str:
        for adapter in self._get_adapters(self._search, ctx.tenant_id):
            query = await adapter.on_search_pre(ctx, query)
        return query

    async def run_search_post(
        self, ctx: AdapterContext, query: str, results: list[TicketHit]
    ) -> list[TicketHit]:
        for adapter in self._get_adapters(self._search, ctx.tenant_id):
            results = await adapter.on_search_post(ctx, query, results)
        return results


# Module-level singleton
adapter_registry = AdapterRegistry()
