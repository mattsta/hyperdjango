"""
Who is calling `tlv_get_addr`, and which of those calls are ours to remove?

A native profile of a real template render puts 35% of samples in
`tlv_get_addr` — the function macOS calls to find a thread-local variable,
which is a real call rather than a register offset. That is the largest single
cost in the render, and "reduce thread-local access" is not an action until it
says WHOSE access.

There are two kinds, and only one is ours:

  ours        a `threadlocal` in the engine — the render state, the name
              cache, the buffer pool. Reachable: the pointer can be fetched
              once per render and passed down instead of re-fetched per use.
  CPython's   inside `dict_getitem`, `_PyDict_SetItem_Take2` and friends,
              where the free-threaded build reaches its per-thread state. Not
              reachable from here at all. The only lever is performing fewer
              dictionary operations.

Splitting the 35% along that line decides whether the work is worth doing and
how much of it there is to win. Reads the tree that `sample(1)` produces and
attributes each `tlv_get_addr` leaf to the frame that called it.

    uv run --no-sync python scripts/profile_tlv_attribution.py <report.txt>
    uv run --no-sync python scripts/profile_native.py --template X   # to make one
"""

import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

# A line of `sample` output: leading tree punctuation, a count, then the frame.
LINE_RE = re.compile(r"^(?P<indent>[\s:|+!]*?)(?P<count>\d+)\s+(?P<frame>\S.*)$")
# "name  (in library) + 4  [0x...]" — the name is everything before "  (in ".
NAME_RE = re.compile(r"^(?P<name>.+?)\s+\(in\s+(?P<lib>[^)]+)\)")


@dataclass(frozen=True, slots=True)
class Frame:
    depth: int
    count: int
    name: str
    library: str

    @property
    def is_ours(self) -> bool:
        return "hyperdjango_native" in self.library


@dataclass(slots=True)
class Attribution:
    callers: Counter[str] = field(default_factory=Counter)
    libraries: Counter[str] = field(default_factory=Counter)
    total: int = 0

    def add(self, caller: Frame, count: int) -> None:
        self.total += count
        self.callers[f"{caller.name}"] += count
        self.libraries["engine" if caller.is_ours else "cpython"] += count


def parse(text: str) -> list[Frame]:
    frames: list[Frame] = []
    for line in text.splitlines():
        match = LINE_RE.match(line)
        if not match:
            frames.append(Frame(-1, 0, "", ""))
            continue
        raw = match.group("frame")
        name_match = NAME_RE.match(raw)
        name = name_match.group("name") if name_match else raw.split("  ")[0]
        library = name_match.group("lib") if name_match else ""
        frames.append(
            Frame(
                depth=len(match.group("indent")),
                count=int(match.group("count")),
                name=name.strip(),
                library=library,
            )
        )
    return frames


def attribute(frames: list[Frame], leaf: str = "tlv_get_addr") -> Attribution:
    """Charge each `leaf` frame to the nearest shallower frame above it.

    The leaf is a parameter because the question generalises: any time a
    profile puts a large share in one primitive — a thread-local fetch, a lock
    wait, an allocator entry — the actionable question is which of OUR frames
    reaches it, and that is the same computation every time.
    """
    result = Attribution()
    for i, frame in enumerate(frames):
        if frame.depth < 0 or leaf not in frame.name:
            continue
        for j in range(i - 1, -1, -1):
            candidate = frames[j]
            if candidate.depth < 0:
                continue
            if candidate.depth < frame.depth:
                result.add(candidate, frame.count)
                break
    return result


def main() -> int:
    if len(sys.argv) < 2:
        print(__doc__)
        return 1
    path = Path(sys.argv[1])
    if not path.is_file():
        print(f"no such report: {path}")
        return 1

    leaf = sys.argv[2] if len(sys.argv) > 2 else "tlv_get_addr"
    frames = parse(path.read_text(encoding="utf-8", errors="replace"))
    result = attribute(frames, leaf)
    if not result.total:
        print(f"no {leaf} samples in this report")
        return 0

    print(f"{result.total} samples in {leaf}, by caller\n")
    print(f"{'samples':>9}{'share':>8}  caller")
    for name, count in result.callers.most_common(18):
        print(f"{count:>9}{count / result.total:>7.1%}  {name}")

    print(f"\n{'=' * 66}")
    for origin in ("engine", "cpython"):
        count = result.libraries[origin]
        print(f"{origin:<10}{count:>7} samples{count / result.total:>8.1%}")
    ours = result.libraries["engine"]
    print(
        f"\nOnly the engine's share is addressable from this repo: "
        f"{ours / result.total:.0%} of the\nthread-local cost, by fetching a "
        f"thread's state once per render rather than per\nuse. The CPython "
        f"share moves only by doing fewer dictionary operations."
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
