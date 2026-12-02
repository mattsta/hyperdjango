#!/usr/bin/env python3
# hyper-test: unit
"""A throttle's class is pinned, and a rate-limit rule's pattern is compiled once.

Run: uv run hyper-test throttle_rules_shape

What was wrong
--------------
Two per-request paths read far below this machine's control on twenty-four
threads.

``check_throttles`` builds one throttle per class in a view's
``throttle_classes`` on every request — it has to, because a throttle carries
the answer to ``get_wait()`` for the refusal it just made. Building
``AnonRateThrottle()`` read two to seventeen per cent of control. Cut into its
pieces (``scripts/bench_throttle_bisect.py``), the constructor's test of the
shared class attribute ``SimpleRateThrottle._backend`` read two per cent on its
own: loading it hands every thread a reference to the one ordinary backend
object they all share, and the interpreter never specialises a class attribute
whose value's type is mutable, so nothing takes that load off the generic
path. The throttle classes themselves were ordinary too — allocating an
instance of an unpinned heap type writes the type's reference count.

``RuleBasedRateLimitMiddleware`` tested each candidate rule's path with
``fnmatch.fnmatch``, which goes through the ``functools.lru_cache`` in front of
``fnmatch``'s pattern compiler — a critical section every call takes — and
read six to sixty-two per cent of control.

What the fix is
---------------
Every throttle class is pinned with its MRO and class-body constants as its
class statement finishes (``BaseThrottle.__init_subclass__``), and the shared
in-memory backend is pinned when it is created. Each distinct rule path
pattern is compiled once, with ``fnmatch.translate``, into a pinned plan that
every index build reuses; exact and trailing-``*`` patterns stay string
operations. Matching is ``fnmatchcase``: case-sensitive on every platform,
identical to ``fnmatch`` wherever ``os.path.normcase`` is the identity
(macOS, Linux).

What this proves
----------------
* SHAPE: every built-in throttle class, its MRO and its ``rate`` string are
  immortal, a subclass is pinned the moment it is defined, and the backend is
  immortal once built; the instance loads on the construct and check path
  specialise. Take out ``__init_subclass__`` or the backend pin: this fails.
* SHAPE: matching a request against a rule index never touches ``fnmatch``'s
  compile cache; the compiled pattern is immortal, and a rebuilt index reuses
  the same compiled object rather than pinning a new one; past the pin limit a
  new pattern is compiled ordinary and still matches. Put ``fnmatch.fnmatch``
  back in ``_path_matches``: this fails.
* PARITY: anonymous, user and scoped throttles admit exactly ``rate`` requests
  and refuse the next with a 429 carrying ``Retry-After``; an anonymous
  throttle skips a signed-in caller.
* PARITY: over paths × patterns (globs, ``?``, ``[...]``, ``[!...]``,
  prefixes, exact, the catch-all, newlines, case), the index answers exactly
  what ``fnmatch.fnmatchcase`` answers, and ``fnmatch.fnmatch`` on this
  platform.
* THREADS: twenty-four threads, each with its own client address, each get
  exactly their own quota admitted; twenty-four threads matching the same
  shared index all get the right rule.

Measured peak RSS: 179 MB (run JSON peak_rss_mb).
"""

import asyncio
import contextlib
import dis
import fnmatch
import os
import threading
from collections.abc import Callable

from hyperdjango import ratelimit
from hyperdjango.auth.user import SessionUser
from hyperdjango.immortal import is_immortal
from hyperdjango.ratelimit import CompiledRuleIndex, match_rule
from hyperdjango.request import CaseInsensitiveDict, Request
from hyperdjango.rest import (
    AnonRateThrottle,
    BaseThrottle,
    DatabaseAnonThrottle,
    DatabaseScopedThrottle,
    DatabaseThrottle,
    DatabaseUserThrottle,
    ScopedRateThrottle,
    SimpleRateThrottle,
    Throttled,
    UserRateThrottle,
    ViewSet,
)
from hyperdjango.testkit import check, finish, run_main

_BUILTIN_THROTTLES: tuple[type[BaseThrottle], ...] = (
    SimpleRateThrottle,
    AnonRateThrottle,
    UserRateThrottle,
    ScopedRateThrottle,
    DatabaseThrottle,
    DatabaseAnonThrottle,
    DatabaseUserThrottle,
    DatabaseScopedThrottle,
)

_THREADS = 24
_QUOTA = 3


# ── fixtures ──────────────────────────────────────────────────────────────────


class _AnonThree(AnonRateThrottle):
    rate = "3/minute"


class _UserThree(UserRateThrottle):
    rate = "3/minute"


