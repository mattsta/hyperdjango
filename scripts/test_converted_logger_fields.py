"""The last three stdlib loggers, and the arguments their lines carry.

The platform ships one logger and one convention: brace-style fields formatted
with ``str.format``. Three modules still held a ``logging.getLogger`` and wrote
``%``-style messages — the REST framework, session auth and the query cache.
The stdlib bridge routed them into the same sinks, so nothing was invisible,
which is precisely why they lasted: the only cost was that an author had to know
which convention a file used before adding a line to it, and getting that wrong
is silent. A ``%``-style message emitted through the platform logger prints its
placeholders verbatim and drops every argument.

These three are the modules where that mattered most. The record they emit is
the only account of a permission check that found no owner column, an
application write to a reserved session key, and a cache invalidation that
failed and fell back to dropping everything — and in each case the useful half
is the argument: WHICH field, WHICH key, WHICH table.

This test drives all three paths with a sink attached to the platform logger and
asserts the emitted line contains the argument, not a placeholder. Reverting a
message to ``%``-style leaves ``%s`` in the line and the value nowhere, and the
check for that line fails. ``tests/test_platform_logger_only.py`` is the standing
gate that keeps a new stdlib logger out of the package; this is the outcome
behind it.

Run: uv run hyper-test converted_logger_fields
"""

# hyper-test: unit

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field

from hyperdjango.auth.sessions import _SessionDict
from hyperdjango.database import Database
from hyperdjango.logging import logger
from hyperdjango.query_cache import set_query_cache
from hyperdjango.rest import ObjectPermission
from hyperdjango.signals import post_save
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.tablemeta import ColumnSpec, model_double

_TABLE = "converted_logger_probe"


@dataclass(slots=True)
class Viewer:
    """The caller a permission class reads an id off."""

    id: int = 41


@dataclass(slots=True)
class PermissionRequest:
    """The request shape ``has_object_permission`` touches."""

    user: Viewer = field(default_factory=Viewer)


@dataclass(slots=True)
class OwnerlessRow:
    """A row with no owner column at all, which is what gets reported."""

    title: str = "no owner here"


@dataclass(slots=True)
class RaisingQueryCache:
    """A cache whose targeted invalidation fails, forcing the loud fallback."""

    failure: str = "version store unreachable"
    invalidate_all_calls: int = 0

    async def invalidate_row(
        self, table: str, pk: object, database: Database | None = None
    ) -> None:
        raise RuntimeError(self.failure)

    async def invalidate_table(
        self, table: str, database: Database | None = None
    ) -> None:
        raise RuntimeError(self.failure)

    async def invalidate_all(self) -> None:
        self.invalidate_all_calls += 1


async def check_rest_names_the_missing_owner_field(records: list[str]) -> None:
    """A REST permission check that finds no owner column says which one."""
    records.clear()
    permission = ObjectPermission()
    # dynamic-attr: ObjectPermission reads only request.user and the object's
    # owner column; a real Request and ViewSet would need a live server.
    allowed = await permission.has_object_permission(
        PermissionRequest(),  # type: ignore[arg-type]
        None,  # type: ignore[arg-type]
        OwnerlessRow(),
    )
    logger.complete()
    check("an ownerless row is refused", allowed is False, f"allowed={allowed}")
    line = next((r for r in records if "ObjectPermission" in r), "")
    check(
        "the refusal names the owner column it looked for",
        "'owner_id'" in line,
        f"line={line!r}",
    )
    check(
        "and the type of the object it looked on",
        "OwnerlessRow" in line,
        f"line={line!r}",
    )


def check_session_names_the_reserved_key(records: list[str]) -> None:
    """A refused write to a reserved session key says which key."""
    records.clear()
    session = _SessionDict({"user_id": 7})
    session["is_superuser"] = True
    logger.complete()
    check(
        "the reserved key keeps the value the store loaded",
        "is_superuser" not in session,
        f"session={dict(session)!r}",
    )
    line = next((r for r in records if "reserved auth key" in r), "")
    check(
        "the refusal names the key that was refused",
        "'is_superuser'" in line,
        f"line={line!r}",
    )


async def check_query_cache_names_the_table(records: list[str]) -> None:
    """A failed invalidation says which table is now being dropped wholesale."""
    records.clear()
    cache = RaisingQueryCache()
    # dynamic-attr: the signal receiver calls three invalidation methods on
    # whatever get_query_cache() returns; a real manager needs a backend.
    set_query_cache(cache)  # type: ignore[arg-type]
    row_class = model_double(
        "ProbeRow",
        _TABLE,
        [ColumnSpec("id", int, primary_key=True, auto=True)],
    )
    row = row_class()
    row.pk = 99
    try:
        await post_save.send(sender=row_class, instance=row)
    finally:
        set_query_cache(None)  # type: ignore[arg-type]
    logger.complete()
    check(
        "the failure fell back to dropping the whole cache",
        cache.invalidate_all_calls == 1,
        f"invalidate_all called {cache.invalidate_all_calls} times",
    )
    line = next((r for r in records if "query cache invalidation failed" in r), "")
    check(
        "the fallback names the table whose write it could not invalidate",
        f"'{_TABLE}'" in line,
        f"line={line!r}",
    )
    check(
        "and the row it was asked about",
        "99" in line,
        f"line={line!r}",
    )


async def run_tests() -> None:
    records: list[str] = []
    handler_id = logger.add(
        lambda rec, msg: records.append(str(msg)), level="DEBUG", enqueue=False
    )
    try:
        print("\n── the REST framework ──")
        await check_rest_names_the_missing_owner_field(records)

        print("\n── session auth ──")
        check_session_names_the_reserved_key(records)

        print("\n── the query cache ──")
        await check_query_cache_names_the_table(records)
    finally:
        logger.remove(handler_id)


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
