"""Where a macOS `sample` capture's non-idle samples land, grouped by image.

The "Sort by top of stack" table mixes threads waiting (a worker parked on its
condition variable, the reactor in kevent with nothing ready, the accept loop in
poll) with threads working. This drops the idle leaves (`--idle`, matched as a
substring of the leaf symbol) and sums the rest by the image they ran in —
python3.15t, the native extension, libsystem_kernel (syscalls) … — then lists
the heaviest leaves of each.

    uv run python scripts/sample_breakdown.py logs/profiles/reactor-c256.sample.txt
"""

import argparse
import re
from collections import Counter, defaultdict
from pathlib import Path

_ROW = re.compile(r"^\s+(?P<symbol>.+?)\s+\(in (?P<image>[^)]+)\)\s+(?P<count>\d+)$")
_IDLE_DEFAULT = ("__psynch_cvwait", "poll", "__semwait_signal")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sample_file", type=Path)
    parser.add_argument("--idle", nargs="*", default=list(_IDLE_DEFAULT))
    parser.add_argument(
        "--idle-kevent",
        type=int,
        default=0,
        help="samples of `kevent` that are the reactor waiting (its thread's count)",
    )
    parser.add_argument("--top", type=int, default=8)
    args = parser.parse_args()

    text = args.sample_file.read_text()
    table = text[text.index("Sort by top of stack") :]
    by_image: Counter[str] = Counter()
    leaves: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for line in table.splitlines()[1:]:
        row = _ROW.match(line)
        if row is None:
            continue
        symbol, image, count = row["symbol"], row["image"], int(row["count"])
        if symbol in args.idle:
            continue
        if symbol == "kevent":
            count -= args.idle_kevent
        by_image[image] += count
        leaves[image][symbol] += count
    total = sum(by_image.values())
    print(f"non-idle samples: {total}")
    for image, count in by_image.most_common():
        print(f"{count:>7} {count / total:6.1%}  {image}")
        for symbol, n in leaves[image].most_common(args.top):
            print(f"           {n:>6} {symbol}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
