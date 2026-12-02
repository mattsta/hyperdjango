"""Validating a rule document (plan D23, row F2).

:func:`check` reads a parsed document against the catalog (``catalog``) for
the scope it is written for and reports every finding at once, each with its
line and column and a stable :class:`Code`:

* ERRORS — a document with one is not published (a draft may hold them):
  a field the stage has no such field (with the nearest names), an operator
  or value the field's type does not take, a ``set`` the stage does not
  decide or a value it cannot take, an action the stage takes no part in, a
  stage the scope holds no rules for, two rules with one label, one rule
  deciding one thing twice, a window that is not one (zone, overlapping
  days), a service / policy / channel the organization does not have;
* WARNINGS — published, but probably not what was meant: a rule (or part of
  one) that can never decide anything because an earlier rule decides the
  same whenever it matches (sound: reported only when it is so — see
  :func:`implies`), an ``in []`` that never matches, a decision a wider
  scope's ``locked`` rule may override, ``locked`` where nothing is narrower.

The names a document refers to are the caller's to load (:class:`Names`);
without them references are not checked (a document checked offline).
"""

from dataclasses import dataclass, field
from decimal import Decimal
from difflib import get_close_matches
from fnmatch import fnmatchcase

from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class
from services.hyperpager.models.paging import RULE_DELAY_MAX_MINUTES
from services.hyperpager.rules.catalog import (
    ACTIONS,
    ROUTE_KINDS,
    SCOPE_RANK,
    SCOPE_STAGES,
    SETTABLE,
    FieldSpec,
    FieldType,
    Scope,
    SetSpec,
    ValueKind,
    decision_of,
    field_names,
    field_spec,
)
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
    RouteKind,
    Rule,
    SetField,
    Span,
    Stage,
    Str,
    Suppress,
    Value,
    Window,
    Word,
)
from services.hyperpager.rules.semantics import Fact, literal, weekly_window

DELAY_MAX_SECONDS = RULE_DELAY_MAX_MINUTES * 60
"""``page via … after`` at most this long (a person's page rules' bound)."""


class Level(Enum):
    ERROR = "error"
    WARNING = "warning"


class Code(Enum):
    SYNTAX = "syntax"
    """Not in the grammar (the parser's refusal, as a finding)."""
    BOUNDS = "bounds"
    """Past a bound the parser holds (size, depth, a value that cannot be one)."""
    UNKNOWN_FIELD = "unknown_field"
    OPERATOR = "operator"
    VALUE = "value"
    STAGE_ACTION = "stage_action"
    SCOPE_STAGE = "scope_stage"
    DUPLICATE_LABEL = "duplicate_label"
    DUPLICATE_DECISION = "duplicate_decision"
    WINDOW = "window"
    REFERENCE = "reference"
    SHADOWED = "shadowed"
    PARTLY_SHADOWED = "partly_shadowed"
    EMPTY_LIST = "empty_list"
    LOCKED_ABOVE = "locked_above"
    LOCK_NARROWEST = "lock_narrowest"
    LINT_INCOMPLETE = "lint_incomplete"


@dataclass(frozen=True, slots=True)
class Finding:
    level: Level
    code: Code
    message: str
    line: int
    column: int

    def __str__(self) -> str:
        return f"{self.line}:{self.column}: {self.level.value}: {self.message}"


@dataclass(frozen=True, slots=True)
class Report:
    findings: tuple[Finding, ...]

    @property
    def errors(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.level is Level.ERROR)

    @property
    def warnings(self) -> tuple[Finding, ...]:
        return tuple(f for f in self.findings if f.level is Level.WARNING)

    @property
    def ok(self) -> bool:
        """No errors: publishable."""
        return not self.errors


@dataclass(frozen=True, slots=True)
class Names:
    """What the organization has, by name."""

    services: frozenset[str]
    policies: frozenset[str]
    channels: frozenset[str]


@dataclass(frozen=True, slots=True)
class Lock:
    """A wider scope's ``locked`` rule deciding ``decision`` at ``stage``."""

    scope: Scope
    stage: Stage
    decision: str
    rule: str
    """The rule, as a finding names it: its label, or ``line N``."""


@dataclass(frozen=True, slots=True)
class Context:
    """What a document is checked for."""

    scope: Scope
    names: Names | None = None
    locks: tuple[Lock, ...] = ()


def rule_name(rule: Rule) -> str:
    return repr(rule.label) if rule.label is not None else f"line {rule.span.line}"


