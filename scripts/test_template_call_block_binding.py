"""A ``{% call %}`` block binds its arguments the way a macro call does.

# hyper-test: unit

Run: uv run hyper-test template_call_block_binding

What was wrong
--------------
``renderCallBlock`` bound the macro's parameters with its own, older rules:

* A positional argument was resolved as a VARIABLE PATH and the result
  released. An argument that is not a path — ``[1]``, ``[1, 2]`` — starts with
  a subscript, and that path resolves to the caller's context object without a
  reference of its own. Every render of ``{% call m([1]) %}`` therefore
  released one reference the context dict never gave; after a few renders the
  dict was freed under its owner and its memory handed to the next allocation.
  In the run that found it, a module-level context dict came back holding
  Jinja2's globals, and the next render segfaulted.
* A keyword argument (``{% call m(b=2) %}``) was bound by POSITION as the text
  ``b=2``.
* A parameter's default was bound as its source TEXT: ``a=3.0`` bound the
  string ``"3.0"``, ``a=x`` the string ``"x"``.

What the fix is
---------------
The block binds keyword, then positional, then default, each through
``resolveArgValue`` — the same routine and the same order a plain macro call
uses — which returns a reference the binding owns.

What this proves
----------------
* Rendering a call block with a list argument a thousand times leaves the
  reference count of the context dict and of every value in it where it was.
* List, expression, keyword and default arguments render what Jinja2 renders.

Reverting the fix fails this: the context dict's reference count falls by one
per render, and the keyword/default checks render the text of the argument.

Memory: a thousand renders of one small template. The run JSON records a peak
RSS of 0.0 MB for this file.
"""

import sys

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

#: Renders per refcount check — enough that a one-per-render leak is obvious.
RENDERS = 1000

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment()  # noqa: S701 - parity reference, renders no user data

CALL_WITH_LIST = (
    "{% macro m(a) %}{{ a }}{{ caller() }}{% endmacro %}{% call m([1]) %}c{% endcall %}"
)

CASES: tuple[str, ...] = (
    CALL_WITH_LIST,
    "{% macro m(a) %}{{ a }}{{ caller() }}{% endmacro %}{% call m([1, 2]) %}c{% endcall %}",
    "{% macro m(a) %}{{ a }}{{ caller() }}{% endmacro %}{% call m(items) %}c{% endcall %}",
    "{% macro m(a) %}{{ a }}{{ caller() }}{% endmacro %}{% call m(x + 1) %}c{% endcall %}",
    "{% macro m(a) %}{{ a }}{{ caller() }}{% endmacro %}{% call m('s,t') %}c{% endcall %}",
    "{% macro m(a, b) %}{{ a }}|{{ b }}{{ caller() }}{% endmacro %}{% call m(1, b=2) %}c{% endcall %}",
    "{% macro m(a, b=5) %}{{ a }}|{{ b }}{{ caller() }}{% endmacro %}{% call m(b=2, a=1) %}c{% endcall %}",
    "{% macro m(a=3.0) %}{{ a }}{{ caller() }}{% endmacro %}{% call m() %}c{% endcall %}",
    "{% macro m(a=x) %}{{ a }}{{ caller() }}{% endmacro %}{% call m() %}c{% endcall %}",
    "{% macro m(a=[1, 2]) %}{{ a }}{{ caller() }}{% endmacro %}{% call m() %}c{% endcall %}",
)


def _context() -> dict[str, object]:
    return {"x": 1, "items": [1, 2, 3], "name": "n" * 40}


def test_a_call_block_does_not_release_the_context() -> None:
    """The context dict and its values keep their reference counts."""
    context = _context()
    dict_before = sys.getrefcount(context)
    values_before = {key: sys.getrefcount(value) for key, value in context.items()}
    for _ in range(RENDERS):
        ENGINE.render_string(CALL_WITH_LIST, context)
    check(
        f"{RENDERS} renders leave the context dict's reference count unchanged",
        sys.getrefcount(context) == dict_before,
        f"{dict_before} -> {sys.getrefcount(context)}",
    )
    values_after = {key: sys.getrefcount(value) for key, value in context.items()}
    check(
        "and every value's",
        values_after == values_before,
        f"{values_before} -> {values_after}",
    )
    check(
        "and the context still holds what it held",
        context == _context(),
        repr(context)[:120],
    )


def test_arguments_bind_as_the_reference_binds_them() -> None:
    for source in CASES:
        text = ENGINE.render_string(source, _context())
        reference = JINJA.from_string(source).render(**_context())
        check(
            f"{source} matches Jinja2",
            text == reference,
            f"ours={text!r} jinja2={reference!r}",
        )


def main() -> bool:
    print("=" * 70)
    print("Template call blocks: argument binding")
    print("=" * 70)
    test_a_call_block_does_not_release_the_context()
    test_arguments_bind_as_the_reference_binds_them()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
