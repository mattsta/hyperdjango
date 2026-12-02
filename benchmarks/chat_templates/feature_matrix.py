"""
Jinja2 feature matrix: which constructs real AI chat templates need, and
which the HyperDjango engine supports.

The compatibility probe reports whole templates as pass/fail, which is the
right top-line number but useless for planning work -- an 8 KB template that
fails to compile tells you nothing about WHICH construct broke it. This module
tests one construct per row, so the failures ARE the backlog.

Every snippet here was taken from a construct that actually appears in the
downloaded templates. Nothing is hypothetical: if a row fails, some shipped
model template will not render.

Each row is rendered by both engines with the same context and compared:

  ok      byte-identical output
  DIFF    both rendered, different bytes (a semantics bug, usually worse than
          an outright failure because it is silent)
  FAIL    HyperDjango could not compile or render it (the feature gap)

Usage:
    uv run --no-sync python benchmarks/chat_templates/feature_matrix.py
    uv run --no-sync python benchmarks/chat_templates/feature_matrix.py --verbose
"""

import argparse
import sys
from dataclasses import dataclass, field
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template, render  # noqa: E402

from hyperdjango.templating import TemplateEngine  # noqa: E402


@dataclass(slots=True, frozen=True)
class Feature:
    """One construct, its snippet, and the context it needs."""

    group: str
    name: str
    source: str
    context: dict[str, object] = field(default_factory=dict)
    note: str = ""


# A message shape mirroring what chat templates actually receive.
_MSGS: list[dict[str, object]] = [
    {"role": "system", "content": "sys"},
    {"role": "user", "content": "hello"},
    {
        "role": "assistant",
        "content": "hi",
        "tool_calls": [{"function": {"name": "f", "arguments": {"a": 1}}}],
    },
]
_PARTS: list[dict[str, str]] = [
    {"type": "text", "text": "one"},
    {"type": "image", "image": "u"},
]
_CTX: dict[str, object] = {"messages": _MSGS, "parts": _PARTS, "n": 3, "s": "AbC"}