def _nearest(word: str, choices: tuple[str, ...] | frozenset[str]) -> str:
    close = get_close_matches(word, sorted(choices), n=1)
    return f" (did you mean {close[0]}?)" if close else ""


def _either(items: tuple[str, ...]) -> str:
    """``a``, ``a or b``, ``a, b or c`` — in the order given."""
    return ", ".join(items[:-1]) + " or " + items[-1] if len(items) > 1 else items[0]


def _words(values: frozenset[str]) -> str:
    return _either(tuple(sorted(values)))


# ── Implication (the shadowing lint) ─────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class _Finite:
    keys: frozenset[tuple[str, Fact]]


@dataclass(frozen=True, slots=True)
class _CoFinite:
    keys: frozenset[tuple[str, Fact]]


@dataclass(frozen=True, slots=True)
class _Interval:
    low: Decimal | None
    low_closed: bool
    high: Decimal | None
    high_closed: bool


@dataclass(frozen=True, slots=True)
class _Glob:
    pattern: str


type _Set = _Finite | _CoFinite | _Interval | _Glob


def _key(fact: Fact) -> tuple[str, Fact]:
    # The kind rides with the value: true is not 1 (semantics: equality of
    # the same kind of fact).
    return (type(fact).__name__, fact)


def _universe(spec: FieldSpec) -> frozenset[tuple[str, Fact]] | None:
    match spec.type:
        case FieldType.ENUM:
            return frozenset(_key(v) for v in spec.values)
        case FieldType.BOOL:
            return frozenset({_key(True), _key(False)})
        case _:
            return None


def _set_of(node: Compare, spec: FieldSpec) -> _Set:
    """The present facts ``node`` is true of."""
    match node.op, node.value:
        case ((Op.IN | Op.NOT_IN), ListV(items=items)):
            keys = frozenset(_key(literal(i, spec)) for i in items)
            found: _Set = _Finite(keys) if node.op is Op.IN else _CoFinite(keys)
        case Op.EQ, (Str() | Num() | Duration() | Word()) as value:
            found = _Finite(frozenset({_key(literal(value, spec))}))
        case Op.NE, (Str() | Num() | Duration() | Word()) as value:
            found = _CoFinite(frozenset({_key(literal(value, spec))}))
        case Op.MATCHES, Str(text=pattern):
            return _Glob(pattern)
        case Op.LT | Op.LE | Op.GT | Op.GE, (Num() | Duration()) as value:
            bound = literal(value, spec)
            assert type(bound) is Decimal
            if node.op in (Op.LT, Op.LE):
                return _Interval(None, False, bound, node.op is Op.LE)
            return _Interval(bound, node.op is Op.GE, None, False)
        case _:
            raise AssertionError(f"unchecked comparison {node!r}")
    universe = _universe(spec)
    if isinstance(found, _CoFinite) and universe is not None:
        return _Finite(universe - found.keys)
    return found


def _decimal(key: tuple[str, Fact]) -> Decimal | None:
    value = key[1]
    return value if type(value) is Decimal else None


def _in_interval(value: Decimal, i: _Interval) -> bool:
    if i.low is not None and (value < i.low or (value == i.low and not i.low_closed)):
        return False
    return not (
        i.high is not None
        and (value > i.high or (value == i.high and not i.high_closed))
    )


def _subset(a: _Set, b: _Set) -> bool:
    match a, b:
        case _, _ if a == b:
            return True
        case _Finite(), _Finite():
            return a.keys <= b.keys
        case _Finite(), _CoFinite():
            return not (a.keys & b.keys)
        case _CoFinite(), _CoFinite():
            return b.keys <= a.keys
        case _Finite(), _Interval():
            return all(
                (d := _decimal(k)) is not None and _in_interval(d, b) for k in a.keys
            )
        case _Finite(), _Glob():
            return all(
                type(k[1]) is str and fnmatchcase(k[1], b.pattern) for k in a.keys
            )
        case _Interval(), _Interval():
            low_ok = b.low is None or (
                a.low is not None
                and (
                    a.low > b.low
                    or (a.low == b.low and (b.low_closed or not a.low_closed))
                )
            )
            high_ok = b.high is None or (
                a.high is not None
                and (
                    a.high < b.high
                    or (a.high == b.high and (b.high_closed or not a.high_closed))
                )
            )
            return low_ok and high_ok
        case _Interval(), _CoFinite():
            return all(
                (d := _decimal(k)) is None or not _in_interval(d, a) for k in b.keys
            )
        case _:
            return False


