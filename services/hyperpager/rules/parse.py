"""Text → :class:`~services.hyperpager.rules.model.Document` (plan D23, row F1).

The grammar is ``rules.lark``; Lark parses it (LALR(1), contextual lexer,
positions propagated) and :class:`_Build` — a non-recursive Lark transformer,
so a deep document cannot exhaust the stack — turns the tree into the typed
model while it enforces the bounds in ``model``. Every refusal is a
:class:`RuleError` naming the line and column it is about:

* :class:`RuleSyntaxError` — the text is not in the grammar (what Lark says
  it expected there, by name);
* :class:`RuleBoundsError` — it is, but it is larger than a document may be
  (too long, too many rules, too deep, a name or string or list too long), or
  a value that cannot be one (``25:00``, a duration past 30 days).

What the words MEAN (does the field exist at that stage, is ``high`` an
urgency) is the validator's (row F2).
"""

import json
from decimal import Decimal
from pathlib import Path

from lark import Lark, Token, Transformer_NonRecursive, Tree, v_args
from lark.exceptions import (
    UnexpectedCharacters,
    UnexpectedEOF,
    UnexpectedInput,
    UnexpectedToken,
    VisitError,
)
from lark.lexer import PatternStr
from lark.tree import Meta

from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.timedeltas import DURATION_UNITS
from services.hyperpager.rules.model import (
    ACTIONS_MAX,
    DEPTH_MAX,
    DOCUMENT_MAX_BYTES,
    DURATION_MAX_SECONDS,
    FIELD_PARTS_MAX,
    IDENT_MAX,
    LIST_MAX,
    NUMBER_DIGITS_MAX,
    RULES_MAX,
    STRING_MAX,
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
    Rule,
    Section,
    SetField,
    Span,
    Stage,
    Str,
    Suppress,
    Value,
    Window,
    Word,
)

GRAMMAR_PATH = Path(__file__).with_name("rules.lark")

PARSER = Lark(
    GRAMMAR_PATH.read_text(encoding="utf-8"),
    parser="lalr",
    lexer="contextual",
    propagate_positions=True,
    maybe_placeholders=True,
)
"""The one parser (Lark's LALR parser is reentrant: one per process)."""


class RuleError(ValueError):
    """A document refused, at ``line``:``column`` (1-based; 0 when the
    refusal is about the whole document)."""

    def __init__(self, message: str, line: int = 0, column: int = 0) -> None:
        self.message = message
        self.line = line
        self.column = column
        where = f"line {line}, column {column}: " if line else ""
        super().__init__(where + message)


class RuleSyntaxError(RuleError):
    """The text is not in the grammar."""


class RuleBoundsError(RuleError):
    """In the grammar, but past a bound or not a possible value."""


register_exception_status(RuleError, 400, safe_detail=True)

# How a terminal is named in an error: the keyword itself, or what it is.
_TERMINAL_NAMES = frozendict(
    {
        "NAME": "a name",
        "STRING": 'a "quoted string"',
        "NUMBER": "a number",
        "DURATION": "a duration (30s, 5m, 2h, 1d)",
        "TIME": "a time (09:00)",
        "OP": "a comparison (== != < <= > >=)",
        "STAGE": "a stage (event, incident, page, level)",
        "DAY": "a day (mon … sun)",
        "ROUTE_KIND": "service or policy",
        "QUIET_MODE": "hold, deliver, skip or escalate_through",
        "LEVEL_MODE": "wait or proceed",
        "$END": "the end of the document",
    }
)

