"""
Convert template measurements into the unified suite schema.

The same shape every other subsystem emits, so one dashboard renders all of
them and a template run archives alongside an HTTP or WebSocket run instead of
into a file only this directory knows how to read.

Three sweeps, each varying ONE x-dimension, which is what the schema is for:

    scenario        input shape (single turn -> long context -> tools -> vision)
    threads         thread count, both engines plus the control
    output_size     rendered prompt size, which is the mechanism behind the
                    scenario sweep rather than another view of it

The per-template drill-down does NOT become a sweep. 586 named templates ranked
by ratio is a table, not a curve over an x-dimension, and forcing it into
`groups` would make 586 small-multiples of one point each. It is written beside
the suite for the report page, which is the view that suits it.
"""

from __future__ import annotations

import sys
from pathlib import Path
from statistics import median

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from measure import SCENARIOS, CorpusResult, ScenarioSummary  # noqa: E402
from measure_processes import ProcessComparison  # noqa: E402
from measure_threads import ScalingComparison  # noqa: E402

import benchmarks.core.results as R  # noqa: E402

# hyperdjango warm, Jinja2 cool — the same convention the HTTP suite uses so a
# reader moving between suites does not have to relearn which line is ours.
_PALETTE = {"hyperdjango": "#e8590c", "jinja2": "#4c6ef5", "control": "#868e96"}

_METRICS = [
    # "renders/sec" with nothing else said reads as what a MACHINE does. This
    # one is a single thread on a single core — the reciprocal of the latency
    # beside it — and a long-context template at 5,771/s on one thread is not
    # the same claim as a server at 5,771/s. The thread sweep carries the
    # concurrent figure; the unit says which is which.
    R.metric("rps", "Renders/sec (1 thread)", "renders/s/thread"),
    R.metric("arps", "Renders/sec (all threads)", "renders/s"),
    R.metric("us", "Latency", "us/render", lower_is_better=True),
    # TWO different questions that were sharing one key. "Speedup vs Jinja2"
    # compares the two engines at the same thread count. "Scaling" compares a
    # variant against ITSELF on one thread. Putting the second under the first
    # label drew hyperdjango starting at 1.0x on a chart headed "Speedup vs
    # Jinja2" — where the real value is about 8x — and gave the control a line
    # there at all, which is meaningless: the control does not render, so it
    # has no speedup against a template engine.
    R.metric("ratio", "Speedup vs Jinja2", "x"),
    R.metric("scaling", "Scaling vs 1 thread", "x"),
    R.metric("cps", "Compiles/sec", "compiles/s"),
    R.metric("cus", "Compile time", "us", lower_is_better=True),
    R.metric("eff", "Scaling efficiency", "x/thread"),
]


def _decimals(value: float) -> int:
    """Decimals for one number: three significant figures, capped.

    Fixed decimals do not work for these columns. A render-cost column spans
    4 microseconds to 800, so one precision for the whole column either
    flattens the small end to a single digit or gives the large end decimals
    it has not earned. Significant figures keep the information content the
    same down the column, which is what makes it scan.

    Above a thousand the decimals go entirely: a throughput is a count, and
    229,444 is exact where 229,444.32 is noise. That is also the case the
    original defect lived in — 5537 on one row and 1229.32 on the next, same
    magnitude, different precision, in the same column.
    """
    magnitude = abs(value)
    if magnitude >= 100:
        return 0
    if magnitude >= 10:
        return 1
    if magnitude >= 1:
        return 2
    if magnitude > 0:
        return 3
    return 0


def _column(values: list[float], suffix: str = "") -> list[str]:
    """One column of numbers, each to three significant figures."""
    return [f"{v:,.{_decimals(v)}f}{suffix}" for v in values]


def _rows(first: list[str], *columns: list[str]) -> list[list[str]]:
    """Stitch a label column and formatted numeric columns into table rows."""
    return [list(row) for row in zip(first, *columns)]