LINT_STEPS_MAX = 200_000
"""The most implication steps the shadowing lint takes over one document.
An and/or structure can make the question exponential to answer; past this
the lint stops (it never reports a shadow it did not prove) and says so."""


@dataclass(slots=True)
class Implier:
    """Answers :meth:`implies` questions for one stage within a step budget,
    remembering every answer by the identity of the two conditions (they
    live as long as the document being checked)."""

    stage: Stage
    budget: int = LINT_STEPS_MAX
    steps: int = 0
    memo: dict[tuple[int, int], bool] = field(default_factory=dict)

    @property
    def exhausted(self) -> bool:
        return self.steps >= self.budget

    def implies(self, a: Expr, b: Expr) -> bool:
        """Whether ``a`` true means ``b`` true, for every input and instant —
        a SOUND test (True only when it is so; False when it cannot tell, or
        the budget is spent): equal conditions, ``always``, and/or/not
        structure, and one field's comparisons by the sets of facts they are
        true of (an enum's or a boolean's ``!=`` is the rest of its
        values)."""
        key = (id(a), id(b))
        found = self.memo.get(key)
        if found is not None:
            return found
        if self.steps >= self.budget:
            return False
        self.steps += 1
        answer = self._implies(a, b)
        self.memo[key] = answer
        return answer

    def _implies(self, a: Expr, b: Expr) -> bool:
        if a == b:
            return True
        match a, b:
            case _, Always():
                return True
            case _, And():
                return all(self.implies(a, item) for item in b.items)
            case Or(), _:
                return all(self.implies(item, b) for item in a.items)
            case And(), _ if any(self.implies(item, b) for item in a.items):
                return True
            case _, Or() if any(self.implies(a, item) for item in b.items):
                return True
            case Not(), Not():
                return self.implies(b.item, a.item)
            case Compare() | Exists(), Exists():
                return a.field == b.field
            case Compare(), Compare() if a.field == b.field:
                spec = field_spec(self.stage, a.field.parts)
                assert spec is not None
                return _subset(_set_of(a, spec), _set_of(b, spec))
            case _:
                return False


def implies(a: Expr, b: Expr, stage: Stage) -> bool:
    """:meth:`Implier.implies` for one question, with a fresh budget."""
    return Implier(stage).implies(a, b)


# ── The checker ──────────────────────────────────────────────────────────────