FEATURES: tuple[Feature, ...] = (
    # -- whitespace control ------------------------------------------------
    Feature(
        "whitespace", "{%- -%} trim both", "A\n{%- if true -%}\nB\n{%- endif -%}\nC"
    ),
    Feature("whitespace", "{{- }} left trim", "A\n  {{- 'B' }}"),
    Feature("whitespace", "{{ -}} right trim", "{{ 'B' -}}  \nC"),
    Feature(
        "whitespace", "trim_blocks+lstrip_blocks", "  {% if true %}\nX\n  {% endif %}\n"
    ),
    # -- namespace: how templates carry state across loop scopes -----------
    Feature(
        "namespace",
        "namespace() create+read",
        "{% set ns = namespace(v=0) %}{{ ns.v }}",
    ),
    Feature(
        "namespace",
        "namespace mutate in loop",
        "{% set ns = namespace(v=0) %}{% for i in [1,2,3] %}{% set ns.v = ns.v + i %}{% endfor %}{{ ns.v }}",
    ),
    # -- macros ------------------------------------------------------------
    Feature(
        "macro",
        "macro define+call",
        "{% macro m(x) %}<{{ x }}>{% endmacro %}{{ m('a') }}",
    ),
    Feature(
        "macro",
        "macro default arg",
        "{% macro m(x, y=1) %}{{ x }}{{ y }}{% endmacro %}{{ m('a') }}",
    ),
    Feature(
        "macro",
        "macro kwarg call",
        "{% macro m(x, y=1) %}{{ x }}{{ y }}{% endmacro %}{{ m('a', y=9) }}",
    ),
    # A macro used as a VALUE, not just emitted. Templates build a system
    # prompt by assigning `parse_content(...)` into a namespace field, so a
    # macro that renders inline but yields nothing when assigned silently
    # blanks the whole prompt.
    Feature(
        "macro",
        "macro call in set",
        "{% macro m(x) %}<{{ x }}>{% endmacro %}{% set r = m('a') %}{{ r }}",
    ),
    Feature(
        "macro",
        "macro call into ns attr",
        "{% macro m(x) %}<{{ x }}>{% endmacro %}{% set ns = namespace(v='') %}"
        "{% set ns.v = m('a') %}{{ ns.v }}",
    ),
    Feature(
        "macro",
        "macro call, subscript arg, into ns",
        "{% macro m(x) %}<{{ x }}>{% endmacro %}{% set ns = namespace(v='') %}"
        '{% set ns.v = m(messages[0]["content"]) %}{{ ns.v }}',
        _CTX,
    ),
    Feature(
        "macro",
        "macro with is-string branch into ns",
        "{% macro m(c) %}{% if c is string %}{{ c }}{% else %}X{% endif %}{% endmacro %}"
        "{% set ns = namespace(v='') %}{% set ns.v = m(messages[0].content) %}{{ ns.v }}",
        _CTX,
    ),
    Feature(
        "macro",
        "ns set via macro inside nested if",
        "{% macro m(c) %}{{ c }}{% endmacro %}{% set ns = namespace(v='') %}"
        '{% if messages %}{% if messages[0].get("content") %}'
        '{% set ns.v = m(messages[0]["content"]) %}{% endif %}{% endif %}'
        "{% if ns.v %}[{{ ns.v }}]{% endif %}",
        _CTX,
    ),
    Feature("macro", "get() double-quoted key", '{{ messages[0].get("role") }}', _CTX),
    Feature(
        "macro",
        "macro call concatenated",
        "{% macro m(x) %}<{{ x }}>{% endmacro %}{{ 'p' ~ m('a') }}",
    ),
    # A macro DEFINED INSIDE a conditional. Templates guard their tool-
    # rendering helpers with `{% if tools %}`, so a registry that only sees
    # top-level macros leaves the call resolving to nothing and the whole
    # tools block renders empty.
    Feature(
        "macro",
        "macro defined inside if",
        "{% if true %}{% macro m(x) %}<{{ x }}>{% endmacro %}{% endif %}{{ m('a') }}",
    ),
    Feature(
        "macro",
        "macro defined inside if, called in loop",
        "{% if true %}{% macro m(x) %}[{{ x }}]{% endmacro %}{% endif %}"
        "{% for i in [1,2] %}{{ m(i) }}{% endfor %}",
    ),
    # Loop variable rebound inside a nested if, then read after the endif.
    Feature(
        "macro",
        "loop var rebound in if",
        "{% for t in parts %}{% if 'text' in t %}{% set t = t['text'] %}{% endif %}"
        "({{ t }}){% endfor %}",
        _CTX,
    ),
    Feature(
        "macro",
        "macro recursion",
        "{% macro m(n) %}{% if n > 0 %}{{ n }}{{ m(n-1) }}{% endif %}{% endmacro %}{{ m(3) }}",
    ),
    # -- is-tests used to branch on content shape --------------------------
    Feature("is-test", "is string", "{{ 'y' if s is string else 'n' }}", _CTX),
    Feature(
        "is-test", "is mapping", "{{ 'y' if messages[0] is mapping else 'n' }}", _CTX
    ),
    Feature("is-test", "is iterable", "{{ 'y' if parts is iterable else 'n' }}", _CTX),
    Feature(
        "is-test", "is not mapping", "{{ 'y' if s is not mapping else 'n' }}", _CTX
    ),
    Feature("is-test", "is none", "{{ 'y' if none is none else 'n' }}"),
    Feature("is-test", "is defined", "{{ 'y' if s is defined else 'n' }}", _CTX),
    Feature("is-test", "is undefined", "{{ 'y' if nope is undefined else 'n' }}"),
    Feature("is-test", "is number", "{{ 'y' if n is number else 'n' }}", _CTX),
    Feature("is-test", "is true", "{{ 'y' if flag is true else 'n' }}", {"flag": True}),
    Feature(
        "is-test", "is false", "{{ 'y' if flag is false else 'n' }}", {"flag": False}
    ),
    # NEGATIVE cases. Testing only that `x is mapping` is true for a dict
    # misses an implementation that answers true for everything -- which is
    # exactly what the multimodal fixture caught after the escape fix landed.
    # A content-as-list message took the `is mapping` branch and rendered
    # `content.text` instead of looping over the parts.
    Feature(
        "is-test",
        "is mapping FALSE for list",
        "{{ 'y' if parts is mapping else 'n' }}",
        _CTX,
    ),
    Feature(
        "is-test",
        "is mapping FALSE for str",
        "{{ 'y' if s is mapping else 'n' }}",
        _CTX,
    ),
    Feature(
        "is-test",
        "is string FALSE for list",
        "{{ 'y' if parts is string else 'n' }}",
        _CTX,
    ),
    Feature(
        "is-test",
        "is iterable TRUE for str",
        "{{ 'y' if s is iterable else 'n' }}",
        _CTX,
    ),
    # -- operators ---------------------------------------------------------
    # String-literal escapes. Chat templates emit their control tokens as
    # `'<|im_start|>system\n'` literals, so an unprocessed escape corrupts
    # every line boundary in the rendered prompt.
    Feature("literal", r"\n escape in literal", r"{{ 'a\nb' }}"),
    Feature("literal", r"\t escape in literal", r"{{ 'a\tb' }}"),
    Feature("literal", r"\\ escape in literal", r"{{ 'a\\b' }}"),
    Feature("literal", "double-quoted \\n", '{{ "a\\nb" }}'),
    Feature("operator", "~ concat", "{{ 'a' ~ 'b' }}"),
    Feature("operator", "~ concat with int", "{{ 'a' ~ 3 }}"),
    Feature("operator", "+ string concat", "{{ 'a' + 'b' }}"),
    # List concatenation. Templates accumulate tool-call arguments with
    # `ns.args = ns.args + [k ~ '=' ~ v]` and then join, so a `+` that does not
    # concatenate lists yields an empty argument list and renders `fn()`.
    Feature("operator", "+ list concat", "{{ ([1] + [2]) | join(',') }}"),
    Feature(
        "operator",
        "+ list accumulate in loop",
        "{% set ns = namespace(l=[]) %}{% for i in [1,2,3] %}"
        "{% set ns.l = ns.l + [i] %}{% endfor %}{{ ns.l | join(',') }}",
    ),
    Feature(
        "operator",
        "+ list accumulate from items()",
        "{% set ns = namespace(l=[]) %}{% for k, v in messages[0].items() %}"
        "{% set ns.l = ns.l + [k ~ '=' ~ (v | tojson)] %}{% endfor %}"
        "{{ ns.l | join(', ') }}",
        _CTX,
    ),
    Feature(
        "operator",
        "+ concat with ns attr",
        '{% set ns = namespace(v=\'X\') %}{{ "a" + ns.v + "b" }}',
    ),
    Feature(
        "operator",
        "+ concat three-way with escape",
        '{% set ns = namespace(v=\'X\') %}{{ "a\\n" + ns.v + "b\\n" }}',
    ),
    Feature(
        "operator",
        "ns attr truthiness",
        "{% set ns = namespace(v='') %}{% set ns.v = 'Y' %}{{ 'y' if ns.v else 'n' }}",
    ),
    Feature(
        "operator", "+ concat in tag", "{% set r = '<|turn>' + 'user' + '\\n' %}{{ r }}"
    ),
    Feature("operator", "in on dict", "{{ 'role' in messages[0] }}", _CTX),
    Feature("operator", "not in on dict", "{{ 'zz' not in messages[0] }}", _CTX),
    Feature("operator", "in on string", "{{ 'b' in 'abc' }}"),
    Feature(
        "operator",
        "in on tuple literal",
        "{{ 'y' if s in ('AbC', 'z') else 'n' }}",
        _CTX,
    ),
    Feature(
        "operator",
        "not in tuple literal",
        "{{ 'y' if s not in ('q', 'z') else 'n' }}",
        _CTX,
    ),
    Feature(
        "operator", "not(...) call form", "{{ 'y' if not(n == 9) else 'n' }}", _CTX
    ),
    Feature(
        "operator", "default() inside set", "{% set r = nope | default('d') %}{{ r }}"
    ),
    # Comparisons against an UNDEFINED name. Jinja treats undefined as a value
    # that is != anything and == nothing, so `ns.never_set != 'tool'` is true.
    # Templates gate the generation prompt on exactly that, so getting it
    # wrong silently drops the final `<|turn>model` from every prompt.
    Feature("operator", "undefined != literal", "{{ 'y' if nope != 'x' else 'n' }}"),
    Feature("operator", "undefined == literal", "{{ 'y' if nope == 'x' else 'n' }}"),
    Feature(
        "operator",
        "unset ns attr != literal",
        "{% set ns = namespace(a=1) %}{{ 'y' if ns.b != 'x' else 'n' }}",
    ),
    Feature(
        "operator",
        "unset ns attr and-chain",
        "{% set ns = namespace(a=1) %}{{ 'y' if ns.b != 'x' and ns.b != 'z' else 'n' }}",
    ),
    Feature("operator", "inline if/else", "{{ 'a' if n > 1 else 'b' }}", _CTX),
    Feature("operator", "and/or/not", "{{ (n > 1 and not false) or false }}", _CTX),
    # -- indexing and attribute access -------------------------------------
    Feature("access", "attr on dict item", "{{ messages[0].role }}", _CTX),
    Feature("access", "negative index", "{{ messages[-1].role }}", _CTX),
    Feature(
        "access",
        "slice [1:]",
        "{% for m in messages[1:] %}{{ m.role }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "access",
        "slice reverse [::-1]",
        "{% for m in messages[::-1] %}{{ m.role }}{% endfor %}",
        _CTX,
        note="Qwen3.8/Ornith walk history backwards to find the last query",
    ),
    Feature(
        "access",
        "namespace multi-kwarg",
        "{% set ns = namespace(a=1, b=2) %}{{ ns.a }}{{ ns.b }}",
    ),
    # The exact constructor shape templates use to seed a system-prompt
    # accumulator: an empty-string field plus a NEGATIVE sentinel index.
    Feature(
        "access",
        "namespace empty-str + negative kwarg",
        '{% set ns = namespace(sp="", idx=-1) %}[{{ ns.sp }}][{{ ns.idx }}]',
    ),
    Feature(
        "access",
        "namespace empty-str assigned then read",
        '{% set ns = namespace(sp="", idx=-1) %}{% set ns.sp = "S" %}'
        "{% if ns.sp %}[{{ ns.sp }}]{% endif %}",
    ),
    Feature(
        "access",
        "nested subscript",
        "{{ messages[2].tool_calls[0].function.name }}",
        _CTX,
    ),
    # COMPUTED indices. A text-folded var_path cannot hold an expression, and
    # the old fallback substituted [0] — so every look-back at the previous
    # turn silently answered about the FIRST message instead.
    Feature(
        "access",
        "computed index",
        "{% for m in messages %}{{ messages[loop.index0].role }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "access",
        "computed index arithmetic",
        "{% for m in messages %}{{ messages[loop.index0 - 1].role if not loop.first }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "access",
        "computed index in condition",
        "{% for m in messages %}"
        "{{ 'Y' if loop.index0 > 0 and messages[loop.index0 - 1].role == 'system' else 'n' }}"
        "{% endfor %}",
        _CTX,
    ),
    Feature("access", "index by variable", "{{ messages[n - 2].role }}", _CTX),
    # String-key subscripts. Templates mix `m.role` and `m["role"]` freely,
    # and the double-quoted form is the one they use in the system-prompt
    # extraction that gates the entire system block.
    Feature("access", "subscript single-quoted key", "{{ messages[0]['role'] }}", _CTX),
    Feature("access", "subscript double-quoted key", '{{ messages[0]["role"] }}', _CTX),
    Feature(
        "access",
        "subscript key compared",
        '{{ "y" if messages[0]["role"] == "system" else "n" }}',
        _CTX,
    ),
    Feature(
        "access",
        "list truthy and subscript",
        '{{ "y" if messages and messages[0]["role"] == "system" else "n" }}',
        _CTX,
    ),
    Feature("access", ".get() method", "{{ messages[0].get('role') }}", _CTX),
    Feature(
        "access",
        ".items()",
        "{% for k, v in messages[0].items() %}{{ k }}{% endfor %}",
        _CTX,
    ),
    # -- loops -------------------------------------------------------------
    Feature(
        "loop",
        "loop.index0",
        "{% for m in messages %}{{ loop.index0 }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "loop", "loop.last", "{% for m in messages %}{{ loop.last }}{% endfor %}", _CTX
    ),
    Feature(
        "loop",
        "loop.first",
        "{% for m in messages %}{{ loop.first }}{% endfor %}",
        _CTX,
    ),
    Feature("loop", "for/else", "{% for x in [] %}a{% else %}empty{% endfor %}"),
    # range() drives the backwards pre-scans templates use to find the last
    # user turn; a missing 3-arg or negative-step form makes that scan find
    # nothing and the whole turn-continuation logic silently misfires.
    Feature("loop", "range(n)", "{% for i in range(3) %}{{ i }}{% endfor %}"),
    Feature("loop", "range(a,b)", "{% for i in range(1,4) %}{{ i }}{% endfor %}"),
    Feature(
        "loop", "range(a,b,-1)", "{% for i in range(3,-1,-1) %}{{ i }}{% endfor %}"
    ),
    Feature(
        "loop",
        "range over |length",
        "{% for i in range(messages | length) %}{{ i }}{% endfor %}",
        _CTX,
    ),
    # Lookahead/lookbehind and counters. `loop.nextitem` decides whether a
    # tool-response block emits its terminator, so getting it wrong drops an
    # <|im_end|> in the middle of a rendered conversation.
    Feature(
        "loop",
        "loop.nextitem",
        "{% for m in messages %}{{ m.role }}>{{ loop.nextitem.role if not loop.last }} {% endfor %}",
        _CTX,
        note="Jinja raises on nextitem during the last iteration, hence the guard",
    ),
    Feature(
        "loop",
        "loop.previtem",
        "{% for m in messages %}{{ loop.previtem.role if not loop.first }}>{{ m.role }} {% endfor %}",
        _CTX,
        note="Jinja raises on previtem during the first iteration, hence the guard",
    ),
    Feature(
        "loop",
        "loop.length",
        "{% for m in messages %}{{ loop.length }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "loop",
        "loop.revindex",
        "{% for m in messages %}{{ loop.revindex }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "loop",
        "loop.revindex0",
        "{% for m in messages %}{{ loop.revindex0 }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "loop",
        "for ... if filter",
        "{% for m in messages if m.role != 'system' %}{{ m.role }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "loop",
        "loop.last with filter",
        "{% for m in messages if m.role != 'system' %}{{ loop.last }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "loop",
        "break (loopcontrols)",
        "{% for i in [1,2,3] %}{{ i }}{% if i == 2 %}{% break %}{% endif %}{% endfor %}",
    ),
    Feature(
        "loop",
        "continue (loopcontrols)",
        "{% for i in [1,2,3] %}{% if i == 2 %}{% continue %}{% endif %}{{ i }}{% endfor %}",
    ),
    # -- filters chat templates rely on ------------------------------------
    Feature("filter", "tojson", "{{ messages[0] | tojson }}", _CTX),
    Feature("filter", "tojson(indent=2)", "{{ messages[0] | tojson(indent=2) }}", _CTX),
    Feature("filter", "length", "{{ messages | length }}", _CTX),
    Feature("filter", "trim", "{{ '  x  ' | trim }}"),
    Feature("filter", "join", "{{ ['a','b'] | join(',') }}"),
    # Two forms because they take different code paths: a for-loop iterable
    # resolves its expression separately from a {{ }} output expression, so a
    # filter can work in one and not the other.
    Feature(
        "filter",
        "selectattr in expr",
        "{{ messages | selectattr('role', 'equalto', 'user') | list | length }}",
        _CTX,
        note="Jinja's selectattr yields a generator, hence the | list",
    ),
    Feature(
        "filter",
        "selectattr",
        "{% for m in messages | selectattr('role', 'equalto', 'user') %}{{ m.role }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "filter",
        "rejectattr",
        "{% for m in messages | rejectattr('role', 'equalto', 'user') %}{{ m.role }}{% endfor %}",
        _CTX,
    ),
    Feature(
        "filter",
        "map(attribute=)",
        "{{ messages | map(attribute='role') | join(',') }}",
        _CTX,
    ),
    Feature("filter", "default", "{{ nope | default('d') }}"),
    # A filter ARGUMENT that is itself an expression, not a literal. Templates
    # chain defaults this way to fall back through several config names:
    # `preserve_thinking | default(keep_past | default(false))`.
    Feature(
        "filter", "nested filter as arg", "{{ nope | default(other | default('d')) }}"
    ),
    Feature("filter", "expression as filter arg", "{{ nope | default(s) }}", _CTX),
    # Variants that localise WHICH half is broken: the undefined input, or the
    # non-literal argument.
    Feature("filter", "default(int) arg", "{{ nope | default(7) }}"),
    Feature("filter", "default(name) defined input", "{{ s | default(n) }}", _CTX),
    Feature(
        "filter",
        "default(name) via set",
        "{% set r = nope | default(s) %}{{ r }}",
        _CTX,
    ),
    Feature("filter", "string filter", "{{ n | string }}", _CTX),
    Feature("filter", "replace chain", r"""{{ "a'b" | replace("'", "\\'") }}"""),
    Feature(
        "filter",
        "get() compared",
        "{{ 'y' if messages[0].get('role') == 'system' else 'n' }}",
        _CTX,
    ),
    Feature("filter", "or-default then string", "{{ (nope or '') | string }}"),
    # Isolating the three root causes the tag bisector found in the real
    # templates, so each has a named row in the backlog rather than living
    # only inside an 8 KB template.
    Feature(
        "filter",
        "filter kwarg",
        "{{ [1] | tojson(ensure_ascii=False) }}",
        note="tojson(ensure_ascii=False) appears in GLM-5.3 and Hy4",
    ),
    Feature(
        "filter",
        "filter then arithmetic",
        "{{ messages | length - 1 }}",
        _CTX,
        note="Qwen3.8/Ornith: `messages|length - 1`; tests | vs - precedence",
    ),
    Feature(
        "filter", "parenthesised filter arith", "{{ (messages | length) - 1 }}", _CTX
    ),
    Feature("filter", "lower/upper", "{{ s | lower }}{{ s | upper }}", _CTX),
    # -- string methods called as attributes -------------------------------
    Feature("strmethod", ".strip()", "{{ '  x '.strip() }}"),
    # Same call, variable receiver. A literal receiver and a variable receiver
    # take different paths (constant-folded literal vs var_path resolution),
    # so splitting them says which one is broken.
    Feature("strmethod", ".strip() on var", "{{ pad.strip() }}", {"pad": "  x  "}),
    Feature("strmethod", ".strip(chars)", "{{ 'xxaxx'.strip('x') }}"),
    Feature("strmethod", ".split()", "{{ 'a,b'.split(',') | join('|') }}"),
    Feature("strmethod", ".startswith()", "{{ 'abc'.startswith('a') }}"),
    Feature("strmethod", ".replace()", "{{ 'abc'.replace('b','X') }}"),
    # -- HF-specific globals -----------------------------------------------
    Feature(
        "hf-global",
        "raise_exception exists",
        "{% if false %}{{ raise_exception('x') }}{% endif %}ok",
        note="must be callable; only raises on the taken branch",
    ),
    # -- statements --------------------------------------------------------
    Feature("stmt", "set literal dict", "{% set d = {'a': 1} %}{{ d.a }}"),
    Feature("stmt", "set literal list", "{% set l = [1,2] %}{{ l[1] }}"),
    Feature(
        "stmt",
        "tuple unpack in for",
        "{% for a, b in [(1,2),(3,4)] %}{{ a }}{{ b }}{% endfor %}",
    ),
    Feature(
        "stmt",
        "elif chain",
        "{% if n == 1 %}a{% elif n == 3 %}b{% else %}c{% endif %}",
        _CTX,
    ),
    Feature("stmt", "{% generation %}", "{% generation %}gen{% endgeneration %}"),
    Feature(
        "stmt",
        "nested set in if in for",
        "{% set ns = namespace(v='') %}{% for m in messages %}{% if m.role == 'user' %}{% set ns.v = ns.v ~ m.content %}{% endif %}{% endfor %}{{ ns.v }}",
        _CTX,
    ),
)


