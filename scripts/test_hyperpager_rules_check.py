#!/usr/bin/env python3
# hyper-test: unit
"""Validating routing rules, and what a condition means (plan D23, row F2).

* A table of documents, each with the EXACT findings ``check`` reports —
  line, column, level, code and message — for the organization and for a
  person's own rules: unknown fields with the nearest name, operators and
  values a field's type does not take, decisions a stage does not make,
  durations and priorities out of range, references the organization does
  not have, windows that are not windows, duplicate labels and decisions,
  stages a scope does not hold, shadowed rules, empty lists, locks.
* A realistic organization document has no findings.
* ``implies`` is SOUND, by brute force: over a finite world of facts
  (present or absent; enum, boolean, number and text fields), whenever it
  says ``a`` implies ``b``, every input ``a`` holds for, ``b`` holds for
  (``semantics.holds`` is the definition) — and it says so often.
* Shadowing is reported: a later rule whose condition narrows an earlier
  one's, deciding what that one decides, is a ``shadowed`` warning.
* The reference semantics by hand: absent fields make every comparison
  false; ``1`` is not ``true``; globs; ``during``/``outside`` across midnight,
  a 24:00 end and the week's wrap, in a real zone.

Peak RSS: 300 MB measured.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from itertools import product

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.testkit import check as expect
from hyperdjango.testkit import finish, run_main, run_property
from services.hyperpager.rules.catalog import Scope, field_spec
from services.hyperpager.rules.check import (
    Code,
    Context,
    Implier,
    Level,
    Lock,
    Names,
    check,
    implies,
)
from services.hyperpager.rules.model import (
    Always,
    And,
    Compare,
    DayRange,
    Document,
    Exists,
    Expr,
    FieldPath,
    ListV,
    Not,
    Num,
    Op,
    Or,
    Quiet,
    QuietMode,
    Rule,
    Section,
    Stage,
    Str,
    Window,
    Word,
)
from services.hyperpager.rules.parse import parse
from services.hyperpager.rules.semantics import Fact, holds

NAMES = Names(
    services=frozenset({"Payments API", "Search"}),
    policies=frozenset({"DB primary"}),
    channels=frozenset({"email", "sms"}),
)
ORG = Context(Scope.ORGANIZATION, NAMES)

type Row = tuple[int, int, Level, Code, str]

E, W = Level.ERROR, Level.WARNING


def _findings(text: str, context: Context) -> list[Row]:
    report = check(parse(text), context)
    return [(f.line, f.column, f.level, f.code, f.message) for f in report.findings]


CASES: list[tuple[str, str, Context, list[Row]]] = [
    (
        "an enum word misspelt, a decision value misspelt",
        "on event:\n  when event.severity == critcal then set urgency hgh",
        ORG,
        [
            (
                2,
                26,
                E,
                Code.VALUE,
                "event.severity is critical, error, info or warning, not critcal (did you mean critical?)",
            ),
            (
                2,
                51,
                E,
                Code.VALUE,
                "urgency is high or low, not hgh (did you mean high?)",
            ),
        ],
    ),
    (
        "an unknown field, with the nearest",
        "on event:\n  when event.sevrity exists then suppress",
        ORG,
        [
            (
                2,
                8,
                E,
                Code.UNKNOWN_FIELD,
                "no field event.sevrity at the event stage (did you mean event.severity?)",
            )
        ],
    ),
    (
        "a field another stage has",
        "on event:\n  when recipient.quiet == true then suppress",
        ORG,
        [(2, 8, E, Code.UNKNOWN_FIELD, "no field recipient.quiet at the event stage")],
    ),
    (
        "text needs quotes; a priority past 5; one decision twice",
        "on event:\n  when event.summary == db then set priority 9, set priority 2",
        ORG,
        [
            (2, 25, E, Code.VALUE, 'event.summary is text: quote it ("db")'),
            (2, 46, E, Code.VALUE, "priority is a whole number 1 to 5"),
            (2, 49, E, Code.DUPLICATE_DECISION, "this rule decides priority twice"),
        ],
    ),
    (
        "an operator an enum does not take; a service the organization lacks",
        'on event:\n  when event.severity < 3 then route service "Payment API"',
        ORG,
        [
            (
                2,
                8,
                E,
                Code.OPERATOR,
                "event.severity is one of a set of words: it is compared with ==, !=, in or not in, not <",
            ),
            (
                2,
                32,
                E,
                Code.REFERENCE,
                "no service named 'Payment API' in this organization (did you mean Payments API?)",
            ),
        ],
    ),
    (
        "in takes a list; == takes one value; matches takes a quoted glob",
        'on event:\n  when event.source in "x" or event.source == ["a"] or event.source matches web then suppress',
        ORG,
        [
            (2, 24, E, Code.VALUE, "in takes a list: [a, b, …]"),
            (2, 47, E, Code.VALUE, "== takes one value, not a list (in takes a list)"),
            (2, 77, E, Code.VALUE, 'matches takes a quoted glob: "web-*"'),
        ],
    ),
    (
        "a duplicate label; a rule after an always-stop is shadowed",
        'on event:\n  a: when always then suppress stop\n  a: when event.source == "x" then suppress',
        ORG,
        [
            (3, 3, E, Code.DUPLICATE_LABEL, "label 'a' is the rule at line 2 too"),
            (
                3,
                3,
                W,
                Code.SHADOWED,
                "rule 'a' never decides anything: rule 'a' matches whenever it does and stops",
            ),
        ],
    ),
    (
        "an incident stage: a timeout too long, a route of the wrong kind, an action it does not take",
        'on incident:\n  when always then set ack_timeout 2d, route service "x", suppress',
        ORG,
        [
            (2, 36, E, Code.VALUE, "ack_timeout is a duration of at most 1d"),
            (
                2,
                40,
                E,
                Code.STAGE_ACTION,
                "the incident stage routes to a policy, not a service",
            ),
            (
                2,
                59,
                E,
                Code.STAGE_ACTION,
                "the incident stage takes route or set, not suppress",
            ),
        ],
    ),
    (
        "a policy the organization lacks; a set the stage does not decide",
        'on incident:\n  when always then route policy "DB", set severity info',
        ORG,
        [
            (
                2,
                20,
                E,
                Code.REFERENCE,
                "no policy named 'DB' in this organization",
            ),
            (
                2,
                39,
                E,
                Code.STAGE_ACTION,
                "the incident stage does not set severity; it sets ack_timeout, auto_resolve, priority, resolution or urgency",
            ),
        ],
    ),
    (
        "a day named twice; a channel that is not one; a delay past an hour",
        'on page:\n  when during mon, mon 09:00-10:00 in "UTC" then page via pager, page via sms after 2h',
        ORG,
        [
            (
                2,
                8,
                E,
                Code.WINDOW,
                "not a window: window 'during' spans Mon 09:00 -> Mon 10:00 and Mon 09:00 -> Mon 10:00 overlap",
            ),
            (
                2,
                50,
                E,
                Code.REFERENCE,
                "no channel pager (the channels are email, sms)",
            ),
            (2, 66, E, Code.VALUE, "page via … after is at most 1h"),
        ],
    ),
    (
        "an unknown zone",
        'on page:\n  when during mon 09:00-10:00 in "Mars/Base" then quiet hold',
        ORG,
        [(2, 8, E, Code.WINDOW, "not a window: unknown time zone 'Mars/Base'")],
    ),
    (
        "a narrower condition deciding the same is shadowed; in [] never matches",
        "on page:\n"
        "  when recipient.quiet == true then quiet hold\n"
        "  when recipient.quiet == true and incident.urgency == low then quiet skip\n"
        "  when incident.urgency in [] then quiet skip",
        ORG,
        [
            (
                3,
                3,
                W,
                Code.SHADOWED,
                "rule line 3 never decides anything: rule line 2 matches whenever it does",
            ),
            (4, 28, W, Code.EMPTY_LIST, "in [] is never true"),
        ],
    ),
    (
        "partly shadowed: one of two decisions is the earlier rule's",
        "on event:\n"
        "  when event.severity in [critical, error] then set urgency high\n"
        "  when event.severity == critical then set urgency low, set priority 1",
        ORG,
        [
            (
                3,
                3,
                W,
                Code.PARTLY_SHADOWED,
                "rule line 3 never decides urgency: an earlier rule does whenever it matches",
            )
        ],
    ),
    (
        "an enum's != is the rest of its values: != low implies == high",
        "on page:\n  when incident.urgency == high then quiet deliver\n  when incident.urgency != low then quiet hold",
        ORG,
        [
            (
                3,
                3,
                W,
                Code.SHADOWED,
                "rule line 3 never decides anything: rule line 2 matches whenever it does",
            )
        ],
    ),
    (
        "number ranges: > 3 implies > 2",
        "on level:\n  when level.number > 2 then level proceed\n  when level.number >= 4 then level wait",
        ORG,
        [
            (
                3,
                3,
                W,
                Code.SHADOWED,
                "rule line 3 never decides anything: rule line 2 matches whenever it does",
            )
        ],
    ),
    (
        "a person's rules hold only the page stage; locked means nothing there; a wider lock",
        "on event:\n  when always then suppress\non page:\n  when always then quiet hold locked",
        Context(
            Scope.USER,
            NAMES,
            (Lock(Scope.ORGANIZATION, Stage.PAGE, "quiet", "'compliance'"),),
        ),
        [
            (1, 1, E, Code.SCOPE_STAGE, "user rules are for the page stage, not event"),
            (
                4,
                3,
                W,
                Code.LOCK_NARROWEST,
                "locked means nothing in a person's own rules: no scope is narrower",
            ),
            (
                4,
                3,
                W,
                Code.LOCKED_ABOVE,
                "quiet is locked by the organization rule 'compliance': this rule decides it only when that one does not match",
            ),
        ],
    ),
    (
        "a label is text; a details path compares JSON",
        'on event:\n  when event.details.region == "eu" and event.details.n > 2 then label team = core',
        ORG,
        [(2, 79, E, Code.VALUE, 'a label is text: label team = "payments"')],
    ),
    (
        "offline (no names): references are not checked",
        'on event:\n  when always then route service "Anything"',
        Context(Scope.SERVICE),
        [],
    ),
]

CLEAN = """
on event:
  staging: when event.source matches "staging-*" then suppress stop
  when event.severity in [critical, error] then set urgency high, label tier = "1"
  when event.details.region == "eu" or event.details.retries >= 3 then set priority 2
  when event.summary matches "*payment*" then route service "Payments API"
