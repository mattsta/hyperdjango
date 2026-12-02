"""A table's storage parameters, declared on its model: ``Meta.storage``.

A hot-churn table needs its own tuning. A queue table updated every few
milliseconds wants a lower ``fillfactor``, so an updated row version fits on
its own page and the update is HOT (it touches no index). It also wants a
small autovacuum scale factor, so dead rows are reclaimed after a few thousand
updates, not after a fifth of a large table has gone dead. PostgreSQL keeps
those as the table's ``reloptions``. Before this, a model could not state
them; they lived in hand-run ``ALTER TABLE ... SET`` statements that a fresh
``hyper setup`` never made.

``Meta.storage = TableStorage(fillfactor=85, autovacuum_vacuum_scale_factor=0.02)``
is the declaration. ``hyper setup`` writes it in the ``CREATE TABLE ... WITH
(...)``, the migration differ and the schema repair bring a live table to it
(``ALTER TABLE ... SET (...)`` / ``RESET (...)``), and the doctor's drift
checks report a table whose options differ.

A model that declares ``Meta.storage`` owns its table's options: a live
option it does not declare is RESET. A model that declares none leaves the
live options alone, so an operator's own tuning of a table whose model says
nothing is not undone.

Each parameter is checked against PostgreSQL's own range when the model class
is created, so a typo'd or out-of-range value is a ``ValueError`` at import,
not a failed ``hyper setup``.
"""

from __future__ import annotations

from dataclasses import dataclass

#: PostgreSQL's largest ``int4``: the ceiling of the threshold parameters.
_INT4_MAX = 2_147_483_647


@dataclass(frozen=True, slots=True)
class _IntRange:
    lo: int
    hi: int


@dataclass(frozen=True, slots=True)
class _FloatRange:
    lo: float
    hi: float


#: Each parameter :class:`TableStorage` declares, with the range PostgreSQL
#: accepts for it (``src/backend/access/common/reloptions.c``). A bool
#: parameter has no range.
_RANGES: frozendict[str, _IntRange | _FloatRange | None] = frozendict(
    {
        "fillfactor": _IntRange(10, 100),
        "toast_tuple_target": _IntRange(128, 8160),
        "parallel_workers": _IntRange(0, 1024),
        "autovacuum_enabled": None,
        "vacuum_truncate": None,
        "autovacuum_vacuum_threshold": _IntRange(0, _INT4_MAX),
        "autovacuum_vacuum_scale_factor": _FloatRange(0.0, 100.0),
        "autovacuum_vacuum_insert_threshold": _IntRange(-1, _INT4_MAX),
        "autovacuum_vacuum_insert_scale_factor": _FloatRange(0.0, 100.0),
        "autovacuum_analyze_threshold": _IntRange(0, _INT4_MAX),
        "autovacuum_analyze_scale_factor": _FloatRange(0.0, 100.0),
        "autovacuum_vacuum_cost_delay": _FloatRange(0.0, 100.0),
        "autovacuum_vacuum_cost_limit": _IntRange(1, 10_000),
    }
)


def _render(value: int | float | bool) -> str:
    """A parameter's value as PostgreSQL text. A float is written in its
    shortest round-tripping form (``0.02``, never ``0.020000000000000000416``),
    the form a live value is compared in after parsing."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return repr(value)


@dataclass(frozen=True, slots=True)
class TableStorage:
    """The storage parameters of one table. ``None`` leaves a parameter at
    PostgreSQL's default (or, for a live table, RESETs it)."""

    fillfactor: int | None = None
    toast_tuple_target: int | None = None
    parallel_workers: int | None = None
    autovacuum_enabled: bool | None = None
    vacuum_truncate: bool | None = None
    autovacuum_vacuum_threshold: int | None = None
    autovacuum_vacuum_scale_factor: float | None = None
    autovacuum_vacuum_insert_threshold: int | None = None
    autovacuum_vacuum_insert_scale_factor: float | None = None
    autovacuum_analyze_threshold: int | None = None
    autovacuum_analyze_scale_factor: float | None = None
    autovacuum_vacuum_cost_delay_ms: float | None = None
    autovacuum_vacuum_cost_limit: int | None = None

    def __post_init__(self) -> None:
        for name, value in self._declared():
            _check(name, value)
        if not self._declared():
            raise ValueError(
                "TableStorage() declares no parameter; leave Meta.storage unset "
                "to keep PostgreSQL's defaults"
            )

    def _declared(self) -> tuple[tuple[str, int | float | bool], ...]:
        """Every parameter this declaration sets, in :data:`_RANGES` order."""
        values: tuple[tuple[str, int | float | bool | None], ...] = (
            ("fillfactor", self.fillfactor),
            ("toast_tuple_target", self.toast_tuple_target),
            ("parallel_workers", self.parallel_workers),
            ("autovacuum_enabled", self.autovacuum_enabled),
            ("vacuum_truncate", self.vacuum_truncate),
            ("autovacuum_vacuum_threshold", self.autovacuum_vacuum_threshold),
            ("autovacuum_vacuum_scale_factor", self.autovacuum_vacuum_scale_factor),
            (
                "autovacuum_vacuum_insert_threshold",
                self.autovacuum_vacuum_insert_threshold,
            ),
            (
                "autovacuum_vacuum_insert_scale_factor",
                self.autovacuum_vacuum_insert_scale_factor,
            ),
            ("autovacuum_analyze_threshold", self.autovacuum_analyze_threshold),
            ("autovacuum_analyze_scale_factor", self.autovacuum_analyze_scale_factor),
            ("autovacuum_vacuum_cost_delay", self.autovacuum_vacuum_cost_delay_ms),
            ("autovacuum_vacuum_cost_limit", self.autovacuum_vacuum_cost_limit),
        )
        return tuple((name, value) for name, value in values if value is not None)

    def options(self) -> frozendict[str, str]:
        """The declared parameters as PostgreSQL text, by name."""
        return frozendict({name: _render(value) for name, value in self._declared()})

    def with_clause(self) -> str:
        """`` WITH (name = value, ...)`` for a ``CREATE TABLE``."""
        body = ", ".join(f"{name} = {text}" for name, text in self.options().items())
        return f" WITH ({body})"


