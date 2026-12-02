#!/usr/bin/env python3
# hyper-test: unit
"""The compiled rule evaluator equals the reference (plan D23, row F3).

* Hypothesis: random chains of one to four scopes (built-in, organization,
  team, service) of random incident-stage rules — conditions over enum,
  number, text, glob, JSON and window fields; one to three decisions each;
  ``stop`` and ``locked`` at random — every document first passing
  ``check`` with no errors; random inputs (each field present or absent) at
  random instants: ``evaluate`` (slots, discrimination index, compiled
  predicates) decides exactly what ``reference`` (every rule, ``holds``)
  decides, values, winning rules, locks and per-scope traces alike — and
  the generated decisions are not vacuous.
* The explanation (``rules.explain``, the walk F7/F8 show) decides exactly
  what the reference does, values and winning rules alike; recorded facts
  round-trip exactly (``facts_to_json``), and what is not a fact is refused.
* By hand: first match per decision field; ``stop`` ends a scope; a
  narrower scope overrides; a ``locked`` wider rule is not overridden (the
  widest lock wins); a rule's ``page via`` actions are one delivery; the
  index of 200 single-service rules is one slot admitting each rule by its
  value; a realistic document decides what it says.

Peak RSS: 220 MB measured.
"""

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check as expect
from hyperdjango.testkit import finish, run_main, run_property
from services.hyperpager.rules.catalog import Scope
from services.hyperpager.rules.check import Context, check
from services.hyperpager.rules.evaluate import (
    PageStep,
    ScopedDocument,
    compile_stage,
    evaluate,
    reference,
)
from services.hyperpager.rules.explain import Source, explain
from services.hyperpager.rules.model import (
    Action,
    Always,
    And,
    Compare,
    DayRange,
    Document,
    Duration,
    Exists,
    Expr,
    FieldPath,
    ListV,
    Not,
    Num,
    Op,
    Or,
    Route,
    RouteKind,
    Rule,
    Section,
    SetField,
    Stage,
    Str,
    Window,
    Word,
)
from services.hyperpager.rules.parse import parse
from services.hyperpager.rules.semantics import Fact, facts_from_json, facts_to_json

STAGE = Stage.INCIDENT
_SCOPES = (Scope.BUILTIN, Scope.ORGANIZATION, Scope.TEAM, Scope.SERVICE)

_URGENCY = FieldPath(("incident", "urgency"))
_PRIORITY = FieldPath(("incident", "priority"))
_TEAM = FieldPath(("labels", "team"))
_TITLE = FieldPath(("incident", "title"))
_SEVERITY = FieldPath(("event", "severity"))
_DETAIL = FieldPath(("event", "details", "n"))

_NUM = st.integers(1, 5).map(lambda n: Num(Decimal(n)))
_SEVERITIES = ["critical", "error", "warning", "info"]


def _words(field: FieldPath, words: list[str]) -> st.SearchStrategy[Expr]:
    return st.one_of(
        st.builds(
            lambda op, w: Compare(field, op, Word(w)),
            st.sampled_from([Op.EQ, Op.NE]),
            st.sampled_from(words),
        ),
        st.builds(
            lambda op, ws: Compare(field, op, ListV(tuple(Word(w) for w in ws))),
            st.sampled_from([Op.IN, Op.NOT_IN]),
            st.lists(st.sampled_from(words), max_size=3, unique=True),
        ),
    )


_ATOMS: st.SearchStrategy[Expr] = st.one_of(
    _words(_URGENCY, ["high", "low"]),
    _words(_SEVERITY, _SEVERITIES),
    st.builds(
        lambda op, n: Compare(_PRIORITY, op, n),
        st.sampled_from([Op.EQ, Op.NE, Op.LT, Op.LE, Op.GT, Op.GE]),
        _NUM,
    ),
    st.builds(
        lambda op, ns: Compare(_PRIORITY, op, ListV(tuple(ns))),
        st.sampled_from([Op.IN, Op.NOT_IN]),
        st.lists(_NUM, max_size=3),
    ),
    st.builds(
        lambda op, s: Compare(_TEAM, op, Str(s)),
        st.sampled_from([Op.EQ, Op.NE]),
        st.sampled_from(["a", "b"]),
    ),
    st.builds(
        lambda ss: Compare(_TEAM, Op.IN, ListV(tuple(Str(s) for s in ss))),
        st.lists(st.sampled_from(["a", "b", "c"]), max_size=2),
    ),
    st.builds(
        lambda g: Compare(_TITLE, Op.MATCHES, Str(g)),
        st.sampled_from(["web-*", "*", "d?", "[dw]*"]),
    ),
    st.builds(
        lambda op, v: Compare(_DETAIL, op, v),
        st.sampled_from([Op.EQ, Op.NE]),
        st.sampled_from([Num(Decimal(1)), Word("true"), Str("x"), Word("null")]),
    ),
    st.builds(
        lambda op, n: Compare(_DETAIL, op, n), st.sampled_from([Op.LT, Op.GE]), _NUM
    ),
    st.builds(
        lambda neg, d, h: Window(
            neg, (DayRange(d, d),), h * 60, ((h + 6) % 24) * 60, "UTC"
        ),
        st.booleans(),
        st.integers(0, 6),
        st.integers(0, 23),
    ),
    st.sampled_from(
        [Exists(f) for f in (_URGENCY, _PRIORITY, _TEAM, _SEVERITY, _DETAIL)]
    ),
    st.just(Always()),
)

