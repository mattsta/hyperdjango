"""Enums that scale: the platform's ``Enum``, ``StrEnum`` and ``IntEnum``.

A request path reads enum members constantly — a route decision's outcome,
an exclusion's stage and reason, a status's ``.value`` into a metric label or
a JSON body. On the free-threaded interpreter the standard library's
``Enum.value`` and ``Enum.name`` are ``enum.property`` descriptors whose
``__get__`` is Python code reading the shared descriptor's own state on every
call: measured on 3.14t, ``member.value`` from eight threads ran at 0.17x of
one thread — slower in total than a single thread — and 2.8x slower than
reading the member's ``_value_`` even single-threaded
(``benchmarks/scaling/workloads/routing.py``, ``route_candidates``' exclusion
counts). A C-level ``property`` over ``_value_`` read the same value at
2.8x from eight threads, 3.9x faster single-threaded.

So the platform's enum bases define ``value`` and ``name`` as builtin
``property`` objects returning ``_value_`` and ``_name_`` — what the standard
descriptor returns for every member of an enum that is not a ``Flag`` — and
every class built on them, and every member, is process-lifetime: pinned
where the interpreter can pin (rule 1, :mod:`hyperdjango.immortal`).

**Pinning without importing the native extension.** This module is on the
bootstrap spine (the test runner's own modules define enums), which must
import with no compiled extension. So it records each class its metaclass
creates, and :mod:`hyperdjango.immortal` — which requires the extension —
installs the pinner when it is imported: every class recorded so far is
pinned then, every later one as it is created. With no extension nothing is
pinned, which is correct: there is nothing to pin with.

Use these in place of the standard library's (a gate,
``tests/test_enums_through_the_platform.py``, refuses the rest in
``hyperdjango/`` and ``services/``); ``Flag`` and ``IntFlag`` keep the
standard library's (their ``name`` of a composite member is computed).
"""

import enum
from collections.abc import Callable
from typing import Any


def _value(self: enum.Enum) -> Any:  # noqa: ANN401 — an enum's value is any type
    return self._value_


def _name(self: enum.Enum) -> str:
    return self._name_


_VALUE = property(_value, doc="The member's value (its ``_value_``).")
_NAME = property(_name, doc="The member's name (its ``_name_``).")

_CREATED: list[type[enum.Enum]] = []
"""Every enum class created before a pinner was installed."""

_PINNER: list[Callable[[type[enum.Enum]], None]] = []
"""The installed pinner (one at most)."""


class _EnumType(enum.EnumType):
    """The platform enums' metaclass: every class it creates is handed to
    the pinner (or recorded until one is installed)."""

    def __new__(mcs, name, bases, namespace, **kwargs):  # noqa: ANN001, ANN204 — EnumType's own signature
        cls = super().__new__(mcs, name, bases, namespace, **kwargs)
        if _PINNER:
            _PINNER[0](cls)
        else:
            _CREATED.append(cls)
        return cls


def install_pinner(pin: Callable[[type[enum.Enum]], None]) -> None:
    """Pin every platform enum created so far with ``pin``, and every later
    one as it is created. Called once, by :mod:`hyperdjango.immortal`."""
    if _PINNER:
        return
    _PINNER.append(pin)
    for cls in _CREATED:
        pin(cls)
    _CREATED.clear()


def descriptors() -> tuple[object, ...]:
    """The shared objects every member read reaches: the two properties and
    the functions inside them (what the pinner pins once)."""
    return (_VALUE, _NAME, _value, _name)


class Enum(enum.Enum, metaclass=_EnumType):
    """:class:`enum.Enum` whose ``value`` and ``name`` scale (module
    docstring)."""

    value = _VALUE
    name = _NAME


class StrEnum(enum.StrEnum, metaclass=_EnumType):
    """:class:`enum.StrEnum` whose ``value`` and ``name`` scale."""

    value = _VALUE
    name = _NAME


class IntEnum(enum.IntEnum, metaclass=_EnumType):
    """:class:`enum.IntEnum` whose ``value`` and ``name`` scale."""

    value = _VALUE
    name = _NAME