def _check(name: str, value: int | float | bool) -> None:
    """Refuse ``value`` for ``name`` when PostgreSQL would."""
    bound = _RANGES[name]
    if bound is None:
        if not isinstance(value, bool):
            raise ValueError(f"TableStorage.{name} is a bool, got {value!r}")
        return
    if isinstance(bound, _IntRange):
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"TableStorage.{name} is an int, got {value!r}")
    elif isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"TableStorage.{name} is a number, got {value!r}")
    elif value != value or value in (float("inf"), float("-inf")):
        raise ValueError(f"TableStorage.{name} must be finite, got {value!r}")
    if not bound.lo <= value <= bound.hi:
        raise ValueError(
            f"TableStorage.{name}={value!r} is outside PostgreSQL's range "
            f"[{bound.lo}, {bound.hi}]"
        )


def parse_reloptions(reloptions: list[str] | None) -> frozendict[str, str]:
    """A live table's ``pg_class.reloptions`` (``["fillfactor=85", ...]``) by
    name."""
    if not reloptions:
        return frozendict()
    parsed: dict[str, str] = {}
    for entry in reloptions:
        name, sep, text = entry.partition("=")
        if not sep:
            raise ValueError(f"malformed reloptions entry {entry!r}")
        parsed[name] = text
    return frozendict(parsed)


def _same_value(name: str, declared: str, live: str) -> bool:
    """Whether a live parameter holds the declared value. A float compares
    by number (``0.020`` written by hand is ``0.02``), a bool by meaning
    (``on``/``true``/``1``), anything else by text."""
    bound = _RANGES.get(name)
    if bound is None and name in _RANGES:
        return _bool_text(declared) == _bool_text(live)
    if isinstance(bound, _FloatRange):
        try:
            return float(declared) == float(live)
        except ValueError:
            return False
    return declared == live


def _bool_text(text: str) -> bool | None:
    lowered = text.strip().lower()
    if lowered in ("true", "on", "yes", "1", "t", "y"):
        return True
    if lowered in ("false", "off", "no", "0", "f", "n"):
        return False
    return None


@dataclass(frozen=True, slots=True)
class StorageDrift:
    """What a live table's options need to become the declaration: the
    parameters to SET (with their text) and those to RESET."""

    set_options: frozendict[str, str]
    reset_options: tuple[str, ...]

    @property
    def empty(self) -> bool:
        return not self.set_options and not self.reset_options

    def statements(self, table_sql: str) -> tuple[str, ...]:
        """The ``ALTER TABLE`` statements, ``table_sql`` already quoted."""
        out: list[str] = []
        if self.set_options:
            body = ", ".join(f"{k} = {v}" for k, v in self.set_options.items())
            out.append(f"ALTER TABLE {table_sql} SET ({body})")
        if self.reset_options:
            out.append(
                f"ALTER TABLE {table_sql} RESET ({', '.join(self.reset_options)})"
            )
        return tuple(out)

    def describe(self) -> str:
        parts = [f"{k}={v}" for k, v in self.set_options.items()]
        parts += [f"reset {k}" for k in self.reset_options]
        return ", ".join(parts)


def storage_drift(
    declared: TableStorage | None, live: frozendict[str, str]
) -> StorageDrift:
    """How ``live`` differs from ``declared``. No declaration manages
    nothing: an undeclared table's live options are the operator's."""
    if declared is None:
        return StorageDrift(set_options=frozendict(), reset_options=())
    wanted = declared.options()
    to_set = {
        name: text
        for name, text in wanted.items()
        if name not in live or not _same_value(name, text, live[name])
    }
    to_reset = tuple(sorted(name for name in live if name not in wanted))
    return StorageDrift(set_options=frozendict(to_set), reset_options=to_reset)


__all__ = [
    "StorageDrift",
    "TableStorage",
    "parse_reloptions",
    "storage_drift",
]
