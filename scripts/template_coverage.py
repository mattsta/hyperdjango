"""
Which branches of the corpus do our fixtures actually reach?

A chat template is mostly branching. It has a `raise_exception` guard no
well-formed input reaches, a reasoning block that appears only with thinking
enabled, a tool-response arm that needs a previous tool call, and a multimodal
arm for content that is a list rather than a string. Rendering it once and
comparing bytes says nothing about the arms that input never visited — and
those are exactly where the bugs were: every divergence found in this corpus so
far lived in a branch the fixtures of the day did not reach.

    uv run --no-sync python scripts/template_coverage.py
    uv run --no-sync python scripts/template_coverage.py --template Qwen_Qwen3-0.6B
    uv run --no-sync python scripts/template_coverage.py --min 0.80

The engine records the ADDRESS of each `{% if %}` / `{% elif %}` / `{% else %}`
arm it takes, and reports every arm the template contains in source order. The
two together give coverage per template, and the uncovered indices line up with
the branch tags in the source, so an unreached arm can be quoted rather than
merely counted.

Exit code is non-zero when coverage falls below `--min`, so this works as a
gate on the fixture set: a template whose branches the fixtures cannot reach is
a template the corpus comparison is not really checking.
"""

import argparse
import os
import sys
from collections import Counter
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _template_branch_chains,
    _template_branch_ids,
    _template_branch_labels,
    _template_compile,
    _template_coverage,
    _template_coverage_ids,
    _template_coverage_reset,
    _template_render,
)

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"
CORPUS = BENCH / "templates_top"
sys.path.insert(0, str(BENCH))

from conversations import ALL_FIXTURES  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from probe_compat import context_for  # noqa: E402
from unreachable import classify  # noqa: E402


@dataclass(frozen=True, slots=True)
class TemplateCoverage:
    """How much of one template's branching the fixtures reached."""

    name: str
    total: int
    covered: int
    uncovered_indices: tuple[int, ...]
    # Source text of the uncovered branch tags, where they could be matched.
    uncovered_text: tuple[str, ...] = ()
    # Fixtures that raised rather than rendering, which reach no branches
    # beyond the guard that stopped them.
    refused: int = 0
    # How many branch tags the textual scan found. Equal to `total` means the
    # scan lines up with the engine and an uncovered arm can be quoted;
    # anything else means it cannot, and the gap says by how much.
    tags_seen: int = 0

    @property
    def ratio(self) -> float:
        return self.covered / self.total if self.total else 1.0


@dataclass(slots=True)
class CorpusCoverage:
    """Coverage across every template measured."""

    templates: list[TemplateCoverage] = field(default_factory=list)

    @property
    def total(self) -> int:
        return sum(t.total for t in self.templates)

    @property
    def covered(self) -> int:
        return sum(t.covered for t in self.templates)

    @property
    def ratio(self) -> float:
        return self.covered / self.total if self.total else 1.0

    def worst(self, limit: int) -> list[TemplateCoverage]:
        return sorted(
            (t for t in self.templates if t.total),
            key=lambda t: (t.ratio, -t.total),
        )[:limit]


def _quote(labels: tuple[str, ...], chains: tuple[str, ...], i: int) -> str:
    """One branch's label, with an `else` named by what it is the else OF.

    `else` on its own was the largest group of unreached arms in the corpus and
    the least actionable: eighty-five of them, indistinguishable, each needing
    the template opened to find out what it guarded.
    """
    label = labels[i]
    if label.strip() == "else" and i < len(chains) and chains[i]:
        return f"else of {' '.join(chains[i].split())}"[:96]
    return label[:96]


# One engine per WORKER PROCESS, built on first use — an engine is not
# picklable and is not sent across the boundary.
_ENGINE = None


def _worker_engine():
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = build_engine()
        _ENGINE.render_string("warm", {})
        _template_coverage(True)
    return _ENGINE


def measure_one(path_str: str, name: str) -> TemplateCoverage:
    """Measure one template in THIS process — the unit of parallel work."""
    source = Path(path_str).read_text(encoding="utf-8")
    return measure(source, name, _worker_engine())


