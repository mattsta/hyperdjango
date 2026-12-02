"""Compiling a rule set, and deciding with it (plan D23, row F3).

:func:`compile_stage` turns one scope's validated document into a
:class:`StageProgram` for one stage; :func:`evaluate` decides over a CHAIN of
them, widest scope first; :func:`reference` is the same decision made by
walking the documents with ``semantics.holds`` — the definition the compiled
path is held equal to.

The decision, per stage:

* within a scope, each decision field (``catalog.decision_of``) is decided
  by the FIRST rule, in document order, that matches and decides it; a
  matching ``stop`` rule ends that scope's evaluation;
* across scopes, a narrower scope's decision of a field overrides a wider
  one's — unless the wider rule that made it is ``locked``, which no
  narrower scope overrides.

What a program is made of:

* SLOTS — every field the rule set reads, interned once; an input's facts
  are read into a list once per program, absent ones as :data:`ABSENT`;
* a DISCRIMINATION INDEX — for each slot some rule REQUIRES (a top-level
  ``==``/``in``, or one inside a top-level ``and``), the rules each value
  admits as a bitset (a Python int), with the rules that do not constrain it;
  the candidates are the AND across slots, so most rules are never looked at;
* PREDICATES — each condition compiled once into closures over slot
  indexes, literals of their exact kind, globs as compiled patterns and
  windows as the platform's ``WeeklyWindow``;
* a rule is tried only while it can still decide something (or stops).

A program is built for and used by ONE thread (the store holds them in a
thread slot, row F4): its closures are never shared, so nothing is pinned
and nothing is locked.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from fnmatch import translate

from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class
from services.hyperpager.rules.catalog import DELIVERY, Scope, decision_of, field_spec
from services.hyperpager.rules.model import (
    Action,
    Always,
    And,
    Compare,
    Document,
    Duration,
    Exists,
    Expr,
    Label,
    LevelBehaviour,
    ListV,
    Not,
    Num,
    Op,
    Or,
    PageVia,
    Quiet,
    Route,
    Rule,
    SetField,
    Stage,
    Str,
    Suppress,
    Window,
    Word,
)
from services.hyperpager.rules.semantics import Fact, holds, literal, weekly_window


class _Absent(Enum):
    ABSENT = "absent"


ABSENT = _Absent.ABSENT
"""A field the input does not have."""

type Slot = Fact | _Absent
type Predicate = Callable[[Sequence[Slot], datetime], bool]


@dataclass(frozen=True, slots=True)
class PageStep:
    """One message of a page: on ``channel``, ``after_seconds`` after it."""

    channel: str
    after_seconds: int


type DecisionValue = str | int | bool | tuple[PageStep, ...]


@dataclass(frozen=True, slots=True)
class RuleRef:
    """Which rule: its scope's set and version, its position among the
    stage's rules (from 0), its label and line."""

    scope: Scope
    version: int
    index: int
    label: str | None
    line: int


@dataclass(frozen=True, slots=True)
class Decided:
    value: DecisionValue
    rule: RuleRef
    locked: bool


@dataclass(frozen=True, slots=True)
class ScopeTrace:
    """What one scope's rules decided, before precedence: each decision field
    and the rule that won it there."""

    scope: Scope
    version: int
    won: tuple[tuple[str, RuleRef], ...]


@dataclass(frozen=True, slots=True)
class Decision:
    stage: Stage
    decided: frozendict[str, Decided]
    trace: tuple[ScopeTrace, ...]

    def value(self, decision: str) -> DecisionValue | None:
        found = self.decided.get(decision)
        return None if found is None else found.value


# ── Values an action decides ─────────────────────────────────────────────────


def rule_values(rule: Rule) -> tuple[tuple[str, DecisionValue], ...]:
    """``(decision, value)`` for each decision ``rule`` makes, in the order
    first written; every ``page via`` of the rule is one delivery."""
    out: dict[str, DecisionValue] = {}
    steps: list[PageStep] = []
    for action in rule.actions:
        if isinstance(action, PageVia):
            steps.append(PageStep(action.channel, action.after_seconds))
            out.setdefault(DELIVERY, ())
        else:
            out.setdefault(decision_of(action), _value(action))
    if steps:
        out[DELIVERY] = tuple(steps)
    return tuple(out.items())


