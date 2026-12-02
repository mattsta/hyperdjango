#!/usr/bin/env python3
# hyper-test: unit
"""The routing-rule language's syntax: Lark grammar → typed model → JSON
(plan D23, row F1).

Properties, over documents Hypothesis draws FROM ``rules.lark`` itself
(``hypothesis.extra.lark.from_lark``; every token followed by a separator,
names drawn clear of the keywords):

* a drawn document parses, or is refused by a bound — never a syntax error
  (the grammar and the parser agree), never any other exception;
* the separators mean nothing: the same tokens with spaces, newlines, tabs or
  comments between them parse to the same document with the same digest;
* the JSON projection is JSON (it survives ``json.dumps``/``json.loads``);
* arbitrary text, and drawn documents with a character inserted or removed,
  raise nothing but a ``RuleError``.

And by hand: what each construct parses to; ``and``/``or`` chains flattened,
so ``(a and b) and c``, ``a and (b and c)`` and ``a and b and c`` are one
document; ``2.50`` and ``2.5`` one digest; a keyword is one only where the
grammar takes it (``service.name`` is a field); every bound refused with its
line and column; errors naming what was expected; one parser shared by
eight threads.

Peak RSS: 300 MB measured.
"""

import json
from concurrent.futures import ThreadPoolExecutor
from contextlib import suppress
from dataclasses import dataclass
from decimal import Decimal

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from hypothesis.extra.lark import from_lark
from lark.lexer import PatternStr

from hyperdjango.canonical import jcs
from hyperdjango.testkit import check, finish, run_main, run_property
from services.hyperpager.rules.codec import digest, to_json
from services.hyperpager.rules.model import (
    ACTIONS_MAX,
    DEPTH_MAX,
    DOCUMENT_MAX_BYTES,
    FIELD_PARTS_MAX,
    IDENT_MAX,
    LIST_MAX,
    RULES_MAX,
    STRING_MAX,
    Always,
    And,
    Compare,
    DayRange,
    Duration,
    Exists,
    Expr,
    FieldPath,
    Label,
    LevelBehaviour,
    LevelMode,
    ListV,
    Not,
    Num,
    Op,
    Or,
    PageVia,
    Quiet,
    QuietMode,
    Route,
    RouteKind,
    SetField,
    Stage,
    Str,
    Suppress,
    Window,
    Word,
)
from services.hyperpager.rules.parse import (
    PARSER,
    RuleBoundsError,
    RuleError,
    RuleSyntaxError,
    parse,
)

# A token separator no token can contain (STRING excludes C0 controls).
_SEP = "\x01"
_SEPARATORS = (" ", "\n", "\t", "  ", "\n\n    ", " # a note\n", "\r\n")

_KEYWORDS = frozenset(
    t.pattern.value for t in PARSER.terminals if isinstance(t.pattern, PatternStr)
)
_NAMES = st.from_regex(r"[a-z_][a-z0-9_]{0,8}", fullmatch=True).filter(
    lambda n: n not in _KEYWORDS
)


def _terminal(pattern_regexp: str) -> st.SearchStrategy[str]:
    return st.from_regex(pattern_regexp, fullmatch=True)


def _explicit() -> dict[str, st.SearchStrategy[str]]:
    out: dict[str, st.SearchStrategy[str]] = {}
    for t in PARSER.terminals:
        if t.name in ("WS", "COMMENT"):
            out[t.name] = st.just(" ")
        elif t.name == "NAME":
            out[t.name] = _NAMES.map(lambda s: s + _SEP)
        elif t.name == "STRING":
            out[t.name] = st.text(
                st.characters(codec="utf-8", exclude_categories=("Cc", "Cs")),
                max_size=12,
            ).map(lambda s: json.dumps(s) + _SEP)
        elif t.name == "TIME":
            # In range: the out-of-range times are the hand cases' (bounds).
            out[t.name] = st.builds(
                lambda h, m: f"{h:02d}:{m:02d}{_SEP}",
                st.integers(0, 23),
                st.integers(0, 59),
            )
        elif t.name == "DURATION":
            out[t.name] = st.builds(
                lambda n, u: f"{n}{u}{_SEP}",
                st.integers(0, 29),
                st.sampled_from("smhd"),
            )
        elif isinstance(t.pattern, PatternStr):
            out[t.name] = st.just(t.pattern.value + _SEP)
        else:
            out[t.name] = _terminal(t.pattern.to_regexp()).map(lambda s: s + _SEP)
    return out


