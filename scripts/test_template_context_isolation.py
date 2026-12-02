"""
Does a render write into the caller's context dictionary?

A template assigns: `{% set reasoning_effort = 'high' %}`. The question is
where that assignment lands. If it lands in the dict the caller passed to
render, then the caller's data has been edited by the template — and every
later render that reuses the dict sees a value it never supplied.

That is not hypothetical. A concurrency benchmark rotated a set of chat
templates through one context, and one template's top-level `set` poisoned the
context for a LATER template, which then rejected the input through its own
`raise_exception` guard and killed the run. Selection had rendered each
template exactly once, in an order where the poisoning template came second,
so it passed selection and failed under measurement. Reused across requests in
a server, the same bug is cross-request contamination: request two sees what
request one's template assigned.

Jinja2 does not behave this way. `template.render(**kwargs)` builds a fresh
context from the keywords, so a template-level assignment cannot reach the
caller's mapping — and the reference is what this engine is measured against.

    uv run --no-sync python scripts/test_template_context_isolation.py

Every case asserts BOTH halves: the caller's dict is unchanged, and the
template still saw the value it assigned. A fix that isolates the context by
dropping the assignment would satisfy half of this file and break every
template in the corpus.
"""

# hyper-test: unit

import sys
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_compile,
    _template_writes_root_scope,
)

from hyperdjango.templating import TemplateEngine  # noqa: E402


@dataclass(frozen=True, slots=True)
class Case:
    """One template, and what it must and must not do to the caller's dict."""

    name: str
    source: str
    # Keys the template assigns to. None of them may appear in, or change, the
    # caller's mapping afterwards.
    writes: frozenset[str]
    context: tuple[tuple[str, object], ...] = ()
    # What the render must still produce. Isolation that loses the assignment
    # is not a fix.
    expect: str = ""


CASES: tuple[Case, ...] = (
    Case(
        "a top-level set does not reach the caller",
        "{% set effort = 'high' %}[{{ effort }}]",
        writes=frozenset({"effort"}),
        expect="[high]",
    ),
    Case(
        "a top-level set does not overwrite a caller's key",
        "{% set effort = 'high' %}[{{ effort }}]",
        writes=frozenset({"effort"}),
        context=(("effort", "low"),),
        expect="[high]",
    ),
    Case(
        "a set inside an if does not reach the caller",
        "{% if x %}{% set effort = 'high' %}{% endif %}[{{ effort }}]",
        writes=frozenset({"effort"}),
        context=(("x", 1),),
        expect="[high]",
    ),
    Case(
        "a set inside a for does not reach the caller",
        "{% for i in items %}{% set last = i %}{% endfor %}[{{ last }}]",
        writes=frozenset({"last"}),
        context=(("items", (1, 2, 3)),),
        # Jinja scopes a loop-body `set` to the iteration, so `last` is
        # undefined once the loop ends. What matters here is only that the
        # caller's dict is untouched.
        expect="[]",
    ),
    Case(
        "a namespace does not reach the caller",
        "{% set ns = namespace(v=0) %}{% for i in items %}"
        "{% set ns.v = ns.v + i %}{% endfor %}[{{ ns.v }}]",
        writes=frozenset({"ns"}),
        context=(("items", (1, 2, 3)),),
        expect="[6]",
    ),
    Case(
        "a set block does not reach the caller",
        "{% set body %}hi{% endset %}[{{ body }}]",
        writes=frozenset({"body"}),
        expect="[hi]",
    ),
    Case(
        "tuple unpacking does not reach the caller",
        "{% set a, b = 1, 2 %}[{{ a }}{{ b }}]",
        writes=frozenset({"a", "b"}),
        expect="[12]",
    ),
    Case(
        "a with block does not reach the caller",
        "{% with scoped = 5 %}[{{ scoped }}]{% endwith %}",
        writes=frozenset({"scoped"}),
        expect="[5]",
    ),
    Case(
        "a macro definition does not reach the caller",
        "{% macro greet(n) %}hi {{ n }}{% endmacro %}[{{ greet('x') }}]",
        writes=frozenset({"greet"}),
        expect="[hi x]",
    ),
    Case(
        "the loop variable does not reach the caller",
        "{% for item in items %}{{ item }}{% endfor %}",
        writes=frozenset({"item", "loop"}),
        context=(("items", (1, 2)),),
        expect="12",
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


def main() -> int:
    report = Report()
    engine = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )

    for case in CASES:
        ctx: dict[str, object] = dict(case.context)
        before = dict(ctx)
        try:
            out = engine.render_string(case.source, ctx)
        except Exception as exc:  # noqa: BLE001 - reported as the failure
            report.check(case.name, False, f"{type(exc).__name__}: {exc}")
            continue

        leaked = {
            k: ctx[k]
            for k in case.writes
            if k in ctx and (k not in before or before[k] != ctx[k])
        }
        changed = {k: (before[k], ctx[k]) for k in before if ctx.get(k) != before[k]}
        if leaked or changed:
            detail = []
            if leaked:
                detail.append(f"template wrote {leaked} into the caller's dict")
            if changed:
                detail.append(f"caller's values changed: {changed}")
            report.check(case.name, False, "; ".join(detail))
            continue
        report.check(
            case.name, out == case.expect, f"rendered {out!r}, expected {case.expect!r}"
        )

    # The failure that started this: two templates, one context, rendered in
    # sequence. The second must not see what the first assigned.
    poisoner = "{% set reasoning_effort = 'high' %}"
    reader = "[{{ reasoning_effort | default('xhigh') }}]"
    shared: dict[str, object] = {}
    engine.render_string(poisoner, shared)
    second = engine.render_string(reader, shared)
    report.check(
        "one template's set is invisible to the next render",
        second == "[xhigh]",
        f"the second render saw {second!r}, so the first render's assignment "
        f"survived into it",
    )

    # The scan that decides WHO pays. Isolation could be had by copying for
    # every template, and that would satisfy every case above while charging
    # the cost to templates that cannot reach the caller's dict — so the
    # negative cases matter as much as the positive ones.
    for source, expected, why in (
        ("{{ x }}", False, "a plain output"),
        ("{% for i in xs %}{{ i }}{% endfor %}", False, "a loop"),
        (
            "{% for i in xs %}{% set y = i %}{{ y }}{% endfor %}",
            False,
            "a loop-body set, which is iteration-scoped",
        ),
        (
            "{% with a = 1 %}{{ a }}{% endwith %}",
            False,
            "a with block, which has its own scope",
        ),
        (
            "{% macro m() %}{% set a = 1 %}{% endmacro %}",
            False,
            "a macro body, which is not rendered where it is defined",
        ),
        ("{% set a = 1 %}", True, "a top-level set"),
        (
            "{% if c %}{% set a = 1 %}{% endif %}",
            True,
            "a set inside an if, which shares the scope",
        ),
        ("{% set a %}b{% endset %}", True, "a set block"),
        (
            "{% for i in xs %}{% else %}{% set a = 1 %}{% endfor %}",
            True,
            "a set in a for-else, which renders with the enclosing scope",
        ),
    ):
        handle = _template_compile(source, "<scan>")
        got = _template_writes_root_scope(handle)
        report.check(
            f"the scan says {'writes' if expected else 'does not write'}: {why}",
            got == expected,
            f"got {got} for {source!r}",
        )

    print(f"\n{'=' * 66}")
    print(f"{report.total - len(report.failures)}/{report.total} passed")
    if report.failures:
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