@dataclass(slots=True)
class Row:
    feature: Feature
    status: str  # ok | DIFF | FAIL
    detail: str = ""


def evaluate(engine: TemplateEngine) -> list[Row]:
    rows: list[Row] = []
    for feat in FEATURES:
        ctx = dict(feat.context)
        try:
            expected = render(compile_template(feat.source), **ctx)
        except Exception as exc:
            # A reference failure means the SNIPPET is wrong, not the engine.
            rows.append(Row(feat, "FAIL", f"reference itself failed: {exc}"))
            continue
        try:
            actual = engine.render_string(feat.source, ctx)
        except Exception as exc:
            rows.append(Row(feat, "FAIL", f"{type(exc).__name__}: {str(exc)[:120]}"))
            continue
        if actual == expected:
            rows.append(Row(feat, "ok"))
        else:
            rows.append(Row(feat, "DIFF", f"want {expected!r} got {actual!r}"[:160]))
    return rows


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--verbose", action="store_true", help="show passing rows too")
    args = parser.parse_args()

    engine = build_engine()
    rows = evaluate(engine)

    current = ""
    for row in rows:
        if row.status == "ok" and not args.verbose:
            continue
        if row.feature.group != current:
            current = row.feature.group
            print(f"\n{current}")
        mark = {"ok": "  ok  ", "DIFF": " DIFF ", "FAIL": " FAIL "}[row.status]
        line = f"  [{mark}] {row.feature.name:<28}"
        if row.detail:
            line += f" {row.detail}"
        print(line)

    by_group: dict[str, list[Row]] = {}
    for row in rows:
        by_group.setdefault(row.feature.group, []).append(row)

    print(f"\n{'=' * 74}")
    print(f"{'group':<14}{'ok':>6}{'DIFF':>7}{'FAIL':>7}   failing constructs")
    for group, group_rows in by_group.items():
        ok = sum(1 for r in group_rows if r.status == "ok")
        diff = sum(1 for r in group_rows if r.status == "DIFF")
        fail = sum(1 for r in group_rows if r.status == "FAIL")
        broken = [r.feature.name for r in group_rows if r.status != "ok"]
        print(f"{group:<14}{ok:>6}{diff:>7}{fail:>7}   {', '.join(broken[:4])}")

    total_ok = sum(1 for r in rows if r.status == "ok")
    print(f"\nTOTAL: {total_ok}/{len(rows)} constructs supported")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
