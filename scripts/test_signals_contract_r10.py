"""Signal dispatch contract (task R10).

Verifies the fail-fast / robust split in ``hyperdjango.signals`` and the
data-correctness guarantee of the query-cache invalidation receivers:

  * ``Signal.send`` PROPAGATES the first receiver exception and STOPS
    iterating (a pre-commit / validating receiver can veto the operation).
  * ``Signal.send`` returns ``[(receiver, return_value), ...]`` on success.
  * ``Signal.send_robust`` CATCHES every receiver exception, calls every
    receiver, and NEVER raises — a failing receiver is captured as its
    ``(receiver, exception)`` response.
  * ``log_robust_responses`` surfaces those captured failures LOUDLY at
    error level (with traceback) — never silent.
  * A raising ``post_save`` cache-invalidation receiver is LOGGED (not
    silent) and does NOT leave a definitively-stale positive cache entry:
    it degrades to a global invalidate so reads miss rather than serve stale.

Run:  uv run hyper-test signals_contract_r10
"""

# hyper-test: unit

import asyncio

from hyperdjango.logging import logger as platform_logger
from hyperdjango.query_cache import (
    QueryCacheManager,
    get_query_cache,
    set_query_cache,
)
from hyperdjango.signals import Signal, log_robust_responses, post_save
from hyperdjango.testkit.tablemeta import ColumnSpec, model_double

_PASS = 0
_FAIL = 0


def check(name: str, condition: bool, detail: str = "") -> None:
    global _PASS, _FAIL
    if condition:
        _PASS += 1
        print(f"  PASS  {name}")
    else:
        _FAIL += 1
        print(f"  FAIL  {name}  {detail}")


class _Boom(RuntimeError):
    """Distinctive receiver failure."""


# ── send(): fail-fast propagation ───────────────────────────────────────────


def test_send_propagates_first_exception() -> None:
    sig = Signal(name="t")
    ran_second = {"v": False}

    def bad(sender, **kw):
        raise _Boom("first receiver failed")

    def second(sender, **kw):
        ran_second["v"] = True
        return "ok"

    sig.connect(bad)
    sig.connect(second)

    raised = None
    try:
        asyncio.run(sig.send(sender=None))
    except _Boom as e:
        raised = e

    check("send() propagates the raising receiver", isinstance(raised, _Boom))
    check(
        "send() stops iterating after the failure (fail-fast)",
        ran_second["v"] is False,
        "second receiver ran despite earlier failure",
    )


def test_send_returns_values_on_success() -> None:
    sig = Signal(name="t")

    async def a(sender, **kw):
        return "a-val"

    def b(sender, **kw):
        return "b-val"

    sig.connect(a)
    sig.connect(b)

    responses = asyncio.run(sig.send(sender=None))
    values = [r for _, r in responses]
    check(
        "send() returns (receiver, return_value) for every receiver on success",
        values == ["a-val", "b-val"],
        f"got {values!r}",
    )


# ── send_robust(): collect, never raise ─────────────────────────────────────


def test_send_robust_collects_without_raising() -> None:
    sig = Signal(name="t")
    ran_second = {"v": False}

    def bad(sender, **kw):
        raise _Boom("robust receiver failed")

    def second(sender, **kw):
        ran_second["v"] = True
        return "ok"

    sig.connect(bad)
    sig.connect(second)

    raised = None
    responses = None
    try:
        responses = asyncio.run(sig.send_robust(sender=None))
    except BaseException as e:  # noqa: BLE001 - test asserts it must NOT raise
        raised = e

    check("send_robust() does not raise", raised is None, repr(raised))
    check(
        "send_robust() still calls later receivers after a failure",
        ran_second["v"] is True,
    )
    check(
        "send_robust() captures the exception as the receiver's response",
        responses is not None
        and isinstance(responses[0][1], _Boom)
        and responses[1][1] == "ok",
        f"got {responses!r}",
    )