def _concurrent_rps(
    scaling: ScalingComparison | None, scenario: str, engine: str = "hyperdjango"
) -> float:
    """One engine's measured all-threads throughput for a shape, top count.

    Zero when the shape was not in the thread sweep, which the caller renders
    as absent rather than silently substituting the single-thread number — a
    substitution the reader could not detect and would rightly call lying.
    Takes the engine because every table shows BOTH sides; a helper that only
    answered for one would push the asymmetry back into the tables.
    """
    if scaling is None:
        return 0.0
    for shape in scaling.per_scenario:
        if shape.scenario == scenario:
            series = shape.hyperdjango if engine == "hyperdjango" else shape.jinja2
            return series.renders_per_sec[-1]
    return 0.0


def _value(number: float, suffix: str = "") -> str:
    """One standalone number, by the same rule the columns use.

    Not abbreviated. A headline reading 1.96M/s beside a table reading
    1,962,462/s is the same quantity written two ways, and the reader has to
    stop and check that it is. Separators make a long number readable without
    changing what it says.
    """
    return f"{number:,.{_decimals(abs(number))}f}{suffix}"


def _scenario_sweep(summaries: list[ScenarioSummary]) -> dict:
    """Throughput and latency per input shape, both engines.

    The x-axis is ordered by what the input COSTS rather than alphabetically,
    so the curve reads as "as the input grows, here is what happens" instead of
    as an arbitrary sequence.
    """
    ordered = sorted(summaries, key=lambda s: s.hf_median_micros)
    xs = [s.label for s in ordered]
    return R.sweep(
        key="scenario",
        label="Input shape",
        xtitle="Input shape (ordered by cost)",
        xs=xs,
        variants=["hyperdjango", "jinja2"],
        data={
            "hyperdjango|": {
                "rps": [s.hd_renders_per_sec for s in ordered],
                "us": [s.hd_median_micros for s in ordered],
                "ratio": [s.median_ratio for s in ordered],
            },
            "jinja2|": {
                "rps": [s.hf_renders_per_sec for s in ordered],
                "us": [s.hf_median_micros for s in ordered],
                "ratio": [1.0 for _ in ordered],
            },
        },
        metrics=["us"],
        desc="Median across every corpus template that renders this shape "
        "identically on both engines.",
        note="Each point is a median over templates, not over runs: the spread "
        "here is between TEMPLATES, which is the spread that matters when "
        "the claim is about a corpus.",
    )


def _threads_sweep(scaling: ScalingComparison) -> dict:
    """Aggregate throughput as threads are added, with the control beside it.

    The control is a variant rather than a footnote. It touches nothing shared,
    so it says what this machine can do at all — and a reader comparing two
    engine curves without it cannot tell a flat engine from a saturated box.
    """
    data: dict[str, dict[str, list[float]]] = {}
    for shape in scaling.per_scenario:
        data[f"hyperdjango|{shape.scenario}"] = {
            "arps": list(shape.hyperdjango.renders_per_sec),
            "eff": list(shape.hyperdjango.efficiencies),
            "scaling": list(shape.hyperdjango.speedups),
            # The engine comparison AT each thread count, which is what
            # "speedup vs Jinja2" has to mean on a chart with both on it.
            "ratio": [shape.ahead_by(i) for i in range(len(scaling.threads))],
        }
        data[f"jinja2|{shape.scenario}"] = {
            "arps": list(shape.jinja2.renders_per_sec),
            "eff": list(shape.jinja2.efficiencies),
            "scaling": list(shape.jinja2.speedups),
            # The reference is the baseline it is measured against, so its own
            # ratio to itself is 1 at every count. Drawn, because a flat line
            # at 1 is what makes the other line legible as a multiple.
            "ratio": [1.0 for _ in scaling.threads],
        }
        # SCALING ONLY, and only here. The control is arithmetic on
        # thread-local values: it does not render, so it has no throughput and
        # no speedup against a template engine. What it does have is this
        # machine's parallel ceiling, which is the one thing that says whether
        # a flat engine curve is the engine or the box.
        data[f"control|{shape.scenario}"] = {
            "scaling": list(scaling.control_speedups),
        }
    return R.sweep(
        key="threads",
        label="Thread scaling",
        xtitle="Threads",
        xs=list(scaling.threads),
        variants=["hyperdjango", "jinja2", "control"],
        data=data,
        groups=[R.group(s.scenario, s.label) for s in scaling.per_scenario],
        groups_label="input shape",
        metrics=["arps"],
        desc="Concurrent throughput per input shape, each thread with its own "
        "templates and its own context. 'control' appears only under "
        "Scaling: it is a pure-arithmetic workload sharing nothing "
        "between threads, so it measures what this machine can do in "
        "parallel at all — not a template engine.",
        note="Measured per shape because they differ by more than an order of "
        "magnitude in what a render costs: a four-message exchange and a "
        "129-message conversation are not the same workload, and one "
        "concurrency figure taken from either describes the other badly. "
        "The control is arithmetic on thread-local values through the "
        "same harness — if IT does not scale, the machine is saturated "
        "and nothing here says anything about either engine.",
    )


