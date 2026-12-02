#!/usr/bin/env python3
"""A width a template asks for, and the memory that width costs.

What was wrong: the native template engine's width-taking filters acted on
whatever number they were handed. ``{{ s|center(2147483647) }}`` returned after
eight seconds having allocated about two gigabytes of spaces around an
eleven-character string; ``{{ s|indent(2147483647) }}`` did the same per line;
``{{ items|slice(2147483647) }}`` built that many Python lists; and ``{{ s * n
}}`` handed the repeat straight to ``PyNumber_Multiply``, so a count taken from
the render context sized the output. A filter argument is template text and a
template's operands come from the render context, and neither has a length this
process chooses — so each of those was one page render away from taking the
machine's memory with it, which is not a slow response, it is the process.

Why it mattered: any of the four is reachable from a template that interpolates
a context value into a width, or from any template whose author wrote a large
number, and the request that triggers it does not fail — it succeeds slowly,
after the allocator has been asked for everything.

What this proves: each of the four refuses a width of 2**31 (and a repeat count
of 10**30, which does not even fit ``Py_ssize_t``) naming the width and the
ceiling, having allocated a tenth of the ceiling's worth at most on either
heap (``testkit.allocation`` — what was built, not how fast the machine is);
the ordinary small widths still produce
exactly the layout they always did; and ``wordwrap`` and ``truncate``, which
take a width but only COMPARE against it, are deliberately unbounded and still
accept 2**31. Reverting ``MAX_RENDER_WIDTH`` / ``renderWidth`` /
``repeatWithinCeiling`` in ``zig/src/template_engine.zig`` turns the refusals
back into two-gigabyte allocations, which fails both the refusal checks and the
allocation bound.

**Bounded against itself.** This file never builds a large object: the hostile
inputs are eleven-character strings and three-element lists paired with a large
NUMBER, so the whole point is that nothing large is ever allocated. It sets
``RLIMIT_DATA`` on itself at import (inert on Darwin, real on Linux) so that a
regression which DOES allocate two gigabytes dies here rather than on the host.
Measured peak RSS: **43 MB**, which is the interpreter and the extension; the
run JSON reports 0 MB because the file finishes inside the sampler's first tick.

Usage:
    uv run hyper-test render_width_bounds
"""

# hyper-test: unit

import resource

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation
from hyperdjango.testkit.memory import cap_own_data

#: The ceiling the native engine enforces, mirrored here so a change to one
#: side is visible as a failure on the other rather than as a silent drift.
MAX_RENDER_WIDTH = 1_000_000

#: The width every hostile case asks for. One past a signed 32-bit maximum is
#: the number that used to cost two gigabytes.
HOSTILE_WIDTH = 2**31

#: A refusal is a comparison and a raise; the widths refused here would each
#: allocate at least the ceiling's worth (a million bytes, or a million list
#: entries). Anything near this means the allocation happened before the
#: answer did — measured on both heaps (Python and the template engine's), so
#: the proof is what was allocated, never how fast the machine is.
REFUSAL_ALLOCATION_BYTES = MAX_RENDER_WIDTH // 10

#: This process may not grow a data segment past this. A revert allocates two
#: gigabytes; on Linux that dies here instead of on the machine. Darwin refuses
#: to lower it for a process's own allocations, so there the smallness of every
#: input and the runner's RSS ceiling are the whole of the protection.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

_engine = TemplateEngine(template_dir="/tmp")


def render(source: str, context: dict[str, object]) -> tuple[str | None, str, int]:
    """Return (rendered, refusal-text, the most bytes the render held at once)."""
    rendered: list[str] = []
    measured = measure_allocation(
        lambda: rendered.append(_engine.render_string(source, context))
    )
    match measured.raised:
        case None:
            return rendered[0], "", measured.peak_bytes
        case RuntimeError() | ValueError() | MemoryError() | OverflowError() as exc:
            return None, f"{type(exc).__name__}: {exc}", measured.peak_bytes
        case other:
            raise other


