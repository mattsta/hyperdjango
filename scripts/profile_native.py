"""
Where does a RENDER actually spend its time, in native frames?

Every profiler in this repo is a Python profiler, and the render path is Zig.
`cProfile` sees one call into `_template_render` and stops there, so every
question about what the engine does inside that call has been answered by
reading code and guessing — which produced three consecutive "optimisations"
that moved a construct's cost by 4 ns between them.

This samples the real stacks. A worker thread renders one construct in a tight
loop while `sample(1)` — the profiler macOS ships — records where the process
is, and the report is grouped by the deepest frame in each stack, which is the
function actually running.

    uv run --no-sync python scripts/profile_native.py --construct "{{ d['role'] }}"
    uv run --no-sync python scripts/profile_native.py --construct "{{ d.role }}" --seconds 5
    uv run --no-sync python scripts/profile_native.py --template Qwen_Qwen3-0.6B

A construct is rendered on its own; a template is rendered with the fixture it
accepts, which is what a real prompt costs. Compare two runs by name — the
absolute sample counts depend on the machine and the duration, the SHARE does
not.
"""

import argparse
import os
import re
import subprocess
import sys
import threading
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"
CORPUS = BENCH / "templates_top"
sys.path.insert(0, str(BENCH))

from conversations import ALL_FIXTURES  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from probe_compat import context_for  # noqa: E402

CTX: dict[str, object] = {
    "d": {"role": "user", "content": "text", "n": 1},
    "s": "hello world",
    "n": 42,
    "items": list(range(8)),
    "msgs": [{"role": "user", "content": "hi"} for _ in range(8)],
}

# A frame in any of these is the harness or the interpreter's own machinery,
# not the engine. Reported separately rather than dropped, because "most of the
# time is in CPython" is itself an answer.
_NOISE = re.compile(
    r"pthread|start_wqthread|_pthread_|thread_start|__psynch|"
    r"PyThread|take_gil|drop_gil|_PyEval_EvalFrame|"
    # The MAIN thread sits in poll(2) waiting for the sampler subprocess.
    # Counting it drowns the worker: it was 63% of every report.
    r"^poll$|kevent|__select|semaphore_wait"
)


@dataclass(frozen=True, slots=True)
class Frame:
    name: str
    samples: int


def render_loop(
    engine, sources: list[str], ctx: dict[str, object], stop: threading.Event
) -> None:
    """One worker rendering flat out, rotating through `sources`.

    A LIST rather than one source, because rotation is a workload of its own:
    the concurrency benchmark rotates eight templates per thread and scales
    differently from one hot template, and a profiler that can only render one
    source cannot see whatever the rotation costs.

    Each worker gets its OWN context, deep-copied so no leaf object is shared:
    a shared string is a reference count every core writes to, and profiling
    that measures the fixture instead of the engine.
    """
    local = _deep_private(ctx)
    count = len(sources)
    index = 0
    while not stop.is_set():
        for _ in range(200):
            engine.render_string(sources[index % count], local)
            index += 1