DOCUMENTS = from_lark(PARSER, explicit=_explicit())


def _spaced(raw: str) -> str:
    return raw.replace(_SEP, " ")


@dataclass(slots=True)
class _Tally:
    """How many drawn documents parsed: the properties are not vacuous."""

    drawn: int = 0
    parsed: int = 0


_TALLY = _Tally()


# ── Properties ───────────────────────────────────────────────────────────────


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(DOCUMENTS)
def drawn_documents_parse_or_hit_a_bound(raw: str) -> None:
    _TALLY.drawn += 1
    with suppress(RuleBoundsError):
        parse(_spaced(raw))
        _TALLY.parsed += 1


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(DOCUMENTS, st.data())
def separators_mean_nothing(raw: str, data: st.DataObject) -> None:
    try:
        plain = parse(_spaced(raw))
    except RuleBoundsError:
        return
    pieces = raw.split(_SEP)
    seps = data.draw(
        st.lists(
            st.sampled_from(_SEPARATORS), min_size=len(pieces), max_size=len(pieces)
        )
    )
    respaced = "".join(p + s for p, s in zip(pieces, seps, strict=True))
    other = parse(respaced)
    assert other == plain, (respaced, other, plain)
    assert digest(other) == digest(plain)
    assert jcs(to_json(other)) == jcs(to_json(plain))


