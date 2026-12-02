"""
Narrow a compile-time leak to the smallest template that shows it.

`test_template_render_allocations.py` reports WHICH constructs retain memory
per compile. This reports the SMALLEST source that still does, by walking a
ladder of progressively simpler templates and printing the drift for each. The
first row that leaks names the construct; the row above it is the control.

Not a test — an investigation tool. Run it when the leak check fails.

Usage:
    uv run --no-sync python scripts/bisect_compile_leak.py
"""

from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
)

# Ordered simplest-first within each family so the first leaking row is the
# minimal reproduction.
LADDER: tuple[tuple[str, str], ...] = (
    ("empty", ""),
    ("text only", "x"),
    ("var", "{{ s }}"),
    ("var dotted", "{{ d.role }}"),
    ("var subscript", "{{ d['role'] }}"),
    ("if", "{% if n %}x{% endif %}"),
    ("if compare", "{% if n > 1 %}x{% endif %}"),
    # for family
    ("for empty body", "{% for i in items %}{% endfor %}"),
    ("for text body", "{% for i in items %}x{% endfor %}"),
    ("for var body", "{% for i in items %}{{ i }}{% endfor %}"),
    ("for unpack", "{% for k, v in d.items() %}x{% endfor %}"),
    ("for filtered iter", "{% for i in items | list %}x{% endfor %}"),
    ("for else", "{% for i in items %}x{% else %}y{% endfor %}"),
    ("for if-clause", "{% for i in items if i %}x{% endfor %}"),
    # set / namespace family
    ("set scalar", "{% set q = n %}"),
    ("set expr", "{% set q = n + 1 %}"),
    ("set call", "{% set q = range(3) %}"),
    ("namespace ctor", "{% set ns = namespace(v=0) %}"),
    ("set dotted target", "{% set ns = namespace(v=0) %}{% set ns.v = 1 %}"),
    # call expressions on their own
    ("call in var", "{{ range(3) }}"),
    ("method call", "{{ d.items() }}"),
    ("filter with args", "{{ items | join(',') }}"),
    # is-tests — `is string` separates leaking corpus templates from clean ones
    # almost perfectly, so the test path is a prime suspect.
    ("is defined", "{% if s is defined %}x{% endif %}"),
    ("is not defined", "{% if s is not defined %}x{% endif %}"),
    ("is string", "{% if s is string %}x{% endif %}"),
    ("is mapping", "{% if d is mapping %}x{% endif %}"),
    ("is iterable", "{% if items is iterable %}x{% endif %}"),
    ("is none", "{% if s is none %}x{% endif %}"),
    ("test in expr", "{{ 'y' if s is string else 'n' }}"),
    # filters the correlation flagged
    ("length filter", "{{ items | length }}"),
    ("tojson filter", "{{ d | tojson }}"),
    ("tojson kwargs", "{{ d | tojson(indent=2) }}"),
    ("string filter", "{{ n | string }}"),
    ("trim filter", "{{ s | trim }}"),
    # macro shapes — `macro` appears in 31 leaking corpus templates and 0 clean
    ("macro no args", "{% macro m() %}x{% endmacro %}{{ m() }}"),
    ("macro one arg", "{% macro m(v) %}{{ v }}{% endmacro %}{{ m(s) }}"),
    ("macro default", "{% macro m(v='d') %}{{ v }}{% endmacro %}{{ m() }}"),
    ("macro two args", "{% macro m(a, b) %}{{ a }}{{ b }}{% endmacro %}{{ m(s, n) }}"),
    (
        "macro calls macro",
        "{% macro a(v) %}{{ v }}{% endmacro %}"
        "{% macro b(v) %}{{ a(v) }}{% endmacro %}{{ b(s) }}",
    ),
    (
        "macro with loop",
        "{% macro m(xs) %}{% for x in xs %}{{ x }}{% endfor %}{% endmacro %}{{ m(items) }}",
    ),
    (
        "nested macro def",
        "{% macro outer() %}{% macro inner() %}i{% endmacro %}{{ inner() }}{% endmacro %}"
        "{{ outer() }}",
    ),
    # elif chains, which every leaking template has
    ("if elif", "{% if n == 1 %}a{% elif n == 2 %}b{% else %}c{% endif %}"),
    # Constructs taken from the smallest leaking corpus template, which the
    # ladder above does not reach: slicing, None, chained subscripts.
    ("slice open end", "{% set x = items[1:] %}"),
    ("slice both", "{% set x = items[1:3] %}"),
    ("slice negative", "{% set x = items[:-1] %}"),
    ("none literal", "{% set x = None %}"),
    ("true literal", "{% set x = true %}"),
    ("index then key", "{% set x = msgs[0]['role'] %}"),
    ("string concat plus", "{{ 'a' + s + 'b' }}"),
    ("list literal", "{% set x = [1, 2, 3] %}"),
    ("dict literal", "{% set x = {'a': 1} %}"),
    ("tuple unpack set", "{% set a, b = 1, 2 %}"),
    # Sequence filters, the family flagged once slicing was fixed.
    ("map attribute", "{{ msgs | map(attribute='role') | list }}"),
    ("select test", "{{ items | select('odd') | list }}"),
    ("reject test", "{{ items | reject('odd') | list }}"),
    ("selectattr", "{{ msgs | selectattr('role') | list }}"),
    ("rejectattr eq", "{{ msgs | rejectattr('role', 'eq', 'user') | list }}"),
    ("dictsort", "{{ d | dictsort }}"),
    ("groupby", "{{ msgs | groupby('role') }}"),
    ("sort", "{{ items | sort }}"),
    ("list filter", "{{ items | list }}"),
    ("join then filter", "{{ items | map('string') | join(',') }}"),
    ("filter in for", "{% for m in msgs | selectattr('role') %}x{% endfor %}"),
    ("set block filtered", "{% set c %}x{% endset %}{{ c | trim }}"),
    ("is boolean", "{% if n is boolean %}x{% endif %}"),
    # Distilled from the worst corpus leaker by reduce_compile_leak.py.
    ("range two args", "{% for j in range(1, 3) %}x{% endfor %}"),
    ("range with filter arg", "{% for j in range(1, items | length) %}x{% endfor %}"),
    ("range with math arg", "{% for j in range(n + 1, 9) %}x{% endfor %}"),
    (
        "nested loop range",
        "{% for i in items %}{% for j in range(loop.index0 + 1, 3) %}x{% endfor %}{% endfor %}",
    ),
    ("whitespace control for", "{%- for j in range(1, 3) -%}x{%- endfor -%}"),
    ("unclosed for", "{% for j in range(1, 3) %}x"),
    ("unclosed if", "{% if n %}x"),
    ("unclosed macro", "{% macro m() %}x"),
)


def drift(source: str, repeats: int = 60) -> float:
    for _ in range(4):
        settle = _template_compile(source, "<bisect>")
        del settle
    _template_alloc_reset()
    _a, _f, _ab, _fb, before, _p = _template_alloc_stats()
    for _ in range(repeats):
        capsule = _template_compile(source, "<bisect>")
        del capsule
    _a2, _f2, _ab2, _fb2, after, _p2 = _template_alloc_stats()
    return (after - before) / repeats


def main() -> int:
    print(f"{'construct':<24}{'bytes/compile':>14}")
    leaking: list[str] = []
    for name, source in LADDER:
        try:
            value = drift(source)
        except Exception as exc:
            print(f"{name:<24}{'ERROR':>14}  {exc}")
            continue
        mark = "  <-- LEAKS" if value > 0 else ""
        if value > 0:
            leaking.append(name)
        print(f"{name:<24}{value:>14.1f}{mark}")

    print()
    if leaking:
        print(f"minimal leaking construct: {leaking[0]}")
        print(f"all leaking: {', '.join(leaking)}")
    else:
        print("no construct in the ladder leaks")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