def _deep_private(value):
    """A copy sharing no leaf object with the original.

    Same rule as the concurrency harness: `dict(base)` hands every thread the
    same message objects, and their contended reference counts then dominate
    any profile taken across threads.
    """
    if isinstance(value, str):
        return "".join([value])
    if isinstance(value, dict):
        return {_deep_private(k): _deep_private(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_deep_private(v) for v in value]
    if isinstance(value, tuple):
        return tuple(_deep_private(v) for v in value)
    return value


def parse_sample(
    report: str, top: int, by_line: bool = False
) -> tuple[list[Frame], int]:
    """The deepest frame of every stack, counted.

    `sample` draws its call tree with `+`, `!`, `|` and `:` as well as spaces,
    so a line's depth is the LENGTH of that prefix rather than an indent count
    — reading it as leading whitespace matches nothing below the thread header
    and attributes every sample to the header. Its leading integer is the
    samples THROUGH that frame, so the time spent IN it is that count minus
    its immediate children's.
    """
    entries: list[tuple[int, int, str]] = []
    for line in report.splitlines():
        match = re.match(r"^([ +!|:]*?)(\d+) (.+)$", line)
        if not match:
            continue
        depth = len(match.group(1))
        count = int(match.group(2))
        raw = match.group(3)
        # `sample` appends the SOURCE LOCATION for frames it has debug info
        # for — `template_engine.zig:6932` — which is the most precise
        # attribution available and is kept when asked for.
        where = re.search(r"([A-Za-z_]+\.zig:\d+)\s*$", raw)
        # `frame  (in lib) + 1234  [0xabc]` — neither the library nor the
        # offset says which function was running.
        name = re.sub(r"\s+\(in [^)]*\).*$", "", raw)
        name = re.sub(r"\s+\+ \d+\s+\[0x[0-9a-f]+\]$", "", name)
        name = name.strip()
        if by_line and where:
            name = f"{name}  {where.group(1)}"
        entries.append((depth, count, name))

    self_time: Counter[str] = Counter()
    total = 0
    for i, (depth, count, name) in enumerate(entries):
        if depth == 0:
            total += count
        # Immediate children are the SHALLOWEST entries deeper than this one,
        # up to the next entry at this depth or above.
        child_depth: int | None = None
        child_sum = 0
        for j in range(i + 1, len(entries)):
            if entries[j][0] <= depth:
                break
            if child_depth is None:
                child_depth = entries[j][0]
            if entries[j][0] == child_depth:
                child_sum += entries[j][1]
        self_time[name] += max(0, count - child_sum)

    ranked = [Frame(n, c) for n, c in self_time.most_common() if c > 0]
    return ranked[:top], total


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--construct",
        default="{{ d['role'] }}",
        help="template source to render in a loop",
    )
    parser.add_argument(
        "--template",
        default=None,
        help="a corpus template stem, rendered with the first "
        "fixture it accepts, instead of a construct",
    )
    parser.add_argument(
        "--threads",
        type=int,
        default=1,
        help="render threads to run while sampling. A cost "
        "that only appears under contention is not in a "
        "single-thread stack at all",
    )
    parser.add_argument(
        "--rotate",
        type=int,
        default=1,
        help="rotate through the first N corpus templates the "
        "fixture renders, like the concurrency bench",
    )
    parser.add_argument("--seconds", type=int, default=8)
    parser.add_argument("--top", type=int, default=20)
    parser.add_argument(
        "--interval", type=int, default=1, help="sampling interval in milliseconds"
    )
    parser.add_argument(
        "--by-line",
        action="store_true",
        help="attribute to the SOURCE LINE where the report "
        "carries one, not just the function — which is "
        "the difference between 'resolveVar is hot' and "
        "knowing which of its branches is",
    )
    parser.add_argument(
        "--show-noise",
        action="store_true",
        help="include interpreter and threading frames",
    )
    args = parser.parse_args()

    engine = build_engine()
    ctx = dict(engine._globals)

    if args.template:
        path = CORPUS / f"{args.template}.jinja"
        if not path.is_file():
            print(f"no such template: {path}")
            return 1
        source = path.read_text(encoding="utf-8")
        for fixture in ALL_FIXTURES:
            trial = dict(ctx)
            trial.update(context_for(fixture))
            try:
                engine.render_string(source, trial)
            except Exception:  # noqa: BLE001 - looking for one that renders
                continue
            ctx = trial
            print(f"profiling {args.template} with fixture {fixture.name}")
            break
        else:
            print(f"{args.template}: no fixture renders")
            return 1
    else:
        source = args.construct
        ctx.update(CTX)
        engine.render_string(source, ctx)
        print(f"profiling construct {source!r}")

    # Rotation, matching what the concurrency benchmark does: the first N
    # corpus templates the fixture renders on. One hot template and an
    # 8-template rotation are different workloads with different scaling, and
    # only a profiler that can run the rotation can say why.
    sources = [source]
    if args.rotate > 1:
        for path in sorted(CORPUS.glob("*.jinja")):
            if len(sources) >= args.rotate:
                break
            candidate = path.read_text(encoding="utf-8")
            try:
                engine.render_string(candidate, dict(ctx))
            except Exception:  # noqa: BLE001 - skip refusals, like the bench
                continue
            if candidate not in sources:
                sources.append(candidate)
        print(f"  rotating {len(sources)} templates")

    stop = threading.Event()
    # N workers, not one. A scaling regression is invisible to a single-thread
    # profile by definition: the cost that only appears when eight threads
    # contend is not in the stack when one thread runs.
    workers = [
        threading.Thread(target=render_loop, args=(engine, sources, ctx, stop))
        for _ in range(max(1, args.threads))
    ]
    for worker in workers:
        worker.start()
    print(f"  {len(workers)} render thread(s)")
    # Let the loop reach steady state before sampling: the first renders
    # compile the template and warm this thread's caches, which is not what is
    # being measured.
    time.sleep(0.3)

    out = Path(os.environ.get("TMPDIR", "/tmp")) / f"native_profile_{os.getpid()}.txt"
    proc = subprocess.run(
        [
            "sample",
            str(os.getpid()),
            str(args.seconds),
            str(args.interval),
            "-f",
            str(out),
        ],
        capture_output=True,
        text=True,
    )
    stop.set()
    for worker in workers:
        worker.join()

    if not out.exists():
        print(f"sample produced nothing: {proc.stderr.strip()[:300]}")
        return 1
    frames, total = parse_sample(
        out.read_text(encoding="utf-8"), args.top * 3, by_line=args.by_line
    )
    if not args.show_noise:
        frames = [f for f in frames if not _NOISE.search(f.name)]
    frames = frames[: args.top]

    grand = sum(f.samples for f in frames) or 1
    print(f"\n{'samples':>9}{'share':>8}  frame")
    for frame in frames:
        print(f"{frame.samples:>9}{frame.samples / grand:>7.1%}  {frame.name[:78]}")
    print(f"\n{'=' * 70}")
    print(
        f"{grand} samples attributed across {len(frames)} frames, "
        f"{args.seconds}s at {args.interval}ms"
    )
    print(f"full report: {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
