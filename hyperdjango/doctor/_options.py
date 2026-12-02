"""Per-run options a doctor plugin's checks read.

A check's thresholds belong to the run, not to the check: the jobs backlog
check warns past ``max_depth`` jobs or ``max_age_seconds`` seconds, and an
operator running ``hyper doctor`` for a deployment with deeper queues sets
them. A plugin declares each option once, typed, with its default and help::

    doctor_option("jobs", "max_depth", type=int, default=10_000,
                  help="Runnable jobs per queue before the backlog WARNs")

and a run sets it — ``hyper doctor --opt jobs.max_depth=50000`` or
``run_doctor(options={"jobs.max_depth": "50000"})`` — while a check reads
``ctx.option("jobs.max_depth")``. An option nobody declared, or a value of
the wrong type, is refused by name before any check runs: a typo'd threshold
must not silently keep the default.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from hyperdjango.conf import _strict_float, _strict_int, parse_bool
from hyperdjango.extensions import Registry

#: The value an option holds.
type OptionValue = int | float | str | bool

#: The types an option may be declared with.
_TYPES: tuple[type, ...] = (int, float, str, bool)


class DoctorOptionError(ValueError):
    """An option a run set that no plugin declared, or a value it cannot be."""


@dataclass(frozen=True, slots=True)
class DoctorOption:
    """A declared option: ``category.name``, its type, default and help."""

    category: str
    name: str
    type: type
    default: OptionValue
    help: str = ""

    def __post_init__(self) -> None:
        if self.type not in _TYPES:
            raise TypeError(
                f"doctor option {self.key}: type is int, float, str or bool"
            )
        if not isinstance(self.default, self.type) or (
            self.type is not bool and isinstance(self.default, bool)
        ):
            raise TypeError(
                f"doctor option {self.key}: default {self.default!r} is not "
                f"{self.type.__name__}"
            )

    @property
    def key(self) -> str:
        return f"{self.category}.{self.name}"

    def parse(self, raw: str) -> OptionValue:
        """``raw`` as this option's type, or a :class:`DoctorOptionError`."""
        try:
            if self.type is bool:
                return parse_bool(raw)
            if self.type is int:
                return _strict_int(raw, allow_negative=True)
            if self.type is float:
                return _strict_float(raw, allow_negative=True)
        except ValueError as exc:
            raise DoctorOptionError(
                f"doctor option {self.key}={raw!r}: not {self.type.__name__} ({exc})"
            ) from exc
        return raw


_options: Registry[str, DoctorOption] = Registry(
    subject="doctor option", call="doctor_option"
)


def doctor_option(
    category: str,
    name: str,
    *,
    type: type,  # noqa: A002 -- the declared type, as a field is declared
    default: OptionValue,
    help: str = "",  # noqa: A002 -- the option's help text
    replace: bool = False,
) -> DoctorOption:
    """Declare an option the ``category``'s checks read."""
    option = DoctorOption(category, name, type, default, help)
    _options.register(option.key, option, replace=replace)
    return option


def declared_options() -> list[DoctorOption]:
    """Every declared option, by key."""
    return [_options[key] for key in sorted(_options.names())]


def declared_default(key: str) -> OptionValue:
    """The declared default of option ``key``; ``KeyError`` naming it when
    no plugin declared it."""
    option = _options.get(key)
    if option is None:
        raise KeyError(f"no doctor option {key!r} is declared")
    return option.default


def resolve_options(raw: Mapping[str, str]) -> dict[str, OptionValue]:
    """Every declared option's value for a run: ``raw`` parsed, defaults for
    the rest. An undeclared key is refused, naming the declared ones."""
    values: dict[str, OptionValue] = {o.key: o.default for o in declared_options()}
    for key, text in raw.items():
        option = _options.get(key)
        if option is None:
            known = ", ".join(sorted(values)) or "none"
            raise DoctorOptionError(
                f"no doctor option {key!r} is declared; declared options: {known}"
            )
        values[key] = option.parse(text)
    return values


def parse_option_arguments(pairs: list[str]) -> dict[str, str]:
    """``--opt category.name=value`` arguments as a key/value map."""
    parsed: dict[str, str] = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        category, dot, name = key.partition(".")
        if not (sep and dot and category and name):
            raise DoctorOptionError(f"--opt {pair!r}: write it as category.name=value")
        parsed[key] = value
    return parsed


__all__ = [
    "DoctorOption",
    "DoctorOptionError",
    "OptionValue",
    "declared_default",
    "declared_options",
    "doctor_option",
    "parse_option_arguments",
    "resolve_options",
]
