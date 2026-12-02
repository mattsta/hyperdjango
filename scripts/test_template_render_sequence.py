"""
Does a render leave anything behind for the next one?

Every other check in this project renders once and compares the bytes. That
design cannot see a defect whose only symptom is what the SECOND render
observes — and one such defect was real: a top-level `{% set %}` wrote into the
caller's context dictionary, so a template poisoned the next template rendered
with the same dict. The parity gate rendered both templates and passed both,
because it never rendered either one after the other.

This is the general check, over the whole corpus:

  same output      render a template twice against one context; the two
                   outputs must be equal. A template that is not idempotent
                   against its own leftovers is carrying state between renders.
  clean context    the caller's dict must be unchanged afterwards — same keys,
                   same values. A template may read its context; it may not
                   edit it.
  no cross-talk    render a NEIGHBOUR template in between, then render the
                   first again. Its output must still match. This is the shape
                   that actually broke: the poisoning template and the poisoned
                   one were different templates.

No reference implementation is involved, so this is cheap enough to run over
the full corpus: three renders per pair and two comparisons, no Jinja2.

    uv run --no-sync python scripts/test_template_render_sequence.py
    uv run --no-sync python scripts/test_template_render_sequence.py --dir <corpus>

A template that refuses its input is not a finding — `raise_exception` is a
legitimate outcome, and a template that refuses twice is consistent. What
counts is a template that renders differently the second time, or one that
changes the dict it was given.
"""

# hyper-test-scans: scratch

# hyper-test: unit

import argparse
import os
import sys
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / "benchmarks" / "chat_templates"))

from conversations import ALL_FIXTURES  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from probe_compat import context_for  # noqa: E402

from hyperdjango.templating import TemplateEngine  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

DEFAULT_DIR = HERE.parent / "benchmarks" / "chat_templates" / "templates_top"

# A template rendered BETWEEN the two renders of the template under test, to
# catch leakage that travels from one template to another rather than from a
# template to itself. It assigns at its outermost scope in every way the engine
# supports, which is exactly what used to escape into the caller's dict.
NEIGHBOUR = (
    "{% set reasoning_effort = 'high' %}"
    "{% set enable_thinking = false %}"
    "{% set messages = [] %}"
    "{% set tools = [] %}"
    "{% set a, b = 1, 2 %}"
    "{% set ns = namespace(v=1) %}"
    "{% set captured %}x{% endset %}"
)

# Templates this file carries itself, so the three properties are checked on
# every machine. The corpus below is fetched rather than tracked, and a sweep
# that silently has nothing to sweep is a check that has stopped running — the
# reason this file reported a single "ok" for years. Each of these exercises the
# outermost-scope assignment that actually escaped into the caller's dict.
BUILTIN: tuple[tuple[str, str], ...] = (
    ("reads-context", "{{ messages | length }} messages"),
    ("sets-a-name", "{% set tools = [] %}{{ tools | length }}"),
    ("sets-a-tuple", "{% set a, b = 1, 2 %}{{ a }}{{ b }}"),
    ("sets-a-namespace", "{% set ns = namespace(v=0) %}{{ ns.v }}"),
    (
        "captures-a-block",
        "{% set captured %}{{ messages | length }}{% endset %}{{ captured }}",
    ),
    ("shadows-a-context-name", "{% set messages = [] %}{{ messages | length }}"),
    ("loops-and-sets", "{% for m in messages %}{% set last = m %}{% endfor %}ok"),
    ("refuses-its-input", "{{ raise_exception('no') }}"),
)


@dataclass(frozen=True, slots=True)
class Finding:
    """One template/fixture pair that carried state across a render."""

    template: str
    fixture: str
    kind: str
    detail: str


@dataclass(frozen=True, slots=True)
class TemplateReport:
    template: str
    pairs: int
    findings: tuple[Finding, ...] = ()


def _outcome(
    engine: TemplateEngine, source: str, ctx: dict[str, object]
) -> tuple[str, str]:
    """What a render produced, as a comparable pair.

    A refusal is an outcome like any other: the template is entitled to reject
    its input, and what matters is whether it does the SAME thing twice.
    """
    try:
        return ("ok", engine.render_string(source, ctx))
    except Exception as exc:  # noqa: BLE001 - the refusal IS the outcome
        return ("raised", f"{type(exc).__name__}: {exc}")


def check_template(path_str: str) -> TemplateReport:
    """Every fixture against one template. Self-contained, so it parallelises.

    A fresh engine per process, not per call: the engine holds a compiled cache
    and building one per template would measure the compiler.
    """
    engine = _worker_engine()
    path = Path(path_str)
    source = path.read_text(encoding="utf-8")
    name = path.stem
    findings: list[Finding] = []
    pairs = 0

    for fixture in ALL_FIXTURES:
        ctx = context_for(fixture)
        before = dict(ctx)
        try:
            first = _outcome(engine, source, ctx)
        except BaseException as exc:  # noqa: BLE001 - a crash is a finding
            findings.append(Finding(name, fixture.name, "crash", repr(exc)))
            continue
        pairs += 1

        changed = {
            k: (before[k], ctx[k])
            for k in before
            if ctx[k] is not before[k] and ctx[k] != before[k]
        }
        added = sorted(set(ctx) - set(before))
        removed = sorted(set(before) - set(ctx))
        if changed or added or removed:
            findings.append(
                Finding(
                    name,
                    fixture.name,
                    "context-mutated",
                    f"changed={changed} added={added} removed={removed}",
                )
            )

        second = _outcome(engine, source, ctx)
        if second != first:
            findings.append(
                Finding(
                    name,
                    fixture.name,
                    "not-idempotent",
                    _describe(first, second),
                )
            )
            continue

        # A neighbour in between, rendered against the SAME context — the
        # shape that actually broke.
        _outcome(engine, NEIGHBOUR, ctx)
        third = _outcome(engine, source, ctx)
        if third != first:
            findings.append(
                Finding(
                    name,
                    fixture.name,
                    "cross-talk",
                    _describe(first, third),
                )
            )

    return TemplateReport(name, pairs, tuple(findings))


