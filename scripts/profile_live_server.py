"""Profile a live server under load with Tachyon — the first step of the
profile-driven process (docs/profiling.md).

Boots one service through ``AppRunner`` (drop + seed through ``hyper setup``),
drives one endpoint with wrk, and samples EVERY thread of the server with
CPython 3.15's sampling profiler while the load runs (``hyperdjango.tachyon``).
Writes, under ``logs/profiles/``:

* ``<label>.bin`` — the binary capture (replay it into any format later);
* ``<label>.html`` — the flame graph, or with ``--baseline OTHER`` a
  differential flame graph against ``OTHER.bin`` (what got hotter / cooler);
* ``<label>.pstats`` — the pstats dump (``python -m pstats``).

    uv run python scripts/profile_live_server.py --label books-before
    # ... change something, rebuild ...
    uv run python scripts/profile_live_server.py --label books-after --baseline books-before

Needs a database (``DATABASE_URL``, default ``postgres://localhost/hyperdjango_bench``,
which ``--drop`` re-seeds) and, with DEBUG off, a ``HYPER_SECRET_KEY``. cProfile
instruments one thread from inside it and hides contention between threads;
Tachyon samples all of them from outside, in CPU mode by default.
"""

import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import AppRunner, hyper_setup  # noqa: E402

from hyperdjango import tachyon  # noqa: E402

_LOGS = Path(__file__).resolve().parent.parent / "logs" / "profiles"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--app", default="services.bookstore_api.app:app")
    parser.add_argument("--seed", default="services.bookstore_api.seed:run")
    parser.add_argument("--path", default="/api/v1/books/")
    parser.add_argument("--port", type=int, default=18803)
    parser.add_argument("--seconds", type=float, default=10.0)
    parser.add_argument("--connections", type=int, default=24)
    parser.add_argument("--threads", type=int, default=4)
    parser.add_argument("--mode", default="cpu", choices=sorted(tachyon.MODES))
    parser.add_argument("--native", action="store_true")
    parser.add_argument("--opcodes", action="store_true")
    parser.add_argument("--label", required=True)
    parser.add_argument("--baseline", default="")
    args = parser.parse_args()

    os.environ.setdefault("DATABASE_URL", "postgres://localhost/hyperdjango_bench")
    os.environ.setdefault("HYPER_LOAD_TEST", "1")
    hyper_setup(
        args.app, drop=False, extra_args=["--drop", "--yes", "--seed", args.seed]
    )

    # What production serves: AppRunner's e2e default is DEBUG on, which
    # re-stats every template per render, among other things.
    runner = AppRunner(module_app=args.app, port=args.port, env={"HYPER_DEBUG": "0"})
    runner.start()
    try:
        load = subprocess.Popen(
            [
                "wrk",
                f"-t{args.threads}",
                f"-c{args.connections}",
                f"-d{args.seconds + 3:g}s",
                runner.url(args.path),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        # Let the load reach steady state before sampling.
        time.sleep(1.5)
        binary = _LOGS / f"{args.label}.bin"
        tachyon.sample(
            tachyon.SampleRequest(
                pid=runner.pid,
                seconds=args.seconds,
                output=binary,
                output_format="binary",
                mode=args.mode,
                native=args.native,
                opcodes=args.opcodes,
            )
        )
        wrk_out, _ = load.communicate(timeout=args.seconds + 60)
    finally:
        runner.stop()

    graph = _LOGS / f"{args.label}.html"
    baseline = _LOGS / f"{args.baseline}.bin" if args.baseline else None
    tachyon.replay(binary, graph, "flamegraph", diff_baseline=baseline)
    tachyon.replay(binary, _LOGS / f"{args.label}.pstats", "pstats")
    rps = [line for line in wrk_out.splitlines() if "Requests/sec" in line]
    print(f"wrk {args.path}: {rps[0].strip() if rps else 'no result'}")
    print(f"→ {binary}\n→ {graph}\n→ {_LOGS / (args.label + '.pstats')}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
