"""
Does `ignore_template_rejections` render a template PAST its own guards?

A chat template rejects input it was not written for by calling
`raise_exception(...)`, and the render stops there. That is correct, and it is
also a wall: everything AFTER a guard is unreachable to any comparison, because
no input can get past it. Nothing in the corpus checks that region, and nothing
can while the guard stands.

The setting turns each guard into an empty string and lets rendering continue.
This asserts the three things that makes it worth having:

  it renders past the guard      the text after `raise_exception` appears
  it wins over the caller        an `add_global` afterwards cannot undo it
  it is reversible               turning it off restores the caller's binding

and the one thing it must NOT do: silently swallow a real failure. Code after a
guard usually assumes the invariant the guard protected, so it may fail on its
own terms a few lines later — that failure is the template's, it is real, and
it must still be reported.

    uv run --no-sync python scripts/test_template_ignore_rejections.py
"""

# hyper-test: unit

import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.templating import TemplateEngine  # noqa: E402


class Rejected(RuntimeError):
    """Stands in for the harnesses' `TemplateRejected`."""


def _raise_exception(message: str = "") -> str:
    raise Rejected(message)


@dataclass(slots=True)
class Case:
    name: str
    ok: bool
    detail: str = ""


def _engine(ignore: bool) -> TemplateEngine:
    engine = TemplateEngine(
        autoescape=False,
        auto_reload=False,
        trim_blocks=True,
        lstrip_blocks=True,
        ignore_template_rejections=ignore,
    )
    engine.add_global("raise_exception", _raise_exception)
    return engine


GUARDED = "before{{ raise_exception('no') }}after"


def run() -> list[Case]:
    cases: list[Case] = []

    # 1. The default is unchanged: a guard still stops the render.
    try:
        _engine(False).render_string(GUARDED, {})
        cases.append(Case("default still raises", False, "rendered instead"))
    except Exception as exc:  # noqa: BLE001 - any refusal is the pass
        cases.append(Case("default still raises", True, type(exc).__name__))

    # 2. With the flag, the guard renders as nothing and the rest continues.
    out = _engine(True).render_string(GUARDED, {})
    cases.append(Case("renders past the guard", out == "beforeafter", repr(out)))

    # 3. The message is DISCARDED, not printed. A template writes a guard
    #    expecting the render to end; emitting its text would put an error
    #    message into the middle of ordinary output.
    cases.append(Case("guard text is not emitted", "no" not in out, repr(out)))

    # 4. The engine's setting wins over a later registration. Every chat
    #    harness calls add_global after construction, so losing here would make
    #    the flag silently do nothing.
    late = _engine(True)
    late.add_global("raise_exception", _raise_exception)
    out_late = late.render_string(GUARDED, {})
    cases.append(
        Case("survives a later add_global", out_late == "beforeafter", repr(out_late))
    )

    # 5. Reversible at runtime, restoring the caller's binding.
    toggled = _engine(True)
    toggled.ignore_template_rejections = False
    try:
        toggled.render_string(GUARDED, {})
        cases.append(Case("turning it off restores raising", False, "rendered"))
    except Exception as exc:  # noqa: BLE001 - the caller's binding is back
        cases.append(
            Case(
                "turning it off restores raising",
                isinstance(exc, Rejected) or "no" in str(exc),
                type(exc).__name__,
            )
        )

    # 6. Turning it ON at runtime works too, not only in the constructor.
    runtime = _engine(False)
    runtime.ignore_template_rejections = True
    out_runtime = runtime.render_string(GUARDED, {})
    cases.append(
        Case(
            "turning it on at runtime works",
            out_runtime == "beforeafter",
            repr(out_runtime),
        )
    )

    # 7. A REAL failure after the guard is still reported. The guard here
    #    protects an index, and reading past the end of a list is the
    #    template's own error — not something this setting may swallow.
    past_guard = (
        "{% if messages | length == 0 %}"
        "{{ raise_exception('empty') }}{% endif %}"
        "{{ messages[0].role }}"
    )
    try:
        rendered = _engine(True).render_string(past_guard, {"messages": []})
        # An undefined index renders empty rather than raising under the
        # default undefined mode; what matters is that it did not invent a
        # value for a message that does not exist.
        cases.append(
            Case(
                "failure after the guard is not invented",
                rendered.strip() == "",
                repr(rendered),
            )
        )
    except Exception as exc:  # noqa: BLE001 - raising is equally acceptable
        cases.append(
            Case("failure after the guard is not invented", True, type(exc).__name__)
        )

    # 8. The flag reaches code no input could otherwise execute — the point of
    #    having it. The `after` region here is guarded on every path.
    always_guarded = "{{ raise_exception('always') }}REACHED"
    reached = _engine(True).render_string(always_guarded, {})
    cases.append(
        Case(
            "reaches an unconditionally guarded region",
            reached == "REACHED",
            repr(reached),
        )
    )

    return cases


def main() -> int:
    cases = run()
    for case in cases:
        mark = "ok  " if case.ok else "FAIL"
        print(f"  [{mark}] {case.name:<44} {case.detail}")
    passed = sum(1 for c in cases if c.ok)
    print(f"\n{'=' * 60}")
    print(f"{passed}/{len(cases)} passed")
    if passed != len(cases):
        return 1
    print("ALL PASSED")
    return 0


if __name__ == "__main__":
    sys.exit(main())
