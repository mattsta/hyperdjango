"""
Profile a render and report where the time goes — in one command.

Replaces a five-stage shell pipeline that had to be retyped for every
investigation: launch a loop in the background, sleep, scrape the PID, run
`sample`, then hand-write awk to aggregate the call graph. That is fragile in
every part — a mistyped sed drops frames silently, and the aggregation was
wrong once already (counting stack LINES rather than sample weights, which made
a hot site look rare).

    uv run --no-sync python scripts/profile_report.py
    uv run --no-sync python scripts/profile_report.py --threads 8 --template <name>
    uv run --no-sync python scripts/profile_report.py --under _PyMutex_LockTimed

Reports three things, which are the three questions worth asking of a profile:

  * the hottest frames, sample-weighted
  * what sits directly above a chosen frame — the callers of a lock, say
  * which source lines of the engine reach it

macOS `sample` is the backend. It needs no build flags and attaches to a
running process; the equivalent elsewhere is `perf record -p`.
"""

import argparse
import re
import subprocess
import sys
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
LOGS = HERE.parent / "logs"

# A sample line looks like:
#   + ! : 1175 template_engine.resolveVar  (in ...so) + 1188  [0x...]  file.zig:5800
FRAME_RE = re.compile(
    r"^[\s|+!:]*(\d+)\s+([A-Za-z_][A-Za-z0-9_.]*)\b.*?(?:\s(\S+\.zig:\d+))?\s*$"
)


@dataclass(frozen=True, slots=True)
class Frame:
    samples: int
    name: str
    source: str | None
    # Tree depth, from the indentation `sample` uses to draw the call graph.
    # The caller of a frame is the nearest PRECEDING line that is shallower —
    # not simply the line above, which is a sibling as often as a parent.
    depth: int


def parse(path: Path) -> list[Frame]:
    frames: list[Frame] = []
    for line in path.read_text(errors="replace").splitlines():
        match = FRAME_RE.match(line)
        if not match:
            continue
        # Everything before the sample count is tree drawing; its width is the
        # depth. Counting it is what makes caller attribution correct.
        depth = len(line) - len(line.lstrip(" |+!:"))
        frames.append(Frame(int(match.group(1)), match.group(2), match.group(3), depth))
    return frames


def callers_of(frames: list[Frame], target: str) -> Counter[str]:
    """Sample-weighted callers of `target`, by walking out to shallower depth.

    Reports the caller's SOURCE LINE when there is one. The function name alone
    is often not enough to act on — `evalExpr` is a thousand-line switch, and
    knowing which arm of it reached a lock is the whole answer.
    """
    found: Counter[str] = Counter()
    for i, frame in enumerate(frames):
        if frame.name != target:
            continue
        for j in range(i - 1, -1, -1):
            if frames[j].depth < frame.depth:
                label = frames[j].name
                if frames[j].source:
                    label = f"{label} {frames[j].source}"
                found[label] += frame.samples
                break
    return found


def collect(args) -> Path:
    """Run the render loop, sample it, and return the sample file."""
    LOGS.mkdir(exist_ok=True)
    out_path = LOGS / f"sample_{args.template[:24]}_{args.threads}t.txt"
    cmd = [
        sys.executable,
        str(HERE / "profile_template_native.py"),
        "--source-name",
        args.source_name,
        "--corpus-template",
        args.template,
        "--threads",
        str(args.threads),
        "--seconds",
        str(args.seconds + args.warmup + args.duration + 4),
    ]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    try:
        # The child prints its PID first; read it rather than scraping ps.
        header = proc.stdout.readline()
        pid = int(header.split()[1])
        time.sleep(args.warmup)
        subprocess.run(
            ["sample", str(pid), str(args.duration), "-file", str(out_path)],
            check=True,
            capture_output=True,
        )
    finally:
        proc.terminate()
        proc.wait(timeout=10)
    return out_path