def _value(action: Action) -> DecisionValue:
    match action:
        case Suppress():
            return True
        case SetField(value=Word(name=name)):
            return name
        case SetField(value=Num(value=number)):
            return int(number)
        case SetField(value=Duration(seconds=seconds)):
            return seconds
        case Route():
            return action.name
        case Label(value=Str(text=text)):
            return text
        case Quiet():
            return action.mode.value
        case LevelBehaviour():
            return action.mode.value
        case _:
            raise AssertionError(f"unvalidated action {action!r}")


# ── Compiling ────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Compiled:
    ref: RuleRef
    predicate: Predicate
    decides: frozenset[str]
    values: tuple[tuple[str, DecisionValue], ...]
    stop: bool
    locked: bool


@dataclass(frozen=True, slots=True)
class _Index:
    """One discriminating slot: the rules each fact key admits, and the
    rules that do not constrain the slot."""

    slot: int
    admits: frozendict[tuple[type, Fact], int]
    wild: int


@dataclass(frozen=True, slots=True)
class StageProgram:
    scope: Scope
    version: int
    stage: Stage
    slots: tuple[str, ...]
    rules: tuple[_Compiled, ...]
    index: tuple[_Index, ...]
    everything: int
    decisions: frozenset[str]
    row_id: int = 0
    """The stored version it was compiled from (0: the built-in rules or a
    service's settings)."""


def _key(fact: Slot) -> tuple[type, Slot]:
    # The kind rides with the value: true is not 1 (semantics).
    return (type(fact), fact)


@dataclass(slots=True)
class _Compiler:
    stage: Stage
    slot_of: dict[str, int]

    def slot(self, dotted: str) -> int:
        found = self.slot_of.get(dotted)
        if found is None:
            found = self.slot_of[dotted] = len(self.slot_of)
        return found

    def predicate(self, expr: Expr) -> Predicate:
        match expr:
            case Always():
                return _always
            case Exists():
                return _exists(self.slot(expr.field.dotted))
            case Compare():
                return self.compare(expr)
            case Window():
                return _window(weekly_window(expr).contains, expr.negated)
            case Not():
                return _not(self.predicate(expr.item))
            case And():
                return _all(tuple(self.predicate(i) for i in expr.items))
            case Or():
                return _any(tuple(self.predicate(i) for i in expr.items))

    def compare(self, node: Compare) -> Predicate:
        spec = field_spec(self.stage, node.field.parts)
        assert spec is not None, f"unvalidated field {node.field.dotted}"
        slot = self.slot(node.field.dotted)
        match node.op, node.value:
            case ((Op.IN | Op.NOT_IN), ListV(items=items)):
                keys = frozenset(_key(literal(i, spec)) for i in items)
                return _in(slot, keys) if node.op is Op.IN else _not_in(slot, keys)
            case Op.EQ, (Str() | Num() | Duration() | Word()) as value:
                fact = literal(value, spec)
                return _eq(slot, type(fact), fact)
            case Op.NE, (Str() | Num() | Duration() | Word()) as value:
                fact = literal(value, spec)
                return _ne(slot, type(fact), fact)
            case Op.MATCHES, Str(text=pattern):
                return _matches(slot, re.compile(translate(pattern)).match)
            case ((Op.LT | Op.LE | Op.GT | Op.GE), (Num() | Duration()) as value):
                bound = literal(value, spec)
                assert type(bound) is Decimal
                return _ORDERED[node.op](slot, bound)
            case _:
                raise AssertionError(f"unvalidated comparison {node!r}")

    def required(self, expr: Expr) -> dict[int, frozenset[tuple[type, Fact]]]:
        """The slots ``expr`` cannot be true without, and the fact keys each
        must hold (an ``==``/``in``, or several in a top-level ``and``)."""
        match expr:
            case Compare(op=Op.EQ | Op.IN):
                spec = field_spec(self.stage, expr.field.parts)
                assert spec is not None
                items = (
                    expr.value.items if isinstance(expr.value, ListV) else (expr.value,)
                )
                return {
                    self.slot(expr.field.dotted): frozenset(
                        _key(literal(i, spec)) for i in items
                    )
                }
            case And():
                merged: dict[int, frozenset[tuple[type, Fact]]] = {}
                for item in expr.items:
                    for slot, keys in self.required(item).items():
                        held = merged.get(slot)
                        merged[slot] = keys if held is None else held & keys
                return merged
            case _:
                return {}