def test_width_filters_refuse_an_impossible_width() -> None:
    """center, indent and slice refuse rather than allocate the width."""
    cases: tuple[tuple[str, str, dict[str, object]], ...] = (
        ("center", f"{{{{ s|center({HOSTILE_WIDTH}) }}}}", {"s": "hello world"}),
        ("indent", f"{{{{ s|indent({HOSTILE_WIDTH}) }}}}", {"s": "a\nb\nc"}),
        ("slice", f"{{{{ items|slice({HOSTILE_WIDTH}) }}}}", {"items": [1, 2, 3]}),
    )
    for name, source, context in cases:
        out, refusal, held = render(source, context)
        check(
            f"{name}({HOSTILE_WIDTH}) is refused",
            out is None,
            f"it rendered {len(out or '')} characters instead of refusing",
        )
        check(
            f"{name} refusal names the width and the ceiling",
            str(HOSTILE_WIDTH) in refusal and str(MAX_RENDER_WIDTH) in refusal,
            refusal,
        )
        check(
            f"{name} refuses before allocating the width",
            held < REFUSAL_ALLOCATION_BYTES,
            f"held {held} bytes — the allocation happened before the answer",
        )


def test_sequence_repeat_refuses_an_impossible_count() -> None:
    """`s * n` is sized by n, and n came from the render context."""
    cases: tuple[tuple[str, dict[str, object]], ...] = (
        ("string repeat", {"s": "ab", "n": HOSTILE_WIDTH}),
        ("list repeat", {"s": [1, 2], "n": HOSTILE_WIDTH}),
        ("count past Py_ssize_t", {"s": "ab", "n": 10**30}),
    )
    for name, context in cases:
        out, refusal, held = render("{{ s * n }}", context)
        check(
            f"{name} is refused",
            out is None,
            f"it produced {len(out or '')} characters instead of refusing",
        )
        check(
            f"{name} refusal names the ceiling",
            str(MAX_RENDER_WIDTH) in refusal,
            refusal,
        )
        check(
            f"{name} refuses before allocating the repeat",
            held < REFUSAL_ALLOCATION_BYTES,
            f"held {held} bytes",
        )


def test_ordinary_widths_are_untouched() -> None:
    """The ceiling refuses an allocation request, not a layout."""
    expected: tuple[tuple[str, dict[str, object], str], ...] = (
        ("{{ s|center(6) }}", {"s": "hi"}, "  hi  "),
        ("{{ s|indent(2) }}", {"s": "a\nb"}, "a\n  b"),
        ("{{ items|slice(2)|length }}", {"items": [1, 2, 3]}, "2"),
        ("{{ s * n }}", {"s": "ab", "n": 3}, "ababab"),
        ("{{ a * b }}", {"a": 6, "b": 7}, "42"),
        ("{{ s * n }}", {"s": "ab", "n": -1}, ""),
    )
    for source, context, want in expected:
        out, refusal, _held = render(source, context)
        check(
            f"{source} with {context} renders {want!r}",
            out == want,
            refusal or repr(out),
        )


def test_comparison_only_widths_stay_unbounded() -> None:
    """wordwrap and truncate size their output from the INPUT, not the width."""
    for name in ("wordwrap", "truncate"):
        source = f"{{{{ s|{name}({HOSTILE_WIDTH}) }}}}"
        out, refusal, held = render(source, {"s": "a b c"})
        check(
            f"{name}({HOSTILE_WIDTH}) still renders",
            out == "a b c",
            refusal or repr(out),
        )
        check(
            f"{name} allocates nothing sized by the width",
            held < REFUSAL_ALLOCATION_BYTES,
            f"held {held} bytes",
        )


def test_the_ceiling_itself_is_accepted() -> None:
    """A width AT the ceiling is allowed; one past it is not."""
    out, refusal, held = render(
        f"{{{{ s|center({MAX_RENDER_WIDTH})|length }}}}", {"s": "hi"}
    )
    check(
        f"center({MAX_RENDER_WIDTH}) renders",
        out == str(MAX_RENDER_WIDTH),
        refusal or repr(out),
    )
    check(
        "the allocation measure sees a width's worth when one is built — so "
        "its silence on a refusal is a finding, not a blind spot",
        held >= MAX_RENDER_WIDTH,
        f"held {held} bytes",
    )
    out, refusal, _held = render(
        f"{{{{ s|center({MAX_RENDER_WIDTH + 1}) }}}}", {"s": "hi"}
    )
    check(
        f"center({MAX_RENDER_WIDTH + 1}) is refused",
        out is None,
        "one past the ceiling was accepted",
    )


def main() -> int:
    test_width_filters_refuse_an_impossible_width()
    test_sequence_repeat_refuses_an_impossible_count()
    test_ordinary_widths_are_untouched()
    test_comparison_only_widths_stay_unbounded()
    test_the_ceiling_itself_is_accepted()
    peak_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1e6
    check(f"peak RSS {peak_mb:.0f} MB stays under 512 MB", peak_mb < 512.0, "")
    return finish()


if __name__ == "__main__":
    run_main(main)