class _ScopedThree(ScopedRateThrottle):
    rate = "3/minute"


class _AnonView(ViewSet):
    throttle_classes = (_AnonThree,)


class _UserView(ViewSet):
    throttle_classes = (_UserThree,)


class _ScopedView(ViewSet):
    throttle_classes = (_ScopedThree,)
    throttle_scope = "uploads"


def _request(ip: str, user: SessionUser | None = None) -> Request:
    return Request(
        method="GET",
        path="/books",
        headers=CaseInsensitiveDict._adopt_lowercased({"host": "x.test"}),
        query_string="",
        body=b"",
        path_params={},
        scope={"client": (ip, 0)},
        user=user,
    )


def _signed_in(user_id: int) -> SessionUser:
    return SessionUser({"id": user_id, "username": f"u{user_id}"})


def _outcomes(view: ViewSet, request: Request, count: int) -> list[str]:
    """What ``check_throttles`` answers for ``count`` requests in a row.

    ``"ok"`` for an admitted request, ``"429:<Retry-After>"`` for a refusal.
    """
    out: list[str] = []
    for _ in range(count):
        try:
            asyncio.run(view.check_throttles(request))
            out.append("ok")
        except Throttled as exc:
            retry = exc.headers.get("retry-after", "") if exc.headers else ""
            out.append(f"429:{'set' if retry.isdigit() else 'missing'}")
    return out


# ── throttle shape ────────────────────────────────────────────────────────────


def test_throttle_classes_pinned() -> None:
    print("\n── throttle classes, MROs and rates are immortal ──")
    for cls in _BUILTIN_THROTTLES:
        check(f"{cls.__name__} is immortal", is_immortal(cls))
        check(f"{cls.__name__}.__mro__ is immortal", is_immortal(cls.__mro__))
        check(
            f"{cls.__name__}.rate string is immortal",
            is_immortal(cls.__dict__["rate"]),
        )
    check(
        "BaseThrottle (reached through every MRO) is immortal",
        is_immortal(BaseThrottle),
    )

    class _DefinedHere(SimpleRateThrottle):
        rate = "7/second"

    check("a throttle subclass is pinned when defined", is_immortal(_DefinedHere))
    check(
        "... with its MRO",
        is_immortal(_DefinedHere.__mro__),
    )


def test_backend_pinned() -> None:
    print("\n── the shared in-memory backend is immortal once built ──")
    AnonRateThrottle()
    backend = SimpleRateThrottle._backend
    check("backend exists after the first throttle", backend is not None)
    check("backend is immortal", is_immortal(backend))


def _adaptive_names(fn: Callable[..., object]) -> dict[str, list[str]]:
    names: dict[str, list[str]] = {}
    for ins in dis.get_instructions(fn, adaptive=True):
        if ins.opname.startswith(("LOAD_ATTR", "STORE_ATTR")):
            name = ins.argrepr.split(" ")[0]
            names.setdefault(name, []).append(ins.opname)
    return names


def test_throttle_loads_specialise() -> None:
    print("\n── the construct/check path's instance loads specialise ──")
    view = _AnonView()
    request = _request("10.9.9.9")
    throttle = _AnonThree()
    throttle._max_requests = 1 << 60
    for _ in range(3000):
        _AnonThree()
        coro = throttle.allow_request(request, view)
        with contextlib.suppress(StopIteration):
            coro.send(None)
    init = _adaptive_names(SimpleRateThrottle.__init__)
    check_path = _adaptive_names(SimpleRateThrottle.allow_request)
    for fn_name, names, wanted in (
        ("__init__", init, ("rate", "_max_requests", "_window")),
        (
            "allow_request",
            check_path,
            ("get_cache_key", "check_and_increment", "_max_requests", "_window"),
        ),
    ):
        for name in wanted:
            ops = names.get(name, [])
            check(
                f"{fn_name}: {name} specialised ({ops})",
                bool(ops) and all(op not in ("LOAD_ATTR", "STORE_ATTR") for op in ops),
            )


# ── throttle parity ───────────────────────────────────────────────────────────


