"""Why a decision came out as it did (plan D23, rows F7/F8).

:func:`explain` decides again over the SAME rule sets, facts and instant a
decision was made with, the reference way (``semantics.holds``, every rule in
order), and says at every step what happened:

* each scope's rules, in order — its label, line and source text, each of its
  condition's atoms (a comparison, ``exists``, a window, ``always``) with its
  source text and whether it held, and its outcome: it decided some fields,
  it matched with nothing left to decide, it did not match, or an earlier
  ``stop`` rule ended its scope before it;
* each decided field — its value, the rule that decided it, and the narrower
  scopes whose decision it overrode (it was locked) or that overrode it.

The same walk serves an explanation of a recorded decision (row F7: the
versions in force then, read back from the ledger) and a simulation of a
hypothetical one (row F8: a draft or a version, a stated input).
"""

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.enums import Enum
from hyperdjango.immortal import pin_class
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager.rules.catalog import Scope
from services.hyperpager.rules.evaluate import DecisionValue, PageStep, rule_values
from services.hyperpager.rules.model import (
    Always,
    And,
    Compare,
    Document,
    Exists,
    Expr,
    Not,
    Or,
    Rule,
    Span,
    Stage,
    Window,
)
from services.hyperpager.rules.semantics import Facts, holds


@dataclass(frozen=True, slots=True)
class Source:
    """One rule set a decision consulted: its scope, version and stored row
    (0: built-in or settings), and its text (None: no longer known)."""

    scope: Scope
    version: int
    row_id: int
    text: str | None
    document: Document | None


@dataclass(frozen=True, slots=True)
class Atom:
    line: int
    column: int
    text: str
    holds: bool


class Outcome(Enum):
    DECIDED = "decided"
    NOTHING_LEFT = "matched_nothing_left"
    NO_MATCH = "no_match"
    NOT_REACHED = "not_reached"


@dataclass(frozen=True, slots=True)
class RuleTrace:
    index: int
    label: str | None
    line: int
    source: str
    outcome: Outcome
    matched: bool | None
    """None: not evaluated (an earlier rule stopped the scope)."""
    atoms: tuple[Atom, ...]
    decided: tuple[str, ...]
    stopped: bool


@dataclass(frozen=True, slots=True)
class ProgramTrace:
    scope: Scope
    version: int
    row_id: int
    available: bool
    rules: tuple[RuleTrace, ...]


@dataclass(frozen=True, slots=True)
class FieldTrace:
    name: str
    value: DecisionValue
    scope: Scope
    version: int
    rule: int
    label: str | None
    line: int
    locked: bool
    others: tuple[tuple[Scope, int, int], ...]
    """Every other scope's decision of the field: (scope, version, rule) —
    wider ones it overrode, narrower ones a lock kept out."""


@dataclass(frozen=True, slots=True)
class Explanation:
    stage: Stage
    at: datetime
    programs: tuple[ProgramTrace, ...]
    fields: tuple[FieldTrace, ...]

    def decided(self) -> dict[str, DecisionValue]:
        return {f.name: f.value for f in self.fields}


def _slice(lines: list[str], span: Span) -> str:
    if span.line < 1 or span.line > len(lines):
        return ""
    if span.end_line == span.line and span.end_column > span.column:
        return lines[span.line - 1][span.column - 1 : span.end_column - 1]
    return lines[span.line - 1][span.column - 1 :]


def _atoms(
    expr: Expr, stage: Stage, facts: Facts, at: datetime, lines: list[str]
) -> list[Atom]:
    match expr:
        case Not():
            return _atoms(expr.item, stage, facts, at, lines)
        case And() | Or():
            return [
                a for item in expr.items for a in _atoms(item, stage, facts, at, lines)
            ]
        case Compare() | Exists() | Window() | Always():
            return [
                Atom(
                    expr.span.line,
                    expr.span.column,
                    _slice(lines, expr.span),
                    holds(expr, stage, facts, at),
                )
            ]