@dataclass(slots=True)
class _Checker:
    context: Context
    findings: list[Finding]

    def add(self, level: Level, code: Code, message: str, at: Span) -> None:
        self.findings.append(Finding(level, code, message, at.line, at.column))

    def error(self, code: Code, message: str, at: Span) -> None:
        self.add(Level.ERROR, code, message, at)

    def warn(self, code: Code, message: str, at: Span) -> None:
        self.add(Level.WARNING, code, message, at)

    # ── conditions ──

    def condition(self, expr: Expr, stage: Stage) -> bool:
        """Check ``expr``; whether it is well-typed (the lint reads only
        conditions that are)."""
        match expr:
            case Always():
                return True
            case Exists():
                return (
                    self.field(expr.field.parts, expr.field.dotted, stage, expr.span)
                    is not None
                )
            case Compare():
                return self.compare(expr, stage)
            case Window():
                return self.window(expr)
            case Not():
                return self.condition(expr.item, stage)
            case And() | Or():
                results = [self.condition(item, stage) for item in expr.items]
                return all(results)

    def field(
        self, parts: tuple[str, ...], dotted: str, stage: Stage, at: Span
    ) -> FieldSpec | None:
        spec = field_spec(stage, parts)
        if spec is None:
            self.error(
                Code.UNKNOWN_FIELD,
                f"no field {dotted} at the {stage.value} stage{_nearest(dotted, field_names(stage))}",
                at,
            )
        return spec

    def compare(self, node: Compare, stage: Stage) -> bool:
        spec = self.field(node.field.parts, node.field.dotted, stage, node.field.span)
        if spec is None:
            return False
        op = node.op
        allowed = _OPERATORS[spec.type]
        if op not in allowed:
            self.error(
                Code.OPERATOR,
                f"{node.field.dotted} is {_TYPE_NAMES[spec.type]}: it is compared with "
                f"{_either(tuple(o.value for o in allowed))}, not {op.value}",
                node.span,
            )
            return False
        if op in (Op.IN, Op.NOT_IN):
            if not isinstance(node.value, ListV):
                self.error(
                    Code.VALUE, f"{op.value} takes a list: [a, b, …]", node.value.span
                )
                return False
            if not node.value.items:
                self.warn(
                    Code.EMPTY_LIST,
                    f"{op.value} [] is {'never' if op is Op.IN else 'always (when present)'} true",
                    node.value.span,
                )
            return all(
                self.scalar(item, spec, op, node.field.dotted)
                for item in node.value.items
            )
        if isinstance(node.value, ListV):
            self.error(
                Code.VALUE,
                f"{op.value} takes one value, not a list (in takes a list)",
                node.value.span,
            )
            return False
        return self.scalar(node.value, spec, op, node.field.dotted)

    def scalar(
        self, value: Str | Num | Duration | Word, spec: FieldSpec, op: Op, dotted: str
    ) -> bool:
        if op is Op.MATCHES:
            ok = isinstance(value, Str)
            if not ok:
                self.error(
                    Code.VALUE, 'matches takes a quoted glob: "web-*"', value.span
                )
            return ok
        if op in (Op.LT, Op.LE, Op.GT, Op.GE):
            ok = isinstance(value, Num | Duration)
            if not ok:
                self.error(Code.VALUE, f"{op.value} compares numbers", value.span)
            return ok
        match spec.type, value:
            case FieldType.TEXT, Str():
                return True
            case FieldType.TEXT, Word():
                self.error(
                    Code.VALUE,
                    f'{dotted} is text: quote it ("{value.name}")',
                    value.span,
                )
            case FieldType.TEXT, _:
                self.error(
                    Code.VALUE,
                    f"{dotted} is text: compare it with a quoted string",
                    value.span,
                )
            case FieldType.ENUM, Word() if value.name in spec.values:
                return True
            case FieldType.ENUM, Word():
                self.error(
                    Code.VALUE,
                    f"{dotted} is {_words(spec.values)}, not {value.name}{_nearest(value.name, spec.values)}",
                    value.span,
                )
            case FieldType.ENUM, _:
                self.error(
                    Code.VALUE,
                    f"{dotted} is {_words(spec.values)} (a bare word)",
                    value.span,
                )
            case FieldType.NUMBER, Num() | Duration():
                return True
            case FieldType.NUMBER, _:
                self.error(Code.VALUE, f"{dotted} is a number", value.span)
            case FieldType.BOOL, Word() if value.name in ("true", "false"):
                return True
            case FieldType.BOOL, _:
                self.error(Code.VALUE, f"{dotted} is true or false", value.span)
            case FieldType.JSON, Str() | Num():
                return True
            case FieldType.JSON, Word() if value.name in ("true", "false", "null"):
                return True
            case FieldType.JSON, _:
                self.error(
                    Code.VALUE,
                    f"{dotted} is compared with a quoted string, a number, true, false or null",
                    value.span,
                )
        return False

    def window(self, node: Window) -> bool:
        try:
            weekly_window(node)
        except (TypeError, ValueError) as exc:
            self.error(Code.WINDOW, f"not a window: {exc}", node.span)
            return False
        return True

    # ── actions ──

    def action(self, action: Action, stage: Stage) -> None:
        if type(action) not in ACTIONS[stage]:
            self.error(
                Code.STAGE_ACTION,
                f"the {stage.value} stage takes {_ACTION_LISTS[stage]}, not {_ACTION_NAMES[type(action)]}",
                action.span,
            )
            return
        match action:
            case SetField():
                self.set_field(action, stage)
            case Route():
                self.route(action, stage)
            case Label() if not isinstance(action.value, Str):
                self.error(
                    Code.VALUE,
                    'a label is text: label team = "payments"',
                    action.value.span,
                )
            case PageVia():
                self.page_via(action)
            case _:
                pass

    def set_field(self, action: SetField, stage: Stage) -> None:
        spec = SETTABLE[stage].get(action.name)
        if spec is None:
            decided = sorted(SETTABLE[stage])
            self.error(
                Code.STAGE_ACTION,
                f"the {stage.value} stage does not set {action.name}; it sets "
                f"{_words(frozenset(decided))}{_nearest(action.name, tuple(decided))}",
                action.span,
            )
            return
        self.set_value(action.name, action.value, spec)

    def set_value(self, name: str, value: Value, spec: SetSpec) -> None:
        match spec.kind, value:
            case ValueKind.ENUM, Word() if value.name in spec.values:
                return
            case ValueKind.ENUM, Word():
                message = f"{name} is {_words(spec.values)}, not {value.name}{_nearest(value.name, spec.values)}"
            case ValueKind.ENUM, _:
                message = f"{name} is {_words(spec.values)}"
            case ValueKind.INTEGER, Num() if (
                value.value == value.value.to_integral_value()
                and spec.low <= value.value <= spec.high
            ):
                return
            case ValueKind.INTEGER, _:
                message = f"{name} is a whole number {spec.low} to {spec.high}"
            case ValueKind.DURATION, Duration() if value.seconds <= spec.high:
                return
            case ValueKind.DURATION, _:
                message = f"{name} is a duration of at most {_duration(spec.high)}"
        self.error(Code.VALUE, message, value.span)

    def route(self, action: Route, stage: Stage) -> None:
        if action.kind not in ROUTE_KINDS[stage]:
            (kind,) = ROUTE_KINDS[stage]
            self.error(
                Code.STAGE_ACTION,
                f"the {stage.value} stage routes to a {kind.value}, not a {action.kind.value}",
                action.span,
            )
            return
        names = self.context.names
        if names is None:
            return
        known = names.services if action.kind is RouteKind.SERVICE else names.policies
        if action.name not in known:
            self.error(
                Code.REFERENCE,
                f"no {action.kind.value} named {action.name!r} in this organization"
                f"{_nearest(action.name, known)}",
                action.span,
            )

    def page_via(self, action: PageVia) -> None:
        if action.after_seconds > DELAY_MAX_SECONDS:
            self.error(
                Code.VALUE,
                f"page via … after is at most {_duration(DELAY_MAX_SECONDS)}",
                action.span,
            )
        names = self.context.names
        if names is not None and action.channel not in names.channels:
            self.error(
                Code.REFERENCE,
                f"no channel {action.channel} (the channels are {', '.join(sorted(names.channels))})"
                f"{_nearest(action.channel, names.channels)}"
                if names.channels
                else f"no channel {action.channel}: no channels are installed",
                action.span,
            )

    # ── rules ──

    def rule(self, rule: Rule, stage: Stage) -> bool:
        typed = self.condition(rule.condition, stage)
        seen: set[str] = set()
        deliveries: set[tuple[str, int]] = set()
        for action in rule.actions:
            self.action(action, stage)
            decision = decision_of(action)
            if isinstance(action, PageVia):
                if (action.channel, action.after_seconds) in deliveries:
                    self.error(
                        Code.DUPLICATE_DECISION,
                        f"page via {action.channel} after {_duration(action.after_seconds)} twice",
                        action.span,
                    )
                deliveries.add((action.channel, action.after_seconds))
            elif decision in seen:
                self.error(
                    Code.DUPLICATE_DECISION,
                    f"this rule decides {decision} twice",
                    action.span,
                )
            seen.add(decision)
        if rule.locked and self.context.scope is Scope.USER:
            self.warn(
                Code.LOCK_NARROWEST,
                "locked means nothing in a person's own rules: no scope is narrower",
                rule.span,
            )
        rank = SCOPE_RANK[self.context.scope]
        for lock in self.context.locks:
            if (
                lock.stage is stage
                and lock.decision in seen
                and SCOPE_RANK[lock.scope] < rank
            ):
                self.warn(
                    Code.LOCKED_ABOVE,
                    f"{lock.decision} is locked by the {lock.scope.value} rule {lock.rule}: "
                    "this rule decides it only when that one does not match",
                    rule.span,
                )
        return typed

    def shadowing(
        self,
        rules: tuple[Rule, ...],
        typed: tuple[bool, ...],
        implier: Implier,
    ) -> None:
        decisions = tuple(frozenset(decision_of(a) for a in r.actions) for r in rules)
        for j, later in enumerate(rules):
            if not typed[j]:
                continue
            dead: set[str] = set()
            by: Rule | None = None
            for i in range(j):
                if not typed[i] or not implier.implies(
                    later.condition, rules[i].condition
                ):
                    continue
                earlier = rules[i]
                if earlier.stop:
                    dead = set(decisions[j])
                    by = earlier
                    break
                newly = decisions[j] & decisions[i]
                if newly - dead:
                    dead |= newly
                    by = by or earlier
            if not dead or by is None:
                continue
            if dead >= decisions[j]:
                self.warn(
                    Code.SHADOWED,
                    f"rule {rule_name(later)} never decides anything: rule {rule_name(by)} "
                    f"matches whenever it does{' and stops' if by.stop else ''}",
                    later.span,
                )
            else:
                self.warn(
                    Code.PARTLY_SHADOWED,
                    f"rule {rule_name(later)} never decides {', '.join(sorted(dead))}: "
                    "an earlier rule does whenever it matches",
                    later.span,
                )

    def document(self, document: Document) -> None:
        scope = self.context.scope
        labels: dict[str, Rule] = {}
        for section in document.sections:
            if section.stage not in SCOPE_STAGES[scope]:
                allowed = ", ".join(sorted(s.value for s in SCOPE_STAGES[scope]))
                self.error(
                    Code.SCOPE_STAGE,
                    f"{scope.value} rules are for the {allowed} stage, not {section.stage.value}",
                    section.span,
                )
            for rule in section.rules:
                if rule.label is None:
                    continue
                first = labels.get(rule.label)
                if first is not None:
                    self.error(
                        Code.DUPLICATE_LABEL,
                        f"label {rule.label!r} is the rule at line {first.span.line} too",
                        rule.span,
                    )
                else:
                    labels[rule.label] = rule
        exhausted = False
        for stage in Stage:
            rules = document.rules_of(stage)
            typed = tuple(self.rule(rule, stage) for rule in rules)
            # One budget per stage's lint: the questions of one stage share
            # their conditions (and so their memo).
            implier = Implier(stage)
            self.shadowing(rules, typed, implier)
            exhausted = exhausted or implier.exhausted
        if exhausted:
            self.warn(
                Code.LINT_INCOMPLETE,
                f"the shadowing lint stopped after {LINT_STEPS_MAX} steps: the "
                "conditions are too intricate to check every rule against every "
                "earlier one (no shadow it did not prove is reported)",
                Span(1, 1),
            )


