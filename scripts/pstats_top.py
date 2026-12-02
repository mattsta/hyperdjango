"""The top functions of a .pstats profile, by cumulative and by own time.

Tachyon replays (``tachyon.replay(..., "pstats")``) and cProfile runs both
write .pstats files; this prints what a reader asks first — where the time
went under each function (cumulative) and in it (own) — optionally only for
functions whose file path contains ``--only``.

    uv run python scripts/pstats_top.py logs/profiles/o3-hn-cold.cold.pstats
    uv run python scripts/pstats_top.py PROFILE --top 40 --only hyperdjango/
"""

import argparse
import pstats
import sys


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("profile")
    parser.add_argument("--top", type=int, default=30)
    parser.add_argument("--only", default="", help="substring of the file path")
    args = parser.parse_args()
    stats = pstats.Stats(args.profile)
    for key, title in (("cumulative", "cumulative"), ("tottime", "own")):
        print(f"\n── top {args.top} by {title} time ──")
        stats.sort_stats(key)
        shown = 0
        # pstats keeps its table in .stats: {(file, line, func): (cc, nc, tt, ct, callers)}
        rows = sorted(
            stats.stats.items(),  # type: ignore[attr-defined]
            key=lambda item: item[1][3] if key == "cumulative" else item[1][2],
            reverse=True,
        )
        for (path, line, func), (_cc, calls, own, cum, _callers) in rows:
            if args.only and args.only not in path:
                continue
            print(f"{cum:9.4f}s cum {own:9.4f}s own {calls:7d}  {func}  {path}:{line}")
            shown += 1
            if shown >= args.top:
                break
    return 0


if __name__ == "__main__":
    sys.exit(main())
