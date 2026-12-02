"""WebSocket and Room message limits run on the platform's rate limiter.

``WebSocketRateLimiter`` was a second token bucket (a copy of the shard code)
and ``Room`` a third limiter (a per-member timestamp log), both on
``time.time()``, neither capped nor counted. Both are now keys on
``ratelimit.in_process_limiter()`` through ``admit_in_process``. Proven by the
condition:

* a wall-clock step forward does not refill an exhausted connection (the
  limiter reads the monotonic clock);
* connections that were never reset cannot grow the bucket table past
  ``RATELIMIT_MAX_BUCKETS``-style cap the backend was built with;
* every refusal (connection and room) is counted in
  ``hyperdjango_rate_limit_hits_total{backend="memory"}``;
* two limiters, and two rooms with the same id, keep separate counts.
"""

# hyper-test: unit

import asyncio
import time
from unittest.mock import patch

from hyperdjango.channels import InMemoryChannelLayer
from hyperdjango.doctor._scrape import labelled_series_values
from hyperdjango.ratelimit import InMemoryRateLimitBackend, in_process_limiter
from hyperdjango.realtime import (
    Room,
    RoomConfig,
    WebSocketRateLimiter,
    WSRateLimitConfig,
)
from hyperdjango.telemetry import disable, enable
from hyperdjango.telemetry.metrics import collect_prometheus_text
from hyperdjango.testkit import check, finish, run_main

METRIC = "hyperdjango_rate_limit_hits_total"


def _memory_hits() -> float:
    text = collect_prometheus_text().decode("utf-8")
    return labelled_series_values(text, METRIC, "backend").get("memory", 0.0)


def test_wall_clock_step_does_not_refill() -> None:
    limiter = WebSocketRateLimiter(
        WSRateLimitConfig(messages_per_second=2, messages_per_minute=100)
    )
    check("first message admitted", limiter.check("c"))
    check("second message admitted", limiter.check("c"))
    check("third refused", not limiter.check("c"))
    stepped = time.time() + 3600.0
    with patch("time.time", return_value=stepped):
        check(
            "an hour's wall-clock step does not refill the connection",
            not limiter.check("c"),
        )


def test_bucket_table_is_capped() -> None:
    cap = 8
    backend = InMemoryRateLimitBackend(max_buckets=cap, shards=1)
    limiter = WebSocketRateLimiter(WSRateLimitConfig(), limiter=backend)
    for n in range(200):
        limiter.check(f"conn-{n}")  # never reset
    held = sum(len(shard) for shard in backend._shards)
    check("connections never reset stay within the cap", held <= cap, f"held={held}")

    room = Room("capped", InMemoryChannelLayer())
    room._limiter = backend
    for n in range(50):
        room._check_rate_limit(f"user-{n}")
    held = sum(len(shard) for shard in backend._shards)
    check("room members stay within the cap", held <= cap, f"held={held}")


def test_refusals_are_counted() -> None:
    enable()
    try:
        limiter = WebSocketRateLimiter(
            WSRateLimitConfig(messages_per_second=1, messages_per_minute=100)
        )
        limiter.check("counted")
        before = _memory_hits()
        limiter.check("counted")
        limiter.check("counted")
        check(
            "each WebSocket refusal is counted",
            _memory_hits() - before == 2.0,
            f"delta={_memory_hits() - before}",
        )

        room = Room("counted", InMemoryChannelLayer(), RoomConfig(rate_limit=1))
        asyncio.run(room.join("u", "U"))
        asyncio.run(room.send_message("u", "one"))
        before = _memory_hits()
        try:
            asyncio.run(room.send_message("u", "two"))
        except PermissionError:
            refused = True
        else:
            refused = False
        check("the room refuses past its per-minute limit", refused)
        check("the room's refusal is counted", _memory_hits() - before == 1.0)
    finally:
        disable()


def test_keys_are_kept_apart() -> None:
    config = WSRateLimitConfig(messages_per_second=1, messages_per_minute=100)
    first = WebSocketRateLimiter(config)
    second = WebSocketRateLimiter(config)
    check("limiter A admits", first.check("same-id"))
    check("limiter A refuses its second", not first.check("same-id"))
    check("limiter B counts its own connection", second.check("same-id"))
    check("both run on the process limiter", first._limiter is in_process_limiter())

    layer = InMemoryChannelLayer()
    room_a = Room("dup", layer, RoomConfig(rate_limit=1))
    room_b = Room("dup", InMemoryChannelLayer(), RoomConfig(rate_limit=1))
    check("room A admits", room_a._check_rate_limit("u"))
    check("room A refuses", not room_a._check_rate_limit("u"))
    check("a second room with the same id counts apart", room_b._check_rate_limit("u"))

    first.reset("same-id")
    check("reset forgets the connection", first.check("same-id"))


def main() -> bool:
    test_wall_clock_step_does_not_refill()
    test_bucket_table_is_capped()
    test_refusals_are_counted()
    test_keys_are_kept_apart()
    return finish()


if __name__ == "__main__":
    run_main(main)
