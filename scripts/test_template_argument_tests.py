"""Template tests that take an argument compare values; join reads its input once.

What was wrong
--------------
* ``select``/``reject`` and ``selectattr``/``rejectattr`` compared an
  ``equalto``/``eq``/``ne`` argument as TEXT: ``selectattr('id', 'equalto', 1)``
  compared every id against the string "1", so integer ids never matched and
  the filter kept nothing; ``ne`` on ``selectattr`` was read as ``eq``; and a
  name argument (``equalto(wanted)``) was compared as the literal word. The
  argument is now resolved once to the value it spells — a quoted string, a
  number, ``true``/``none``, or a name in the context — and the test compares
  values, as Jinja's does (``gt``/``lt``/``sameas``/``divisibleby``/``in``
  included).
* ``join`` tried ``str.join`` on its input first and fell back to converting
  each item. ``map``/``select`` hand ``join`` an iterator; the first attempt
  consumed it before refusing an integer, and the fallback joined the empty
  remainder: ``rows | map(attribute='id') | join(',')`` over integer ids
  rendered nothing. ``join`` materialises its input once.
* ``{% set obj.attr = v %}`` ignored a refused store — an object whose
  ``__setattr__`` raises — and rendered on with the exception pending. The
  render now ends with that exception.

Every case below is rendered by this engine and by Jinja2, and the two must
agree, refusals included.

# hyper-test: unit
"""

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

OURS = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment(autoescape=False)  # noqa: S701 - parity reference

ROWS: list[dict[str, object]] = [
    {"id": 1, "role": "user", "ok": True, "score": 3.5, "tag": None},
    {"id": 2, "role": "tool", "ok": False, "score": 7.0, "tag": "x"},
    {"id": 3, "role": "user", "ok": True, "score": 1.0, "tag": None},
]
CONTEXT: dict[str, object] = {
    "rows": ROWS,
    "nums": [1, 2, 3, 4, 5, 6],
    "words": ["a", "b", "1"],
    "wanted": 2,
    "wanted_role": "tool",
    "keep": [1, 3],
}

CASES: tuple[str, ...] = (
    # selectattr / rejectattr with an integer, a bool, None, a float, a name
    "{{ rows | selectattr('id', 'equalto', 1) | map(attribute='role') | join(',') }}",
    "{{ rows | selectattr('id', 'eq', 2) | map(attribute='role') | join(',') }}",
    "{{ rows | rejectattr('id', 'equalto', 1) | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('id', 'ne', 1) | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('ok', 'equalto', true) | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('tag', 'equalto', none) | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('score', 'gt', 3) | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('id', 'equalto', wanted) | map(attribute='role') | join(',') }}",
    "{{ rows | selectattr('role', 'equalto', wanted_role) | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('role', 'equalto', 'user') | map(attribute='id') | join(',') }}",
    "{{ rows | selectattr('id', 'in', keep) | map(attribute='id') | join(',') }}",
    # select / reject over plain values
    "{{ nums | select('equalto', 2) | join(',') }}",
    "{{ nums | reject('equalto', 2) | join(',') }}",
    "{{ nums | select('ne', 2) | join(',') }}",
    "{{ nums | select('gt', 4) | join(',') }}",
    "{{ nums | select('lessthan', 3) | join(',') }}",
    "{{ nums | select('divisibleby', 3) | join(',') }}",
    "{{ words | select('equalto', '1') | join(',') }}",
    "{{ words | select('equalto', 1) | join(',') }}",
    "{{ nums | select('equalto', wanted) | join(',') }}",
    # join over an iterator of non-strings
    "{{ rows | map(attribute='id') | join(',') }}",
    "{{ rows | map(attribute='score') | join('|') }}",
    "{{ nums | select('odd') | join('-') }}",
    "{{ rows | map(attribute='ok') | join(',') }}",
)


def _ours(source: str) -> str:
    try:
        return OURS.render_string(source, dict(CONTEXT))
    except Exception as exc:  # noqa: BLE001
        # blind-except: a refusal is an outcome compared against the reference.
        return f"ERR {type(exc).__name__}"


def _theirs(source: str) -> str:
    try:
        return JINJA.from_string(source).render(**CONTEXT)
    except Exception as exc:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        return f"ERR {type(exc).__name__}"


def test_parity() -> None:
    for source in CASES:
        ours, theirs = _ours(source), _theirs(source)
        check(f"{source} → {theirs!r}", ours == theirs, f"ours {ours!r}")


class _Refuses:
    """An object whose attribute store raises."""

    def __setattr__(self, name: str, value: object) -> None:
        raise ValueError(f"{name} is read-only")


def test_a_refused_store_ends_the_render() -> None:
    raised: BaseException | None = None
    try:
        OURS.render_string("{% set obj.x = 1 %}after", {"obj": _Refuses()})
    except ValueError as exc:
        raised = exc
    check(
        "{% set obj.x %} on an object whose __setattr__ raises ends the render with it",
        raised is not None and "read-only" in str(raised),
        repr(raised),
    )
    check(
        "and the engine renders the next template cleanly (nothing left pending)",
        OURS.render_string("{{ 1 + 1 }}", {}) == "2",
    )


def main() -> bool:
    test_parity()
    test_a_refused_store_ends_the_render()
    return finish()


if __name__ == "__main__":
    run_main(main)