def _duration(seconds: int) -> str:
    for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
        if seconds and seconds % size == 0:
            return f"{seconds // size}{unit}"
    return f"{seconds}s"


_OPERATORS: frozendict[FieldType, tuple[Op, ...]] = frozendict(
    {
        FieldType.TEXT: (Op.EQ, Op.NE, Op.IN, Op.NOT_IN, Op.MATCHES),
        FieldType.ENUM: (Op.EQ, Op.NE, Op.IN, Op.NOT_IN),
        FieldType.NUMBER: (Op.EQ, Op.NE, Op.LT, Op.LE, Op.GT, Op.GE, Op.IN, Op.NOT_IN),
        FieldType.BOOL: (Op.EQ, Op.NE),
        FieldType.JSON: (
            Op.EQ,
            Op.NE,
            Op.LT,
            Op.LE,
            Op.GT,
            Op.GE,
            Op.IN,
            Op.NOT_IN,
            Op.MATCHES,
        ),
    }
)

_TYPE_NAMES: frozendict[FieldType, str] = frozendict(
    {
        FieldType.TEXT: "text",
        FieldType.ENUM: "one of a set of words",
        FieldType.NUMBER: "a number",
        FieldType.BOOL: "true or false",
        FieldType.JSON: "a value the source sent",
    }
)

