"""
Does a BROKEN template fail, or quietly render most of itself?

An unterminated tag used to be treated as text. `{{ name` put the tag's own
source into the output, and `{% if x %}` with no `{% endif %}` rendered
everything up to the end of the file and then stopped — which is
indistinguishable from the condition being false. A chat template with a typo
produced a truncated prompt and said nothing, and a truncated prompt nobody is
told about is the worst failure this engine has.

The reference refuses to compile any of these, and refusing is the only answer
that cannot be mistaken for a result.

    uv run --no-sync python scripts/test_template_malformed.py

The second half matters as much as the first: a template that is merely
UNUSUAL — a stray brace in prose, a `{#` comment holding an apostrophe, a
`{% raw %}` block full of tag-looking text — must still render. A parser that
refuses those has traded one silent failure for a loud wrong one.
"""

# hyper-test: unit

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.templating import TemplateEngine  # noqa: E402


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    source: str
    context: dict[str, object]


# Every one of these is a template someone could type by accident, and every
# one of them used to render.
MALFORMED: tuple[Case, ...] = (
    Case("unterminated output tag", "{{ name", {"name": "x"}),
    Case("unterminated block tag", "{% set", {}),
    Case("unterminated comment", "{# note", {}),
    Case("output tag missing its close", "before {{ name after", {"name": "x"}),
    Case("if with no endif", "{% if x %}body", {"x": True}),
    Case("for with no endfor", "{% for i in items %}{{ i }}", {"items": [1]}),
    Case("macro with no endmacro", "{% macro m() %}body", {}),
    Case(
        "nested if missing inner endif",
        "{% if x %}{% if y %}b{% endif %}",
        {"x": 1, "y": 1},
    ),
    Case("block with no endblock", "{% block b %}body", {}),
    Case("with no endwith", "{% with a = 1 %}{{ a }}", {}),
)

# And every one of these is legal, and must keep working.
WELL_FORMED: tuple[tuple[Case, str], ...] = (
    (Case("plain text", "just words", {}), "just words"),
    (Case("a single brace", "100% { of it", {}), "100% { of it"),
    (
        Case("a lone open brace pair in prose", "use two braces to interpolate", {}),
        "use two braces to interpolate",
    ),
    (Case("comment holding an apostrophe", "a{# don't #}b", {}), "ab"),
    (
        Case(
            "raw block holding tag-like text",
            "{% raw %}{{ not a tag }}{% endraw %}",
            {},
        ),
        "{{ not a tag }}",
    ),
    (Case("closed tags", "{% if x %}A{% endif %}B", {"x": 1}), "AB"),
    (Case("comment then tag", "{# c #}{{ v }}", {"v": "V"}), "V"),
    (Case("empty template", "", {}), ""),
)


def main() -> int:
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})

    passed = 0
    failed: list[str] = []

    for case in MALFORMED:
        try:
            out = engine.render_string(case.source, dict(case.context))
        except Exception:  # noqa: BLE001 - refusing is the whole point
            print(f"  [ok  ] refuses {case.name}")
            passed += 1
            continue
        print(f"  [FAIL] {case.name}: rendered {out!r} instead of refusing")
        failed.append(case.name)

    for case, expected in WELL_FORMED:
        try:
            out = engine.render_string(case.source, dict(case.context))
        except Exception as exc:  # noqa: BLE001 - refusing a valid one is the failure
            print(f"  [FAIL] {case.name}: refused a valid template ({exc})")
            failed.append(case.name)
            continue
        if out != expected:
            print(f"  [FAIL] {case.name}: {out!r} != {expected!r}")
            failed.append(case.name)
            continue
        print(f"  [ok  ] renders {case.name}")
        passed += 1

    total = len(MALFORMED) + len(WELL_FORMED)
    print(f"\n{'=' * 60}")
    print(f"{passed}/{total} passed")
    if failed:
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