def _always(values: Sequence[Slot], at: datetime) -> bool:
    return True


def _exists(slot: int) -> Predicate:
    def exists(values: Sequence[Slot], at: datetime) -> bool:
        return values[slot] is not ABSENT

    return exists


def _eq(slot: int, kind: type, fact: Fact) -> Predicate:
    def eq(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return type(value) is kind and value == fact

    return eq


def _ne(slot: int, kind: type, fact: Fact) -> Predicate:
    def ne(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return value is not ABSENT and not (type(value) is kind and value == fact)

    return ne


def _in(slot: int, keys: frozenset[tuple[type, Fact]]) -> Predicate:
    def in_(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return (type(value), value) in keys

    return in_


def _not_in(slot: int, keys: frozenset[tuple[type, Fact]]) -> Predicate:
    def not_in(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return value is not ABSENT and (type(value), value) not in keys

    return not_in


def _matches(slot: int, match: Callable[[str], re.Match[str] | None]) -> Predicate:
    # fnmatch.fnmatchcase is this: re.compile(translate(pattern)).match.
    def matches(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return type(value) is str and match(value) is not None

    return matches


def _lt(slot: int, bound: Decimal) -> Predicate:
    def lt(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return type(value) is Decimal and value < bound

    return lt


def _le(slot: int, bound: Decimal) -> Predicate:
    def le(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return type(value) is Decimal and value <= bound

    return le


def _gt(slot: int, bound: Decimal) -> Predicate:
    def gt(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return type(value) is Decimal and value > bound

    return gt


def _ge(slot: int, bound: Decimal) -> Predicate:
    def ge(values: Sequence[Slot], at: datetime) -> bool:
        value = values[slot]
        return type(value) is Decimal and value >= bound

    return ge


_ORDERED: frozendict[Op, Callable[[int, Decimal], Predicate]] = frozendict(
    {Op.LT: _lt, Op.LE: _le, Op.GT: _gt, Op.GE: _ge}
)


def _window(contains: Callable[[datetime], bool], negated: bool) -> Predicate:
    def window(values: Sequence[Slot], at: datetime) -> bool:
        return contains(at) is not negated

    return window


def _not(inner: Predicate) -> Predicate:
    def not_(values: Sequence[Slot], at: datetime) -> bool:
        return not inner(values, at)

    return not_


def _all(items: tuple[Predicate, ...]) -> Predicate:
    def all_(values: Sequence[Slot], at: datetime) -> bool:
        for item in items:
            if not item(values, at):
                return False
        return True

    return all_


def _any(items: tuple[Predicate, ...]) -> Predicate:
    def any_(values: Sequence[Slot], at: datetime) -> bool:
        for item in items:
            if item(values, at):
                return True
        return False

    return any_


def compile_stage(
    scope: Scope, version: int, document: Document, stage: Stage, *, row_id: int = 0
) -> StageProgram:
    """``document``'s rules for ``stage`` as a program (``document`` is one
    ``check`` passed)."""
    compiler = _Compiler(stage, {})
    rules: list[_Compiled] = []
    requirements: list[dict[int, frozenset[tuple[type, Fact]]]] = []
    for index, rule in enumerate(document.rules_of(stage)):
        values = rule_values(rule)
        rules.append(
            _Compiled(
                RuleRef(scope, version, index, rule.label, rule.span.line),
                compiler.predicate(rule.condition),
                frozenset(d for d, _ in values),
                values,
                rule.stop,
                rule.locked,
            )
        )
        requirements.append(compiler.required(rule.condition))
    everything = (1 << len(rules)) - 1
    index: list[_Index] = []
    for slot in sorted({s for r in requirements for s in r}):
        admits: dict[tuple[type, Fact], int] = {}
        wild = 0
        for position, required in enumerate(requirements):
            keys = required.get(slot)
            if keys is None:
                wild |= 1 << position
                continue
            for key in keys:
                admits[key] = admits.get(key, 0) | 1 << position
        index.append(_Index(slot, frozendict(admits), wild))
    return StageProgram(
        scope,
        version,
        stage,
        tuple(compiler.slot_of),
        tuple(rules),
        tuple(index),
        everything,
        frozenset(d for r in rules for d in r.decides),
        row_id,
    )


# ── Deciding ─────────────────────────────────────────────────────────────────

type _Won = dict[str, tuple[DecisionValue, RuleRef, bool]]


def _run(program: StageProgram, facts: Mapping[str, Fact], at: datetime) -> _Won:
    values = [facts.get(name, ABSENT) for name in program.slots]
    candidates = program.everything
    for entry in program.index:
        value = values[entry.slot]
        candidates &= entry.admits.get((type(value), value), 0) | entry.wild
        if not candidates:
            return {}
    won: _Won = {}
    remaining = program.decisions
    rules = program.rules
    while candidates:
        lowest = candidates & -candidates
        candidates ^= lowest
        rule = rules[lowest.bit_length() - 1]
        new = rule.decides & remaining
        if not new and not rule.stop:
            continue
        if not rule.predicate(values, at):
            continue
        for decision, value in rule.values:
            if decision in new:
                won[decision] = (value, rule.ref, rule.locked)
        remaining = remaining - new
        if rule.stop or not remaining:
            break
    return won


def _merge(stage: Stage, per_scope: list[tuple[Scope, int, _Won]]) -> Decision:
    decided: dict[str, Decided] = {}
    trace: list[ScopeTrace] = []
    for scope, version, won in per_scope:
        for decision, (value, ref, locked) in won.items():
            held = decided.get(decision)
            if held is None or not held.locked:
                decided[decision] = Decided(value, ref, locked)
        trace.append(
            ScopeTrace(scope, version, tuple(sorted((d, w[1]) for d, w in won.items())))
        )
    return Decision(stage, frozendict(decided), tuple(trace))


def evaluate(
    chain: Sequence[StageProgram], facts: Mapping[str, Fact], at: datetime
) -> Decision:
    """The decision ``chain`` (one stage's programs, widest scope first)
    makes for ``facts`` at ``at``."""
    assert chain, "a chain holds at least the built-in rules"
    stage = chain[0].stage
    return _merge(stage, [(p.scope, p.version, _run(p, facts, at)) for p in chain])


@dataclass(frozen=True, slots=True)
class ScopedDocument:
    scope: Scope
    version: int
    document: Document


def reference(
    chain: Sequence[ScopedDocument],
    stage: Stage,
    facts: Mapping[str, Fact],
    at: datetime,
) -> Decision:
    """The decision by definition: every rule in order, ``holds`` for each."""
    per_scope: list[tuple[Scope, int, _Won]] = []
    for scoped in chain:
        won: _Won = {}
        for index, rule in enumerate(scoped.document.rules_of(stage)):
            if not holds(rule.condition, stage, facts, at):
                continue
            ref = RuleRef(
                scoped.scope, scoped.version, index, rule.label, rule.span.line
            )
            for decision, value in rule_values(rule):
                if decision not in won:
                    won[decision] = (value, ref, rule.locked)
            if rule.stop:
                break
        per_scope.append((scoped.scope, scoped.version, won))
    return _merge(stage, per_scope)


for _cls in (PageStep, RuleRef, Decided, ScopeTrace, Decision, ScopedDocument):
    pin_class(_cls)
del _cls

__all__ = [
    "ABSENT",
    "Decided",
    "Decision",
    "DecisionValue",
    "PageStep",
    "RuleRef",
    "ScopeTrace",
    "ScopedDocument",
    "StageProgram",
    "compile_stage",
    "evaluate",
    "reference",
    "rule_values",
]
