"""The native render configuration belongs to a (thread, engine) pair.

Zig keeps ONE set of render settings per thread — sandbox, autoescape,
delimiters, template loader, undefined mode, safety limits — not one per
engine. `TemplateEngine` pushes its own set into that thread-local state and
records that it did, so the eight FFI setters do not run on every render. Two
things made that record answer the wrong question.

A warm render read the record off the ENGINE ("is my configuration current?")
instead of off the THREAD ("whose configuration is installed here?"). Any
second engine rendering on the same thread overwrote the settings, and the
first engine's next warm render inherited them: a `sandboxed=True` engine
resolved `{{ x.__class__ }}` instead of refusing it, and `autoescape` flipped
to the other engine's. That is the containment for user-supplied template
source — the only reason to construct a sandboxed engine is to render
untrusted templates through it while rendering your own through another — and
it lasted exactly until the other engine rendered once.

Fixed at one cause: the record now describes the THREAD. Installing a
configuration is the one place it is written, and installing also tears down
every other engine's warm view on that thread — so a warm render that still
finds its own view is thereby the proof that its engine still owns the thread's
settings, and the warm path asks nothing and costs nothing (measured: +0.19%
on a tiny template, -0.05% on a 20-item loop).

Not in scope, by design: the record lives in the thread's native slot and is
never reclaimed per thread. Every render thread in this platform — native
workers, task workers, executor threads — is created at startup and lives for
the whole serve, so a thread that exits and hands its ident to a newcomer is a
harness artifact, not a production state, and no lifecycle machinery is added
for it. `thread_renderer` is likewise bound to the configuration it was taken
under and asks nothing per call; a thread that renders through several engines
uses `render_string`.

What this proves: two engines interleaved on one thread each keep their own
sandbox, autoescape and loader on cold AND warm renders, and a configuration
change reaches a thread that has already rendered.

Bounded: every template here is under 200 bytes, every context under ten
entries, and the thread-churn helpers run one thread at a time. Measured peak
RSS 54.9 MB.

# hyper-test: unit
"""

import tempfile
from pathlib import Path

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

DUNDER = "{{ x.__class__ }}"
RAW = "{{ x }}"
HOSTILE = "<b>"


def _render(engine: TemplateEngine, source: str, context: dict[str, str]) -> str:
    """Render, reporting a refusal as text so a check compares outcomes."""
    try:
        return engine.render_string(source, context)
    # blind-except: a sandbox refusal and a loader failure are outcomes this
    # test compares, not errors it should propagate.
    except Exception as exc:
        return f"<{type(exc).__name__}: {exc}>"


# ── Two engines, one thread ────────────────────────────────────────────────


def test_sandbox_survives_another_engine() -> None:
    print("\n-- a sandboxed engine keeps its sandbox across an interleave --")
    sandboxed = TemplateEngine(template_dir=".", sandboxed=True)
    plain = TemplateEngine(template_dir=".", sandboxed=False)

    cold = _render(sandboxed, DUNDER, {"x": "s"})
    check("sandboxed cold render refuses the dunder", cold == "", repr(cold))

    other = _render(plain, RAW, {"x": "z"})
    check("the plain engine renders in between", other == "z", repr(other))

    warm = _render(sandboxed, DUNDER, {"x": "s"})
    check("sandboxed warm render refuses the dunder", warm == "", repr(warm))

    again = _render(sandboxed, DUNDER, {"x": "s"})
    check("and every render after it", again == "", repr(again))


def test_autoescape_survives_another_engine() -> None:
    print("\n-- each engine keeps its own autoescape across an interleave --")
    raw = TemplateEngine(template_dir=".", autoescape=False)
    escaping = TemplateEngine(template_dir=".", autoescape=True)

    check(
        "autoescape=False renders markup as given (cold)",
        _render(raw, RAW, {"x": HOSTILE}) == HOSTILE,
    )
    escaped_cold = _render(escaping, RAW, {"x": HOSTILE})
    check(
        "autoescape=True escapes markup (cold)",
        escaped_cold == "&lt;b&gt;",
        repr(escaped_cold),
    )

    warm_raw = _render(raw, RAW, {"x": HOSTILE})
    check(
        "autoescape=False still renders markup as given (warm)",
        warm_raw == HOSTILE,
        repr(warm_raw),
    )
    warm_escaped = _render(escaping, RAW, {"x": HOSTILE})
    check(
        "autoescape=True still escapes markup (warm)",
        warm_escaped == "&lt;b&gt;",
        repr(warm_escaped),
    )


def test_loader_survives_another_engine() -> None:
    print("\n-- each engine resolves includes out of its own directory --")
    with (
        tempfile.TemporaryDirectory() as dir_a,
        tempfile.TemporaryDirectory() as dir_b,
    ):
        (Path(dir_a) / "part.html").write_text("FROM-A", encoding="utf-8")
        (Path(dir_b) / "part.html").write_text("FROM-B", encoding="utf-8")
        engine_a = TemplateEngine(template_dir=dir_a, bytecode_cache=False)
        engine_b = TemplateEngine(template_dir=dir_b, bytecode_cache=False)
        # A DYNAMIC include: the name is a context variable, so the native
        # loader is consulted while rendering rather than while compiling.
        source = "{% include name %}"

        cold_a = _render(engine_a, source, {"name": "part.html"})
        check("engine A includes its own part (cold)", cold_a == "FROM-A", repr(cold_a))
        cold_b = _render(engine_b, source, {"name": "part.html"})
        check("engine B includes its own part (cold)", cold_b == "FROM-B", repr(cold_b))

        warm_a = _render(engine_a, source, {"name": "part.html"})
        check("engine A includes its own part (warm)", warm_a == "FROM-A", repr(warm_a))
        warm_b = _render(engine_b, source, {"name": "part.html"})
        check("engine B includes its own part (warm)", warm_b == "FROM-B", repr(warm_b))


# ── A configuration change on a thread that has already rendered ───────────


def test_config_change_reaches_a_warm_thread() -> None:
    print("\n-- changing an engine's configuration reaches warm threads --")
    engine = TemplateEngine(template_dir=".", autoescape=False)
    first = _render(engine, RAW, {"x": HOSTILE})
    check("autoescape=False renders markup as given", first == HOSTILE, repr(first))

    engine.autoescape = True
    after = _render(engine, RAW, {"x": HOSTILE})
    check(
        "the same thread escapes once autoescape is turned on",
        after == "&lt;b&gt;",
        repr(after),
    )

    engine.autoescape = False
    back = _render(engine, RAW, {"x": HOSTILE})
    check("and stops escaping when it is turned off", back == HOSTILE, repr(back))


def main() -> bool:
    test_sandbox_survives_another_engine()
    test_autoescape_survives_another_engine()
    test_loader_survives_another_engine()
    test_config_change_reaches_a_warm_thread()
    return finish()


if __name__ == "__main__":
    run_main(main)
