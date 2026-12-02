"""A call's arguments reach the callee as written: none is never substituted, none is moved or replaced.

# hyper-test: unit

Run: uv run hyper-test template_call_arguments

What was wrong
--------------
* A positional argument to a global callable that did not resolve —
  ``{{ probe(missing) }}`` — was passed as ``None``: a value the template never
  wrote, indistinguishable to the callee from an explicit ``none``. A keyword
  argument in the same position was already passed as the undefined, which is
  what Jinja2 passes for both.
* A keyword given twice — ``f(a=1, a=2)`` — was collected into the keyword
  dict, the second write replacing the first, and the call ran with one of
  them and no word about the other.
* A positional argument after a keyword — ``f(a=1, 2)`` — was counted into the
  positional tuple, so ``2`` became the FIRST positional argument: bound to a
  different parameter than the one it was written after.

What this proves
----------------
An unresolved positional argument reaches the callee as the same undefined an
unresolved keyword does, not as None, while an explicit ``none`` still arrives
as None. A repeated keyword and a positional-after-keyword list are refused
when the template compiles — for a global call, a macro call, a method call
and a filter — naming the keyword or the rule. Jinja2 refuses the same lists,
except a filter's repeated keyword, which it silently resolves to the last.

Peak RSS: under 60 MB — a handful of one-line templates.
"""

from __future__ import annotations

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment()  # noqa: S701 - parity reference, renders no user data


def _probe(*args: object, **kwargs: object) -> str:
    """Name what each argument arrived as: none, or anything else by type."""

    def spell(value: object) -> str:
        return "None" if value is None else type(value).__name__

    positional = ",".join(spell(a) for a in args)
    keywords = ",".join(f"{k}={spell(v)}" for k, v in sorted(kwargs.items()))
    return f"({positional};{keywords})"


ENGINE.add_global("probe", _probe)


def _render(source: str) -> str:
    return ENGINE.render_string(source, {"present": 1})


def _refusal(source: str) -> str:
    """The message the engine refuses ``source`` with, or "" when it rendered."""
    try:
        _render(source)
    except Exception as exc:  # noqa: BLE001 - the message is what is asserted
        return f"{type(exc).__name__}: {exc}"
    return ""


def _jinja_refuses(source: str) -> bool:
    try:
        JINJA.from_string(source)
    # Jinja2 refuses a repeated keyword when Python compiles the code it
    # generated (SyntaxError), and the argument order in its own parser.
    except jinja2.TemplateSyntaxError, SyntaxError:
        return True
    return False


def _undefined_arguments() -> None:
    got = _render("{{ probe(missing) }}")
    check(
        "an unresolved positional argument is not passed as None",
        got.startswith("(") and not got.startswith("(None"),
        got,
    )
    kw = _render("{{ probe(k=missing) }}")
    positional_kind = got[1:].split(";")[0]
    keyword_kind = kw.split("k=")[1].rstrip(")")
    check(
        "it arrives as the same undefined an unresolved keyword does",
        positional_kind == keyword_kind and positional_kind != "None",
        f"{got} / {kw}",
    )
    got = _render("{{ probe(none, present) }}")
    check("an explicit none still arrives as None", got == "(None,int;)", got)


def _argument_lists() -> None:
    for label, source, words in (
        (
            "a global call with a repeated keyword",
            "{{ probe(a=1, a=2) }}",
            "'a' repeated",
        ),
        (
            "a macro call with a repeated keyword",
            "{% macro m(a) %}{{ a }}{% endmacro %}{{ m(a=1, a=2) }}",
            "'a' repeated",
        ),
        (
            "a method call with a repeated keyword",
            "{{ 'x'.center(width=3, width=4) }}",
            "'width' repeated",
        ),
        (
            "a global call with a positional after a keyword",
            "{{ probe(a=1, 2) }}",
            "positional argument follows keyword argument",
        ),
        (
            "a filter with a positional after a keyword",
            "{{ 'x'|indent(width=2, 4) }}",
            "positional argument follows keyword argument",
        ),
    ):
        message = _refusal(source)
        check(
            f"{label} is refused at compile time, as Jinja2 refuses it",
            words in message and _jinja_refuses(source),
            message or "it rendered",
        )
    # Jinja2 compiles a filter's keywords into a dict literal, so a repeated
    # one is silently the last and the other is dropped. Refused here: a value
    # the template wrote must not vanish.
    message = _refusal("{{ 'x'|indent(width=2, width=4) }}")
    check(
        "a filter with a repeated keyword is refused at compile time",
        "'width' repeated" in message,
        message or "it rendered",
    )
    got = _render("{{ probe(1, a=2, b=3) }}")
    check(
        "positionals then distinct keywords still call", got == "(int;a=int,b=int)", got
    )


def main() -> bool:
    _undefined_arguments()
    _argument_lists()
    return finish()


if __name__ == "__main__":
    run_main(main)