_DAYS = frozendict(
    {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
)
_DURATION_DIGITS_MAX = len(str(DURATION_MAX_SECONDS))
_MINUTES_PER_DAY = 24 * 60


def _terminal_name(name: str) -> str:
    named = _TERMINAL_NAMES.get(name)
    if named is not None:
        return named
    pattern = PARSER.get_terminal(name).pattern
    if isinstance(pattern, PatternStr):
        return f"'{pattern.value}'"
    return name.lower()


def _expected(names: set[str] | frozenset[str]) -> str:
    return ", ".join(sorted(_terminal_name(n) for n in names))


def _end_of(text: str) -> tuple[int, int]:
    """The line and column just past the last character of ``text``."""
    return text.count("\n") + 1, len(text) - text.rfind("\n")


def _syntax_error(exc: UnexpectedInput, text: str) -> RuleSyntaxError:
    """Lark's refusal, said in the language's words, where it happened. At
    the end of the text Lark reports the LAST token's start; the refusal is
    about what is missing after it, so it points just past that token."""
    match exc:
        case UnexpectedToken() if exc.token.type == "$END":
            what, expected = "the document ends early", exc.expected
            if exc.token.end_line is not None and exc.token.end_column is not None:
                line, column = exc.token.end_line, exc.token.end_column
            else:
                line, column = _end_of(text)
        case UnexpectedToken():
            what, expected = f"unexpected {exc.token.value!r}", exc.expected
            line, column = exc.line, exc.column
        case UnexpectedCharacters():
            what, expected = f"unexpected {text[exc.pos_in_stream]!r}", exc.allowed
            line, column = exc.line, exc.column
        case UnexpectedEOF():
            what, expected = "the document ends early", exc.expected
            line, column = _end_of(text)
        case _:
            what, expected = "not a rule document", set()
            line, column = _end_of(text)
    tail = f"; expected {_expected(expected)}" if expected else ""
    return RuleSyntaxError(what + tail, line, column)


def _span(meta: Meta) -> Span:
    return Span(meta.line, meta.column, meta.end_line, meta.end_column)


def _at(token: Token) -> Span:
    return Span(
        token.line or 0, token.column or 0, token.end_line or 0, token.end_column or 0
    )


def _refuse(message: str, where: Span) -> RuleBoundsError:
    return RuleBoundsError(message, where.line, where.column)


def _name(token: Token) -> str:
    if len(token) > IDENT_MAX:
        raise _refuse(f"a name is at most {IDENT_MAX} characters", _at(token))
    return str(token)


def _unstored(text: str) -> bool:
    """Whether ``text`` holds what no stored or sent text may: a C0 control
    or DEL (PostgreSQL text and JSON refuse NUL; the rest is no name or
    label anyone means) or a lone surrogate (not UTF-8)."""
    return any(
        ord(c) < 0x20 or ord(c) == 0x7F or 0xD800 <= ord(c) <= 0xDFFF for c in text
    )


def _quoted(token: Token, limit: int, what: str, where: Span) -> str:
    """A quoted literal's text (JSON escapes), bounded and storable."""
    text = json.loads(token)
    if len(text) > limit:
        raise _refuse(f"{what} is at most {limit} characters", where)
    if _unstored(text):
        raise _refuse(f"{what} holds a control character or a lone surrogate", where)
    return text


def _seconds(token: Token) -> int:
    digits, unit = token[:-1], token[-1]
    if len(digits) > _DURATION_DIGITS_MAX:
        raise _refuse("a duration is at most 30 days", _at(token))
    seconds = int(digits) * DURATION_UNITS[unit]
    if seconds > DURATION_MAX_SECONDS:
        raise _refuse("a duration is at most 30 days", _at(token))
    return seconds


def _minutes(token: Token, *, end: bool) -> int:
    hours, minutes = (int(part) for part in token.split(":"))
    total = hours * 60 + minutes
    if (
        minutes > 59
        or total > _MINUTES_PER_DAY
        or (total == _MINUTES_PER_DAY and not end)
    ):
        raise _refuse(f"{token} is not a time of day", _at(token))
    return total


@v_args(meta=True)
class _Build(Transformer_NonRecursive[Token, Document]):
    """The tree → the model, bottom-up, bounding as it goes.

    ``_depth`` holds each condition node's nesting depth by identity: the
    children are alive until their parent is built, so an id is never
    reused while it is a key."""

    def __init__(self) -> None:
        super().__init__()
        self._depth: dict[int, int] = {}
        self._rules = 0

    # ── Values ──

    def string(self, meta: Meta, children: list[Token]) -> Str:
        return Str(
            _quoted(children[0], STRING_MAX, "a string", _span(meta)), _span(meta)
        )

    def number(self, meta: Meta, children: list[Token]) -> Num:
        token = children[0]
        # The grammar's NUMBER is ASCII: [-] digits [. digits].
        if len(token.lstrip("-").replace(".", "")) > NUMBER_DIGITS_MAX:
            raise _refuse(
                f"a number is at most {NUMBER_DIGITS_MAX} digits", _span(meta)
            )
        return Num(Decimal(token), _span(meta))

    def duration(self, meta: Meta, children: list[Token]) -> Duration:
        return Duration(_seconds(children[0]), _span(meta))

    def word(self, meta: Meta, children: list[Token]) -> Word:
        return Word(_name(children[0]), _span(meta))

    def empty_list(self, meta: Meta, children: list[Token]) -> ListV:
        return ListV((), _span(meta))

    def list(self, meta: Meta, children: list[Str | Num | Duration | Word]) -> ListV:
        if len(children) > LIST_MAX:
            raise _refuse(f"a list is at most {LIST_MAX} items", _span(meta))
        return ListV(tuple(children), _span(meta))

    # ── Conditions ──

    def field(self, meta: Meta, children: list[Token]) -> FieldPath:
        if len(children) > FIELD_PARTS_MAX:
            raise _refuse(f"a field is at most {FIELD_PARTS_MAX} parts", _span(meta))
        return FieldPath(tuple(_name(part) for part in children), _span(meta))

    def _leaf[E: Expr](self, node: E) -> E:
        self._depth[id(node)] = 1
        return node

    def _branch[E: Expr](self, node: E, items: tuple[Expr, ...], meta: Meta) -> E:
        depth = 1 + max(self._depth.pop(id(item)) for item in items)
        if depth > DEPTH_MAX:
            raise _refuse(f"a condition nests at most {DEPTH_MAX} deep", _span(meta))
        self._depth[id(node)] = depth
        return node

    def compare(self, meta: Meta, children: list[FieldPath | Token | Value]) -> Compare:
        field, op, value = children
        return self._leaf(Compare(field, Op(str(op)), value, _span(meta)))

    def in_(self, meta: Meta, children: list[FieldPath | Value]) -> Compare:
        field, value = children
        return self._leaf(Compare(field, Op.IN, value, _span(meta)))

    def not_in(self, meta: Meta, children: list[FieldPath | Value]) -> Compare:
        field, value = children
        return self._leaf(Compare(field, Op.NOT_IN, value, _span(meta)))

    def matches(self, meta: Meta, children: list[FieldPath | Value]) -> Compare:
        field, value = children
        return self._leaf(Compare(field, Op.MATCHES, value, _span(meta)))

    def exists(self, meta: Meta, children: list[FieldPath]) -> Exists:
        return self._leaf(Exists(children[0], _span(meta)))

    def always(self, meta: Meta, children: list[Token]) -> Always:
        return self._leaf(Always(_span(meta)))

    def every_day(self, meta: Meta, children: list[Token]) -> tuple[DayRange, ...]:
        return (DayRange(0, 6),)

    def day_range(self, meta: Meta, children: list[Token | None]) -> DayRange:
        first, last = children
        assert first is not None
        start = _DAYS[first]
        return DayRange(start, start if last is None else _DAYS[last])

    def day_ranges(self, meta: Meta, children: list[DayRange]) -> tuple[DayRange, ...]:
        return tuple(children)

    def _window(
        self, meta: Meta, children: list[tuple[DayRange, ...] | Token], *, negated: bool
    ) -> Window:
        days, start, end, zone = children
        assert isinstance(days, tuple) and isinstance(start, Token)
        assert isinstance(end, Token) and isinstance(zone, Token)
        first, last = _minutes(start, end=False), _minutes(end, end=True)
        if first == last:
            raise _refuse("a window's start and end are the same time", _at(end))
        name = _quoted(zone, IDENT_MAX, "a zone name", _at(zone))
        return self._leaf(Window(negated, days, first, last, name, _span(meta)))

    def during(
        self, meta: Meta, children: list[tuple[DayRange, ...] | Token]
    ) -> Window:
        return self._window(meta, children, negated=False)

    def outside(
        self, meta: Meta, children: list[tuple[DayRange, ...] | Token]
    ) -> Window:
        return self._window(meta, children, negated=True)

    def not_(self, meta: Meta, children: list[Expr]) -> Not:
        return self._branch(Not(children[0], _span(meta)), (children[0],), meta)

    def and_(self, meta: Meta, children: list[Expr]) -> And:
        return self._flat(And, children, meta)

    def or_(self, meta: Meta, children: list[Expr]) -> Or:
        return self._flat(Or, children, meta)

    def _flat[E: And | Or](self, kind: type[E], children: list[Expr], meta: Meta) -> E:
        """``a and b and c`` is one And of three — the left-recursive tree
        flattened, as is a parenthesised And inside an And. A flattened
        child's items sit one level higher than the child did."""
        items: list[Expr] = []
        depth = 0
        for child in children:
            child_depth = self._depth.pop(id(child))
            if isinstance(child, kind):
                items.extend(child.items)
                depth = max(depth, child_depth - 1)
            else:
                items.append(child)
                depth = max(depth, child_depth)
        if depth + 1 > DEPTH_MAX:
            raise _refuse(f"a condition nests at most {DEPTH_MAX} deep", _span(meta))
        node = kind(tuple(items), _span(meta))
        self._depth[id(node)] = depth + 1
        return node

    # ── Actions ──

    def suppress(self, meta: Meta, children: list[Token]) -> Suppress:
        return Suppress(_span(meta))

    def set_(self, meta: Meta, children: list[Token | Value]) -> SetField:
        name, value = children
        assert isinstance(name, Token)
        return SetField(_name(name), value, _span(meta))

    def route(self, meta: Meta, children: list[Token]) -> Route:
        kind, name = children
        text = _quoted(name, STRING_MAX, "a string", _at(name))
        return Route(RouteKind(str(kind)), text, _span(meta))

    def label(self, meta: Meta, children: list[Token | Value]) -> Label:
        key, value = children
        assert isinstance(key, Token)
        return Label(_name(key), value, _span(meta))

    def page_via(self, meta: Meta, children: list[Token | None]) -> PageVia:
        channel, after = children
        assert channel is not None
        return PageVia(
            _name(channel), 0 if after is None else _seconds(after), _span(meta)
        )

    def quiet(self, meta: Meta, children: list[Token]) -> Quiet:
        return Quiet(QuietMode(str(children[0])), _span(meta))

    def level(self, meta: Meta, children: list[Token]) -> LevelBehaviour:
        return LevelBehaviour(LevelMode(str(children[0])), _span(meta))

    # ── Rules ──

    def stop(self, meta: Meta, children: list[Token]) -> str:
        return "stop"

    def locked(self, meta: Meta, children: list[Token]) -> str:
        return "locked"

    def rule(
        self, meta: Meta, children: list[Token | Expr | Action | str | None]
    ) -> Rule:
        label, condition, *rest = children
        actions = tuple(a for a in rest if not isinstance(a, str))
        modifiers = {m for m in rest if isinstance(m, str)}
        if len(actions) > ACTIONS_MAX:
            raise _refuse(f"a rule has at most {ACTIONS_MAX} actions", _span(meta))
        self._rules += 1
        if self._rules > RULES_MAX:
            raise _refuse(f"a document has at most {RULES_MAX} rules", _span(meta))
        self._depth.pop(id(condition))
        return Rule(
            None if label is None else _name(label),
            condition,
            actions,
            stop="stop" in modifiers,
            locked="locked" in modifiers,
            span=_span(meta),
        )

    def section(self, meta: Meta, children: list[Token | Rule]) -> Section:
        stage, *rules = children
        return Section(Stage(str(stage)), tuple(rules), _span(meta))

    def start(self, meta: Meta, children: list[Section]) -> Document:
        return Document(tuple(children))


def parse(text: str) -> Document:
    """The document ``text`` says, or a :class:`RuleError` saying where and
    why it is not one."""
    if len(text.encode("utf-8", "surrogatepass")) > DOCUMENT_MAX_BYTES:
        raise RuleBoundsError(f"a document is at most {DOCUMENT_MAX_BYTES} bytes")
    try:
        tree: Tree[Token] = PARSER.parse(text)
    except UnexpectedInput as exc:
        raise _syntax_error(exc, text) from None
    try:
        return _Build().transform(tree)
    except VisitError as exc:
        if isinstance(exc.orig_exc, RuleError):
            raise exc.orig_exc from None
        raise


pin_class(_Build)

__all__ = [
    "GRAMMAR_PATH",
    "PARSER",
    "RuleBoundsError",
    "RuleError",
    "RuleSyntaxError",
    "parse",
]
