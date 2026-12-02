"""
Which templates scale across threads, and what do the bad ones have in common?

Two templates from the same corpus behaved completely differently: one reached
5.76x on eight threads, another 0.96x. Chasing a single template found real
bugs, but it cannot say whether a fix generalises or whether some other
construct has the same problem — and template shape demonstrably drives this,
so one sample is not coverage.

This measures thread scaling for MANY corpus templates and then reports which
constructs separate the ones that scale from the ones that do not, the same way
`correlate_compile_leak.py` found the slicing bug: split the population, count
constructs on each side, and let the difference name the suspect.

A template that scales poorly is not automatically a bug — a very cheap render
is dominated by per-call overhead and cannot scale — so the per-render cost is
reported alongside, and the correlation is drawn over templates of comparable
weight.

There are two populations to split. The corpus is one, and it needs the fetched
chat templates; `--constructs` is the other and needs nothing, because the
templates are written here. It measures the registry scaling workload's own
template and then every construct inside it on its own — the bare loop, each
filter, each kind of member access, the test, the boolean expression, the `if`,
concatenation, and the same output node with autoescape off and on. A compound
template can only report that it is slow; a table of isolated constructs
measured against one control says which part is, and a construct at the same
fraction of control as the compound is the one carrying it.

Usage:
    uv run --no-sync python scripts/bench_template_scaling_matrix.py
    uv run --no-sync python scripts/bench_template_scaling_matrix.py --limit 12 --threads 4
    uv run --no-sync python scripts/bench_template_scaling_matrix.py --constructs \
        --thread-counts 1,8,24
"""

import argparse
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from _render_worker import build_context, load_source  # noqa: E402
from _scaling import measure_control, measure_scaling  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _pin_object,
    _template_alias,
    _template_compile,
    _template_render,
)

from hyperdjango.templating import TemplateEngine  # noqa: E402

CORPUS = HERE.parent / "benchmarks" / "chat_templates" / "templates_top"

TAG_RE = re.compile(r"\{%-?\s*(\w+)")
FILTER_RE = re.compile(r"\|\s*(\w+)")
# The BODY of a tag — `{{ ... }}` or `{% ... %}` — and nothing else.
TAG_BODY_RE = re.compile(r"\{\{(.*?)\}\}|\{%(.*?)%\}", re.DOTALL)
# A quoted string inside one, which may contain anything at all.
STRING_RE = re.compile(r"'[^']*'|\"[^\"]*\"")


@dataclass(frozen=True, slots=True)
class TemplateResult:
    name: str
    single_rate: float
    speedup: float
    source_bytes: int
    # Speedup at each thread count measured, in ascending order. One number is
    # a point; the curve is what says whether a template stops scaling early or
    # never started.
    curve: tuple[tuple[int, float], ...] = ()

    @property
    def micros_per_render(self) -> float:
        return 1e6 / self.single_rate if self.single_rate > 0 else 0.0


@dataclass(frozen=True, slots=True)
class Construct:
    """One template construct, isolated so its scaling is its own.

    `autoescape` is part of the construct: the escape path runs per output
    node, and the registry workload renders with it ON while every corpus
    measurement here has it off, so a row that does not carry the setting
    cannot be compared with either.
    """

    name: str
    source: str
    autoescape: bool = False


@dataclass(frozen=True, slots=True)
class Row:
    """An attribute-access context leaf, so dict and object access split."""

    name: str
    price: float


# The registry workload's template, and every construct inside it on its own.
#
# The point of the split is that the workload is a compound: a twenty-item loop
# carrying six filters, a test, a boolean expression, two kinds of member
# access and autoescape, all at once. A compound row can only say "slow"; these
# say which part. Every loop-carrying row does the same twenty iterations so
# the rows are comparable to each other and to `registry`, and `loop_only` is
# the loop with nothing in it — the control the ledger says nobody measured.
_REGISTRY_SOURCE = """\
<ul>
{% for item in items %}
  <li class="{{ loop.index is divisibleby(2) and 'even' or 'odd' }}">
    {{ item.name|upper }} — {{ item.price|round(2) }}
    {% if item.tags %}[{{ item.tags|join(', ') }}]{% endif %}
  </li>
{% endfor %}
</ul>
<p>{{ items|length }} items for {{ user.name|default('guest') }}</p>
"""