def test_throttle_decisions() -> None:
    print("\n── anon / user / scoped: allow to the limit, then 429 + Retry-After ──")
    expected = ["ok"] * _QUOTA + ["429:set", "429:set"]
    check(
        "anon throttle: quota then refusals",
        _outcomes(_AnonView(), _request("10.1.0.1"), _QUOTA + 2) == expected,
    )
    check(
        "anon throttle skips a signed-in caller",
        _outcomes(_AnonView(), _request("10.1.0.2", _signed_in(501)), _QUOTA + 2)
        == ["ok"] * (_QUOTA + 2),
    )
    check(
        "user throttle: quota then refusals, counted per user",
        _outcomes(_UserView(), _request("10.1.0.3", _signed_in(502)), _QUOTA + 2)
        == expected,
    )
    check(
        "user throttle: a second user from the same address has its own quota",
        _outcomes(_UserView(), _request("10.1.0.3", _signed_in(503)), _QUOTA + 1)
        == ["ok"] * _QUOTA + ["429:set"],
    )
    check(
        "user throttle counts an anonymous caller by address",
        _outcomes(_UserView(), _request("10.1.0.4"), _QUOTA + 1)
        == ["ok"] * _QUOTA + ["429:set"],
    )
    check(
        "scoped throttle: quota then refusals",
        _outcomes(_ScopedView(), _request("10.1.0.5"), _QUOTA + 2) == expected,
    )


def test_throttle_threads_independent() -> None:
    print(f"\n── {_THREADS} threads, each its own address: each gets its own quota ──")
    admitted = [0] * _THREADS
    refused = [0] * _THREADS
    barrier = threading.Barrier(_THREADS)

    def worker(index: int) -> None:
        view = _AnonView()
        request = _request(f"10.2.{index}.1")
        barrier.wait()
        for outcome in _outcomes(view, request, _QUOTA + 4):
            if outcome == "ok":
                admitted[index] += 1
            else:
                refused[index] += 1

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("every thread admitted exactly its quota", admitted == [_QUOTA] * _THREADS)
    check("every thread refused the rest", refused == [4] * _THREADS)


# ── rule matching ─────────────────────────────────────────────────────────────

_PATTERNS: tuple[str, ...] = (
    "*",
    "/api/*",
    "/api/reports*",
    "/api/v?/export/*",
    "/api/v[12]/books/*",
    "/api/v[!3]/books/*",
    "/api/*/detail",
    "/exact/path",
    "/exact/path/",
    "/Admin/*",
    "/files/*.csv",
    "/a[b-d]c",
    "/lit[",
    "/weird]path",
    "/back\\slash",
    "?",
    "",
)

_PATHS: tuple[str, ...] = (
    "/",
    "",
    "/api",
    "/api/",
    "/api/books",
    "/api/reports",
    "/api/reports/2026",
    "/api/v1/export/all",
    "/api/v12/export/all",
    "/api/v1/books/9",
    "/api/v3/books/9",
    "/api/v2/books/",
    "/api/x/detail",
    "/api/x/y/detail",
    "/exact/path",
    "/exact/path/",
    "/exact/pathx",
    "/admin/users",
    "/Admin/users",
    "/files/a.csv",
    "/files/a.csv.bak",
    "/abc",
    "/aec",
    "/lit[",
    "/weird]path",
    "/back\\slash",
    "x",
    "/api/v1/export/line\nbreak",
    "/api/reports\n",
)


def _single_rule_index(pattern: str) -> CompiledRuleIndex:
    return CompiledRuleIndex.build(
        [{"method": "GET", "tier": "free", "path_pattern": pattern, "priority": 1}]
    )


def test_rule_match_parity() -> None:
    print("\n── compiled pattern answers exactly what fnmatch answers ──")
    mismatches: list[tuple[str, str]] = []
    linear_mismatches: list[tuple[str, str]] = []
    fnmatch_mismatches: list[tuple[str, str]] = []
    posix = os.path.normcase("/A") == "/A"
    for pattern in _PATTERNS:
        index = _single_rule_index(pattern)
        rules: list[dict[str, int | str | bool]] = [
            {"method": "GET", "tier": "free", "path_pattern": pattern}
        ]
        for path in _PATHS:
            got = index.match(path, "GET", "free") is not None
            want = pattern == "*" or fnmatch.fnmatchcase(path, pattern)
            if got != want:
                mismatches.append((pattern, path))
            if (match_rule(rules, path, "GET", "free") is not None) != want:
                linear_mismatches.append((pattern, path))
            if posix and got != (pattern == "*" or fnmatch.fnmatch(path, pattern)):
                fnmatch_mismatches.append((pattern, path))
    check(
        f"index == fnmatchcase over {len(_PATTERNS)}×{len(_PATHS)} (mismatches {mismatches[:5]})",
        not mismatches,
    )
    check(f"match_rule == fnmatchcase ({linear_mismatches[:5]})", not linear_mismatches)
    check(
        f"index == fnmatch on this platform ({fnmatch_mismatches[:5]})",
        not fnmatch_mismatches,
    )


