"""
HyperGuard compiled policy records — what a loaded .guard policy compiles to.

These two records are the shared vocabulary of the registry (which builds and
stores them) and the SQL generator (which reads them). They live in their own
leaf module so each side can name them at module top: the registry answers
``where_clause()`` by calling the SQL generator, and the SQL generator reads the
records the registry built, so neither may import the other for the records.
"""

from dataclasses import dataclass

from hyperdjango.guard.compiler import CompiledGuard
from hyperdjango.guard.parser import (
    RelationConditionAST,
    ResourceRefConditionAST,
    RuleEffect,
)


@dataclass(frozen=True)
class CompiledRule:
    """A single compiled allow/deny rule.

    Simple conditions are compiled to Zig bytecode.
    Rules with relation checks or cross-resource refs are flagged as needs_python.
    """

    action: str
    effect: RuleEffect
    compiled: CompiledGuard | None  # None if needs_python
    needs_python: bool
    python_conditions: tuple[RelationConditionAST | ResourceRefConditionAST, ...]
    or_indices: frozenset[int]


@dataclass(frozen=True)
class CompiledResource:
    """All compiled rules for a single resource type."""

    name: str
    rules: tuple[CompiledRule, ...]
    actions: frozenset[str]  # All defined actions
