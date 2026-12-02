"""The ``random`` filter is the reference's ``random.choice(seq)``.

# hyper-test: unit

Run: uv run hyper-test template_random_filter

What was wrong
--------------
The engine had no ``random`` filter. Every template that used it was refused
with "No filter named 'random'", where Jinja2 renders one item of the
sequence, and ``{{ nope | random }}`` over an undefined renders nothing.

What this proves
----------------
An item is always one of the sequence's own items, of its own type; every item
of a small sequence is reached; a str yields one of its characters; an empty
sequence and an undefined render nothing, as Jinja2 renders them; a value with
no length is refused, as ``random.choice`` refuses it.

Peak RSS: under 60 MB — a few hundred renders of one-line templates.
"""

from __future__ import annotations

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

ENGINE = TemplateEngine(autoescape=False, auto_reload=False)
JINJA = jinja2.Environment()  # noqa: S701 - parity reference, renders no user data

#: Renders per sampling check: enough that missing one of four items is a
#: chance of (3/4)**400, which does not happen.
DRAWS = 400


def _ours(source: str, ctx: dict[str, object]) -> str:
    return ENGINE.render_string(source, ctx)


def _refused(source: str, ctx: dict[str, object]) -> bool:
    try:
        _ours(source, ctx)
    except Exception:  # noqa: BLE001 - any refusal is the answer here
        return True
    return False


def main() -> bool:
    items = ["a", "b", "c", "d"]
    seen = {_ours("{{ xs | random }}", {"xs": items}) for _ in range(DRAWS)}
    check("every item of a four-item list is reached", seen == set(items), repr(seen))

    ints = [10, 20, 30]
    picked = {_ours("{{ (xs | random) + 1 }}", {"xs": ints}) for _ in range(DRAWS)}
    check(
        "the item is the sequence's own value (an int stays an int)",
        picked == {"11", "21", "31"},
        repr(picked),
    )

    chars = {_ours("{{ s | random }}", {"s": "xyz"}) for _ in range(DRAWS)}
    check("a str yields one of its characters", chars == {"x", "y", "z"}, repr(chars))

    for label, source, ctx in (
        ("an empty list", "[{{ xs | random }}]", {"xs": []}),
        ("an undefined", "[{{ nope | random }}]", {}),
        ("a one-item tuple", "[{{ xs | random }}]", {"xs": (7,)}),
    ):
        ours = _ours(source, ctx)
        theirs = JINJA.from_string(source).render(**ctx)
        check(
            f"{label}: the same answer as Jinja2",
            ours == theirs,
            f"{ours!r} vs {theirs!r}",
        )

    check(
        "a number has no items and is refused",
        _refused("{{ n | random }}", {"n": 5}),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
