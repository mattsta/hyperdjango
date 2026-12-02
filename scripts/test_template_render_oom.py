"""A failed allocation anywhere in a render is a MemoryError, never a page with a piece missing.

What was wrong: the native template engine appended rendered fragments with
``catch {}``. ``xmlattr`` escaped its keys through a helper that dropped any
character it could not append, ``urlize`` did the same for its ``rel`` and
``target`` attributes, ``urlencode`` and the autoescaped ``tojson`` dropped
bytes, and the render's own output buffer returned from ``write`` without
writing when it could not grow. Each of those finished the render and handed
back text with a fragment silently left out — an attribute without its name,
a link without its closing tag, JSON with a character gone — and reported
success. Output with a piece missing reads as what the template said.

What this proves: for each shape below the template is compiled and rendered
once (the baseline), then rendered again with the engine's allocator told to
fail after ``n`` allocations, for ``n = 0, 1, 2, …`` until a render gets
through. Every attempt ends exactly one of two ways: the baseline, byte for
byte, or a ``MemoryError``. At least one attempt must have been refused (so the
injected failure really reached the render), and a render after the injection
is switched off gives the baseline again (nothing was left broken).

The failure is injected with ``_test_template_fail_allocs_after(n)``, a
thread-local switch on the engine's counting allocator; it touches only this
thread's allocations and is always switched off in a ``finally``.

Inputs are built one at a time and stay under 64 KiB each; the largest render
is 1.2 MB of output.

Run: uv run hyper-test template_render_oom
"""

# hyper-test: unit

from __future__ import annotations

from dataclasses import dataclass

from hyperdjango._hyperdjango_native import _test_template_fail_allocs_after

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

#: Allocation budgets tried before giving up on a render ever getting through.
MAX_BUDGET: int = 4000

#: What the shapes below put in a template context.
type ContextValue = dict[str, str] | dict[str, list[str]] | str | list[int]


@dataclass(frozen=True, slots=True)
class Shape:
    name: str
    source: str
    context: dict[str, ContextValue]
    #: A fragment the baseline must contain, so the baseline is known to be
    #: the filter's real output and not an empty render.
    marker: str


@dataclass(slots=True)
class Sweep:
    refused: int = 0
    completed_at: int = -1
    wrong: str = ""


def _shapes() -> list[Shape]:
    return [
        Shape(
            name="xmlattr",
            source="<p{{ attrs|xmlattr }}>",
            context={"attrs": {f"data-k&{i}": "v<&>" * 40 for i in range(60)}},
            marker='data-k&amp;59="',
        ),
        Shape(
            name="urlize",
            source="{{ text|urlize(target='_blank', rel='me') }}",
            context={
                "text": " ".join(f"see https://example.com/p{i}." for i in range(400))
            },
            marker='<a href="https://example.com/p399" rel="me noopener" target="_blank">',
        ),
        Shape(
            name="urlencode",
            source="{{ text|urlencode }}",
            context={"text": "a b&c/é" * 2000},
            marker="a%20b%26c%2F%C3%A9",
        ),
        Shape(
            name="tojson under autoescape",
            source="{% autoescape true %}{{ data|tojson }}{% endautoescape %}",
            context={"data": {"k": ["</script>'&"] * 800}},
            marker="\\u003c/script\\u003e\\u0027\\u0026",
        ),
        # Past the 1 MiB the per-thread buffer pool keeps, so every render grows
        # its output buffer afresh instead of reusing the baseline's.
        Shape(
            name="output buffer growth",
            source="{% for i in items %}{{ i }}:{{ pad }},{% endfor %}",
            context={"items": list(range(1200)), "pad": "x" * 1000},
            marker="1199:x",
        ),
    ]


def _render(engine: TemplateEngine, shape: Shape) -> str:
    return engine.render_string(shape.source, shape.context)


def _sweep(engine: TemplateEngine, shape: Shape, baseline: str) -> Sweep:
    sweep = Sweep()
    for budget in range(MAX_BUDGET):
        previous = _test_template_fail_allocs_after(budget)
        try:
            out = _render(engine, shape)
        except MemoryError:
            sweep.refused += 1
            continue
        except Exception as exc:  # noqa: BLE001 - any other refusal is the finding
            sweep.wrong = f"budget {budget}: {type(exc).__name__}: {exc}"
            return sweep
        finally:
            _test_template_fail_allocs_after(previous)
        if out != baseline:
            sweep.wrong = f"budget {budget}: {len(out)} bytes rendered, baseline is {len(baseline)}"
            return sweep
        sweep.completed_at = budget
        return sweep
    return sweep


def _check_shape(shape: Shape) -> None:
    engine = TemplateEngine()
    baseline = _render(engine, shape)
    check(
        f"{shape.name}: the baseline is the filter's output",
        shape.marker in baseline,
        baseline[:120],
    )
    sweep = _sweep(engine, shape, baseline)
    check(
        f"{shape.name}: every render under a failing allocator is the baseline or a MemoryError",
        not sweep.wrong,
        sweep.wrong,
    )
    check(
        f"{shape.name}: the injected failure reached the render",
        sweep.refused > 0,
        f"{sweep.refused} refused",
    )
    check(
        f"{shape.name}: a large enough budget renders it",
        sweep.completed_at >= 0,
        f"no render got through within {MAX_BUDGET} allocations",
    )
    check(
        f"{shape.name}: with the failure off, the render is the baseline again",
        _render(engine, shape) == baseline,
    )


def main() -> bool:
    check("the failure switch starts off", _test_template_fail_allocs_after(-1) == -1)
    for shape in _shapes():
        _check_shape(shape)
    return finish()


if __name__ == "__main__":
    run_main(main)
