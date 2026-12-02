"""Profile the Python half of one native-server request, in process, per call.

On the native server a request is native until the route's wrapper is called
(`HyperApp._wrap_handler_for_zig`'s `wrapper`, with the fixed ten-argument
vector `callPythonHandler` builds) and native again once it returns its tuple.
A sampling profiler attached to the live server rarely lands on that Python —
it runs for microseconds per request between syscalls — so this calls the SAME
wrapper, built the same way `_run_native` builds it, with the same arguments,
in a loop on one thread: per-call wall time, then cProfile's top self-time.

    uv run python scripts/profile_native_dispatch.py --path /plaintext

The application is the HTTP battery's (`benchmarks/http/apps/hyperdjango_app.py`)
unless `--app module:attr` names another. Writes logs/profiles/dispatch-<label>.txt.
"""

import argparse
import asyncio
import cProfile
import importlib
import io
import pstats
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.app import HyperApp  # noqa: E402
from hyperdjango.body import body_parameter  # noqa: E402

_LOGS = Path(__file__).resolve().parent.parent / "logs" / "profiles"

# What curl/wrk send, as the native server hands it over: names lower-cased.
_HEADERS = {"host": "127.0.0.1:18811", "user-agent": "wrk", "accept": "*/*"}


def _load(spec: str) -> HyperApp:
    module_name, attr = spec.split(":", 1)
    module = importlib.import_module(module_name)
    app = vars(module)[attr]
    assert isinstance(app, HyperApp)
    return app


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", default="benchmarks.http.apps.hyperdjango_app:app")
    parser.add_argument("--method", default="GET")
    parser.add_argument("--path", default="/plaintext")
    parser.add_argument("--calls", type=int, default=200_000)
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--label", default="")
    args = parser.parse_args()

    app = _load(args.app)
    # The boot `_run_native` runs before it hands routes over.
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    loop.run_until_complete(app._startup())

    route = next(
        r
        for r in app.router.routes()
        if r.method == args.method and r.pattern == args.path
    )
    wrapper = HyperApp._wrap_handler_for_zig(
        route.handler,
        app._middleware,
        app._resolve_exception,
        app=app,
        converting=route if route.app_converters else None,
        body=body_parameter(route),
    )
    argv = (
        args.method,
        args.path,
        b"",
        "",
        None,
        {},
        None,
        None,
        ("127.0.0.1", 50000),
        True,
    )

    def call_once() -> tuple[int, str, bytes, list[tuple[str, str]]]:
        # A fresh header dict per call, as the native server builds one.
        return wrapper(*argv[:4], dict(_HEADERS), *argv[5:])

    first = call_once()
    for _ in range(2_000):
        call_once()

    start = time.perf_counter_ns()
    for _ in range(args.calls):
        call_once()
    per_call_us = (time.perf_counter_ns() - start) / args.calls / 1000

    profiler = cProfile.Profile()
    profiler.enable()
    for _ in range(args.calls // 4):
        call_once()
    profiler.disable()
    buffer = io.StringIO()
    stats = pstats.Stats(profiler, stream=buffer)
    stats.sort_stats("tottime").print_stats(args.top)

    label = args.label or args.path.strip("/").replace("/", "_") or "root"
    target = _LOGS / f"dispatch-{label}.txt"
    target.parent.mkdir(parents=True, exist_ok=True)
    report = (
        f"{args.method} {args.path}: {per_call_us:.3f} µs/call over {args.calls} calls "
        f"(status {first[0]})\n\n{buffer.getvalue()}"
    )
    target.write_text(report)
    print(report.splitlines()[0])
    print(f"→ {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
