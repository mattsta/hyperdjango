"""The routing-rule language's typed model (plan D23, row F1).

A rule DOCUMENT is sections, one per STAGE of a decision; a section is rules
in order; a rule is ``when <condition> then <actions> [stop] [locked]``.
The text form is ``rules.lark``; ``parse`` (Lark, then a transformer) builds
these nodes and enforces the bounds below. Every node is a frozen, slotted,
pinned dataclass. Where a node came from in the text (``Span``) rides along
for error messages and explanations and is not part of its value:
``compare=False``, so two texts that differ only in whitespace, comments or
parentheses parse to equal documents.

The model says what was WRITTEN. What a field or an action may be at a
stage, and whether the names it uses exist, is the validator's (row F2);
what it does, the compiler's (row F3).
"""

from dataclasses import dataclass, field
from decimal import Decimal

from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class

# ── Bounds: every document is hostile input until proved otherwise ───────────

DOCUMENT_MAX_BYTES = 64 * 1024
RULES_MAX = 500
DEPTH_MAX = 32
LIST_MAX = 256
STRING_MAX = 1024
IDENT_MAX = 64
FIELD_PARTS_MAX = 8
ACTIONS_MAX = 16
NUMBER_DIGITS_MAX = 30
DURATION_MAX_SECONDS = 30 * 24 * 3600


class Stage(Enum):
    """Where a rule set is consulted."""

    EVENT = "event"
    """At ingest: suppress, severity/urgency/priority, route, labels."""
    INCIDENT = "incident"
    """When an incident opens or triggers again: urgency, policy, timeouts."""
    PAGE = "page"
    """For each person paged: channels, delays, quiet-hours behaviour."""
    LEVEL = "level"
    """For an escalation level everyone it reached is quiet and escalating
    through (``quiet escalate_through``): wait out its timeout, or proceed."""


class Op(Enum):
    EQ = "=="
    NE = "!="
    IN = "in"
    NOT_IN = "not in"
    MATCHES = "matches"
    LT = "<"
    LE = "<="
    GT = ">"
    GE = ">="


@dataclass(frozen=True, slots=True)
class Span:
    """Where something is in the text: its first character's 1-based line and
    column, and the line and column just past its last (0: not known)."""

    line: int
    column: int
    end_line: int = 0
    end_column: int = 0


_NOWHERE = Span(0, 0)


def _span() -> Span:
    return field(default=_NOWHERE, compare=False)


# ── Values ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Str:
    text: str
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Num:
    """A number, exactly (a Decimal: no float rounding in a rule)."""

    value: Decimal
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Duration:
    seconds: int
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Word:
    """A bare word: an enum value (``high``, ``critical``) or a channel name."""

    name: str
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class ListV:
    items: tuple[Str | Num | Duration | Word, ...]
    span: Span = _span()


type Value = Str | Num | Duration | Word | ListV


# ── Conditions ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class FieldPath:
    """``event.severity``, ``labels.team``, ``event.details.region``."""

    parts: tuple[str, ...]
    span: Span = _span()

    @property
    def dotted(self) -> str:
        return ".".join(self.parts)


@dataclass(frozen=True, slots=True)
class Compare:
    field: FieldPath
    op: Op
    value: Value
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Exists:
    field: FieldPath
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class DayRange:
    """Weekdays ``first``..``last`` inclusive (0 = Monday … 6 = Sunday)."""

    first: int
    last: int


@dataclass(frozen=True, slots=True)
class Window:
    """``during`` (or ``outside``, ``negated``) the days' local hours
    ``start``–``end`` (minutes of the day; ``end <= start`` runs past
    midnight) in ``zone``."""

    negated: bool
    days: tuple[DayRange, ...]
    start: int
    end: int
    zone: str
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Not:
    item: Expr
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class And:
    items: tuple[Expr, ...]
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Or:
    items: tuple[Expr, ...]
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Always:
    """``always`` — a rule that matches everything (a scope's default)."""

    span: Span = _span()


type Expr = Compare | Exists | Window | Not | And | Or | Always


# ── Actions ──────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Suppress:
    """The event is recorded and nothing is escalated."""

    span: Span = _span()


@dataclass(frozen=True, slots=True)
class SetField:
    """``set urgency high``, ``set severity critical``, ``set priority 2``,
    ``set ack_timeout 15m``."""

    name: str
    value: Value
    span: Span = _span()


class RouteKind(Enum):
    SERVICE = "service"
    POLICY = "policy"


@dataclass(frozen=True, slots=True)
class Route:
    """``route service "Payments API"``, ``route policy "DB primary"``."""

    kind: RouteKind
    name: str
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Label:
    """``label team = "payments"``."""

    key: str
    value: Value
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class PageVia:
    """``page via sms after 2m``: message the person's verified contact on
    that channel this long after the page."""

    channel: str
    after_seconds: int
    span: Span = _span()


class QuietMode(Enum):
    """What a page does inside the person's quiet hours."""

    HOLD = "hold"
    """Wait until quiet hours end (and the step is still theirs)."""
    DELIVER = "deliver"
    """Send anyway."""
    SKIP = "skip"
    """Send nothing to this person for this page."""
    ESCALATE_THROUGH = "escalate_through"
    """Wait, and keep the message for whoever the escalation reaches next."""


@dataclass(frozen=True, slots=True)
class Quiet:
    mode: QuietMode
    span: Span = _span()


class LevelMode(Enum):
    """What a level does when every person it reaches is in quiet hours."""

    WAIT = "wait"
    PROCEED = "proceed"


@dataclass(frozen=True, slots=True)
class LevelBehaviour:
    mode: LevelMode
    span: Span = _span()


type Action = Suppress | SetField | Route | Label | PageVia | Quiet | LevelBehaviour


# ── Rules and documents ──────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Rule:
    """``[label:] when <condition> then <actions> [stop] [locked]``.

    ``stop`` ends this scope's evaluation for the stage once this rule
    matched; ``locked`` makes the decision fields it sets unoverridable by a
    narrower scope (an organization's compliance rule)."""

    label: str | None
    condition: Expr
    actions: tuple[Action, ...]
    stop: bool = False
    locked: bool = False
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Section:
    stage: Stage
    rules: tuple[Rule, ...]
    span: Span = _span()


@dataclass(frozen=True, slots=True)
class Document:
    sections: tuple[Section, ...]

    def rules_of(self, stage: Stage) -> tuple[Rule, ...]:
        """Every rule of ``stage``, in document order."""
        return tuple(r for s in self.sections if s.stage is stage for r in s.rules)


for _cls in (
    Span,
    Str,
    Num,
    Duration,
    Word,
    ListV,
    FieldPath,
    Compare,
    Exists,
    DayRange,
    Window,
    Not,
    And,
    Or,
    Always,
    Suppress,
    SetField,
    Route,
    Label,
    PageVia,
    Quiet,
    LevelBehaviour,
    Rule,
    Section,
    Document,
):
    pin_class(_cls)
del _cls