CONSTRUCTS: tuple[Construct, ...] = (
    Construct("registry", _REGISTRY_SOURCE, autoescape=True),
    Construct("registry_noescape", _REGISTRY_SOURCE),
    Construct("static_text", "<ul>" + ("x" * 60) + "</ul>"),
    Construct("loop_only", "{% for item in items %}x{% endfor %}"),
    Construct("loop_index", "{% for item in items %}{{ loop.index }}{% endfor %}"),
    Construct("var_dict_member", "{% for item in items %}{{ item.name }}{% endfor %}"),
    Construct("var_object_member", "{% for row in rows %}{{ row.name }}{% endfor %}"),
    Construct(
        "var_dict_subscript",
        "{% for item in items %}{{ item['name'] }}{% endfor %}",
    ),
    Construct(
        "filter_upper", "{% for item in items %}{{ item.name|upper }}{% endfor %}"
    ),
    Construct(
        "filter_round", "{% for item in items %}{{ item.price|round(2) }}{% endfor %}"
    ),
    Construct(
        "filter_join", "{% for item in items %}{{ item.tags|join(', ') }}{% endfor %}"
    ),
    Construct(
        "filter_length", "{% for item in items %}{{ item.tags|length }}{% endfor %}"
    ),
    # The two filters that reached into Python for a module per application.
    # `tojson` serialises one small dict per iteration; `groupby` runs once
    # over the whole twenty-item list, which is how a template uses it.
    Construct("filter_tojson", "{% for item in items %}{{ item|tojson }}{% endfor %}"),
    Construct(
        "filter_groupby",
        "{% for g in items|groupby('kind') %}{{ g.grouper }}{% endfor %}",
    ),
    Construct(
        "filter_default",
        "{% for item in items %}{{ item.missing|default('guest') }}{% endfor %}",
    ),
    Construct(
        "test_divisibleby",
        "{% for item in items %}{{ loop.index is divisibleby(2) }}{% endfor %}",
    ),
    Construct(
        "bool_expr",
        "{% for item in items %}"
        "{{ loop.index is divisibleby(2) and 'even' or 'odd' }}"
        "{% endfor %}",
    ),
    Construct(
        "if_tag", "{% for item in items %}{% if item.tags %}y{% endif %}{% endfor %}"
    ),
    Construct("concat", "{% for item in items %}{{ 'a' ~ item.name }}{% endfor %}"),
    Construct("autoescape_off", "{% for item in items %}{{ item.name }}{% endfor %}"),
    Construct(
        "autoescape_on",
        "{% for item in items %}{{ item.name }}{% endfor %}",
        autoescape=True,
    ),
)


def construct_context() -> dict[str, object]:
    """The registry workload's context, every leaf built by the calling thread.

    Strings are built here rather than referenced from module scope: a shared
    string read per loop iteration touches a reference count every core is
    writing to, which measures the fixture instead of the engine.
    """
    return {
        "items": [
            {
                "name": f"item-{i}",
                "price": i * 1.25,
                "tags": ["a", "b"] if i % 3 else [],
                # Four repeating values, so `groupby` has groups to build
                # rather than one group per item.
                "kind": "abcd"[i % 4],
            }
            for i in range(20)
        ],
        "rows": [Row(name=f"item-{i}", price=i * 1.25) for i in range(20)],
        "user": {"name": "alice"},
    }


def measure_construct(
    construct: Construct, thread_counts: tuple[int, ...], seconds: float
) -> TemplateResult | None:
    """One construct's scaling at every thread count, through the real engine.

    Rendered through `engine.render_string` rather than the raw native call:
    that is the entry point the registry workload measures and the one an
    application uses, so a difference found here is a difference production
    sees.
    """
    engine = TemplateEngine(autoescape=construct.autoescape, auto_reload=False)
    engine.render_string(construct.source, construct_context())

    def make_work(_index: int):
        render_string = engine.render_string
        source = construct.source
        ctx = construct_context()

        def work(_i: int) -> None:
            render_string(source, ctx)

        return work

    result = measure_scaling(
        make_work, thread_counts, seconds, label=construct.name, repeats=2
    )
    if result.baseline <= 0:
        return None
    return TemplateResult(
        name=construct.name,
        single_rate=result.baseline,
        speedup=result.speedup_at(thread_counts[-1]),
        source_bytes=len(construct.source),
        curve=tuple((n, result.speedup_at(n)) for n in thread_counts),
    )


