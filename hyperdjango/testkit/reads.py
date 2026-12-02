"""Strict, typed reads of a parsed JSON response body.

An end-to-end test that reads a field the contract REQUIRES must fail at that
read, naming the field, when the field is missing or of another type. The
lenient idiom this replaces — a ``_json(r)`` helper that returns ``{}`` on any
parse failure, then ``.get("field", default)`` — turns a renamed or removed
field into its default; when the default equals the value the check expects,
the check cannot fail at all, and otherwise the failure surfaces later as an
unrelated downstream mismatch.

Every reader takes a body (any parsed JSON value) and a dotted path. A path
segment reads a key of an object; a segment of digits indexes a list
(``"lines.0.provider"``); the empty path is the body itself. A missing key, an
index out of range, a step through a non-container or a value of another type
raises :class:`E2EContractError` naming the path, the expected type, what was
found and the first bytes of the body.

Presence and ``null`` are distinct:

- :func:`field` / :func:`obj` / :func:`arr` / :func:`objs` / :func:`strs` /
  :func:`ints` — the field must be present and of the type (``null`` is a
  wrong type);
- :func:`nullable` / :func:`nullable_obj` — the field must be present; ``null``
  reads as ``None``;
- :func:`optional` — the field may be absent (``None``); when present it must
  be of the type. This is the one accessor for a genuinely optional field.
- :func:`has` — whether the path is present.

Numbers: ``int`` refuses ``bool`` (a JSON ``true`` is not a count); ``float``
accepts a JSON integer and returns it as a float, since JSON has one number
type and ``1`` vs ``1.0`` is the serializer's choice, not the contract's.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import cast

from hyperdjango.digits import ascii_digits
from hyperdjango.types import JSONObject, JSONValue

# How much of the body an error quotes: enough to see the shape, never a
# megabyte of listing in a failure line.
EXCERPT_CHARS = 300


@dataclass(eq=False)
class E2EContractError(AssertionError):
    """A response body that does not hold what the contract requires.

    ``path`` is the dotted path read, ``expected`` the type asked for,
    ``found`` what was there instead (a type name, or ``missing``),
    ``excerpt`` the first :data:`EXCERPT_CHARS` characters of the body and
    ``context`` the request (``METHOD url -> status``) when the read went
    through an :class:`~hyperdjango.testkit.e2e.E2EResponse`."""

    path: str
    expected: str
    found: str
    excerpt: str
    context: str = ""

    def __str__(self) -> str:
        where = f"{self.context}: " if self.context else ""
        shown = self.path or "<body>"
        return (
            f"{where}response field {shown!r}: expected {self.expected}, "
            f"found {self.found}; body: {self.excerpt}"
        )


def excerpt_of(body: JSONValue) -> str:
    """The first :data:`EXCERPT_CHARS` characters of ``body`` as JSON."""
    return json.dumps(body, default=str)[:EXCERPT_CHARS]


def _type_name(value: JSONValue) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, dict):
        return "object"
    if isinstance(value, list):
        return "list"
    return type(value).__name__


def _refuse(body: JSONValue, path: str, expected: str, found: str) -> E2EContractError:
    return E2EContractError(path, expected, found, excerpt_of(body))


def _walk(body: JSONValue, path: str, expected: str) -> tuple[bool, JSONValue]:
    """``(True, value)`` at ``path``, or ``(False, None)`` when its LAST
    segment is not there. A missing intermediate step, or a step through a
    scalar, raises."""
    if path == "":
        return True, body
    value: JSONValue = body
    segments = path.split(".")
    for depth, segment in enumerate(segments):
        last = depth == len(segments) - 1
        walked = ".".join(segments[: depth + 1])
        if isinstance(value, dict):
            if segment not in value:
                if last:
                    return False, None
                raise _refuse(body, path, expected, f"missing ({walked!r} absent)")
            value = value[segment]
        elif isinstance(value, list) and ascii_digits(segment):
            index = int(segment)
            if index >= len(value):
                if last:
                    return False, None
                raise _refuse(
                    body, path, expected, f"missing ({walked!r}: list of {len(value)})"
                )
            value = value[index]
        else:
            parent = ".".join(segments[:depth]) or "<body>"
            raise _refuse(
                body,
                path,
                expected,
                f"{_type_name(value)} at {parent!r}, cannot read {segment!r}",
            )
    return True, value


def _present(body: JSONValue, path: str, expected: str) -> JSONValue:
    found, value = _walk(body, path, expected)
    if not found:
        raise _refuse(body, path, expected, "missing")
    return value


def _typed[T: ("str", "int", "float", "bool")](
    body: JSONValue, path: str, value: JSONValue, kind: type[T]
) -> T:
    if kind is float and isinstance(value, int) and not isinstance(value, bool):
        return cast(T, float(value))
    if isinstance(value, bool) and kind is not bool:
        raise _refuse(body, path, kind.__name__, "bool")
    if not isinstance(value, kind):
        raise _refuse(body, path, kind.__name__, _type_name(value))
    return value


def has(body: JSONValue, path: str) -> bool:
    """Whether ``path`` is present in ``body`` (a ``null`` value is present)."""
    return _walk(body, path, "presence")[0]


def field[T: ("str", "int", "float", "bool")](
    body: JSONValue, path: str, kind: type[T]
) -> T:
    """The required scalar at ``path``: present, not ``null``, of ``kind``."""
    return _typed(body, path, _present(body, path, kind.__name__), kind)


def nullable[T: ("str", "int", "float", "bool")](
    body: JSONValue, path: str, kind: type[T]
) -> T | None:
    """The required, nullable scalar at ``path``: present; ``null`` is
    ``None``, anything else must be of ``kind``."""
    expected = f"{kind.__name__} or null"
    value = _present(body, path, expected)
    if value is None:
        return None
    return _typed(body, path, value, kind)


def optional[T: ("str", "int", "float", "bool")](
    body: JSONValue, path: str, kind: type[T]
) -> T | None:
    """The optional scalar at ``path``: ``None`` when absent; when present it
    must be of ``kind`` (``null`` is a wrong type — use :func:`nullable`)."""
    found, value = _walk(body, path, f"{kind.__name__} (optional)")
    if not found:
        return None
    return _typed(body, path, value, kind)


def obj(body: JSONValue, path: str = "") -> JSONObject:
    """The required JSON object at ``path``."""
    value = _present(body, path, "object")
    if not isinstance(value, dict):
        raise _refuse(body, path, "object", _type_name(value))
    return value


def nullable_obj(body: JSONValue, path: str) -> JSONObject | None:
    """The required, nullable JSON object at ``path``."""
    value = _present(body, path, "object or null")
    if value is None:
        return None
    if not isinstance(value, dict):
        raise _refuse(body, path, "object or null", _type_name(value))
    return value


def arr(body: JSONValue, path: str = "") -> list[JSONValue]:
    """The required JSON list at ``path``."""
    value = _present(body, path, "list")
    if not isinstance(value, list):
        raise _refuse(body, path, "list", _type_name(value))
    return value


def objs(body: JSONValue, path: str = "") -> list[JSONObject]:
    """The required list of JSON objects at ``path``: every item an object."""
    items = arr(body, path)
    out: list[JSONObject] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict):
            raise _refuse(
                body,
                f"{path}.{index}" if path else str(index),
                "object",
                _type_name(item),
            )
        out.append(item)
    return out


def _scalars[T: ("str", "int", "float", "bool")](
    body: JSONValue, path: str, kind: type[T]
) -> list[T]:
    items = arr(body, path)
    return [
        _typed(body, f"{path}.{index}" if path else str(index), item, kind)
        for index, item in enumerate(items)
    ]


def strs(body: JSONValue, path: str = "") -> list[str]:
    """The required list of strings at ``path``."""
    return _scalars(body, path, str)


def ints(body: JSONValue, path: str = "") -> list[int]:
    """The required list of integers at ``path``."""
    return _scalars(body, path, int)


def parse_json_object(body: str) -> JSONObject:
    """``body`` parsed as a JSON object, or :class:`E2EContractError`."""
    excerpt = body[:EXCERPT_CHARS]
    try:
        value = cast(JSONValue, json.loads(body))
    except ValueError as exc:
        raise E2EContractError("", "JSON object", f"not JSON ({exc})", excerpt) from exc
    if not isinstance(value, dict):
        raise E2EContractError("", "JSON object", _type_name(value), excerpt)
    return value


def parse_json_list(body: str) -> list[JSONValue]:
    """``body`` parsed as a JSON list, or :class:`E2EContractError`."""
    excerpt = body[:EXCERPT_CHARS]
    try:
        value = cast(JSONValue, json.loads(body))
    except ValueError as exc:
        raise E2EContractError("", "JSON list", f"not JSON ({exc})", excerpt) from exc
    if not isinstance(value, list):
        raise E2EContractError("", "JSON list", _type_name(value), excerpt)
    return value