CONDITIONS: st.SearchStrategy[Expr] = st.recursive(
    _ATOMS,
    lambda inner: st.one_of(
        inner.map(Not),
        st.lists(inner, min_size=2, max_size=3).map(lambda xs: And(tuple(xs))),
        st.lists(inner, min_size=2, max_size=3).map(lambda xs: Or(tuple(xs))),
    ),
    max_leaves=5,
)

_ACTIONS: tuple[st.SearchStrategy[Action], ...] = (
    st.sampled_from(["high", "low"]).map(lambda u: SetField("urgency", Word(u))),
    _NUM.map(lambda n: SetField("priority", n)),
    st.integers(0, 3600).map(lambda s: SetField("ack_timeout", Duration(s))),
    st.sampled_from(["all_alerts", "any_alert", "human_only"]).map(
        lambda r: SetField("resolution", Word(r))
    ),
    st.sampled_from(["p1", "p2"]).map(lambda p: Route(RouteKind.POLICY, p)),
)


@st.composite
def rules(draw: st.DrawFn) -> Rule:
    picks = draw(
        st.lists(st.integers(0, len(_ACTIONS) - 1), min_size=1, max_size=3, unique=True)
    )
    return Rule(
        draw(st.none()),
        draw(CONDITIONS),
        tuple(draw(_ACTIONS[i]) for i in picks),
        stop=draw(st.booleans()) and draw(st.booleans()),
        locked=draw(st.booleans()) and draw(st.booleans()),
    )


@st.composite
def chains(draw: st.DrawFn) -> tuple[ScopedDocument, ...]:
    count = draw(st.integers(1, len(_SCOPES)))
    out: list[ScopedDocument] = []
    for position, scope in enumerate(_SCOPES[:count]):
        body = tuple(draw(st.lists(rules(), max_size=8)))
        document = Document((Section(STAGE, body),) if body else ())
        report = check(document, Context(scope))
        assert report.ok, report.errors
        out.append(ScopedDocument(scope, position + 1, document))
    return tuple(out)


_WEEK = datetime(2026, 11, 2, tzinfo=UTC)  # a Monday


@st.composite
def inputs(draw: st.DrawFn) -> tuple[dict[str, Fact], datetime]:
    pools: dict[str, list[Fact]] = {
        "incident.urgency": ["high", "low"],
        "incident.priority": [Decimal(n) for n in range(1, 6)],
        "labels.team": ["a", "b", "c"],
        "incident.title": ["web-1", "db", "x"],
        "event.severity": list(_SEVERITIES),
        "event.details.n": [Decimal(1), Decimal(4), True, "x", None],
    }
    facts: dict[str, Fact] = {}
    for name, pool in pools.items():
        if draw(st.booleans()):
            facts[name] = draw(st.sampled_from(pool))
    at = _WEEK + timedelta(minutes=draw(st.integers(0, 7 * 24 * 60 - 1)))
    return facts, at


@dataclass(slots=True)
class _Tally:
    decisions: int = 0
    locked_won: int = 0


_TALLY = _Tally()


