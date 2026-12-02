"""
Does the scaling matrix's construct detector see TEMPLATE syntax, or text?

`bench_template_scaling_matrix.py` splits the corpus into templates that scale
across threads and templates that do not, then counts constructs on each side
and lets the difference name a suspect. That is only worth reading if the
constructs it counts are real.

They were not. A chat template's output is full of control tokens for the
model — `<|channel|>`, `<|im_start|>`, `<|tool_call|>` — and the detector
scanned the whole source for `|word`, so every one of them was reported as a
Jinja filter. The suspect list came back naming `filter:channel`.

    uv run --no-sync python scripts/test_scaling_matrix_detector.py

A detector for a correlation tool needs its own test more than most: a wrong
answer here does not fail anything, it just points the next investigation at
something that was never there.
"""

# hyper-test: unit

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bench_template_scaling_matrix import constructs  # noqa: E402


@dataclass(frozen=True, slots=True)
class Case:
    name: str
    source: str
    must_have: frozenset[str] = frozenset()
    must_not_have: frozenset[str] = frozenset()


CASES: tuple[Case, ...] = (
    Case(
        "a real filter in an output tag",
        "{{ name | upper }}",
        must_have=frozenset({"filter:upper"}),
    ),
    Case(
        "a real filter in a block tag",
        "{% if x | length %}y{% endif %}",
        must_have=frozenset({"filter:length", "tag:if"}),
    ),
    Case(
        "control tokens in TEXT are not filters",
        "<|im_start|>system\n<|channel|>final<|message|>",
        must_not_have=frozenset(
            {"filter:im_start", "filter:channel", "filter:message", "filter:final"}
        ),
    ),
    Case(
        "control tokens beside a real filter",
        "<|im_start|>{{ content | trim }}<|im_end|>",
        must_have=frozenset({"filter:trim"}),
        must_not_have=frozenset({"filter:im_start", "filter:im_end"}),
    ),
    Case(
        "a pipe inside a STRING argument is not a filter",
        "{{ text | replace('|sep|', '-') }}",
        must_have=frozenset({"filter:replace"}),
        must_not_have=frozenset({"filter:sep"}),
    ),
    Case(
        "a control token emitted FROM a tag is not a filter",
        "{{ '<|tool_call|>' }}",
        must_not_have=frozenset({"filter:tool_call"}),
    ),
    Case(
        "chained filters all count",
        "{{ x | first | upper | trim }}",
        must_have=frozenset({"filter:first", "filter:upper", "filter:trim"}),
    ),
    Case(
        "tags are found",
        "{% for m in messages %}{% set x = 1 %}{% endfor %}{% macro f() %}{% endmacro %}",
        must_have=frozenset({"tag:for", "tag:set", "tag:endfor", "tag:macro"}),
    ),
    Case(
        "whitespace-controlled tags are found",
        "{%- if x -%}{{- y | upper -}}{%- endif -%}",
        must_have=frozenset({"tag:if", "filter:upper"}),
    ),
    Case(
        "a multi-line tag body is still one body",
        "{{ x\n   | upper }}",
        must_have=frozenset({"filter:upper"}),
    ),
)


def main() -> int:
    failures: list[str] = []
    for case in CASES:
        found = constructs(case.source)
        missing = case.must_have - found
        present = case.must_not_have & found
        if missing or present:
            detail = []
            if missing:
                detail.append(f"missing {sorted(missing)}")
            if present:
                detail.append(f"wrongly found {sorted(present)}")
            print(f"  [FAIL] {case.name}: {'; '.join(detail)}")
            failures.append(case.name)
        else:
            print(f"  [ok  ] {case.name}")

    print(f"\n{'=' * 60}")
    print(f"{len(CASES) - len(failures)}/{len(CASES)} passed")
    if failures:
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