def test_rule_match_skips_fnmatch_cache() -> None:
    print("\n── matching never reaches fnmatch's compile cache ──")
    index = _single_rule_index("/api/v?/export/*")
    compile_cache = fnmatch._compile_pattern
    before = compile_cache.cache_info()
    hits = 0
    for _ in range(200):
        if index.match("/api/v1/export/all", "GET", "free") is not None:
            hits += 1
        index.match("/api/v1/books", "GET", "free")
    after = compile_cache.cache_info()
    check("the glob rule matched every time", hits == 200)
    check(
        f"fnmatch's compile cache untouched ({before.hits}+{before.misses} → "
        f"{after.hits}+{after.misses})",
        (after.hits, after.misses) == (before.hits, before.misses),
    )


def test_rule_plan_pinned_and_reused() -> None:
    print("\n── a pattern is compiled and pinned once, reused across reloads ──")
    first = _single_rule_index("/reports/*/q?")
    second = _single_rule_index("/reports/*/q?")
    compiled_first = first._index[("GET", "free")][0]
    compiled_second = second._index[("GET", "free")][0]
    check("compiled pattern is immortal", is_immortal(compiled_first.regex))
    check(
        "a rebuilt index reuses the same compiled pattern",
        compiled_first.regex is compiled_second.regex,
    )
    check(
        "pattern string is immortal",
        is_immortal(compiled_first.path_pattern),
    )
    prefix = _single_rule_index("/pfx/*")._index[("GET", "free")][0]
    check(
        "prefix rule keeps a pinned prefix",
        prefix.is_prefix_only and is_immortal(prefix.prefix),
    )

    saved = ratelimit.GLOB_PLAN_PIN_LIMIT
    ratelimit.GLOB_PLAN_PIN_LIMIT = len(ratelimit._GLOB_PLANS)
    try:
        over = _single_rule_index("/past/the/limit/*.x")._index[("GET", "free")][0]
        check(
            "past the limit a new pattern is not added to the pinned table",
            "/past/the/limit/*.x" not in ratelimit._GLOB_PLANS,
        )
        check("... and is not pinned", not is_immortal(over.regex))
        check(
            "... and still matches",
            _single_rule_index("/past/the/limit/*.x").match(
                "/past/the/limit/a.x", "GET", "free"
            )
            is not None,
        )
    finally:
        ratelimit.GLOB_PLAN_PIN_LIMIT = saved
    check(
        f"the pinned table never exceeds its limit ({len(ratelimit._GLOB_PLANS)})",
        len(ratelimit._GLOB_PLANS) <= ratelimit.GLOB_PLAN_PIN_LIMIT,
    )


def test_rule_match_threads() -> None:
    print(f"\n── {_THREADS} threads matching one shared index ──")
    rules: list[dict[str, int | str | bool]] = [
        {
            "method": "GET",
            "tier": "free",
            "path_pattern": "/api/v1/search*",
            "priority": 50,
        },
        {
            "method": "GET",
            "tier": "free",
            "path_pattern": "/api/v?/export/*",
            "priority": 60,
        },
        {"method": "GET", "tier": "*", "path_pattern": "/admin/*", "priority": 70},
        {
            "method": "*",
            "tier": "free",
            "path_pattern": "/uploads/[a-f]*",
            "priority": 80,
        },
        {"method": "*", "tier": "*", "path_pattern": "*", "priority": 99},
    ]
    index = CompiledRuleIndex.build(rules)
    cases: tuple[tuple[str, str, int], ...] = (
        ("/api/v1/search?q=x", "GET", 50),
        ("/api/v2/export/all", "GET", 60),
        ("/admin/users", "GET", 70),
        ("/uploads/abc", "POST", 80),
        ("/uploads/zzz", "POST", 99),
        ("/api/v10/export/all", "GET", 99),
    )
    wrong = [0] * _THREADS
    barrier = threading.Barrier(_THREADS)

    def worker(i: int) -> None:
        barrier.wait()
        for _ in range(500):
            for path, method, priority in cases:
                found = index.match(path, method, "free")
                if found is None or found["priority"] != priority:
                    wrong[i] += 1

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check("every thread matched every case to the right rule", wrong == [0] * _THREADS)


def main() -> int:
    test_throttle_classes_pinned()
    test_backend_pinned()
    test_throttle_loads_specialise()
    test_throttle_decisions()
    test_throttle_threads_independent()
    test_rule_match_parity()
    test_rule_match_skips_fnmatch_cache()
    test_rule_plan_pinned_and_reused()
    test_rule_match_threads()
    return finish()


if __name__ == "__main__":
    run_main(main)
