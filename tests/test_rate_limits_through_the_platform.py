"""Gate: an in-process rate limit is a key on the platform's limiter.

The platform's limiter is ``hyperdjango.ratelimit.InMemoryRateLimitBackend``
(the monotonic clock, sharded locks, a bucket cap, refusals counted in
``hyperdjango_rate_limit_hits_total``) reached through ``admit()`` /
``admit_in_process()``. Beside it ``realtime.WebSocketRateLimiter`` kept a
second token bucket (``_TokenBucket``, a copy of the shard code) and
``realtime.Room`` a third limiter (a timestamp log per member), both on
``time.time()`` -- a wall-clock step backwards stalled refill and forwards
refilled the bucket -- with no cap and no metric. Both are now keys on
``ratelimit.in_process_limiter()``, and so is the job dashboard's per-connection
action limit (``LiveFeed.is_rate_limited``, once a deque of action times
pruned from the left, uncapped and unmetered).

Refused in ``hyperdjango/`` and ``services/``:

* a ``time.time()`` call inside a function or class named for rate limiting
  (``rate_limit``, ``ratelimit``, ``limiter``, ``throttle`` in any case): a
  limit measured on the wall clock;
* a ``.popleft()`` call in such a scope outside ``hyperdjango/ratelimit.py``:
  a hand-kept sliding window of action times;
* a class named ``*TokenBucket*`` outside ``hyperdjango/ratelimit.py``: a
  second bucket implementation.

The behaviour (wall-clock step, cap, metric) is proven by
``scripts/test_ws_rate_limit_platform.py``.
"""

from __future__ import annotations

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

_ROOTS = ("hyperdjango", "services")

#: The one module that may define a token bucket.
_OWNER = "hyperdjango/ratelimit.py"

_LIMITER_NAME = re.compile(r"rate_?limit|limiter|throttl", re.IGNORECASE)
_BUCKET_NAME = re.compile(r"token_?bucket", re.IGNORECASE)

_SCOPES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)

#: Limiters found by this gate and not yet converged, each with what it is.
#: The list only shrinks: an entry whose file no longer violates is refused.
_NOT_YET_CONVERGED: dict[str, str] = {}


def _is_test_file(relative: str) -> bool:
    """A test pins the clock it reads (monkeypatching time.time is how a test
    holds a window still); the rule is about the limiters themselves."""
    name = relative.rsplit("/", 1)[-1]
    return name.startswith("test_") or name == "conftest.py"


def _is_wall_clock(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "time"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "time"
    )


def _is_window_pop(node: ast.AST) -> bool:
    """A ``.popleft()`` call: in limiter code, the shape of a hand-kept
    sliding window (a deque of action times pruned from the left)."""
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "popleft"
    )


def violations_in(source: str, label: str) -> list[str]:
    """Every wall-clock read in limiter code and every second token bucket."""
    tree = ast.parse(source, filename=label)
    found: set[str] = set()
    for scope in ast.walk(tree):
        if not isinstance(scope, _SCOPES):
            continue
        if (
            isinstance(scope, ast.ClassDef)
            and label != _OWNER
            and _BUCKET_NAME.search(scope.name)
        ):
            found.add(
                f"{label}:{scope.lineno}: class {scope.name} (a second token bucket)"
            )
        if not _LIMITER_NAME.search(scope.name):
            continue
        for node in ast.walk(scope):
            if _is_wall_clock(node):
                found.add(
                    f"{label}:{node.lineno}: time.time() in {scope.name} (limits run on the monotonic clock)"
                )
            if label != _OWNER and _is_window_pop(node):
                found.add(
                    f"{label}:{node.lineno}: .popleft() in {scope.name} (a hand-kept window of action times)"
                )
    return sorted(found)


def _scan() -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for root in _ROOTS:
        for path in sorted(shipped(REPO_ROOT / root, "*.py")):
            relative = str(path.relative_to(REPO_ROOT))
            if _is_test_file(relative):
                continue
            source = read_source(path)
            if source is None:
                continue
            found = violations_in(source, relative)
            if found:
                out[relative] = found
    return out


def test_the_gate_refuses_a_hand_rolled_limiter() -> None:
    """The detector, on planted source."""
    room = (
        "import time\n"
        "class Room:\n"
        "    def _check_rate_limit(self, user):\n"
        "        now = time.time()\n"
        "        return now\n"
    )
    assert violations_in(room, "a.py"), "a limit on the wall clock"
    bucket = "class _TokenBucket:\n    tokens: float\n"
    assert violations_in(bucket, "b.py"), "a second token bucket"
    assert not violations_in(bucket, _OWNER)
    limiter_class = (
        "import time\n"
        "class WebSocketRateLimiter:\n"
        "    def check(self, cid):\n"
        "        return time.time()\n"
    )
    assert violations_in(limiter_class, "c.py"), "inside a limiter class"
    monotonic = "import time\ndef check_rate_limit():\n    return time.monotonic()\n"
    assert not violations_in(monotonic, "d.py")
    window = (
        "def is_rate_limited(self, client):\n"
        "    while client.times and now - client.times[0] > 1.0:\n"
        "        client.times.popleft()\n"
    )
    assert violations_in(window, "f.py"), "a hand-kept window of action times"
    assert not violations_in(window, _OWNER)
    stamp = "import time\ndef joined():\n    return time.time()\n"
    assert not violations_in(stamp, "e.py"), "a timestamp outside a limiter"


def test_rate_limits_run_on_the_platform() -> None:
    by_file = _scan()
    found = [
        site
        for relative, sites in by_file.items()
        if relative not in _NOT_YET_CONVERGED
        for site in sites
    ]
    assert not found, (
        f"{len(found)} hand-rolled limiter site(s). Count a limit with "
        "hyperdjango.ratelimit.admit() / admit_in_process() on the platform "
        "limiter (in_process_limiter() for per-connection limits):\n" + "\n".join(found)
    )


def test_the_not_yet_converged_list_only_shrinks() -> None:
    stale = sorted(set(_NOT_YET_CONVERGED) - set(_scan()))
    assert not stale, "converged -- drop from _NOT_YET_CONVERGED: " + ", ".join(stale)