def test_log_robust_responses_is_loud() -> None:
    """The helper emits on the platform logger; that is where loudness is judged."""
    sig = Signal(name="notify")

    def bad(sender, **kw):
        raise _Boom("captured")

    sig.connect(bad)
    responses = asyncio.run(sig.send_robust(sender=None))

    seen: list[tuple[dict, str]] = []
    handler_id = platform_logger.add(
        lambda rec, msg: seen.append((rec, msg)), level="ERROR", enqueue=False
    )
    try:
        n = log_robust_responses(responses, "notify")
        platform_logger.complete()
    finally:
        platform_logger.remove(handler_id)

    ours = [(rec, msg) for rec, msg in seen if "notify" in msg]
    check("log_robust_responses reports the failure count", n == 1, f"n={n}")
    check(
        "log_robust_responses emits an ERROR record (loud, not silent)",
        len(ours) == 1 and "ERROR" in ours[0][1],
        f"records={[m for _, m in seen]!r}",
    )
    check(
        "logged record carries the traceback",
        bool(ours)
        and (ours[0][0].get("exception") is not None or "Traceback" in ours[0][1]),
    )


# ── post_save cache invalidation: loud + safe on receiver failure ────────────


# A row of a "widgets" table, carrying the real TableMeta rather than a
# hand-written stand-in of it: the receiver reads _meta.table and pk, and a
# double that is a copy of the dataclass drifts from it the day a field is
# added.
Widget = model_double(
    "Widget",
    "widgets",
    [ColumnSpec("id", int, primary_key=True, auto=True)],
)


async def test_post_save_invalidation_loud_and_safe_on_failure() -> None:
    # Fresh manager so we don't disturb the app-wide cache.
    prev = get_query_cache()
    mgr = QueryCacheManager(default_ttl=60)
    set_query_cache(mgr)

    # Seed a positive cache entry for the table (pre-write cached rows).
    key = await mgr.make_key("widgets", "SELECT * FROM widgets WHERE id=$1", (1,))
    await mgr.set(key, [{"id": 1, "name": "stale"}])
    seeded_ok = await mgr.get(key) is not None

    # Force the targeted invalidation path to fail (transient backend error).
    async def _boom_invalidate(table, pk):
        raise _Boom("backend invalidation exploded")

    mgr.invalidate_row = _boom_invalidate  # type: ignore[method-assign]

    # The query cache emits on the platform logger, so loudness is judged with
    # a sink attached to it; a stdlib handler named after the module sees
    # nothing, because the bridge runs the other way.
    seen: list[str] = []
    handler_id = platform_logger.add(
        lambda _rec, msg: seen.append(str(msg)), level="ERROR", enqueue=False
    )

    widget = Widget()
    widget.pk = 1

    raised = None
    try:
        # Real post_save dispatch, robust: receiver failure must be captured,
        # not propagated. This exercises _on_post_save -> _safe_invalidate.
        await post_save.send_robust(sender=Widget, instance=widget)
        platform_logger.complete()
    except BaseException as e:  # noqa: BLE001
        raised = e
    finally:
        platform_logger.remove(handler_id)
        set_query_cache(prev)

    check("seed: positive cache entry was present before the write", seeded_ok)
    check(
        "post_save.send_robust does not propagate the receiver failure",
        raised is None,
        repr(raised),
    )
    reported = [line for line in seen if "query cache invalidation failed" in line]
    check(
        "failed invalidation is LOGGED loudly (not silent)",
        len(reported) == 1,
        f"records={seen!r}",
    )
    check(
        "and the record names the table it could not invalidate",
        bool(reported) and "'widgets'" in reported[0],
        f"record={reported[0] if reported else None!r}",
    )
    # Fail-safe: the fallback invalidate_all cleared the backend AND bumped the
    # generation, so the old positive entry can no longer be served.
    check(
        "stale positive entry is gone after the failed invalidation",
        await mgr.get(key) is None,
    )
    check(
        "generation/version advanced so recomputed key differs (reads miss)",
        await mgr.make_key("widgets", "SELECT * FROM widgets WHERE id=$1", (1,)) != key,
    )


def run() -> bool:
    test_send_propagates_first_exception()
    test_send_returns_values_on_success()
    test_send_robust_collects_without_raising()
    test_log_robust_responses_is_loud()
    asyncio.run(test_post_save_invalidation_loud_and_safe_on_failure())
    print(f"\n{'=' * 60}")
    print(f"Results: {_PASS} passed, {_FAIL} failed")
    print(f"{'=' * 60}")
    return _FAIL == 0


if __name__ == "__main__":
    import sys

    sys.exit(0 if run() else 1)