def _output_size_sweep(corpus: CorpusResult) -> dict:
    """Does the advantage hold as the rendered prompt grows?

    A speed claim that only holds for small outputs is a claim about overhead,
    not about rendering. Templates are bucketed by the bytes they produce and
    the ratio reported per bucket, which is the mechanism the scenario sweep
    only shows the consequence of.
    """
    buckets = ((0, 2048), (2048, 8192), (8192, 32768), (32768, 1 << 30))
    labels = ["<2 KB", "2-8 KB", "8-32 KB", ">32 KB"]
    xs: list[str] = []
    hd_us: list[float] = []
    hf_us: list[float] = []
    ratios: list[float] = []
    for (low, high), label in zip(buckets, labels):
        rows = [m for m in corpus.measurements if low <= m.output_bytes < high]
        if not rows:
            continue
        rows.sort(key=lambda m: m.ratio)
        mid = rows[len(rows) // 2]
        xs.append(f"{label} (n={len(rows)})")
        hd_us.append(sorted(m.hd_micros for m in rows)[len(rows) // 2])
        hf_us.append(sorted(m.hf_micros for m in rows)[len(rows) // 2])
        ratios.append(mid.ratio)
    return R.sweep(
        key="output_size",
        label="Output size",
        xtitle="Rendered prompt size",
        xs=xs,
        variants=["hyperdjango", "jinja2"],
        data={
            "hyperdjango|": {"us": hd_us, "ratio": ratios},
            "jinja2|": {"us": hf_us, "ratio": [1.0 for _ in xs]},
        },
        metrics=["us"],
        desc="Median template in each output-size bucket.",
        note="A speed advantage that only held for small outputs would be a "
        "statement about per-call overhead rather than about rendering.",
    )


def _compile_sweep(corpus: CorpusResult) -> dict:
    """Compile throughput, by template size.

    A cold template is a first-request cost, and a restarting service pays
    it far more often than a benchmark rendering in a loop would suggest.
    Bucketed by source size because that is what compiling scales with.
    """
    rows = sorted(corpus.compiles, key=lambda c: c.hf_micros)
    if not rows:
        return {}
    buckets = 4
    per = max(len(rows) // buckets, 1)
    xs: list[str] = []
    hd_cps: list[float] = []
    hf_cps: list[float] = []
    hd_us: list[float] = []
    hf_us: list[float] = []
    ratios: list[float] = []
    for i in range(buckets):
        chunk = rows[i * per : (i + 1) * per] if i < buckets - 1 else rows[i * per :]
        if not chunk:
            continue
        xs.append(f"quartile {i + 1} (n={len(chunk)})")
        hd_us.append(median([c.hd_micros for c in chunk]))
        hf_us.append(median([c.hf_micros for c in chunk]))
        hd_cps.append(median([c.hd_per_sec for c in chunk]))
        hf_cps.append(median([c.hf_per_sec for c in chunk]))
        ratios.append(median([c.ratio for c in chunk]))
    return R.sweep(
        key="compile",
        label="Compile throughput",
        xtitle="Templates by compile cost (quartiles of the corpus)",
        xs=xs,
        variants=["hyperdjango", "jinja2"],
        data={
            "hyperdjango|": {"cps": hd_cps, "cus": hd_us, "ratio": ratios},
            "jinja2|": {"cps": hf_cps, "cus": hf_us, "ratio": [1.0 for _ in xs]},
        },
        metrics=["cps", "cus"],
        desc="Compiles per second, measured once per template — compiling does "
        "not depend on the input.",
    )


def _processes_sweep(procs: ProcessComparison) -> dict:
    """Throughput across independent interpreters.

    The thread sweep says what one worker does inside itself; this says what a
    box does. They are different questions and a serving fleet asks the second
    one — it runs workers, not a single process with a thread pool.

    Together they also separate a ceiling that belongs to the engine from one
    that belongs to the interpreter: processes share no allocator, no reference
    counts and no per-thread caches, so where processes scale and threads do
    not, the limit is above the engine.
    """
    data: dict[str, dict[str, list[float]]] = {}
    for shape in procs.per_scenario:
        data[f"hyperdjango|{shape.scenario}"] = {
            "arps": list(shape.hyperdjango.renders_per_sec),
            "eff": list(shape.hyperdjango.efficiencies),
            "scaling": list(shape.hyperdjango.speedups),
            "ratio": [shape.ahead_by(i) for i in range(len(procs.workers))],
        }
        data[f"jinja2|{shape.scenario}"] = {
            "arps": list(shape.jinja2.renders_per_sec),
            "eff": list(shape.jinja2.efficiencies),
            "scaling": list(shape.jinja2.speedups),
            "ratio": [1.0 for _ in procs.workers],
        }
    return R.sweep(
        key="processes",
        label="Process fan-out",
        xtitle="Worker processes",
        xs=list(procs.workers),
        variants=["hyperdjango", "jinja2"],
        data=data,
        groups=[R.group(s.scenario, s.label) for s in procs.per_scenario],
        groups_label="input shape",
        metrics=["arps"],
        desc="Independent interpreters, each rendering flat out. Every worker "
        "times its own window, so no interpreter startup lands in the "
        "throughput.",
        note="Processes share no allocator, no reference counts and no "
        "per-thread caches. Where they scale and threads do not, the "
        "ceiling is the interpreter rather than the engine.",
    )


def _per_template_sweep(corpus: CorpusResult) -> dict:
    """Every template by name, ranked — the drill-down, inside the dashboard.

    This is the view that says "which template, and how much", and it belongs
    in the same instrument as everything else rather than in a page of its own.
    It is expressible as a sweep because the x-dimension is real: templates
    ordered by how much faster they render.

    The Group selector facets it by input shape, so "this template on long
    context" is two clicks rather than a different tool.
    """
    # Each facet sorts by ITS OWN speedup, descending, so every facet is a
    # monotone silhouette rather than a sawtooth. A global ordering made rank
    # 296 on "tool calling" the template that happened to be 296th on the
    # cross-shape MEDIAN — the facet then jumped up and down around its
    # neighbours, which read as noise and was really a sorting choice. Rank N
    # on one facet is a different template than rank N on another, which is
    # why the names travel per facet.
    by_scenario: dict[str, dict[str, list[float | None]]] = {}
    facet_names: dict[str, list[str]] = {}
    max_len = 0
    for scenario in SCENARIOS:
        rows = sorted(
            corpus.for_scenario(scenario.key), key=lambda m: m.ratio, reverse=True
        )
        if not rows:
            continue
        max_len = max(max_len, len(rows))
        facet_names[scenario.key] = [m.template for m in rows]
        by_scenario[f"hyperdjango|{scenario.key}"] = {
            "ratio": [m.ratio for m in rows],
            "us": [m.hd_micros for m in rows],
            "rps": [m.hd_rps for m in rows],
        }
        by_scenario[f"jinja2|{scenario.key}"] = {
            "ratio": [1.0 for _ in rows],
            "us": [m.hf_micros for m in rows],
            "rps": [m.hf_rps for m in rows],
        }
    # One shared x-axis: the longest facet's rank range. Shorter facets simply
    # end early, and a series ending is what "fewer templates accept this
    # shape" looks like.
    for key, series in by_scenario.items():
        for metric_key, values in series.items():
            values.extend([None] * (max_len - len(values)))
    for key in facet_names:
        facet_names[key] = facet_names[key] + [""] * (max_len - len(facet_names[key]))
    return R.sweep(
        key="per_template",
        label="Every template, ranked",
        # RANK, not name. 583 template names as categorical ticks is an axis
        # nobody can read; the rank is the real ordinate — "how far down the
        # corpus is this" — and the name belongs in the hover, where it is
        # legible and does not compete with 582 others.
        xtitle="Template rank (1 = fastest on this shape)",
        xs=list(range(1, max_len + 1)),
        group_names=facet_names,
        variants=["hyperdjango", "jinja2"],
        data=by_scenario,
        groups=[
            R.group(s.key, s.label) for s in SCENARIOS if corpus.for_scenario(s.key)
        ],
        groups_label="input shape",
        metrics=["rps", "us"],
        # BARS: templates are discrete entities, and a line through 583 of
        # them draws an interpolation between neighbours that share nothing
        # but a rank. Sorted descending, the bars read as the distribution's
        # silhouette; the hover names any single one.
        mark="bar",
        desc="Each input shape's templates, sorted by that shape's own "
        "speedup. Hover names the template at any rank.",
        note="A facet ending early is a shape fewer templates accept — chat "
        "templates are not interchangeable, and a refusal is recorded "
        "rather than filled in.",
    )


def _summary(
    corpus: CorpusResult,
    summaries: list[ScenarioSummary],
    procs: ProcessComparison | None,
    scaling: ScalingComparison | None,
) -> dict:
    """What this suite says, stated before any chart is touched.

    Leads with the corpus-wide figures, then the per-shape table that says
    WHERE the advantage comes from — input shape decides how much of a render
    is loop, how much is serialization, and how much is fixed overhead, and the
    aggregate alone cannot show that.

    Every figure here is computed over the whole measured grid. A median taken
    across all 4,000-odd pairs is a number that survives someone recomputing
    it; one taken across a chosen subset is not, and the difference costs
    nothing to keep.
    """
    ratios = sorted(m.ratio for m in corpus.measurements)
    n = len(ratios)
    faster = sum(1 for r in ratios if r > 1.0)
    templates = len({m.template for m in corpus.measurements})

    figures = [
        R.figure(
            _value(median(ratios), "x") if ratios else "—",
            "Median speedup",
            "Across every measured pair, not a chosen benchmark.",
        ),
        R.figure(
            f"{faster / n * 100:.1f}%" if n else "—",
            "Pairs rendered faster",
            f"{faster:,} of {n:,} template/input pairs.",
        ),
        R.figure(
            _value(ratios[int(n * 0.90)], "x") if n else "—",
            "90th percentile",
            "The top decile of the corpus.",
        ),
    ]
    # The highest throughput this measured, whichever way it was reached. A
    # serving fleet runs worker PROCESSES, so the process figure is the one
    # that describes a box; leading with the smaller thread number would
    # understate the engine by whatever the interpreter's own ceiling costs.
    phead = procs.headline() if procs is not None else None
    if phead is not None and procs.workers:
        last = len(procs.workers) - 1
        ours = phead.hyperdjango.renders_per_sec[last]
        figures.append(
            R.figure(
                _value(ours, "/s"),
                f"Peak, {procs.workers[last]} processes",
                f"{phead.label.lower()} — {_value(phead.ahead_by(last), 'x')} the "
                f"reference.",
            )
        )

    head = scaling.headline() if scaling is not None else None
    if head is not None and scaling.threads:
        last = len(scaling.threads) - 1
        ours = head.hyperdjango.renders_per_sec[last]
        figures.append(
            R.figure(
                _value(ours, "/s"),
                f"Threads, {scaling.threads[last]} in one process",
                f"{head.label.lower()} — {_value(head.ahead_by(last), 'x')} the "
                f"reference.",
            )
        )

    if corpus.compiles:
        figures.append(
            R.figure(
                _value(median([c.ratio for c in corpus.compiles]), "x"),
                "Compile speedup",
                f"{_value(median([c.hd_per_sec for c in corpus.compiles]))} vs "
                f"{_value(median([c.hf_per_sec for c in corpus.compiles]))} "
                f"compiles/sec.",
            )
        )

    ordered = sorted(summaries, key=lambda s: s.hf_median_micros)
    tables = [
        R.table(
            "Where the advantage comes from",
            [
                "Input shape",
                "Templates",
                "HyperDjango (µs)",
                "Jinja2 (µs)",
                "HyperDjango 8t (renders/s)",
                "Jinja2 8t (renders/s)",
                "Speedup",
            ],
            _rows(
                [s.label for s in ordered],
                [f"{s.templates:,}" for s in ordered],
                _column([s.hd_median_micros for s in ordered]),
                _column([s.hf_median_micros for s in ordered]),
                # FULL concurrent throughput for BOTH engines, not the
                # single-thread reciprocal of the latency beside it. The
                # advantage this table exists to show is what a machine
                # delivers, and it is a comparison: one engine's number
                # without the other's makes the reader reconstruct the missing
                # side from the speedup.
                [
                    _value(_concurrent_rps(scaling, s.scenario))
                    if _concurrent_rps(scaling, s.scenario)
                    else "—"
                    for s in ordered
                ],
                [
                    _value(_concurrent_rps(scaling, s.scenario, "jinja2"))
                    if _concurrent_rps(scaling, s.scenario, "jinja2")
                    else "—"
                    for s in ordered
                ],
                _column([s.median_ratio for s in ordered], "x"),
            ),
            note="Latency is the median per render across every template that "
            "renders the shape identically on both engines; renders/sec "
            "is measured concurrent throughput across 8 threads in one "
            "process, for each engine. The thread table below breaks out "
            "1/2/4/8. Ordered by what the shape costs the reference "
            "engine.",
            emphasis=6,
        ),
    ]
    if corpus.compiles:
        rows = sorted(corpus.compiles, key=lambda c: c.hf_micros)
        tables.append(
            R.table(
                "Compiling a cold template",
                [
                    "Corpus",
                    "HyperDjango (µs)",
                    "Jinja2 (µs)",
                    "HyperDjango (compiles/s)",
                    "Jinja2 (compiles/s)",
                    "Speedup",
                ],
                _rows(
                    [f"{len(rows):,} templates (median)"],
                    _column([median([c.hd_micros for c in rows])]),
                    _column([median([c.hf_micros for c in rows])]),
                    _column([median([c.hd_per_sec for c in rows])]),
                    # BOTH sides, always: the page exists to compare, and a table
                    # showing one engine's throughput makes the reader compute the
                    # other's from the speedup — or suspect it was hidden.
                    _column([median([c.hf_per_sec for c in rows])]),
                    _column([median([c.ratio for c in rows])], "x"),
                ),
                note="Measured once per template — compiling does not depend on "
                "the input. A first-request cost, paid again whenever a "
                "process starts cold.",
                emphasis=5,
            )
        )
    if scaling is not None and scaling.per_scenario:
        last = len(scaling.threads) - 1
        # Both engines' ABSOLUTE numbers at every count. The comparison is the
        # entire point of the page, and a table carrying one engine plus an
        # "ahead by" makes the reader reconstruct the other side — or wonder
        # what the omission was covering.
        tables.append(
            R.table(
                f"Concurrent throughput at {scaling.threads[last]} threads",
                ["Input shape"]
                + [f"HyperDjango {n}t" for n in scaling.threads]
                + [f"Jinja2 {n}t" for n in scaling.threads]
                + ["Ahead by"],
                _rows(
                    [s.label for s in scaling.per_scenario],
                    *[
                        _column(
                            [
                                s.hyperdjango.renders_per_sec[i]
                                for s in scaling.per_scenario
                            ]
                        )
                        for i in range(len(scaling.threads))
                    ],
                    *[
                        _column(
                            [s.jinja2.renders_per_sec[i] for s in scaling.per_scenario]
                        )
                        for i in range(len(scaling.threads))
                    ],
                    _column([s.ahead_by(last) for s in scaling.per_scenario], "x"),
                ),
                note=f"Renders per second across all threads, per input shape — a "
                f"four-message exchange and a 129-message conversation differ "
                f"by more than an order of magnitude in cost, so one figure "
                f"describes neither. A control touching no shared state "
                f"reaches {scaling.control_speedups[last]:.2f}x on this "
                f"machine, which is what makes these attributable.",
                emphasis=2 * len(scaling.threads) + 1,
            )
        )
    if procs is not None and procs.per_scenario:
        last = len(procs.workers) - 1
        tables.append(
            R.table(
                f"Process fan-out at {procs.workers[last]} workers",
                ["Input shape"]
                + [f"HyperDjango {n}w" for n in procs.workers]
                + [f"Jinja2 {n}w" for n in procs.workers]
                + ["Ahead by"],
                _rows(
                    [s.label for s in procs.per_scenario],
                    *[
                        _column(
                            [
                                s.hyperdjango.renders_per_sec[i]
                                for s in procs.per_scenario
                            ]
                        )
                        for i in range(len(procs.workers))
                    ],
                    *[
                        _column(
                            [s.jinja2.renders_per_sec[i] for s in procs.per_scenario]
                        )
                        for i in range(len(procs.workers))
                    ],
                    _column([s.ahead_by(last) for s in procs.per_scenario], "x"),
                ),
                note="Independent interpreters, which is what a serving fleet "
                "actually runs. Each worker times its own window, so no "
                "interpreter startup lands in the throughput. Processes share "
                "no allocator and no reference counts, so where these exceed "
                "the thread figures the remaining ceiling is the interpreter "
                "rather than the engine.",
                emphasis=2 * len(procs.workers) + 1,
            )
        )

    return R.summary(
        headline=f"{templates} model chat templates x {len(ordered)} input "
        f"shapes, {n:,} measured pairs. Every pair renders "
        f"byte-identical output on both engines before it is timed.",
        figures=figures,
        tables=tables,
    )


def build_template_suite(
    corpus: CorpusResult,
    summaries: list[ScenarioSummary],
    scaling: ScalingComparison | None,
    interpreter: str = "",
    procs: ProcessComparison | None = None,
) -> dict:
    """One core suite block from the measurements."""
    sweeps = {
        "scenario": _scenario_sweep(summaries),
        "output_size": _output_size_sweep(corpus),
        "per_template": _per_template_sweep(corpus),
    }
    compile_sweep = _compile_sweep(corpus)
    if compile_sweep:
        sweeps["compile"] = compile_sweep
    if scaling is not None:
        sweeps["threads"] = _threads_sweep(scaling)
    if procs is not None and procs.per_scenario:
        sweeps["processes"] = _processes_sweep(procs)

    measured = {m.template for m in corpus.measurements}
    return R.suite(
        key="templates",
        label="Chat templates",
        variants=["hyperdjango", "jinja2", "control"],
        metrics=_METRICS,
        sweeps=sweeps,
        colors=_PALETTE,
        configs={
            "hyperdjango": {
                "engine": "native Zig, sandboxed, trim_blocks + lstrip_blocks",
                "templates": len(measured),
                "scenarios": len(SCENARIOS),
            },
            "jinja2": {
                "engine": "ImmutableSandboxedEnvironment, as transformers "
                "configures it",
                "templates": len(measured),
                "scenarios": len(SCENARIOS),
            },
        },
        interpreter=interpreter,
        summary=_summary(corpus, summaries, procs, scaling),
        note=f"{len(measured)} model chat templates x {len(SCENARIOS)} input "
        f"shapes. Every measured pair renders BYTE-IDENTICAL output on "
        f"both engines; a pair that does not is excluded rather than "
        f"timed.",
    )
