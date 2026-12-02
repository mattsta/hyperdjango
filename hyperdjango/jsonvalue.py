"""What a stored JSON document may hold: JSON's own values, each exactly itself.

The platform reads a json/jsonb column back untyped, so a stored document
gives back only None, bool, int, float, str, list and dict with str keys. A
value of any other type — a Decimal, a datetime, a UUID, an enum member, a
tuple, a set, bytes — would be written as its text or as an array and read
back as a str or a list: a different value from the one stored. A subclass of
a JSON type (an IntEnum, a StrEnum, an OrderedDict) is read back as its base
type, so it is not one either.

The native bind writer (``hyperdjango.native.json_dumps_bind``, and every
json/jsonb query parameter) enforces this rule while it writes, which is where
every store refuses such a value. ``require_json_value`` is the same rule for
the code that has to decide BEFORE anything is written — a field's
``validate`` — and says where in the value the refused part sits in the same
``[key][index]`` form.
"""

from __future__ import annotations

import math

from hyperdjango.types import JSONValue

__all__ = ["require_json_value"]

#: How much of a refused value's repr a message carries.
_REPR_MAX = 80


def require_json_value(value: JSONValue, where: str) -> None:
    """Refuse anything that is not exactly a JSON value, at any depth.

    ``where`` names the value for the message (``"JSONField"``); each level
    below it adds ``[key]`` or ``[index]``. Raises ValueError for anything
    with no JSON form -- a value of another type, NaN, a dict key that is not
    a str -- the one refusal type the native bind writer raises.
    """
    kind = type(value)
    if value is None or kind is bool or kind is int or kind is str:
        return
    if kind is float:
        # NaN and ±Infinity have no JSON form: the bind writer refuses them,
        # so this rule, which answers for it before anything is written, does.
        if not math.isfinite(value):
            spelled = (
                "NaN"
                if math.isnan(value)
                else ("Infinity" if value > 0 else "-Infinity")
            )
            raise ValueError(
                f"{where}: the float {spelled} has no JSON form and cannot be "
                "stored in a JSON document"
            )
        return
    if kind is list:
        for i, item in enumerate(value):
            require_json_value(item, f"{where}[{i}]")
        return
    if kind is dict:
        for key, item in value.items():
            if type(key) is not str:
                raise ValueError(
                    f"{where}: a JSON object key must be str, not "
                    f"{type(key).__name__}: it would read back as its text"
                )
            require_json_value(item, f"{where}[{key!r}]")
        return
    raise ValueError(
        f"{where}: {repr(value)[:_REPR_MAX]} ({kind.__name__}) is not a JSON value "
        f"and would not read back as itself; store its JSON form explicitly"
    )
