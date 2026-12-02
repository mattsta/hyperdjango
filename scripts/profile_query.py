"""Answer "where does <this function> rank in that profile?" against a .prof dump.

The profile-driven workflow needs one question answered over and over: a
candidate optimisation names a hot spot, and before writing a line of code we
have to know whether that hot spot is actually in the top 30 by self time, and
what share of total self time it carries. The sibling profilers each write a
top-30 table, but a top-30 table cannot answer "and where is the function that
did NOT make the cut" — which is exactly the answer that kills a bad candidate.

    uv run python scripts/profile_query.py logs/profile_write_cprofile.prof
    uv run python scripts/profile_query.py logs/x.prof --match 'init_model_full|__init__'
    uv run python scripts/profile_query.py logs/x.prof --match save --top 50

With --match, every function whose "file:line(name)" matches the regex is
printed with its rank in the full self-time ranking and its share of total self
time, whether or not it is in the top N. Without --match, the top N is printed.
"""

import argparse
import pstats
import re
import sys
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Entry:
    """One function's position in a profile's self-time ranking."""

    rank: int
    label: str
    call_count: int
    tottime_s: float
    cumtime_s: float
    pct_of_total: float


def rank_entries(prof_path: Path) -> list[Entry]:
    stats = pstats.Stats(str(prof_path))
    stats.strip_dirs()
    total_tt = sum(v[2] for v in stats.stats.values())
    ranked = sorted(stats.stats.items(), key=lambda kv: kv[1][2], reverse=True)
    out: list[Entry] = []
    for idx, ((fname, lineno, func), (cc, _nc, tt, ct, _callers)) in enumerate(
        ranked, start=1
    ):
        out.append(
            Entry(
                rank=idx,
                label=f"{fname}:{lineno}({func})",
                call_count=cc,
                tottime_s=tt,
                cumtime_s=ct,
                pct_of_total=(tt / total_tt * 100.0) if total_tt else 0.0,
            )
        )
    return out


def render(entries: list[Entry], total_count: int) -> str:
    lines = [
        f"  {'rank':>5} {'tottime(s)':>11} {'pct':>7} {'cumtime(s)':>11} {'calls':>10}  function"
    ]
    for e in entries:
        lines.append(
            f"  {e.rank:>5}/{total_count} {e.tottime_s:>10.4f} {e.pct_of_total:>6.2f}% "
            f"{e.cumtime_s:>11.4f} {e.call_count:>10}  {e.label}"
        )
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("profile", type=Path, help="path to a cProfile .prof dump")
    parser.add_argument(
        "--match",
        default=None,
        help="regex over 'file:line(name)'; prints rank of each hit",
    )
    parser.add_argument(
        "--top", type=int, default=30, help="rows to print without --match"
    )
    args = parser.parse_args()

    if not args.profile.exists():
        print(f"no such profile: {args.profile}")
        return 1

    entries = rank_entries(args.profile)
    total_tt = sum(e.tottime_s for e in entries)
    print(f"{args.profile}: {len(entries)} functions, {total_tt:.3f}s total self time")

    if args.match is None:
        print(render(entries[: args.top], len(entries)))
        return 0

    pattern = re.compile(args.match)
    hits = [e for e in entries if pattern.search(e.label)]
    if not hits:
        print(
            f"  no function matches /{args.match}/ — it is not in this profile at all"
        )
        return 0
    print(f"  {len(hits)} function(s) match /{args.match}/:")
    print(render(hits, len(entries)))
    share = sum(e.tottime_s for e in hits)
    print(
        f"  combined: {share:.4f}s self = "
        f"{(share / total_tt * 100.0) if total_tt else 0.0:.2f}% of total self time"
    )
    best = min(h.rank for h in hits)
    print(f"  best rank: {best} (top-30 gate: {'PASS' if best <= 30 else 'FAIL'})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