def run_constructs(counts: tuple[int, ...], seconds: float) -> int:
    """The construct matrix: every row measured against the same control."""
    control = measure_control(threads=counts, seconds=seconds)
    ceiling = "  ".join(f"{n}t {control.speedup_at(n):.2f}x" for n in counts[1:])
    print(
        f"{len(CONSTRUCTS)} constructs | threads {list(counts)} | control {ceiling}\n"
    )
    header = f"{'construct':<22}{'us/render':>11}{'1t rend/s':>12}"
    header += "".join(f"{str(n) + 't':>9}" for n in counts[1:])
    header += "".join(f"{'%ctl' + str(n) + 't':>10}" for n in counts[1:])
    print(header)
    for construct in CONSTRUCTS:
        got = measure_construct(construct, counts, seconds)
        if got is None:
            print(f"{construct.name[:20]:<22}{'SKIP (render failed)':>32}")
            continue
        row = (
            f"{got.name[:20]:<22}{got.micros_per_render:>11.1f}"
            f"{got.single_rate:>12,.0f}"
        )
        row += "".join(f"{s:>8.2f}x" for n, s in got.curve if n != 1)
        row += "".join(
            f"{100.0 * s / control.speedup_at(n):>9.0f}%"
            for n, s in got.curve
            if n != 1
        )
        print(row)
    return 0


def constructs(source: str) -> set[str]:
    """Which Jinja constructs a template uses.

    Filters are looked for INSIDE tag bodies only, with string literals
    removed. A chat template's text is full of `<|channel|>`, `<|im_start|>`
    and `<|tool_call|>` — control tokens for the model, not template syntax —
    and scanning the whole source for `|word` reported every one of them as a
    filter. The correlation this feeds then named `filter:channel` and
    `filter:im_start` among the constructs that separate templates which scale
    from those which do not, which is a suspect list made of noise.
    """
    found = {f"tag:{m}" for m in TAG_RE.findall(source)}
    for output_body, block_body in TAG_BODY_RE.findall(source):
        body = STRING_RE.sub("", output_body or block_body)
        found |= {f"filter:{m}" for m in FILTER_RE.findall(body)}
    return found


def measure_template(
    name: str, thread_counts: tuple[int, ...], seconds: float
) -> TemplateResult | None:
    """One template's scaling at EVERY thread count, in one pass.

    Every count is measured against the same warm engine and the same pinned
    template, so the curve is internally comparable — measuring 1 and 8 in
    separate runs would let a frequency change between them read as scaling.
    """
    threads = thread_counts[-1]
    source = load_source(name)
    engine = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )
    engine.render_string("warm", {})
    try:
        owner = _template_compile(source, "<matrix>")
        _pin_object(owner)
        _template_render(owner, build_context(dict(engine._globals)))
    except Exception:
        return None

    def make_work(_index: int):
        # Runs on the worker thread, and this first line is why it matters:
        # undefined mode, the sandbox, autoescape, the safety limits, the
        # delimiters and the loader reach thread-local state only through an
        # engine render, and the loop below calls `_template_render` directly.
        # Without it a worker holds the defaults for all of them and measures a
        # configuration the corpus does not validate. Block trimming is the
        # exception — compiled in, so it travels with the template. See
        # `scripts/test_render_thread_config.py`.
        engine.render_string("warm", {})
        # A private handle and a private context per thread, which is what the
        # engine hands out; anything shared here would be measured instead of
        # the template.
        handle = _template_alias(owner)
        ctx = build_context(dict(engine._globals))
        render = _template_render

        def work(_i: int) -> None:
            render(handle, ctx)

        return work

    result = measure_scaling(make_work, thread_counts, seconds, label=name, repeats=2)
    return TemplateResult(
        name=name,
        single_rate=result.baseline,
        speedup=result.speedup_at(threads),
        source_bytes=len(source),
        curve=tuple((n, result.speedup_at(n)) for n in thread_counts),
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="templates to measure, largest first; 0 for all",
    )
    parser.add_argument("--threads", type=int, default=8)
    parser.add_argument(
        "--thread-counts",
        default="",
        help="comma-separated counts for the full N-by-Y "
        "matrix, e.g. 1,2,4,8. Default measures 1 and "
        "--threads only, which is a point rather than a "
        "curve",
    )
    parser.add_argument("--seconds", type=float, default=0.4)
    parser.add_argument(
        "--constructs",
        action="store_true",
        help="measure the isolated construct table instead of the "
        "corpus: the registry workload's template and every "
        "construct inside it on its own, so a bad row names a "
        "construct rather than a template. Needs no corpus",
    )
    args = parser.parse_args()

    # SERIAL by construction, unlike every other corpus walk here: this
    # measures how N threads scale, which needs the machine to itself. Running
    # templates concurrently would have them measure each other.
    if args.thread_counts:
        counts = tuple(sorted({int(x) for x in args.thread_counts.split(",")}))
    else:
        counts = (1, args.threads)
    if counts[0] != 1:
        counts = (1,) + counts

    if args.constructs:
        return run_constructs(counts, args.seconds)

    paths = sorted(CORPUS.glob("*.jinja"), key=lambda p: -p.stat().st_size)
    if args.limit:
        paths = paths[: args.limit]
    if not paths:
        print(f"no templates in {CORPUS}")
        return 1

    control = measure_control(threads=counts, seconds=args.seconds)
    ceiling = control.speedup_at(counts[-1])
    print(
        f"{len(paths)} templates | threads {list(counts)} | "
        f"control ceiling {ceiling:.2f}x at {counts[-1]}\n"
    )
    header = f"{'template':<44}{'us/render':>11}{'1t rend/s':>12}"
    header += "".join(f"{str(n) + 't':>8}" for n in counts[1:])
    print(header)

    results: list[TemplateResult] = []
    for path in paths:
        got = measure_template(path.stem, counts, args.seconds)
        if got is None:
            print(f"{path.stem[:42]:<44}{'SKIP (render failed)':>32}")
            continue
        results.append(got)
        row = (
            f"{got.name[:42]:<44}{got.micros_per_render:>11.1f}"
            f"{got.single_rate:>12,.0f}"
        )
        row += "".join(f"{speedup:>7.2f}x" for n, speedup in got.curve if n != 1)
        print(row)

    if len(results) < 4:
        print("\ntoo few templates to correlate")
        return 0

    ranked = sorted(results, key=lambda r: r.speedup)
    half = len(ranked) // 2
    worst, best = ranked[:half], ranked[half:]
    print(f"\n{'=' * 76}")
    print(
        f"worst half {worst[0].speedup:.2f}x-{worst[-1].speedup:.2f}x   "
        f"best half {best[0].speedup:.2f}x-{best[-1].speedup:.2f}x"
    )

    report_correlation(results)
    return 0