def _describe(first: tuple[str, str], later: tuple[str, str]) -> str:
    if first[0] != later[0]:
        return f"first {first[0]} ({first[1][:80]}), later {later[0]} ({later[1][:80]})"
    for i, (a, b) in enumerate(zip(first[1], later[1])):
        if a != b:
            lo = max(0, i - 30)
            return (
                f"first differs at byte {i}: "
                f"{first[1][lo : i + 30]!r} vs {later[1][lo : i + 30]!r}"
            )
    return f"length {len(first[1])} vs {len(later[1])}"


_ENGINE: TemplateEngine | None = None


def _worker_engine() -> TemplateEngine:
    """One engine per worker process, built on first use.

    Module-level rather than passed in: an engine cannot be pickled to a
    subprocess, and rebuilding one per template would throw away the compiled
    cache that makes the second and third renders cheap.
    """
    global _ENGINE
    if _ENGINE is None:
        _ENGINE = build_engine()
    return _ENGINE


@dataclass(slots=True)
class Summary:
    templates: int = 0
    pairs: int = 0
    findings: list[Finding] = field(default_factory=list)


def _report_findings(name: str, pairs: int, findings: tuple[Finding, ...]) -> None:
    """One check per template, naming the first thing it carried across."""
    for finding in findings:
        print(
            f"  [{finding.kind}] {finding.template} / {finding.fixture}: {finding.detail}"
        )
    first = findings[0] if findings else None
    check(
        f"{name}: {pairs} fixtures render clean twice, and after a neighbour",
        not findings,
        f"{len(findings)} finding(s), first {first.kind} on {first.fixture}"
        if first is not None
        else "",
    )


def check_builtin() -> int:
    """The templates this file carries. Returns the number of pairs checked."""
    engine = _worker_engine()
    pairs = 0
    for name, source in BUILTIN:
        findings: list[Finding] = []
        for fixture in ALL_FIXTURES:
            ctx = context_for(fixture)
            before = dict(ctx)
            first = _outcome(engine, source, ctx)
            pairs += 1
            changed = {
                k: (before[k], ctx[k])
                for k in before
                if ctx[k] is not before[k] and ctx[k] != before[k]
            }
            added = sorted(set(ctx) - set(before))
            removed = sorted(set(before) - set(ctx))
            if changed or added or removed:
                findings.append(
                    Finding(
                        name,
                        fixture.name,
                        "context-mutated",
                        f"changed={changed} added={added} removed={removed}",
                    )
                )
            second = _outcome(engine, source, ctx)
            if second != first:
                findings.append(
                    Finding(
                        name, fixture.name, "not-idempotent", _describe(first, second)
                    )
                )
                continue
            _outcome(engine, NEIGHBOUR, ctx)
            third = _outcome(engine, source, ctx)
            if third != first:
                findings.append(
                    Finding(name, fixture.name, "cross-talk", _describe(first, third))
                )
        _report_findings(name, len(ALL_FIXTURES), tuple(findings))
    return pairs


def main() -> bool:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dir", default=str(DEFAULT_DIR))
    parser.add_argument("--workers", type=int, default=min(16, (os.cpu_count() or 4)))
    parser.add_argument(
        "--limit", type=int, default=0, help="templates to check; 0 for all"
    )
    args = parser.parse_args()

    print(f"\n=== templates carried by this file x {len(ALL_FIXTURES)} fixtures ===")
    summary = Summary()
    summary.templates = len(BUILTIN)
    summary.pairs = check_builtin()

    corpus = Path(args.dir)
    paths = sorted(corpus.glob("*.jinja"))
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        # The corpus is fetched rather than tracked, so a machine without it
        # runs the built-in templates above and nothing else. That is a smaller
        # run, not a passing one: the tally says exactly how much was checked.
        print("\n  (corpus not fetched — run fetch_top_models.py for the full sweep)")
        print(f"{summary.templates} templates, {summary.pairs} pairs checked")
        return finish()

    print(
        f"\n=== {len(paths)} corpus templates x {len(ALL_FIXTURES)} fixtures, "
        f"{args.workers} workers ==="
    )
    # Processes, not threads: each worker holds its own engine and its own
    # compiled cache, and the work is entirely independent.
    with ProcessPoolExecutor(max_workers=args.workers) as pool:
        futures = {pool.submit(check_template, str(p)): p.stem for p in paths}
        for future in as_completed(futures):
            report = future.result()
            summary.templates += 1
            summary.pairs += report.pairs
            summary.findings.extend(report.findings)
            _report_findings(report.template, report.pairs, report.findings)

    print(f"\n{'=' * 70}")
    print(f"{summary.templates} templates, {summary.pairs} pairs checked")
    return finish()


if __name__ == "__main__":
    run_main(main)
