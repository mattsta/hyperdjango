"""
Does `format` evaluate its arguments, or only look them up?

`{{ "%.4f"|format(log.cost_cents / 10000) }}` is a currency column rendered as
dollars, and it is the shape that matters: the argument is an EXPRESSION, not a
name. A filter argument resolver that handles literals and paths but not
arithmetic turns that into an undefined value, and an undefined value handed to
a numeric specifier does not render as a blank — it raises
`TypeError: must be real number, not str`, which reaches the user as a 500.

The failure is invisible until there is a row to render: the enclosing loop has
no iterations while the table is empty, so the page is fine right up to the
moment it has something to show.

Compared against Jinja2, which is the definition of what `%` formatting in a
template means.

    uv run --no-sync python scripts/test_template_format_filter.py
"""

# hyper-test: unit

import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import jinja2  # noqa: E402

from hyperdjango.templating import TemplateEngine  # noqa: E402


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    source: str
    context: tuple[tuple[str, object], ...] = ()


@dataclass(frozen=True, slots=True)
class Row:
    """A stand-in for the model instance a real template iterates over."""

    cost_cents: int
    input_tokens: int


CASES: tuple[Case, ...] = (
    Case("a literal argument", '{{ "%.4f"|format(1.5) }}'),
    Case("an integer literal", '{{ "%d"|format(42) }}'),
    Case("a plain name", '{{ "%s"|format(who) }}', (("who", "world"),)),
    Case(
        "an attribute path",
        '{{ "%d"|format(row.cost_cents) }}',
        (("row", Row(12345, 7)),),
    ),
    # The shape that produced the 500.
    Case(
        "arithmetic on an attribute",
        '{{ "%.4f"|format(row.cost_cents / 10000) }}',
        (("row", Row(12345, 7)),),
    ),
    Case(
        "arithmetic on two attributes",
        '{{ "%d"|format(row.cost_cents + row.input_tokens) }}',
        (("row", Row(12345, 7)),),
    ),
    Case("arithmetic on a plain name", '{{ "%.2f"|format(n / 4) }}', (("n", 10),)),
    Case("multiplication", '{{ "%d"|format(n * 3) }}', (("n", 10),)),
    Case("subtraction with a literal", '{{ "%d"|format(n - 1) }}', (("n", 10),)),
    Case(
        "two computed arguments",
        '{{ "%d/%d"|format(a * 2, b + 1) }}',
        (("a", 3), ("b", 4)),
    ),
    Case("a subscript argument", '{{ "%s"|format(d["k"]) }}', (("d", {"k": "v"}),)),
    Case("a filtered argument", '{{ "%s"|format(name|upper) }}', (("name", "ada"),)),
    Case(
        "a parenthesised expression",
        '{{ "%d"|format((a + b) * 2) }}',
        (("a", 1), ("b", 2)),
    ),
    Case("a string argument with a space", '{{ "%s!"|format("hello world") }}'),
    Case(
        "percent literal alongside a specifier",
        '{{ "100%% of %d"|format(n) }}',
        (("n", 5),),
    ),
    # Probes that separate "the arithmetic is broken" from "the single
    # filter-argument path is broken". They are not about `format` at all.
    Case("arithmetic on its own", "{{ n * 3 }}", (("n", 10),)),
    Case(
        "arithmetic bound through set",
        "{% set v = n * 3 %}{{ '%d'|format(v) }}",
        (("n", 10),),
    ),
    Case(
        "arithmetic as a single arg to another filter",
        "{{ items|join(sep * 2) }}",
        (("items", ["a", "b"]), ("sep", "-")),
    ),
    Case(
        "arithmetic as a single arg to round",
        "{{ (n / 3)|round(1 + 1) }}",
        (("n", 10),),
    ),
)


@dataclass(slots=True)
class Report:
    total: int = 0
    failures: list[str] = field(default_factory=list)

    def check(self, name: str, ok: bool, detail: str = "") -> None:
        self.total += 1
        if ok:
            print(f"  [ok  ] {name}")
            return
        print(f"  [FAIL] {name}{': ' + detail if detail else ''}")
        self.failures.append(name)


def _outcome(render) -> tuple[str, str]:
    try:
        return ("ok", render())
    except Exception as exc:  # noqa: BLE001 - a refusal is an outcome
        return ("raised", type(exc).__name__)


def main() -> int:
    # `--verbose` prints the outcome pair for the cases that AGREE too. When a
    # fix moves some cases and not others, the ones that already passed are
    # what say which code path each case is taking.
    verbose = "--verbose" in sys.argv
    report = Report()
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    env = jinja2.Environment(autoescape=False)

    for case in CASES:
        ctx = dict(case.context)
        ours = _outcome(lambda: engine.render_string(case.source, dict(ctx)))
        theirs = _outcome(lambda: env.from_string(case.source).render(**ctx))
        # Both raising is agreement — a template asking for the impossible is
        # entitled to be refused, as long as both engines refuse it.
        agree = ours == theirs or (ours[0] == "raised" and theirs[0] == "raised")
        report.check(case.name, agree, f"ours={ours!r} reference={theirs!r}")
        if agree and verbose:
            print(f"          ours={ours!r} reference={theirs!r}")

    print(f"\n{'=' * 66}")
    print(f"{report.total - len(report.failures)}/{report.total} passed")
    if report.failures:
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