def report_correlation(results: list[TemplateResult]) -> None:
    """Which constructs separate the templates that scale from those that do not.

    Split by speedup alone and this answers the wrong question. A cheap render
    is dominated by per-call overhead and cannot scale whatever it contains —
    measured here at 2.1x for a 7.4 us template against 6.1x for a 27 us one —
    so the worst half is largely the FAST half, and every construct commoner in
    short templates arrives looking like a scaling suspect. The first run of
    this named `tojson`, which is mostly a fact about which templates are big.

    So render cost is controlled for rather than warned about: templates are
    banded by us/render, split into worst and best WITHIN each band, and the
    per-band differences combined. A construct only scores if it separates
    templates that cost about the same to render.
    """
    ranked_cost = sorted(results, key=lambda r: r.micros_per_render)
    band_count = max(2, min(4, len(ranked_cost) // 8))
    size = len(ranked_cost) // band_count
    bands = [ranked_cost[i * size : (i + 1) * size] for i in range(band_count)]
    bands[-1].extend(ranked_cost[band_count * size :])

    totals: Counter[str] = Counter()
    worst_seen: Counter[str] = Counter()
    best_seen: Counter[str] = Counter()
    weight = 0
    print("\ncost bands, so a construct is compared within comparable renders:")
    for band in bands:
        if len(band) < 4:
            continue
        inner = sorted(band, key=lambda r: r.speedup)
        cut = len(inner) // 2
        lo, hi = inner[:cut], inner[cut:]
        print(
            f"  {band[0].micros_per_render:>5.1f}-"
            f"{band[-1].micros_per_render:<5.1f} us  n={len(band):<3} "
            f"worst {lo[0].speedup:.2f}x-{lo[-1].speedup:.2f}x   "
            f"best {hi[0].speedup:.2f}x-{hi[-1].speedup:.2f}x"
        )
        lo_counts: Counter[str] = Counter()
        for r in lo:
            lo_counts.update(constructs(load_source(r.name)))
        hi_counts: Counter[str] = Counter()
        for r in hi:
            hi_counts.update(constructs(load_source(r.name)))
        worst_seen.update(lo_counts)
        best_seen.update(hi_counts)
        weight += 1
        for key in set(lo_counts) | set(hi_counts):
            totals[key] += lo_counts[key] / len(lo) - hi_counts[key] / len(hi)

    if not weight:
        print("  too few templates per band to correlate")
        return

    scored = sorted(((v / weight, k) for k, v in totals.items()), reverse=True)
    print(
        "\nconstructs commoner in the templates that scale WORST, at equal render cost:"
    )
    shown = 0
    for score, name in scored:
        if score <= 0.15:  # below this a single template moves the number
            break
        print(
            f"  {name:<24}{worst_seen[name]:>3} worst{best_seen[name]:>5} "
            f"best   {score:+.2f}"
        )
        shown += 1
    if not shown:
        print(
            "  none — no construct separates templates of similar cost,\n"
            "  so what looked like a scaling suspect was render cost itself."
        )


if __name__ == "__main__":
    raise SystemExit(main())
