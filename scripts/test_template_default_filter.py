"""
`default` filter behaviour, especially with an UNDEFINED input.

`default` is the one filter whose entire purpose is to run when its input does
not resolve, so the usual "unresolved variable renders empty" shortcut is
exactly wrong for it. Chat templates chain it to fall back through several
config names, and a `default` that silently yields "" takes every downstream
branch the wrong way with no error.

The cases are split by ARGUMENT FORM (literal / int / name / nested filter)
and by whether the input resolves, because those travel different paths
through the engine: a bare `x | f` compiles to a variable node with a filter
chain, while anything the expression parser has to handle becomes a filter
expression node. A fix in one path does not imply the other.

# hyper-test: unit
"""

from hyperdjango.templating import TemplateEngine

CTX: dict[str, object] = {"s": "AbC", "n": 3, "empty": "", "zero": 0, "pad": "xy"}

# (name, template, expected) — expectations are Jinja2 semantics, verified
# against jinja2 in benchmarks/chat_templates/feature_matrix.py.
CASES: tuple[tuple[str, str, str], ...] = (
    ("literal arg, undefined input", "{{ nope | default('d') }}", "d"),
    ("int arg, undefined input", "{{ nope | default(7) }}", "7"),
    ("name arg, undefined input", "{{ nope | default(s) }}", "AbC"),
    ("name arg, defined input", "{{ s | default(n) }}", "AbC"),
    # Distinguishes "the name resolved to nothing" from "the name was never
    # looked up": if the argument were treated as a literal we would see 'n'.
    ("int-valued name arg", "{{ nope | default(n) }}", "3"),
    ("two-char name arg", "{{ nope | default(pad) }}", "xy"),
    # A DEFINED value wins even when falsy, which is Jinja's rule: `default`
    # fills in for something UNDEFINED. This asserted "AbC" and so locked in
    # the opposite — substituting for anything falsy — which flipped a real
    # template's `enable_thinking` back to true the moment a caller set it to
    # false. The two-argument form below is how a template opts into the
    # falsy behaviour.
    ("name arg, falsy input keeps the value", "{{ empty | default(s) }}", ""),
    ("nested default as arg", "{{ nope | default(other | default('d')) }}", "d"),
    ("in set, name arg", "{% set r = nope | default(s) %}{{ r }}", "AbC"),
    ("in set, literal arg", "{% set r = nope | default('d') %}{{ r }}", "d"),
    ("chained after default", "{{ nope | default('ab') | upper }}", "AB"),
    # Two-argument form: the boolean asks for FALSY values to be substituted,
    # not only undefined ones. Dispatched as a method call it yielded None,
    # and templates rendered the literal text "None" as the message body.
    ("two-arg default, falsy input", "{{ empty | default('d', true) }}", "d"),
    ("two-arg default, undefined input", "{{ nope | default('d', true) }}", "d"),
    ("two-arg default, truthy input", "{{ s | default('d', true) }}", "AbC"),
    ("two-arg default in concat", "{{ 'p' ~ (empty | default('d', true)) }}", "pd"),
    (
        "boolean arg stays boolean",
        "{% set r = nope | default(false) %}{{ 'yes' if r else 'no' }}",
        "no",
    ),
)


def run_tests() -> None:
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    passed = 0
    failed = 0
    for name, source, expected in CASES:
        try:
            got = engine.render_string(source, dict(CTX))
        except Exception as exc:
            print(f"  FAIL: {name}: raised {type(exc).__name__}: {exc}")
            failed += 1
            continue
        if got == expected:
            print(f"  PASS: {name}")
            passed += 1
        else:
            print(f"  FAIL: {name}: want {expected!r} got {got!r}")
            failed += 1

    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"default filter: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
