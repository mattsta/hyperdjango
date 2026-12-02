"""
What does a render leave behind? — one command.

The allocation budgets prove that a render retains something: real chat
templates hold onto six GC-tracked containers per render, exactly, while every
synthetic construct holds none. That is unbounded growth for a server that
renders the same template millions of times, and on a free-threaded build it is
also a throughput problem — the cyclic collector triggers on growth in live
tracked objects, and every collection stops all threads at once. An 8-thread
profile spent 18% of its time parked in `_PyThreadState_Attach` waiting for
exactly that.

So the question is which objects, and who holds them. This answers both:

    uv run --no-sync python scripts/find_retained_objects.py
    uv run --no-sync python scripts/find_retained_objects.py --template Qwen_Qwen3-0.6B
    uv run --no-sync python scripts/find_retained_objects.py --source '{{ s }}'

It renders, collects, and compares the tracked-object census before and after,
which names the leaking TYPE; then for the biggest growth it walks referrers to
name the HOLDER. Types are counted rather than objects tracked individually so
the census cost stays proportional to the heap rather than to the leak.

A collection runs before each census, so anything reported is genuinely
reachable — cyclic garbage awaiting collection is not a leak and would
otherwise dominate the diff.
"""

import argparse
import gc
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango._hyperdjango_native import _template_compile, _template_render

from hyperdjango.templating import TemplateEngine

HERE = Path(__file__).resolve().parent
CORPUS = HERE.parent / "benchmarks" / "chat_templates" / "templates_top"


@dataclass(frozen=True, slots=True)
class Growth:
    """One type's growth across the render window."""

    type_name: str
    before: int
    after: int

    @property
    def delta(self) -> int:
        return self.after - self.before

    def per_render(self, renders: int) -> float:
        return self.delta / renders if renders else 0.0


@dataclass(slots=True)
class Census:
    """A count of live tracked objects by type name."""

    counts: Counter[str] = field(default_factory=Counter)

    @classmethod
    def take(cls) -> Census:
        # Collect first so the census sees only reachable objects. Without
        # this, garbage that simply has not been collected yet reads as a leak.
        gc.collect()
        counts: Counter[str] = Counter()
        for obj in gc.get_objects():
            counts[type(obj).__name__] += 1
        return cls(counts)

    def growth_against(self, later: Census) -> list[Growth]:
        names = set(self.counts) | set(later.counts)
        rows = [
            Growth(name, self.counts.get(name, 0), later.counts.get(name, 0))
            for name in names
        ]
        return sorted((r for r in rows if r.delta > 0), key=lambda r: -r.delta)


@dataclass(frozen=True, slots=True)
class CycleReport:
    """The cyclic garbage a render window produced."""

    renders: int
    types: Counter[str]
    samples: tuple[str, ...]

    @property
    def total(self) -> int:
        return sum(self.types.values())

    @property
    def per_render(self) -> float:
        return self.total / self.renders if self.renders else 0.0


def collect_cycles(
    capsule, ctx: dict[str, object], renders: int, samples: int = 6
) -> CycleReport:
    """Census the REFERENCE CYCLES a render creates.

    This is the measurement that matters, and it took two wrong instruments to
    get to. A render retains six tracked containers each time, but none of them
    are reachable afterwards — so they are not a leak in the ordinary sense.
    They are cycles: objects that refer to one another, which reference counting
    alone cannot free, so they sit in memory until the cyclic collector runs.

    On a free-threaded build that is expensive out of proportion to the memory.
    The collector triggers on growth in live tracked objects, and cyclic garbage
    counts as live until collected — so every cycle a render creates brings the
    next stop-the-world pause closer, and each pause halts every thread.

    `DEBUG_SAVEALL` diverts collected garbage to `gc.garbage` instead of freeing
    it, which is what makes the objects inspectable rather than merely countable.
    """
    gc.collect()
    gc.set_debug(gc.DEBUG_SAVEALL)
    try:
        for _ in range(renders):
            _template_render(capsule, ctx)
        gc.collect()
        garbage = list(gc.garbage)
        gc.garbage.clear()
    finally:
        gc.set_debug(0)
        gc.collect()

    types: Counter[str] = Counter(type(o).__name__ for o in garbage)
    shown: list[str] = []
    for obj in garbage[:samples]:
        text = repr(obj)
        if len(text) > 110:
            text = text[:107] + "..."
        shown.append(f"{type(obj).__name__}: {text}")
    return CycleReport(renders, types, tuple(shown))