def _walk(
    source: Source, stage: Stage, facts: Facts, at: datetime
) -> tuple[ProgramTrace, dict[str, tuple[DecisionValue, int, Rule]]]:
    if source.document is None:
        return ProgramTrace(source.scope, source.version, source.row_id, False, ()), {}
    # Lines as the parser counts them: by "\n" only (a "\r" or "\f" is
    # whitespace inside a line, and a comment may hold anything else).
    lines = (source.text or "").split("\n")
    won: dict[str, tuple[DecisionValue, int, Rule]] = {}
    traces: list[RuleTrace] = []
    stopped = False
    for index, rule in enumerate(source.document.rules_of(stage)):
        source_line = (
            lines[rule.span.line - 1].strip()
            if 0 < rule.span.line <= len(lines)
            else ""
        )
        if stopped:
            traces.append(
                RuleTrace(
                    index,
                    rule.label,
                    rule.span.line,
                    source_line,
                    Outcome.NOT_REACHED,
                    None,
                    (),
                    (),
                    rule.stop,
                )
            )
            continue
        atoms = tuple(_atoms(rule.condition, stage, facts, at, lines))
        matched = holds(rule.condition, stage, facts, at)
        decided: list[str] = []
        if matched:
            for decision, value in rule_values(rule):
                if decision not in won:
                    won[decision] = (value, index, rule)
                    decided.append(decision)
            stopped = rule.stop
        outcome = (
            Outcome.NO_MATCH
            if not matched
            else Outcome.DECIDED
            if decided
            else Outcome.NOTHING_LEFT
        )
        traces.append(
            RuleTrace(
                index,
                rule.label,
                rule.span.line,
                source_line,
                outcome,
                matched,
                atoms,
                tuple(decided),
                rule.stop,
            )
        )
    return ProgramTrace(
        source.scope, source.version, source.row_id, True, tuple(traces)
    ), won


def explain(
    sources: Sequence[Source], stage: Stage, facts: Facts, at: datetime
) -> Explanation:
    """The decision ``sources`` (widest scope first) make for ``facts`` at
    ``at``, with every step of it."""
    programs: list[ProgramTrace] = []
    per_scope: list[tuple[Source, dict[str, tuple[DecisionValue, int, Rule]]]] = []
    for source in sources:
        trace, won = _walk(source, stage, facts, at)
        programs.append(trace)
        per_scope.append((source, won))
    final: dict[str, tuple[Source, DecisionValue, int, Rule]] = {}
    for source, won in per_scope:
        for decision, (value, index, rule) in won.items():
            held = final.get(decision)
            if held is None or not held[3].locked:
                final[decision] = (source, value, index, rule)
    fields: list[FieldTrace] = []
    for name in sorted(final):
        source, value, index, rule = final[name]
        others = tuple(
            (s.scope, s.version, won[name][1])
            for s, won in per_scope
            if name in won and s is not source
        )
        fields.append(
            FieldTrace(
                name,
                value,
                source.scope,
                source.version,
                index,
                rule.label,
                rule.span.line,
                rule.locked,
                others,
            )
        )
    return Explanation(stage, at, tuple(programs), tuple(fields))


# ── JSON ─────────────────────────────────────────────────────────────────────


def _value_json(value: DecisionValue) -> JSONValue:
    if isinstance(value, tuple):
        return [
            [step.channel, step.after_seconds]
            for step in value
            if isinstance(step, PageStep)
        ]
    return value


def explanation_json(found: Explanation) -> JSONObject:
    """An explanation as the API answers it."""
    return {
        "stage": found.stage.value,
        "at": found.at.isoformat(),
        "programs": [
            {
                "scope": p.scope.value,
                "version": p.version,
                "row_id": p.row_id,
                "available": p.available,
                "rules": [
                    {
                        "index": r.index,
                        "label": r.label,
                        "line": r.line,
                        "source": r.source,
                        "outcome": r.outcome.value,
                        "matched": r.matched,
                        "stop": r.stopped,
                        "decided": list(r.decided),
                        "atoms": [
                            {
                                "line": a.line,
                                "column": a.column,
                                "text": a.text,
                                "holds": a.holds,
                            }
                            for a in r.atoms
                        ],
                    }
                    for r in p.rules
                ],
            }
            for p in found.programs
        ],
        "decided": {
            f.name: {
                "value": _value_json(f.value),
                "scope": f.scope.value,
                "version": f.version,
                "rule": f.rule,
                "label": f.label,
                "line": f.line,
                "locked": f.locked,
                "others": [
                    {"scope": s.value, "version": v, "rule": i} for s, v, i in f.others
                ],
            }
            for f in found.fields
        },
    }


def redact_person(explained: JSONObject) -> None:
    """Clear the text of a person's own rules from an explanation: which of
    their rules decided what stays, what the rules say does not."""
    programs = explained.get("programs")
    for program in programs if isinstance(programs, list) else []:
        if not isinstance(program, dict) or program.get("scope") != Scope.USER.value:
            continue
        rules = program.get("rules")
        for rule in rules if isinstance(rules, list) else []:
            if not isinstance(rule, dict):
                continue
            rule["source"], rule["label"] = "", None
            atoms = rule.get("atoms")
            for atom in atoms if isinstance(atoms, list) else []:
                if isinstance(atom, dict):
                    atom["text"] = ""
    decided = explained.get("decided")
    for entry in decided.values() if isinstance(decided, dict) else []:
        if isinstance(entry, dict) and entry.get("scope") == Scope.USER.value:
            entry["label"] = None


for _cls in (Source, Atom, RuleTrace, ProgramTrace, FieldTrace, Explanation):
    pin_class(_cls)
del _cls

__all__ = [
    "Explanation",
    "Outcome",
    "Source",
    "explain",
    "explanation_json",
    "redact_person",
]