@settings(max_examples=200, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(DOCUMENTS)
def json_projection_is_json(raw: str) -> None:
    try:
        document = parse(_spaced(raw))
    except RuleBoundsError:
        return
    for spans in (False, True):
        projected = to_json(document, spans=spans)
        assert json.loads(json.dumps(projected)) == projected


@settings(max_examples=300, deadline=None)
@given(st.text(max_size=200))
def arbitrary_text_is_a_rule_error_or_a_document(text: str) -> None:
    with suppress(RuleError):
        parse(text)


@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(DOCUMENTS, st.data())
def a_damaged_document_is_a_rule_error_or_a_document(
    raw: str, data: st.DataObject
) -> None:
    text = _spaced(raw)
    at = data.draw(st.integers(0, len(text)))
    if data.draw(st.booleans()) and at < len(text):
        damaged = text[:at] + text[at + 1 :]
    else:
        damaged = text[:at] + data.draw(st.characters()) + text[at:]
    with suppress(RuleError):
        parse(damaged)


# ── By hand ──────────────────────────────────────────────────────────────────


def _cond(text: str) -> Expr:
    return parse(f"on event: when {text} then suppress").sections[0].rules[0].condition


def _refused(text: str, kind: type[RuleError]) -> RuleError | None:
    try:
        parse(text)
    except kind as exc:
        return exc
    return None


def test_constructs() -> None:
    doc = parse(
        """
        # comments and blank lines are nothing
        on event:
          staging: when event.source matches "staging-*" then suppress stop
          when event.severity in [critical, error] then set urgency high, label team = "core"
          when service.name == "Payments" then route service "Payments API" locked
        on page:
          when during mon-fri, sun 09:00-17:30 in "Europe/London"
            then page via push, page via sms after 2m
          when outside every day 22:00-07:00 in "UTC" then quiet hold
        on level:
          when always then level proceed
        """
    )
    check(
        "three sections, in order",
        [s.stage for s in doc.sections] == [Stage.EVENT, Stage.PAGE, Stage.LEVEL],
    )
    ev = doc.rules_of(Stage.EVENT)
    check(
        "a labelled rule with stop",
        ev[0].label == "staging"
        and ev[0].stop
        and not ev[0].locked
        and ev[0].condition
        == Compare(FieldPath(("event", "source")), Op.MATCHES, Str("staging-*"))
        and ev[0].actions == (Suppress(),),
        repr(ev[0]),
    )
    check(
        "in a list of words; two actions",
        ev[1].condition
        == Compare(
            FieldPath(("event", "severity")),
            Op.IN,
            ListV((Word("critical"), Word("error"))),
        )
        and ev[1].actions
        == (SetField("urgency", Word("high")), Label("team", Str("core"))),
        repr(ev[1]),
    )
    check(
        "service.name is a field; route service a route; locked",
        ev[2].condition
        == Compare(FieldPath(("service", "name")), Op.EQ, Str("Payments"))
        and ev[2].actions == (Route(RouteKind.SERVICE, "Payments API"),)
        and ev[2].locked,
        repr(ev[2]),
    )
    pg = doc.rules_of(Stage.PAGE)
    check(
        "a window over day ranges; a rule across lines; page via defaults to now",
        pg[0].condition
        == Window(
            False,
            (DayRange(0, 4), DayRange(6, 6)),
            9 * 60,
            17 * 60 + 30,
            "Europe/London",
        )
        and pg[0].actions == (PageVia("push", 0), PageVia("sms", 120)),
        repr(pg[0]),
    )
    check(
        "outside every day past midnight",
        pg[1].condition == Window(True, (DayRange(0, 6),), 22 * 60, 7 * 60, "UTC")
        and pg[1].actions == (Quiet(QuietMode.HOLD),),
        repr(pg[1]),
    )
    check(
        "always; level proceed",
        doc.rules_of(Stage.LEVEL)[0].condition == Always()
        and doc.rules_of(Stage.LEVEL)[0].actions
        == (LevelBehaviour(LevelMode.PROCEED),),
    )
    check(
        "positions: the rule and its condition, 1-based",
        (ev[0].span.line, ev[0].span.column) == (4, 11)
        and (ev[0].condition.span.line, ev[0].condition.span.column) == (4, 25),
        f"{ev[0].span} {ev[0].condition.span}",
    )
    check(
        "an empty document is an empty document", parse("  # nothing\n").sections == ()
    )


def test_values_and_operators() -> None:
    check(
        "numbers are exact",
        _cond("a == 2.50") == Compare(FieldPath(("a",)), Op.EQ, Num(Decimal("2.50"))),
    )
    check(
        "negative numbers",
        _cond("a > -3") == Compare(FieldPath(("a",)), Op.GT, Num(Decimal(-3))),
    )
    check(
        "durations in seconds",
        _cond("a <= 1d") == Compare(FieldPath(("a",)), Op.LE, Duration(86400)),
    )
    check(
        "not in",
        _cond("a not in []") == Compare(FieldPath(("a",)), Op.NOT_IN, ListV(())),
    )
    check("exists", _cond("a.b exists") == Exists(FieldPath(("a", "b"))))
    check(
        "JSON string escapes",
        _cond(r'a == "slash\/ \u00e9 \"q\" back\\"')
        == Compare(FieldPath(("a",)), Op.EQ, Str('slash/ é "q" back\\')),
    )
    for op in ("==", "!=", "<", "<=", ">", ">="):
        check(
            f"operator {op}",
            _cond(f"a {op} 1") == Compare(FieldPath(("a",)), Op(op), Num(Decimal(1))),
        )
    check(
        "a day range may wrap past Sunday",
        _cond('during fri-mon 00:00-24:00 in "UTC"')
        == Window(False, (DayRange(4, 0),), 0, 1440, "UTC"),
    )


def test_boolean_structure() -> None:
    a, b, c = (Exists(FieldPath((n,))) for n in "abc")
    flat = And((a, b, c))
    check(
        "a and b and c is one And", _cond("a exists and b exists and c exists") == flat
    )
    check(
        "(a and b) and c is the same",
        _cond("(a exists and b exists) and c exists") == flat,
    )
    check(
        "a and (b and c) is the same",
        _cond("a exists and (b exists and c exists)") == flat,
    )
    check(
        "and binds tighter than or",
        _cond("a exists or b exists and c exists") == Or((a, And((b, c)))),
    )
    check(
        "parentheses override",
        _cond("(a exists or b exists) and c exists") == And((Or((a, b)), c)),
    )
    check("not binds tightest", _cond("not a exists and b exists") == And((Not(a), b)))
    check("redundant parentheses are nothing", _cond("((((a exists))))") == a)
    same = [
        parse(t)
        for t in (
            "on event: when a == 2.5 and (b exists) then set x 1.0",
            "on event:\n  # c\n  when (a == 2.50) and b exists\n  then set x 1",
        )
    ]
    check(
        "equal documents: equal digests",
        same[0] == same[1] and digest(same[0]) == digest(same[1]),
    )
    check(
        "different documents: different digests",
        digest(parse("on event: when a exists then suppress"))
        != digest(parse("on event: when b exists then suppress")),
    )


def test_keywords_are_contextual() -> None:
    doc = parse(
        'on event: when service.name == "x" and level.page exists and policy == event then route policy "p"'
    )
    rule = doc.sections[0].rules[0]
    check(
        "stage, route-kind words are names where a name goes",
        rule.condition
        == And(
            (
                Compare(FieldPath(("service", "name")), Op.EQ, Str("x")),
                Exists(FieldPath(("level", "page"))),
                Compare(FieldPath(("policy",)), Op.EQ, Word("event")),
            )
        ),
        repr(rule.condition),
    )
    err = _refused(
        "on page: when always then quiet hold stop: when always then quiet skip",
        RuleSyntaxError,
    )
    check("a modifier word cannot also be a label", err is not None, str(err))


def test_bounds() -> None:
    def bound(name: str, text: str, line: int, column: int) -> None:
        err = _refused(text, RuleBoundsError)
        check(
            name,
            err is not None and (err.line, err.column) == (line, column),
            str(err),
        )

    big = "on event: when always then suppress\n" * (DOCUMENT_MAX_BYTES // 36 + 1)
    err = _refused(big, RuleBoundsError)
    check("a document past the byte bound", err is not None and err.line == 0, str(err))
    rules = "on event:\n" + "when always then suppress\n" * (RULES_MAX + 1)
    bound("too many rules", rules, RULES_MAX + 2, 1)
    bound(
        "a condition too deep",
        "on event: when " + "not " * DEPTH_MAX + "a exists then suppress",
        1,
        16,
    )
    ok = parse("on event: when " + "not " * (DEPTH_MAX - 1) + "a exists then suppress")
    check("a condition at the depth bound", len(ok.sections) == 1)
    chain = " and ".join(f"a{i} exists" for i in range(200))
    check(
        "a long chain is not deep",
        len(parse(f"on event: when {chain} then suppress").sections) == 1,
    )
    alternating = (
        "on event: when "
        + "(a exists or " * DEPTH_MAX
        + "b exists"
        + ")" * DEPTH_MAX
        + " then suppress"
    )
    check(
        "nested ors flatten: not deep",
        _refused(alternating, RuleBoundsError) is None,
    )
    nested = (
        "on event: when "
        + "(a exists and (b exists or " * (DEPTH_MAX // 2)
        + "c exists"
        + "))" * (DEPTH_MAX // 2)
        + " then suppress"
    )
    check(
        "and/or alternation past the bound",
        _refused(nested, RuleBoundsError) is not None,
    )
    bound(
        "a list too long",
        "on event: when a in [" + ",".join(["1"] * (LIST_MAX + 1)) + "] then suppress",
        1,
        21,
    )
    bound(
        "a string too long",
        'on event: when a == "' + "x" * (STRING_MAX + 1) + '" then suppress',
        1,
        21,
    )
    bound(
        "a name too long",
        "on event: when " + "a" * (IDENT_MAX + 1) + " exists then suppress",
        1,
        16,
    )
    bound(
        "a field with too many parts",
        "on event: when "
        + ".".join(["a"] * (FIELD_PARTS_MAX + 1))
        + " exists then suppress",
        1,
        16,
    )
    bound(
        "too many actions",
        "on event: when always then " + ", ".join(["suppress"] * (ACTIONS_MAX + 1)),
        1,
        11,
    )
    bound(
        "a number too long", "on event: when a == " + "9" * 31 + " then suppress", 1, 21
    )
    bound("a duration past 30 days", "on event: when a == 31d then suppress", 1, 21)
    bound(
        "a duration of 10**400 seconds",
        "on event: when a == " + "9" * 400 + "s then suppress",
        1,
        21,
    )
    bound(
        "not a time of day",
        'on page: when during mon 9:60-10:00 in "UTC" then quiet hold',
        1,
        26,
    )
    bound(
        "24:00 does not start a window",
        'on page: when during mon 24:00-10:00 in "UTC" then quiet hold',
        1,
        26,
    )
    bound(
        "an empty window",
        'on page: when during mon 10:00-10:00 in "UTC" then quiet hold',
        1,
        32,
    )
    check(
        "30 days exactly", parse("on event: when a == 30d then suppress").sections != ()
    )


def test_unstorable_text() -> None:
    for name, text in (
        ("a NUL in a string", 'on event: when a == "x\\u0000" then suppress'),
        ("a lone surrogate in a string", 'on event: when a == "\\ud800" then suppress'),
        ("a tab in a label", 'on event: when always then label k = "a\\tb"'),
        (
            "a control in a route name",
            'on event: when always then route service "a\\u0007"',
        ),
        (
            "a control in a zone name",
            'on page: when during mon 09:00-10:00 in "UTC\\u0000" then quiet hold',
        ),
    ):
        err = _refused(text, RuleBoundsError)
        check(
            f"{name}: refused at parse",
            err is not None and "control character or a lone surrogate" in err.message,
            str(err),
        )
    check(
        "a non-ASCII string is fine",
        parse('on event: when a == "café ☕" then suppress').sections != (),
    )


def test_digest_is_exact() -> None:
    a = parse("on event: when a == " + "1" * 29 + "0 then suppress")
    b = parse("on event: when a == " + "1" * 29 + "1 then suppress")
    check(
        "two 30-digit numbers differing in the last digit: two digests",
        digest(a) != digest(b),
    )
    c = parse("on event: when a == 1." + "0" * 25 + " then suppress")
    d = parse("on event: when a == 1 then suppress")
    check("trailing zeros are one number: one digest", digest(c) == digest(d))


def test_syntax_errors() -> None:
    cases = [
        ("on event: when a then suppress", 1, 18, "expected"),
        ("on event when", 1, 10, "':'"),
        ("on bogus: when always then suppress", 1, 4, "a stage"),
        ("on event: when always then", 1, 27, "ends early"),
        ("\x00", 1, 1, "'on'"),
        (
            "on event:\n  when always then suppress\n  when a == ?? then suppress",
            3,
            13,
            "unexpected",
        ),
        ('on event: when a == "unterminated then suppress', 1, 21, "unexpected"),
    ]
    for text, line, column, says in cases:
        err = _refused(text, RuleSyntaxError)
        check(
            f"syntax error at {line}:{column} ({says})",
            err is not None
            and (err.line, err.column) == (line, column)
            and says in err.message,
            f"{text!r}: {err}",
        )


def test_shared_parser() -> None:
    texts = [f"on event: when a{i} == {i} then set x {i}" for i in range(64)]
    want = [parse(t) for t in texts]
    with ThreadPoolExecutor(8) as pool:
        got = list(pool.map(parse, texts * 8))
    check("eight threads, one parser, the same documents", got == want * 8)


def main() -> bool:
    for prop in (
        drawn_documents_parse_or_hit_a_bound,
        separators_mean_nothing,
        json_projection_is_json,
        arbitrary_text_is_a_rule_error_or_a_document,
        a_damaged_document_is_a_rule_error_or_a_document,
    ):
        run_property(prop)
    check(
        "most drawn documents parse (the properties are about documents)",
        _TALLY.parsed * 2 >= _TALLY.drawn > 0,
        f"{_TALLY.parsed}/{_TALLY.drawn}",
    )
    test_constructs()
    test_values_and_operators()
    test_boolean_structure()
    test_keywords_are_contextual()
    test_bounds()
    test_syntax_errors()
    test_unstorable_text()
    test_digest_is_exact()
    test_shared_parser()
    return finish()


if __name__ == "__main__":
    run_main(main)