def build_context(engine: TemplateEngine) -> dict[str, object]:
    ctx = dict(engine._globals)
    ctx.update(
        {
            "messages": [
                {"role": "system", "content": "sys"},
                {"role": "user", "content": "hi"},
            ],
            "tools": None,
            "add_generation_prompt": True,
            "bos_token": "",
            "eos_token": "",
            "d": {"role": "user", "content": "hi"},
            "s": "hello world",
            "n": 42,
            "items": list(range(8)),
            "msgs": [{"role": "user", "content": "hi"} for _ in range(8)],
        }
    )
    return ctx


def describe_holders(type_name: str, limit: int = 3) -> list[str]:
    """Who refers to the most recently created objects of `type_name`.

    The type alone rarely identifies a leak — a retained `dict` could be
    anything. The referrer is what makes it actionable, so the last few
    instances are traced back one level.
    """
    instances = [o for o in gc.get_objects() if type(o).__name__ == type_name]
    lines: list[str] = []
    for obj in instances[-limit:]:
        summary = repr(obj)
        if len(summary) > 90:
            summary = summary[:87] + "..."
        holders = [type(r).__name__ for r in gc.get_referrers(obj)]
        lines.append(f"{summary}  <- held by {Counter(holders).most_common(4)}")
    return lines


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template", default="Qwen_Qwen3-0.6B", help="corpus template stem"
    )
    parser.add_argument(
        "--source", default=None, help="inline template source instead of a corpus file"
    )
    parser.add_argument("--renders", type=int, default=2_000)
    parser.add_argument("--top", type=int, default=12)
    parser.add_argument(
        "--holders",
        type=int,
        default=2,
        help="how many growing types to trace referrers for",
    )
    args = parser.parse_args()

    engine = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )
    engine.render_string("warm", {})
    ctx = build_context(engine)

    if args.source is not None:
        source, label = args.source, "<inline>"
    else:
        path = CORPUS / f"{args.template}.jinja"
        if not path.is_file():
            print(f"no such corpus template: {path}")
            return 1
        source, label = path.read_text(encoding="utf-8"), path.name

    capsule = _template_compile(source, label)
    # Warm first: the first render populates lazily-built state, which is a
    # one-off and would otherwise be reported as a per-render leak.
    for _ in range(50):
        _template_render(capsule, ctx)

    print(f"{label}  {args.renders:,} renders\n")

    # Cycles first: they are the common case, and a reachable-growth census
    # reports nothing at all when the retention is cyclic — which is exactly
    # what happened the first time this ran.
    cycles = collect_cycles(capsule, ctx, args.renders)
    if cycles.total:
        print(
            f"reference cycles: {cycles.total:,} objects, "
            f"{cycles.per_render:.2f} per render"
        )
        for name, count in cycles.types.most_common(args.top):
            print(f"  {name:<26}{count:>10,}{count / args.renders:>13.2f}")
        print("\nsample cycle members:")
        for line in cycles.samples:
            print(f"  {line}")
        print()
    else:
        print("no reference cycles created by rendering\n")

    before = Census.take()
    for _ in range(args.renders):
        _template_render(capsule, ctx)
    after = Census.take()

    rows = before.growth_against(after)
    if not rows:
        print("no reachable tracked-object growth")
        return 0

    print(f"{'type':<28}{'growth':>10}{'per render':>13}")
    for row in rows[: args.top]:
        print(
            f"{row.type_name:<28}{row.delta:>10,}{row.per_render(args.renders):>13.2f}"
        )

    for row in rows[: args.holders]:
        if row.per_render(args.renders) < 0.5:
            continue
        print(f"\nlast {row.type_name} instances and their referrers:")
        for line in describe_holders(row.type_name):
            print(f"  {line}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
