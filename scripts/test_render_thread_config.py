"""
Does a render on a worker thread use the ENGINE's configuration, or the defaults?

Part of the engine's configuration is consumed when a template is COMPILED —
`trim_blocks` and `lstrip_blocks` change what the tokenizer emits, so they are
baked into the compiled object and travel with it to any thread. The rest is
applied per render, into thread-local state on the Zig side, and gets there
only when a render goes through `TemplateEngine`:

    undefined mode | sandbox | autoescape | safety limits | delimiters
    | i18n callback | LOADER

Every benchmark here renders through the native entry point directly instead,
because going through the engine would measure the engine's Python wrapper
rather than the template. So a benchmark thread that has never rendered through
the engine holds the DEFAULTS for all seven — silent undefined instead of
strict, no sandbox, escaping on, and no loader at all, which means `include`
and `extends` cannot resolve.

That is not the configuration anything else in this project validates, and a
benchmark measuring the wrong configuration does not fail, it just reports. The
fix is one warm render through the engine on each worker before the measured
window; this is the check that makes the fix load-bearing rather than
decorative.

    uv run --no-sync python scripts/test_render_thread_config.py

The compile-time half is asserted too, in the direction that matters: a
compiled template must NOT need the warm render to keep its trimming, or every
harness would be measuring whitespace instead of work.
"""

# hyper-test: unit

import sys
import threading
from dataclasses import dataclass, field
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango._hyperdjango_native import (  # noqa: E402
    _pin_object,
    _template_alias,
    _template_compile,
    _template_render,
)

from hyperdjango.templating import TemplateEngine  # noqa: E402

# Renders differently under strict and silent undefined: one raises, the other
# produces empty output. Undefined mode is applied per render, so this is the
# fixture that can tell a warmed thread from a cold one.
UNDEFINED_SOURCE = "[{{ missing }}]"

# Renders differently with and without block trimming, which is applied at
# COMPILE time — the opposite case, and the one that must NOT depend on warming.
TRIM_SOURCE = "A\n  {% if x %}\nB\n  {% endif %}\nC"


@dataclass(slots=True)
class ThreadRender:
    """One render performed on a thread of its own.

    A dataclass rather than a list slot because a thread that raised must stay
    distinguishable from a thread that returned nothing; as bare values the two
    are the same.
    """

    warm_through_engine: bool
    output: bytes | None = None
    error: str | None = None

    def run(
        self, engine: TemplateEngine, owner: object, ctx: dict[str, int]
    ) -> ThreadRender:
        thread = threading.Thread(target=self._body, args=(engine, owner, ctx))
        thread.start()
        thread.join()
        return self

    def _body(self, engine: TemplateEngine, owner: object, ctx: dict[str, int]) -> None:
        try:
            if self.warm_through_engine:
                engine.render_string("warm", {})
            self.output = _template_render(_template_alias(owner), ctx)
        except Exception as exc:  # noqa: BLE001 - reported, not handled
            self.error = f"{type(exc).__name__}: {exc}"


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

    silent = TemplateEngine(autoescape=False, auto_reload=False)
    strict = TemplateEngine(autoescape=False, auto_reload=False, undefined="strict")

    # A render-time setting is only a useful probe if the two engines really do
    # disagree on the main thread. Without this the thread assertions below
    # could pass for the wrong reason.
    silent_output = silent.render_string(UNDEFINED_SOURCE, {})
    strict_raised = False
    try:
        strict.render_string(UNDEFINED_SOURCE, {})
    except Exception:  # noqa: BLE001 - the raise IS the observation
        strict_raised = True
    report.check(
        "strict and silent undefined differ on the main thread",
        strict_raised and silent_output == "[]",
        f"strict_raised={strict_raised} silent={silent_output!r}",
    )

    owner = _template_compile(UNDEFINED_SOURCE, "<thread-config>")
    _pin_object(owner)

    # The main thread now holds STRICT. A cold worker must not inherit it.
    cold = ThreadRender(warm_through_engine=False).run(strict, owner, {})
    report.check(
        "a cold worker thread rendering directly gets the DEFAULT mode",
        cold.error is None and cold.output == b"[]",
        f"error={cold.error} output={cold.output!r}",
    )

    warm = ThreadRender(warm_through_engine=True).run(strict, owner, {})
    report.check(
        "a worker warmed through the engine gets the CONFIGURED mode",
        warm.error is not None and warm.output is None,
        f"error={warm.error} output={warm.output!r}",
    )

    report.check(
        "the two workers disagreed, so the state really is per-thread",
        (cold.error is None) != (warm.error is None),
        f"cold={cold.error!r} warm={warm.error!r}",
    )

    # The compile-time half, asserted in the direction the benchmarks rely on:
    # trimming survives to a cold thread, because it is already in the compiled
    # object. If this ever fails, every harness is measuring whitespace.
    trimming = TemplateEngine(
        autoescape=False, auto_reload=False, trim_blocks=True, lstrip_blocks=True
    )
    trimmed = trimming.render_string(TRIM_SOURCE, {"x": 1})
    trim_owner = _template_compile(TRIM_SOURCE, "<thread-trim>")
    _pin_object(trim_owner)
    cold_trim = ThreadRender(warm_through_engine=False).run(
        trimming, trim_owner, {"x": 1}
    )
    report.check(
        "compile-time trimming survives to a cold thread",
        cold_trim.error is None and cold_trim.output == trimmed.encode(),
        f"error={cold_trim.error} output={cold_trim.output!r} "
        f"expected={trimmed.encode()!r}",
    )

    # Switching engines on ONE thread must re-apply, or a harness measuring
    # several engines in sequence carries the first one's configuration into
    # the rest.
    back_to_silent = silent.render_string(UNDEFINED_SOURCE, {})
    report.check(
        "switching engines on one thread re-applies the configuration",
        back_to_silent == "[]",
        f"got {back_to_silent!r} after rendering through the strict engine",
    )

    print(f"\n{'=' * 60}")
    print(f"{report.total - len(report.failures)}/{report.total} passed")
    if report.failures:
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