def measure(source: str, name: str, engine) -> TemplateCoverage:
    # A template that will not COMPILE has no branches to reach, and some of
    # what is published on the Hub is not valid Jinja — the reference refuses
    # those too. Counting zero arms out of zero is the honest reading; letting
    # the exception out ended the measurement for the whole corpus.
    try:
        capsule = _template_compile(source, name)
    except Exception:  # noqa: BLE001 - an invalid template has no coverage
        return TemplateCoverage(name, 0, 0, ())
    all_ids = _template_branch_ids(capsule)
    if not all_ids:
        return TemplateCoverage(name, 0, 0, ())

    _template_coverage(True)
    _template_coverage_reset()
    refused = 0
    for fixture in ALL_FIXTURES:
        ctx = dict(engine._globals)
        # A fresh context per fixture: a top-level `{% set %}` writes into the
        # context it is handed, so one dictionary would carry one fixture's
        # bindings into the next and change which branches the next reaches.
        ctx.update(context_for(fixture))
        try:
            _template_render(capsule, ctx)
        except Exception:  # noqa: BLE001 - a refusal is a result, not a failure
            refused += 1
    taken = set(_template_coverage_ids())
    _template_coverage(False)

    order = {branch_id: i for i, branch_id in enumerate(all_ids)}
    uncovered = tuple(sorted(order[b] for b in all_ids if b not in taken))

    # The ENGINE names each arm. A regular expression over the source used to
    # do this, lined up with the branch list by index — and it aligned on 10 of
    # 210 corpus templates, because mirroring a parser with a regex only holds
    # until a condition contains a `%` or a tag sits inside a comment. The
    # engine already knows which text it compiled into which branch.
    labels = _template_branch_labels(capsule)
    chains = _template_branch_chains(capsule)
    quotes = tuple(_quote(labels, chains, i) for i in uncovered if i < len(labels))

    return TemplateCoverage(
        name=name,
        total=len(all_ids),
        covered=len(all_ids) - len(uncovered),
        uncovered_indices=uncovered,
        uncovered_text=quotes,
        refused=refused,
        tags_seen=len(labels),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--template",
        default=None,
        help="one corpus template stem; default is all of them",
    )
    parser.add_argument(
        "--min",
        type=float,
        default=0.0,
        help="fail when overall coverage is below this fraction",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=max(1, (os.cpu_count() or 4) - 2),
        help="templates measured at once, in separate "
        "processes; `--workers 1` serialises",
    )
    parser.add_argument(
        "--worst",
        type=int,
        default=10,
        help="how many least-covered templates to detail",
    )
    parser.add_argument(
        "--max-gap",
        type=int,
        default=None,
        help="fail when more than this many unreached arms "
        "lack an entry in unreachable.py. Use 0 to require "
        "that every arm is either reached or explained — "
        "the only form of 'done' this measurement has, "
        "since some arms are dead in the template itself",
    )
    parser.add_argument(
        "--gap-report",
        default=None,
        help="write every unexplained unreached arm to this "
        "file as template<TAB>condition, so the tail can "
        "be worked through without re-measuring per query",
    )
    parser.add_argument(
        "--label",
        default=None,
        help="name every template with an unreached arm whose "
        "condition contains this text. The summary counts "
        "how many arms share a condition; this says WHICH "
        "templates to open to work out what input reaches "
        "them, which is the next question every time",
    )
    args = parser.parse_args()

    paths = sorted(CORPUS.glob("*.jinja"))
    if args.template:
        paths = [p for p in paths if p.stem == args.template]
    if not paths:
        print(f"no templates found in {CORPUS}")
        return 1

    # The recorder is comptime-gated so an ordinary build pays nothing for it,
    # and there the FFI refuses rather than silently recording nothing. Ask
    # once, up front: a build flag is not a failing gate, and reporting it as
    # one trains people to ignore the gate.
    try:
        _template_coverage(False)
    except RuntimeError:
        print(
            "coverage recorder not compiled in — rebuild with "
            "`uv run hyper-build --template-coverage` to measure"
        )
        return 0

    # One PROCESS per worker. Each template is self-contained — the recorder is
    # per-thread and reset before each one — so the only thing shared is the
    # answer. Serially this walked 586 templates × 173 fixtures, which is a
    # hundred thousand renders in one interpreter and minutes of wall clock.
    #
    # Processes rather than threads because the recorder is THREAD-LOCAL: two
    # templates measured on two threads of one interpreter would each see only
    # their own arms, which happens to be correct, but they would also share an
    # allocator and a collector for no benefit. Separate interpreters make the
    # isolation structural instead of incidental.
    corpus = CorpusCoverage()
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {
            pool.submit(measure_one, str(path), path.stem): path for path in paths
        }
        done = {futures[f]: f.result() for f in as_completed(futures)}
    # Re-sorted into corpus order, so the report reads the same however the
    # work was scheduled.
    for path in paths:
        corpus.templates.append(done[path])

    if corpus.total and not corpus.covered:
        # The recorder is comptime-gated so the render path pays nothing for it
        # in an ordinary build, and there it records NOTHING — which looks
        # identical to every arm being unreached. Saying so beats reporting 0%
        # coverage and failing a gate over a build flag.
        print(
            "coverage recorder not compiled in — rebuild with "
            "`uv run hyper-build --template-coverage` to measure. "
            f"({corpus.total} arms across {len(paths)} templates, none "
            "recorded)"
        )
        return 0

    print(f"{len(paths)} templates | {len(ALL_FIXTURES)} fixtures\n")
    print(f"{'template':<46}{'branches':>10}{'covered':>9}{'ratio':>8}")
    for t in corpus.worst(args.worst):
        print(f"{t.name[:44]:<46}{t.total:>10}{t.covered:>9}{t.ratio:>7.0%}")

    print(f"\n{'=' * 74}")
    print(f"branch coverage {corpus.covered}/{corpus.total} = {corpus.ratio:.1%}")

    # What are the unreached arms TESTING, corpus-wide? One template's
    # uncovered branch is a curiosity; the same condition uncovered across
    # forty templates is a missing fixture axis, and that is the actionable
    # unit — writing one fixture closes it everywhere at once.
    #
    # Split first, because an arm that is dead in the TEMPLATE is not a missing
    # fixture and counting it as one keeps the number from ever converging.
    # `unreachable.py` carries the reason for each; anything not explained
    # there is a GAP, and the gap is the number that has to reach zero.
    conditions: Counter[str] = Counter()
    dead_count = 0
    for t in corpus.templates:
        for text in t.uncovered_text:
            normalised = " ".join(text.split())
            if classify(t.name, normalised) is not None:
                dead_count += 1
                continue
            conditions[normalised] += 1
    gap = sum(conditions.values())
    print(
        f"unreached {corpus.total - corpus.covered}: "
        f"{dead_count} explained as unreachable, {gap} gap"
    )
    aligned = sum(1 for t in corpus.templates if t.total and t.tags_seen == t.total)
    measured = sum(1 for t in corpus.templates if t.total)
    print(f"branch tags quotable in {aligned}/{measured} templates")

    if conditions:
        print(
            "\nmost common unreached conditions (a fixture that satisfies one "
            "closes it\nin every template that shares it):"
        )
        for text, count in conditions.most_common(25):
            print(f"  {count:>4}x  {text[:78]}")

    if args.gap_report:
        # EVERY gap arm, template by template, in one file. The summary shows
        # the top few conditions; closing the tail means reading the templates
        # behind each one, and re-running this measurement per question costs
        # minutes. One file answers all of them.
        lines = [
            "# unreached arms with no entry in unreachable.py",
            "# template<TAB>condition",
            "",
        ]
        for t in sorted(corpus.templates, key=lambda t: t.name):
            for text in t.uncovered_text:
                normalised = " ".join(text.split())
                if classify(t.name, normalised) is None:
                    lines.append(f"{t.name}\t{normalised}")
        Path(args.gap_report).write_text("\n".join(lines) + "\n", encoding="utf-8")
        print(f"\ngap report written to {args.gap_report} ({gap} arms)")

    if args.label:
        needle = args.label.lower()
        print(f"\ntemplates with an unreached arm matching {args.label!r}:")
        hits = 0
        for t in sorted(corpus.templates, key=lambda t: t.name):
            matching = [x for x in t.uncovered_text if needle in x.lower()]
            if not matching:
                continue
            hits += 1
            print(
                f"\n  {t.name}   ({t.covered}/{t.total} covered, "
                f"{t.refused} fixtures refused)"
            )
            for text in matching:
                print(f"    {' '.join(text.split())[:88]}")
        if not hits:
            print("  none")

    worst = corpus.worst(args.worst)
    detailed = [t for t in worst if t.uncovered_text]
    if detailed:
        print("\nunreached branches, by template:")
        for t in detailed[:4]:
            print(f"\n  {t.name}")
            for text in t.uncovered_text[:6]:
                print(f"    {text}")

    unquotable = [t for t in worst if t.uncovered_indices and not t.uncovered_text]
    if unquotable:
        print(
            "\nunreached branches that could not be quoted (the textual scan "
            "of\n`if`/`elif`/`else` tags did not line up with the engine's "
            "branch list —\na condition containing `%`, or a tag inside a "
            "comment, is enough):"
        )
        for t in unquotable[:4]:
            shown = ", ".join(str(i) for i in t.uncovered_indices[:12])
            print(f"  {t.name[:44]:<46}branch index {shown}")

    print(
        "\nAn unreached branch is not a bug — a template may guard against "
        "input\nthis corpus has no fixture for. It IS a gap in what the "
        "byte-comparison\nchecks: that arm is never rendered, so nothing "
        "compares it against Jinja2."
    )

    if corpus.ratio < args.min:
        print(f"\nFAIL: coverage {corpus.ratio:.1%} below the required {args.min:.1%}")
        return 1
    if args.max_gap is not None and gap > args.max_gap:
        print(
            f"\nFAIL: {gap} unreached arms are neither reached nor explained "
            f"in unreachable.py (limit {args.max_gap})"
        )
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
