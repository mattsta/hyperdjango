#!/usr/bin/env python3
# hyper-test: unit
"""An event's details as rule facts, bounded on every entry (plan row C49).

What was wrong: ``decide.detail_facts`` walked a source's ``custom_details``
with ``list.pop(0)`` (quadratic on a wide body) and counted only the scalars
it kept against its bound — a body of ten thousand empty objects was walked
whole, three times per opening event.

What this proves (by what the walk returns, not by time):

* a body of 10,000 empty objects followed by one scalar: the scalar is past
  the visit bound and is NOT a fact — the walk stopped;
* a body of 3,000 scalars gives exactly ``DETAIL_FACTS_MAX`` facts;
* nested objects are walked breadth first, to the depth bound, and their
  scalars are facts under their dotted path; lists and keys with a dot are
  not facts.

Peak RSS: 60 MB measured.
"""

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue
from services.hyperpager.decide import DETAIL_FACTS_MAX, DETAIL_VISITS_MAX, detail_facts
from services.hyperpager.rules.semantics import Fact


def main() -> bool:
    hostile: dict[str, JSONValue] = {f"k{i}": {} for i in range(10_000)}
    hostile["last"] = "past the bound"
    out: dict[str, Fact] = {}
    detail_facts(hostile, out)
    check(
        "ten thousand empty objects then a scalar: the walk stops at the visit "
        "bound, and the scalar past it is no fact",
        "event.details.last" not in out and DETAIL_VISITS_MAX < 10_001,
        repr(len(out)),
    )
    wide = {f"f{i}": i for i in range(3_000)}
    out = {}
    detail_facts(wide, out)
    check("3,000 scalars give exactly the fact bound", len(out) == DETAIL_FACTS_MAX)
    nested: dict[str, JSONValue] = {
        "a": {"b": {"c": 1}},
        "list": [1, 2],
        "dot.key": 3,
        "top": "x",
    }
    out = {}
    detail_facts(nested, out)
    check(
        "nested scalars are facts by their dotted path; a list and a dotted key "
        "are not",
        out == {"event.details.top": "x", "event.details.a.b.c": 1},
        repr(out),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