on incident:
  when labels.tier == "1" then set ack_timeout 30m, route policy "DB primary"
  when service.name == "Search" then set auto_resolve 4h, set resolution any_alert
on page:
  when recipient.quiet == true and incident.urgency == low then quiet hold
  when during mon-fri 09:00-17:00 in "Europe/London" then page via email
  when always then page via sms, page via email after 5m
on level:
  when incident.urgency == high then level proceed
"""


def test_table() -> None:
    for name, text, context, want in CASES:
        got = _findings(text, context)
        expect(name, got == want, "\n".join(map(repr, got)))
    report = check(parse(CLEAN), ORG)
    expect(
        "a realistic organization document: no findings",
        report.findings == () and report.ok,
        str(report.findings),
    )
    errors = check(parse(CASES[0][1]), ORG)
    expect(
        "errors make a document unpublishable",
        not errors.ok and len(errors.errors) == 2,
    )
    warns = check(parse(CASES[11][1]), ORG)
    expect("warnings do not", warns.ok and len(warns.warnings) == 2)


# ── implies is sound (brute force over a finite world) ───────────────────────

_STAGE = Stage.PAGE
_URGENCY = FieldPath(("incident", "urgency"))
_QUIET = FieldPath(("recipient", "quiet"))
_LEVEL = FieldPath(("level", "number"))
_TEAM = FieldPath(("labels", "team"))
_TITLE = FieldPath(("incident", "title"))

_ABSENT = "absent"
# "absent" (a value no world field takes) marks the field left out.
_WORLD: dict[str, tuple[Fact, ...]] = {
    "incident.urgency": ("high", "low", _ABSENT),
    "recipient.quiet": (True, False, _ABSENT),
    "level.number": (Decimal(0), Decimal(1), Decimal(2), Decimal(3), _ABSENT),
    "labels.team": ("a", "b", _ABSENT),
    "incident.title": ("web-1", "db", _ABSENT),
}


def _inputs() -> list[dict[str, Fact]]:
    names = list(_WORLD)
    out: list[dict[str, Fact]] = []
    for combo in product(*_WORLD.values()):
        out.append({n: v for n, v in zip(names, combo, strict=True) if v != _ABSENT})
    return out


_INPUTS = _inputs()
_AT = datetime(2026, 11, 2, 12, 0, tzinfo=UTC)

_NUMS = st.integers(0, 3).map(lambda n: Num(Decimal(n)))
_ATOMS: st.SearchStrategy[Expr] = st.one_of(
    st.builds(
        lambda op, w: Compare(_URGENCY, op, Word(w)),
        st.sampled_from([Op.EQ, Op.NE]),
        st.sampled_from(["high", "low"]),
    ),
    st.builds(
        lambda op, ws: Compare(_URGENCY, op, ListV(tuple(Word(w) for w in ws))),
        st.sampled_from([Op.IN, Op.NOT_IN]),
        st.lists(st.sampled_from(["high", "low"]), max_size=2, unique=True),
    ),
    st.builds(
        lambda op, b: Compare(_QUIET, op, Word(b)),
        st.sampled_from([Op.EQ, Op.NE]),
        st.sampled_from(["true", "false"]),
    ),
    st.builds(
        lambda op, n: Compare(_LEVEL, op, n),
        st.sampled_from(list(Op)).filter(
            lambda o: o is not Op.MATCHES and o not in (Op.IN, Op.NOT_IN)
        ),
        _NUMS,
    ),
    st.builds(
        lambda op, ns: Compare(_LEVEL, op, ListV(tuple(ns))),
        st.sampled_from([Op.IN, Op.NOT_IN]),
        st.lists(_NUMS, max_size=3),
    ),
    st.builds(
        lambda op, s: Compare(_TEAM, op, Str(s)),
        st.sampled_from([Op.EQ, Op.NE]),
        st.sampled_from(["a", "b"]),
    ),
    st.builds(
        lambda g: Compare(_TITLE, Op.MATCHES, Str(g)),
        st.sampled_from(["web-*", "*", "d?", "x*"]),
    ),
    st.builds(
        lambda s: Compare(_TITLE, Op.EQ, Str(s)), st.sampled_from(["web-1", "db"])
    ),
    st.sampled_from([Exists(f) for f in (_URGENCY, _QUIET, _LEVEL, _TEAM, _TITLE)]),
    st.just(Always()),
)

CONDITIONS: st.SearchStrategy[Expr] = st.recursive(
    _ATOMS,
    lambda inner: st.one_of(
        inner.map(Not),
        st.lists(inner, min_size=2, max_size=3).map(lambda xs: And(tuple(xs))),
        st.lists(inner, min_size=2, max_size=3).map(lambda xs: Or(tuple(xs))),
    ),
    max_leaves=6,
)


def _weaker(a: Expr) -> st.SearchStrategy[Expr]:
    """Conditions ``a`` implies by construction, and others."""
    return st.one_of(
        st.just(a),
        st.just(Always()),
        CONDITIONS.map(lambda x: Or((a, x))),
        CONDITIONS.map(lambda x: Or((x, a))),
        CONDITIONS,
    )


@dataclass(slots=True)
class _Tally:
    claimed: int = 0
    shadowed: int = 0


_TALLY = _Tally()


@settings(max_examples=400, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(CONDITIONS.flatmap(lambda a: st.tuples(st.just(a), _weaker(a))))
def implies_is_sound(pair: tuple[Expr, Expr]) -> None:
    a, b = pair
    if not implies(a, b, _STAGE):
        return
    _TALLY.claimed += 1
    for facts in _INPUTS:
        if holds(a, _STAGE, facts, _AT):
            assert holds(b, _STAGE, facts, _AT), (a, b, facts)


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(CONDITIONS, CONDITIONS)
def a_narrowed_rule_is_shadowed(a: Expr, extra: Expr) -> None:
    # Built as the model directly: the generator draws conditions, not text.
    document = Document(
        (
            Section(
                Stage.PAGE,
                (
                    Rule(None, a, (Quiet(QuietMode.HOLD),)),
                    Rule(None, And((a, extra)), (Quiet(QuietMode.SKIP),)),
                ),
            ),
        )
    )
    codes = [f.code for f in check(document, ORG).findings]
    assert Code.SHADOWED in codes, codes
    _TALLY.shadowed += 1


# ── The reference semantics by hand ──────────────────────────────────────────


def _holds(
    text: str, facts: dict[str, Fact], at: datetime = _AT, stage: str = "page"
) -> bool:
    rule = parse(f"on {stage}: when {text} then quiet hold").sections[0].rules[0]
    return holds(rule.condition, Stage(stage), facts, at)


def test_semantics() -> None:
    expect("absent: == is false", not _holds('labels.team == "a"', {}))
    expect("absent: != is false too", not _holds('labels.team != "a"', {}))
    expect("absent: not in is false", not _holds('labels.team not in ["a"]', {}))
    expect("absent: not (==) is true", _holds('not labels.team == "a"', {}))
    expect(
        "exists",
        _holds("labels.team exists", {"labels.team": "x"})
        and not _holds("labels.team exists", {}),
    )
    details = {
        "event.details.n": Decimal(1),
        "event.details.flag": True,
        "event.details.v": None,
    }
    expect(
        "1 is not true; true is true; null is null",
        not _holds("event.details.n == true", details, stage="event")
        and _holds("event.details.flag == true", details, stage="event")
        and not _holds("event.details.flag == 1", details, stage="event")
        and _holds("event.details.v == null", details, stage="event"),
    )
    expect(
        "a number compares; a string does not",
        _holds("event.details.n < 2", details, stage="event")
        and not _holds("event.details.flag < 2", details, stage="event"),
    )
    expect(
        "a glob is case-sensitive and whole",
        _holds('incident.title matches "web-*"', {"incident.title": "web-12"})
        and not _holds('incident.title matches "web-*"', {"incident.title": "WEB-12"})
        and not _holds('incident.title matches "web"', {"incident.title": "web-12"}),
    )
    expect(
        "2.50 equals 2.5",
        _holds("level.number == 2.50", {"level.number": Decimal("2.5")}),
    )
    london = "Europe/London"
    mon_0930 = datetime(
        2026, 11, 2, 9, 30, tzinfo=UTC
    )  # Monday; London is UTC in November
    mon_1000 = datetime(2026, 11, 2, 10, 0, tzinfo=UTC)
    expect(
        "inside a window", _holds(f'during mon 09:00-10:00 in "{london}"', {}, mon_0930)
    )
    expect(
        "a window's end is outside it",
        not _holds(f'during mon 09:00-10:00 in "{london}"', {}, mon_1000),
    )
    expect(
        "outside is the rest",
        _holds(f'outside mon 09:00-10:00 in "{london}"', {}, mon_1000),
    )
    tue_0300 = datetime(2026, 11, 3, 3, 0, tzinfo=UTC)
    expect(
        "22:00-07:00 runs past midnight",
        _holds(f'during mon 22:00-07:00 in "{london}"', {}, tue_0300),
    )
    expect(
        "Sunday night runs into Monday (the week wraps)",
        _holds(
            'during sun 22:00-07:00 in "UTC"',
            {},
            datetime(2026, 11, 2, 6, 59, tzinfo=UTC),
        ),
    )
    expect(
        "24:00 ends the day",
        _holds(
            'during mon 23:00-24:00 in "UTC"',
            {},
            datetime(2026, 11, 2, 23, 59, tzinfo=UTC),
        )
        and not _holds(
            'during mon 23:00-24:00 in "UTC"',
            {},
            datetime(2026, 11, 3, 0, 0, tzinfo=UTC),
        ),
    )
    summer = datetime(2026, 7, 6, 8, 30, tzinfo=UTC)  # Monday 09:30 in London (BST)
    expect(
        "the zone's offset applies",
        _holds(f'during mon 09:00-10:00 in "{london}"', {}, summer),
    )
    window = (
        parse('on page: when during fri-mon 00:00-24:00 in "UTC" then quiet hold')
        .sections[0]
        .rules[0]
        .condition
    )
    expect(
        "a wrapping day range",
        isinstance(window, Window) and window.days == (DayRange(4, 0),),
    )
    expect(
        "fri-mon covers Sunday, not Wednesday",
        _holds(
            'during fri-mon 00:00-24:00 in "UTC"',
            {},
            datetime(2026, 11, 8, 12, tzinfo=UTC),
        )
        and not _holds(
            'during fri-mon 00:00-24:00 in "UTC"',
            {},
            datetime(2026, 11, 4, 12, tzinfo=UTC),
        ),
    )


def _caterpillar(depth: int, leaf: str) -> Expr:
    """An and/or chain ``depth`` deep: each level one leaf and the rest —
    the shape whose implication question is exponential without a memo."""
    node: Expr = Exists(FieldPath(("labels", f"{leaf}{depth}")))
    for level in range(depth):
        item = Exists(FieldPath(("labels", f"{leaf}{level}")))
        node = And((item, node)) if level % 2 else Or((item, node))
    return node


def _size(expr: Expr) -> int:
    match expr:
        case And() | Or():
            return 1 + sum(_size(i) for i in expr.items)
        case Not():
            return 1 + _size(expr.item)
        case _:
            return 1


def test_lint_is_bounded() -> None:
    a, b = _caterpillar(31, "a"), _caterpillar(31, "b")
    implier = Implier(Stage.PAGE)
    answer = implier.implies(a, b)
    expect(
        "two 31-deep and/or chains: answered within the memo's bound (each pair of nodes once)",
        answer is False
        and 0 < implier.steps <= _size(a) * _size(b)
        and not implier.exhausted,
        f"steps={implier.steps} bound={_size(a) * _size(b)}",
    )
    x, y, p = (Exists(FieldPath(("labels", n))) for n in ("x", "y", "p"))
    narrow, wide = And((p, x)), Or((x, y))
    expect(
        "p and x implies x or y (a full budget proves it)",
        Implier(Stage.PAGE).implies(narrow, wide),
    )
    starved = Implier(Stage.PAGE, budget=1)
    expect(
        "a spent budget answers False — sound: no shadow it did not prove — and says so",
        starved.implies(narrow, wide) is False and starved.exhausted,
    )
    document = Document(
        (
            Section(
                Stage.PAGE,
                (
                    Rule(None, a, (Quiet(QuietMode.HOLD),)),
                    Rule(None, b, (Quiet(QuietMode.SKIP),)),
                ),
            ),
        )
    )
    report = check(document, ORG)
    expect("check of that document completes", report.ok, str(report.findings))


def test_catalog_offers_only_stated_fields() -> None:
    expect(
        "labels are decided at the event stage, read from the incident stage on",
        field_spec(Stage.EVENT, ("labels", "team")) is None
        and all(
            field_spec(s, ("labels", "team")) is not None
            for s in (Stage.INCIDENT, Stage.PAGE, Stage.LEVEL)
        ),
    )


def main() -> bool:
    test_table()
    test_catalog_offers_only_stated_fields()
    test_lint_is_bounded()
    run_property(implies_is_sound)
    expect(
        "implies was claimed often (the soundness property is not vacuous)",
        _TALLY.claimed >= 100,
        str(_TALLY.claimed),
    )
    run_property(a_narrowed_rule_is_shadowed)
    expect("shadowing was exercised", _TALLY.shadowed > 0, str(_TALLY.shadowed))
    test_semantics()
    return finish()


if __name__ == "__main__":
    run_main(main)