def report(frames: list[Frame], args) -> None:
    totals: Counter[str] = Counter()
    for frame in frames:
        totals[frame.name] += frame.samples

    print(f"\n{'frame':<44}{'samples':>10}")
    for name, samples in totals.most_common(args.top):
        print(f"{name:<44}{samples:>10,}")

    if args.under:
        callers = callers_of(frames, args.under)
        total = sum(f.samples for f in frames if f.name == args.under)
        print(f"\nreaching {args.under} ({total:,} samples):")
        for name, samples in callers.most_common(8):
            print(f"  {name:<42}{samples:>10,}")

    if args.inside:
        children = callees_of(frames, args.inside)
        total = sum(f.samples for f in frames if f.name == args.inside)
        print(f"\ninside {args.inside} ({total:,} samples):")
        for name, samples in children.most_common(10):
            print(f"  {name:<52}{samples:>10,}")

    engine_lines: Counter[str] = Counter()
    for frame in frames:
        if frame.source and frame.name.startswith("template_engine."):
            engine_lines[f"{frame.name} {frame.source}"] += frame.samples
    if engine_lines:
        print("\nhottest engine source lines:")
        for name, samples in engine_lines.most_common(8):
            print(f"  {name:<58}{samples:>10,}")


def callees_of(frames: list[Frame], target: str) -> Counter[str]:
    """Sample-weighted DIRECT children of `target`.

    The counterpart to `callers_of`, and the half that says where a frame's own
    time goes. A dispatch site like `renderNodes` shows a large inclusive
    figure; only its children say whether that is one expensive branch or many
    ordinary ones.
    """
    found: Counter[str] = Counter()
    for i, frame in enumerate(frames):
        # Match a source line as well as a name. The optimiser inlines small
        # engine functions, so `renderSetVar` has no frame of its own and its
        # cost appears at the CALL SITE — `renderNodes template_engine.zig:5932`.
        # Without this the tool reports zero for a function that is plainly hot.
        if not (
            frame.name == target
            or (frame.source and f"{frame.name} {frame.source}" == target)
            or (frame.source and frame.source == target)
        ):
            continue
        # Children are the following lines deeper than this frame, stopping at
        # the first line that returns to this depth or shallower.
        for j in range(i + 1, len(frames)):
            if frames[j].depth <= frame.depth:
                break
            # Direct children only: skip anything nested under a child.
            if any(
                frames[k].depth < frames[j].depth and frames[k].depth > frame.depth
                for k in range(i + 1, j)
            ):
                continue
            label = frames[j].name
            if frames[j].source:
                label = f"{label} {frames[j].source}"
            found[label] += frames[j].samples
    return found


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template",
        default="0bserverx_Qwen3.8-27B-Heretic-Abliterated-Uncensored-GGUF",
    )
    parser.add_argument("--source-name", default="corpus")
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument(
        "--warmup",
        type=float,
        default=6.0,
        help="seconds before sampling, so compilation and cache "
        "warming are not in the profile",
    )
    parser.add_argument("--duration", type=float, default=6.0)
    parser.add_argument(
        "--seconds",
        type=float,
        default=4.0,
        help="extra render time beyond the sample window",
    )
    parser.add_argument("--top", type=int, default=14)
    parser.add_argument(
        "--under",
        default=None,
        help="report what reaches this frame, e.g. _PyMutex_LockTimed",
    )
    parser.add_argument(
        "--inside",
        default=None,
        help="report what this frame calls, e.g. template_engine.renderSetVar",
    )
    parser.add_argument(
        "--sample-file",
        default=None,
        help="re-report an existing sample file instead of collecting",
    )
    args = parser.parse_args()

    path = Path(args.sample_file) if args.sample_file else collect(args)
    frames = parse(path)
    if not frames:
        print(f"no frames parsed from {path}")
        return 1
    print(f"{path}  ({len(frames)} stack lines)")
    report(frames, args)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