_ACTION_NAMES: frozendict[type[Action], str] = frozendict(
    {
        Suppress: "suppress",
        SetField: "set",
        Route: "route",
        Label: "label",
        PageVia: "page via",
        Quiet: "quiet",
        LevelBehaviour: "level",
    }
)

_ACTION_LISTS: frozendict[Stage, str] = frozendict(
    {
        stage: _words(frozenset(_ACTION_NAMES[a] for a in ACTIONS[stage]))
        for stage in Stage
    }
)


def check(document: Document, context: Context) -> Report:
    """Every finding about ``document`` written for ``context``, in document
    order (errors and warnings together)."""
    checker = _Checker(context, [])
    checker.document(document)
    ordered = sorted(checker.findings, key=lambda f: (f.line, f.column))
    return Report(tuple(ordered))


for _cls in (
    Finding,
    Report,
    Names,
    Lock,
    Context,
    _Finite,
    _CoFinite,
    _Interval,
    _Glob,
    _Checker,
    Implier,
):
    pin_class(_cls)
del _cls

__all__ = [
    "DELAY_MAX_SECONDS",
    "Code",
    "Context",
    "Finding",
    "Level",
    "Lock",
    "Names",
    "Report",
    "check",
    "Implier",
    "LINT_STEPS_MAX",
    "implies",
    "rule_name",
]
