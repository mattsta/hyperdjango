"""
Which construct allocates on the render path, and how much output it takes.

`test_template_render_allocations.py` says WHICH constructs allocate.
`bench_render_ops.py` says what they cost. Neither says WHY, and reading the
code did not find it: the obvious candidates — the NUL-termination scratch,
`py.newString`, the buffer pool — all turned out to be innocent.

So measure instead of read. This walks a ladder of near-identical templates so
that the first row to allocate differs from the row above it by one construct,
and separately sweeps output size so buffer growth can be told apart from a
per-construct allocation. Those two look identical in a single number and have
completely different fixes.

Not a test — an investigation tool. Run it when a construct allocates and the
reason is not obvious.

Usage:
    uv run --no-sync python scripts/bisect_render_allocs.py
"""

from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
    _template_render,
)

from hyperdjango.templating import TemplateEngine

CTX: dict[str, object] = {
    "s": "hello",
    "n": 42,
    "d": {"role": "user", "content": "hi"},
    "items": list(range(8)),
    "msgs": [{"role": "user", "content": "hi"} for _ in range(8)],
}

# Ordered so each row adds ONE thing to the row above it.
LADDER: tuple[tuple[str, str], ...] = (
    ("static text", "x"),
    ("plain var", "{{ s }}"),
    ("int var", "{{ n }}"),
    ("dict attribute", "{{ d.role }}"),
    ("dict subscript", "{{ d['role'] }}"),
    ("list int subscript", "{{ items[0] }}"),
    ("list of dict subscript", "{{ msgs[0] }}"),
    ("nested attribute", "{{ msgs[0].role }}"),
    ("nested subscript", "{{ msgs[0]['role'] }}"),
    ("set scalar", "{% set q = n %}"),
    ("set then read", "{% set q = n %}{{ q }}"),
    ("set from attribute", "{% set q = d.role %}"),
    ("namespace ctor", "{% set ns = namespace(v=0) %}"),
    ("namespace write", "{% set ns = namespace(v=0) %}{% set ns.v = n %}"),
    ("dict method", "{% for k, v in d.items() %}{{ k }}{% endfor %}"),
    ("macro def only", "{% macro m(v) %}{{ v }}{% endmacro %}"),
    ("macro call", "{% macro m(v) %}{{ v }}{% endmacro %}{{ m(s) }}"),
    ("tojson", "{{ d | tojson }}"),
    ("filter no arg", "{{ s | upper }}"),
    ("filter with arg", "{{ items | join(',') }}"),
)


def allocs_and_bytes(source: str, repeats: int = 50) -> tuple[float, float]:
    """Allocations AND bytes per render.

    The size is the identifying clue when reading the code has not found the
    site: a 128-byte block is a name scratch, 16 is a slice header, a power of
    two in the kilobytes is a growable buffer. One number says an allocation
    happens; two say what it is.
    """
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = dict(engine._globals)
    ctx.update(CTX)
    capsule = _template_compile(source, "<alloc-bisect>")
    for _ in range(5):
        _template_render(capsule, ctx)
    _template_alloc_reset()
    for _ in range(repeats):
        _template_render(capsule, ctx)
    allocs, _f, byte_count, _fb, _live, _peak = _template_alloc_stats()
    return allocs / repeats, byte_count / repeats


def allocs_per_render(source: str, repeats: int = 50) -> float:
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = dict(engine._globals)
    ctx.update(CTX)
    capsule = _template_compile(source, "<alloc-bisect>")
    for _ in range(5):  # let the buffer pool reach steady state
        _template_render(capsule, ctx)
    _template_alloc_reset()
    for _ in range(repeats):
        _template_render(capsule, ctx)
    allocs, _f, _b, _fb, _live, _peak = _template_alloc_stats()
    return allocs / repeats


def output_size_sweep() -> None:
    """Separate buffer growth from per-construct allocation.

    A template whose output outgrows the pooled buffer allocates once per
    render to grow it, which looks exactly like a construct that allocates.
    Repeating ONE construct changes both the construct count and the output
    length at the same time, so neither can be blamed from that alone.
    """
    print(f"\n{'output bytes':<16}{'allocs/render':>14}   (static text only)")
    for size in (16, 256, 4096, 8192, 65536):
        print(f"{size:<16}{allocs_per_render('x' * size):>14.2f}")
    print("\nA row that jumps is the buffer growing, not a construct allocating.")


def main() -> int:
    print(
        f"{'construct':<26}{'allocs/render':>14}{'bytes/render':>14}{'bytes each':>12}"
    )
    previous = 0.0
    for name, source in LADDER:
        try:
            value, byte_count = allocs_and_bytes(source)
        except Exception as exc:
            print(f"{name:<26}{'ERROR':>14}  {exc}")
            continue
        each = byte_count / value if value > 0 else 0.0
        delta = value - previous
        mark = "   <--" if delta > 0.01 else ""
        print(f"{name:<26}{value:>14.2f}{byte_count:>14.0f}{each:>12.0f}{mark}")
        previous = value

    output_size_sweep()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