@settings(
    max_examples=300,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(chains(), st.lists(inputs(), min_size=1, max_size=12))
def compiled_equals_reference(
    chain: tuple[ScopedDocument, ...], cases: list[tuple[dict[str, Fact], datetime]]
) -> None:
    programs = [compile_stage(s.scope, s.version, s.document, STAGE) for s in chain]
    for facts, at in cases:
        want = reference(chain, STAGE, facts, at)
        got = evaluate(programs, facts, at)
        assert got == want, (facts, at, got, want)
        _TALLY.decisions += len(got.decided)
        _TALLY.locked_won += sum(1 for d in got.decided.values() if d.locked)


# ── By hand ──────────────────────────────────────────────────────────────────

_AT = datetime(2026, 11, 2, 12, tzinfo=UTC)


def _decide(
    texts: list[tuple[Scope, str]], facts: dict[str, Fact], stage: Stage = STAGE
) -> dict[str, object]:
    chain = [
        ScopedDocument(scope, n + 1, parse(text))
        for n, (scope, text) in enumerate(texts)
    ]
    for scoped in chain:
        report = check(scoped.document, Context(scoped.scope))
        assert report.ok, report.errors
    programs = [compile_stage(s.scope, s.version, s.document, stage) for s in chain]
    got = evaluate(programs, facts, _AT)
    assert got == reference(chain, stage, facts, _AT)
    return {
        d: (v.value, v.rule.scope.value, v.rule.index) for d, v in got.decided.items()
    }


def test_precedence() -> None:
    first = _decide(
        [
            (
                Scope.ORGANIZATION,
                "on incident:\n  when always then set urgency low\n"
                "  when always then set urgency high, set priority 2",
            )
        ],
        {},
    )
    expect(
        "first match per decision field",
        first
        == {"urgency": ("low", "organization", 0), "priority": (2, "organization", 1)},
        str(first),
    )
    stopped = _decide(
        [
            (
                Scope.ORGANIZATION,
                "on incident:\n  when always then set urgency low stop\n  when always then set priority 2",
            )
        ],
        {},
    )
    expect(
        "stop ends the scope",
        stopped == {"urgency": ("low", "organization", 0)},
        str(stopped),
    )
    narrower = _decide(
        [
            (
                Scope.BUILTIN,
                "on incident: when always then set urgency high, set priority 3",
            ),
            (
                Scope.SERVICE,
                'on incident: when labels.team == "a" then set urgency low',
            ),
        ],
        {"labels.team": "a"},
    )
    expect(
        "a narrower scope overrides, field by field",
        narrower == {"urgency": ("low", "service", 0), "priority": (3, "builtin", 0)},
        str(narrower),
    )
    locked = _decide(
        [
            (
                Scope.ORGANIZATION,
                "on incident: when always then set urgency high locked",
            ),
            (Scope.TEAM, "on incident: when always then set urgency low locked"),
            (Scope.SERVICE, "on incident: when always then set urgency low"),
        ],
        {},
    )
    expect(
        "the widest lock holds",
        locked == {"urgency": ("high", "organization", 0)},
        str(locked),
    )
    page = _decide(
        [
            (
                Scope.USER,
                "on page: when always then page via sms, page via email after 5m, quiet hold",
            )
        ],
        {},
        stage=Stage.PAGE,
    )
    expect(
        "a rule's page via actions are one delivery",
        page
        == {
            "delivery": ((PageStep("sms", 0), PageStep("email", 300)), "user", 0),
            "quiet": ("hold", "user", 0),
        },
        str(page),
    )


def test_index() -> None:
    text = "on event:\n" + "".join(
        f'  when service.name == "s{i}" then set priority {i % 5 + 1}\n'
        for i in range(200)
    )
    document = parse(text)
    program = compile_stage(Scope.ORGANIZATION, 1, document, Stage.EVENT)
    expect(
        "200 single-service rules: one slot, each value admitting its rule, none wild",
        len(program.index) == 1
        and len(program.index[0].admits) == 200
        and program.index[0].wild == 0,
    )
    got = evaluate([program], {"service.name": "s137"}, _AT)
    expect(
        "the indexed rule decides",
        got.value("priority") == 137 % 5 + 1
        and got.decided["priority"].rule.index == 137,
    )
    expect(
        "no rule admits an unknown service",
        evaluate([program], {"service.name": "nope"}, _AT).decided == {},
    )
    expect(
        "an absent field admits only unconstrained rules",
        evaluate([program], {}, _AT).decided == {},
    )
    mixed = parse(
        'on event:\n  when event.severity in [critical, error] and service.name == "a" then set urgency high\n'
        "  when always then set urgency low"
    )
    program = compile_stage(Scope.ORGANIZATION, 1, mixed, Stage.EVENT)
    expect(
        "an and's conjuncts are each indexed",
        sorted(len(e.admits) for e in program.index) == [1, 2],
    )
    for facts, want in (
        ({"event.severity": "error", "service.name": "a"}, "high"),
        ({"event.severity": "info", "service.name": "a"}, "low"),
        ({"service.name": "a"}, "low"),
    ):
        expect(
            f"wild rules stay candidates: {facts}",
            evaluate([program], facts, _AT).value("urgency") == want,
        )


def test_realistic() -> None:
    org = """
on event:
  staging: when event.source matches "staging-*" then suppress stop
  when event.severity in [critical, error] then set urgency high, label tier = "1"
  when always then set urgency low
"""
    got = _decide(
        [(Scope.ORGANIZATION, org)],
        {"event.source": "staging-eu", "event.severity": "critical"},
        Stage.EVENT,
    )
    expect(
        "staging is suppressed and nothing else decided",
        got == {"suppress": (True, "organization", 0)},
        str(got),
    )
    got = _decide(
        [(Scope.ORGANIZATION, org)],
        {"event.source": "prod", "event.severity": "critical"},
        Stage.EVENT,
    )
    expect(
        "critical: high urgency, labelled",
        got
        == {
            "urgency": ("high", "organization", 1),
            "labels.tier": ("1", "organization", 1),
        },
        str(got),
    )
    got = _decide(
        [(Scope.ORGANIZATION, org)],
        {"event.source": "prod", "event.severity": "info"},
        Stage.EVENT,
    )
    expect("info: low", got == {"urgency": ("low", "organization", 2)}, str(got))


@settings(
    max_examples=200,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)
@given(chains(), st.lists(inputs(), min_size=1, max_size=8))
def explanation_equals_reference(
    chain: tuple[ScopedDocument, ...], cases: list[tuple[dict[str, Fact], datetime]]
) -> None:
    sources = [Source(s.scope, s.version, 0, None, s.document) for s in chain]
    for facts, at in cases:
        want = reference(chain, STAGE, facts, at)
        found = explain(sources, STAGE, facts, at)
        assert found.decided() == {n: d.value for n, d in want.decided.items()}, (
            facts,
            at,
        )
        winners = {f.name: (f.scope, f.version, f.rule, f.locked) for f in found.fields}
        assert winners == {
            n: (d.rule.scope, d.rule.version, d.rule.index, d.locked)
            for n, d in want.decided.items()
        }


_FACTS = st.dictionaries(
    st.text(min_size=1, max_size=12),
    st.one_of(
        st.text(max_size=20),
        st.booleans(),
        st.none(),
        st.decimals(allow_nan=False, allow_infinity=False, places=None),
    ),
    max_size=8,
)


@settings(max_examples=300, deadline=None)
@given(_FACTS)
def facts_round_trip(facts: dict[str, Fact]) -> None:
    encoded = facts_to_json(facts)
    assert json.loads(json.dumps(encoded)) == encoded
    back = facts_from_json(json.loads(json.dumps(encoded)))
    assert back == facts and all(type(back[k]) is type(v) for k, v in facts.items())


def test_explained_lines() -> None:
    text = "on event:\r\n  # a note\x85with a NEL in it\r\n  first: when always then suppress\r\n  second: when always then set urgency low\r\n"
    document = parse(text)
    found = explain(
        [Source(Scope.ORGANIZATION, 1, 0, text, document)], Stage.EVENT, {}, _AT
    )
    sources = [r.source for r in found.programs[0].rules]
    expect(
        "each rule's source line is its own (lines counted by \\n, as the parser counts them)",
        sources
        == [
            "first: when always then suppress",
            "second: when always then set urgency low",
        ],
        repr(sources),
    )


def test_fact_refusals() -> None:
    refused = []
    for bad in (1, 1.5, Decimal("NaN"), Decimal("Infinity"), [1]):
        try:
            facts_to_json({"x": bad})
        except TypeError, ValueError:
            refused.append(True)
        else:
            refused.append(False)
    expect(
        "a value that is not a fact, or a number that is not finite, is refused",
        all(refused),
        str(refused),
    )
    unreadable = []
    for bad in (["number", "abc"], ["number", "NaN"], ["text", 1], ["date", "x"], "x"):
        try:
            facts_from_json({"x": bad})
        except ValueError:
            unreadable.append(True)
        else:
            unreadable.append(False)
    expect(
        "an entry that is not a recorded fact is refused by name",
        all(unreadable),
        str(unreadable),
    )


def main() -> bool:
    run_property(compiled_equals_reference)
    run_property(explanation_equals_reference)
    run_property(facts_round_trip)
    test_fact_refusals()
    test_explained_lines()
    expect("the property decided things", _TALLY.decisions > 500, str(_TALLY.decisions))
    expect("locks won sometimes", _TALLY.locked_won > 0, str(_TALLY.locked_won))
    test_precedence()
    test_index()
    test_realistic()
    return finish()


if __name__ == "__main__":
    run_main(main)
