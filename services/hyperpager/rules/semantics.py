"""What a rule's condition MEANS — the reference definition (plan D23, F2/F3).

:func:`holds` decides a condition over an input's facts and instant by
walking the model directly: the obviously-correct reading the compiled
program (row F3) is held equal to, and the definition the validator's
implication lint (``check``) is proved sound against.

* A fact is a string, an exact number (``Decimal``), true/false, or null
  (``None``: a JSON null a source sent). An input carries only the facts it
  has: an ABSENT field makes every comparison on it false — ``!=`` and
  ``not in`` included — and only ``exists`` is true of a present one.
* ``==`` is equality of the same kind of fact: ``1`` is not ``true``, and
  ``"1"`` is not ``1``.
* ``matches`` is a case-sensitive glob (``fnmatch.fnmatchcase``): ``*``,
  ``?``, ``[seq]``.
* ``< <= > >=`` compare numbers; anything else is false.
* ``during``/``outside`` ask the platform's weekly window
  (``hyperdjango.windows.WeeklyWindow``) whether the instant is inside.
"""

from collections.abc import Mapping
from datetime import datetime, time
from decimal import Decimal, InvalidOperation
from fnmatch import fnmatchcase

from hyperdjango.civil import Weekday
from hyperdjango.types import JSONValue
from hyperdjango.windows import WeeklySpan, WeeklyWindow
from services.hyperpager.rules.catalog import FieldSpec, FieldType, field_spec
from services.hyperpager.rules.model import (
    Always,
    And,
    Compare,
    Duration,
    Exists,
    Expr,
    ListV,
    Not,
    Num,
    Op,
    Or,
    Stage,
    Str,
    Window,
    Word,
)

type Fact = str | Decimal | bool | None
type Facts = Mapping[str, Fact]

_WORD_FACTS: frozendict[str, bool | None] = frozendict(
    {"true": True, "false": False, "null": None}
)

_MINUTES_PER_DAY = 24 * 60


def literal(value: Str | Num | Duration | Word, spec: FieldSpec) -> Fact:
    """The fact a rule's value stands for, compared with a ``spec`` field."""
    match value:
        case Str():
            return value.text
        case Num():
            return value.value
        case Duration():
            return Decimal(value.seconds)
        case Word() if (
            spec.type in (FieldType.BOOL, FieldType.JSON) and value.name in _WORD_FACTS
        ):
            return _WORD_FACTS[value.name]
        case Word():
            return value.name


def _same(fact: Fact, other: Fact) -> bool:
    return type(fact) is type(other) and fact == other


def _compare(node: Compare, stage: Stage, facts: Facts) -> bool:
    dotted = node.field.dotted
    if dotted not in facts:
        return False
    fact = facts[dotted]
    spec = field_spec(stage, node.field.parts)
    assert spec is not None, f"{dotted} is not a field at {stage}: validate first"
    match node.op, node.value:
        case Op.IN | Op.NOT_IN, ListV(items=items):
            found = any(_same(fact, literal(item, spec)) for item in items)
            return found if node.op is Op.IN else not found
        case Op.EQ, (Str() | Num() | Duration() | Word()) as value:
            return _same(fact, literal(value, spec))
        case Op.NE, (Str() | Num() | Duration() | Word()) as value:
            return not _same(fact, literal(value, spec))
        case Op.MATCHES, Str(text=pattern):
            return type(fact) is str and fnmatchcase(fact, pattern)
        case ((Op.LT | Op.LE | Op.GT | Op.GE), (Num() | Duration()) as value):
            bound = literal(value, spec)
            if type(fact) is not Decimal or type(bound) is not Decimal:
                return False
            match node.op:
                case Op.LT:
                    return fact < bound
                case Op.LE:
                    return fact <= bound
                case Op.GT:
                    return fact > bound
                case _:
                    return fact >= bound
        case _:
            raise AssertionError(f"{node.op.value} with {node.value!r}: validate first")


def weekly_window(window: Window) -> WeeklyWindow:
    """The platform weekly window a rule's ``during``/``outside`` names
    (``ValueError`` naming why it cannot be one: an unknown zone, a day
    named twice so two spans overlap)."""
    spans: list[WeeklySpan] = []
    for days in window.days:
        span_days = (days.last - days.first) % 7 + 1
        for offset in range(span_days):
            day = (days.first + offset) % 7
            spans.append(_daily_span(day, window.start, window.end))
    label = "during" if not window.negated else "outside"
    return WeeklyWindow(label, window.zone, tuple(spans))


def _clock(minute: int) -> time:
    return time(minute // 60, minute % 60)


def _daily_span(day: int, start: int, end: int) -> WeeklySpan:
    # end at or before start: the span runs past midnight into the next day;
    # 24:00 is the next day's 00:00.
    end_day = day if start < end < _MINUTES_PER_DAY else (day + 1) % 7
    return WeeklySpan(
        Weekday(day), _clock(start), Weekday(end_day), _clock(end % _MINUTES_PER_DAY)
    )


def holds(expr: Expr, stage: Stage, facts: Facts, at: datetime) -> bool:
    """Whether ``expr`` is true of ``facts`` at ``at`` (a validated rule's
    condition at ``stage``)."""
    match expr:
        case Always():
            return True
        case Exists():
            return expr.field.dotted in facts
        case Compare():
            return _compare(expr, stage, facts)
        case Window():
            return weekly_window(expr).contains(at) is not expr.negated
        case Not():
            return not holds(expr.item, stage, facts, at)
        case And():
            return all(holds(item, stage, facts, at) for item in expr.items)
        case Or():
            return any(holds(item, stage, facts, at) for item in expr.items)


# ── Facts as JSON (what a decision's trace records) ──────────────────────────


def facts_to_json(facts: Facts) -> dict[str, JSONValue]:
    """``facts`` as JSON, exactly: each ``[kind, value]`` — a number as its
    exact decimal text, so nothing is rounded. A value that is not a fact
    (or a number that is not finite) is refused (``TypeError`` /
    ``ValueError``)."""
    out: dict[str, JSONValue] = {}
    for name, fact in facts.items():
        match fact:
            case bool():
                out[name] = ["bool", fact]
            case str():
                out[name] = ["text", fact]
            case Decimal() if fact.is_finite():
                out[name] = ["number", str(fact)]
            case Decimal():
                raise ValueError(f"fact {name} is {fact}: not a finite number")
            case None:
                out[name] = ["null", None]
            case _:
                raise TypeError(f"fact {name} is a {type(fact).__name__}, not a fact")
    return out


def facts_from_json(found: dict[str, JSONValue]) -> dict[str, Fact]:
    """The facts :func:`facts_to_json` wrote (``ValueError`` naming the first
    entry that is not one)."""
    out: dict[str, Fact] = {}
    for name, entry in found.items():
        match entry:
            case ["bool", bool() as value]:
                out[name] = value
            case ["text", str() as value]:
                out[name] = value
            case ["number", str() as value]:
                try:
                    number = Decimal(value)
                except InvalidOperation:
                    raise ValueError(
                        f"fact {name}: {value!r} is not a number"
                    ) from None
                if not number.is_finite():
                    raise ValueError(f"fact {name} is {value}: not a finite number")
                out[name] = number
            case ["null", None]:
                out[name] = None
            case _:
                raise ValueError(f"fact {name}: {entry!r} is not a recorded fact")
    return out


__all__ = [
    "Fact",
    "Facts",
    "facts_from_json",
    "facts_to_json",
    "holds",
    "literal",
    "weekly_window",
]
