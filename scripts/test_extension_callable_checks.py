"""An extension point refuses the wrong kind of callable where it is registered.

Every extension point calls its callable in exactly one way: some await it,
some do not. Passing the wrong kind is the easiest mistake to make against
these APIs, and in the direction that matters it is completely silent.

A coroutine function handed to a site that does not await it returns a
coroutine object. That object is truthy, is not None, and is a perfectly good
dictionary key — so it flows onward and gets used as if it were an answer.
A rate limiter keyed on one gives every request its own bucket and stops
limiting, with no error anywhere. A meter attributes usage to a coroutine
object. A telemetry sampler never updates its gauges, and the drain worker's
exception channel reports nothing, because producing a coroutine is not an
error. The only trace is a "never awaited" warning in a stream nobody reads
during an incident.

All of it is decidable when the callable is handed over, which is where these
checks now happen.

Run: uv run hyper-test extension_callable_checks
"""

# hyper-test: unit

from hyperdjango.extensions import require_async_callable, require_sync_callable
from hyperdjango.metering import MeteringMiddleware
from hyperdjango.ratelimit import RateLimitMiddleware, ip_key
from hyperdjango.telemetry.metrics import register_sampler
from hyperdjango.testkit import check, finish, run_main


async def _async_key(request) -> str:
    return "k"


def _sync_key(request) -> str:
    return "k"


class _AsyncCallable:
    """A callable OBJECT whose __call__ is async — the shape a bare
    iscoroutinefunction() check misses."""

    async def __call__(self, request) -> str:
        return "k"


def _refusal(target, **kwargs) -> str:
    """The TypeError message, or "" if the call was accepted."""
    try:
        target(**kwargs)
    except TypeError as exc:
        return str(exc)
    return ""


def test_the_rate_limiter_refuses_an_async_key_function() -> None:
    """The headline: this is what silently stops the limiter limiting."""
    refused = _refusal(RateLimitMiddleware, key_func=_async_key)
    check(
        "an async key_func is refused at construction",
        bool(refused),
        "accepted silently — every request gets its own bucket and the "
        "limiter never limits",
    )
    check(
        "and the message says why a coroutine is not caught later",
        "not None" in refused and "truthy" in refused,
        refused,
    )
    check(
        "a plain key_func is accepted",
        _refusal(RateLimitMiddleware, key_func=_sync_key) == "",
    )
    check(
        "and so is the default",
        _refusal(RateLimitMiddleware) == ""
        and RateLimitMiddleware().key_func is ip_key,
    )


def test_the_metering_middleware_refuses_both_async_resolvers() -> None:
    """Neither is awaited, so either would meter against a coroutine object."""
    check(
        "an async account_resolver is refused",
        bool(_refusal(MeteringMiddleware, engine=None, account_resolver=_async_key)),
    )
    check(
        "an async dimension_extractor is refused",
        bool(_refusal(MeteringMiddleware, engine=None, dimension_extractor=_async_key)),
    )
    check(
        "sync resolvers are accepted",
        _refusal(
            MeteringMiddleware,
            engine=None,
            account_resolver=_sync_key,
            dimension_extractor=lambda req, resp: {"requests": 1},
        )
        == "",
    )


def test_the_sampler_registry_refuses_an_async_sampler() -> None:
    """Its gauges would never update and nothing would report it."""
    check(
        "an async sampler is refused",
        bool(_refusal(register_sampler, fn=_async_key)),
        "it would be called and never awaited, so the gauges stay stale and "
        "the drain worker's error channel stays empty",
    )


def test_the_check_sees_through_callable_objects() -> None:
    """A bare iscoroutinefunction() misses this shape."""
    check(
        "a callable object with an async __call__ is refused",
        bool(
            _refusal(
                require_sync_callable, fn=_AsyncCallable(), owner="probe", param="fn"
            )
        ),
    )


def test_the_opposite_direction_is_checked_too() -> None:
    """A site that awaits must refuse a plain function, for the same reason."""
    refused = _refusal(require_async_callable, fn=_sync_key, owner="probe", param="fn")
    check("a plain function is refused where the caller awaits", bool(refused))
    check(
        "and the message says the failure would otherwise land in a request",
        "inside a request" in refused,
        refused,
    )
    check(
        "a coroutine function is accepted there",
        _refusal(require_async_callable, fn=_async_key, owner="probe", param="fn")
        == "",
    )


def test_an_omitted_optional_callable_is_not_an_error() -> None:
    """None means "not supplied", which is never a mistake."""
    check(
        "None passes both checks",
        _refusal(require_sync_callable, fn=None, owner="probe", param="fn") == ""
        and _refusal(require_async_callable, fn=None, owner="probe", param="fn") == "",
    )


def main() -> bool:
    print("\n── the silent direction ──")
    test_the_rate_limiter_refuses_an_async_key_function()
    test_the_metering_middleware_refuses_both_async_resolvers()
    test_the_sampler_registry_refuses_an_async_sampler()
    print("\n── shapes a naive check misses ──")
    test_the_check_sees_through_callable_objects()
    print("\n── and the loud direction ──")
    test_the_opposite_direction_is_checked_too()
    test_an_omitted_optional_callable_is_not_an_error()
    return finish()


if __name__ == "__main__":
    run_main(main)
