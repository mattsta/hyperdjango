"""Asset partitions: how an asset's data is split, each piece named by a key.

An ASSET PARTITION is one slice of an asset that is materialized on its own --
one day of ``orders_daily``, one region of ``sales_by_region`` -- named by a
canonical key string. (It is never the fair-share ``lane`` a job carries; the
two used to share a word, and now each has its own.) An asset declares how it
is partitioned with one of:

* :class:`HourlyPartitions`, :class:`DailyPartitions`, :class:`WeeklyPartitions`,
  :class:`MonthlyPartitions` -- TIME WINDOWS from ``start`` in ``timezone``:
  one partition per complete window up to now. A day, week and month are
  local calendar periods (a daylight-saving day is 23 or 25 hours long); an
  hour is a real hour, so a fall-back day has 25 hourly partitions and a
  spring-forward day 23. Keys: ``2026-03-08`` (the window's first local date)
  for days, weeks and months, ``2026-11-01T01:00-04:00`` (the window's local
  start with its offset, unambiguous across a repeated hour) for hours;
* :class:`StaticPartitions` -- a declared set of keys;
* :class:`DynamicPartitions` -- a named set whose keys are added at run time
  (``jorb_asset_partition``: ``hyper jobs assets add-partitions``, the admin API);
* :class:`MultiPartitions` -- the product of two or more of the above, one per
  named dimension, keyed ``a|b`` in the dimensions' name order.

Every definition is stored as a JSON document on its asset's row
(:meth:`PartitionsDefinition.to_json`, read back by :func:`partitions_from_json`)
so a process without the application's code -- a scheduler, the CLI, the
catalog -- enumerates, parses and checks keys exactly as the declaring
application does. :meth:`PartitionsDefinition.space` answers the partitions
that exist now as a :class:`PartitionSpace`: a count, the key at an index and
the index of a key, so a page of 10,000 hourly partitions is arithmetic, not a
walk.

A dependency maps a downstream partition to the upstream partitions it reads
(:class:`PartitionMapping`): IDENTITY (the same key; both sides partitioned
the same way), TIME_WINDOW (the upstream windows that overlap the downstream
window, shifted by ``offset`` downstream windows: ``offset=-1`` reads the
previous day), or ALL (every upstream partition).
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import ClassVar, Final
from zoneinfo import ZoneInfo

from hyperdjango.civil import add_months, local_reading, zone_clock, zone_info
from hyperdjango.enums import StrEnum
from hyperdjango.immortal import immortal
from hyperdjango.types import JSONValue

#: A static or dynamic partition key: 1-255 characters, none of them a
#: control character or ``|`` (which joins a multi-partition key's parts), and
#: not starting or ending with whitespace.
PARTITION_KEY: Final = immortal(re.compile(r"(?!\s)[^|\x00-\x1f\x7f]{1,255}(?<!\s)\Z"))

#: A partitions definition's dimension name, and a dynamic set's name.
DIMENSION_NAME: Final = immortal(re.compile(r"[A-Za-z_][A-Za-z0-9_\-]{0,62}\Z"))

#: Joins a multi-partition key's parts, in dimension-name order.
MULTI_SEPARATOR: Final = "|"

#: The most partitions one definition may hold (a static set, a multi
#: product): the bound every enumeration of it stays under.
MAX_PARTITIONS: Final = 1_000_000

_HOUR: Final = timedelta(hours=1)


class PartitionKeyRefused(ValueError):
    """A key that names no partition of a definition: malformed, outside its
    set, or a time window that has not ended yet. Says which and why."""


class TimeUnit(StrEnum):
    """A time-window definition's window."""

    HOUR = "hour"
    DAY = "day"
    WEEK = "week"
    MONTH = "month"


class PartitionsKind(StrEnum):
    """How an asset is partitioned (a definition's ``kind``)."""

    TIME_WINDOW = "time_window"
    STATIC = "static"
    DYNAMIC = "dynamic"
    MULTI = "multi"


def check_partition_key(key: str, what: str = "a partition key") -> str:
    """``key`` when it is a static/dynamic partition key (:data:`PARTITION_KEY`),
    else :class:`PartitionKeyRefused` naming ``what``."""
    if not isinstance(key, str) or PARTITION_KEY.match(key) is None:
        raise PartitionKeyRefused(
            f"{what} is 1-255 characters with no control character or '|', not "
            f"starting or ending with whitespace; got {key!r}"
        )
    return key


@dataclass(frozen=True, slots=True)
class TimeWindow:
    """One partition's window: ``[start, end)``, two instants."""

    start: datetime
    end: datetime


@dataclass(frozen=True, slots=True)
class PartitionSpace:
    """The partitions a definition holds now, indexable: ``count`` of them,
    the key at an index (``0`` the oldest window / the first declared key)
    and the index of a key. Built by :meth:`PartitionsDefinition.space`."""

    definition: PartitionsDefinition
    count: int
    #: A static or dynamic set's keys in order; empty for a time window and
    #: a multi product (computed).
    keys_in_order: tuple[str, ...] = ()
    #: A multi product's dimension spaces, in dimension-name order.
    dimensions: tuple[PartitionSpace, ...] = ()

    def key_at(self, index: int) -> str:
        """The key of partition ``index`` (``0 <= index < count``)."""
        if not 0 <= index < self.count:
            raise IndexError(f"partition index {index} outside 0..{self.count - 1}")
        definition = self.definition
        if isinstance(definition, TimeWindowPartitions):
            return definition.key_of(index)
        if isinstance(definition, MultiPartitions):
            parts: list[str] = []
            rest = index
            for dimension in reversed(self.dimensions):
                rest, position = divmod(rest, dimension.count)
                parts.append(dimension.key_at(position))
            return MULTI_SEPARATOR.join(reversed(parts))
        return self.keys_in_order[index]

    def keys(self, offset: int = 0, limit: int | None = None) -> list[str]:
        """The keys ``[offset, offset + limit)`` (all from ``offset`` when
        ``limit`` is None), in index order."""
        stop = self.count if limit is None else min(self.count, offset + limit)
        return [self.key_at(index) for index in range(max(offset, 0), stop)]

    def index_of(self, key: str) -> int:
        """The index of ``key``, or :class:`PartitionKeyRefused` naming why it
        is no partition here (malformed, not in the set, not ended yet)."""
        definition = self.definition
        if isinstance(definition, TimeWindowPartitions):
            index = definition.index_of_key(key)
            if index >= self.count:
                raise PartitionKeyRefused(
                    f"partition {key!r} is a window that has not ended yet"
                )
            return index
        if isinstance(definition, MultiPartitions):
            parts = key.split(MULTI_SEPARATOR)
            if len(parts) != len(self.dimensions):
                raise PartitionKeyRefused(
                    f"a partition key of {definition.label()} has {len(self.dimensions)} "
                    f"parts joined by '|', got {key!r}"
                )
            index = 0
            for part, dimension in zip(parts, self.dimensions, strict=True):
                index = index * dimension.count + dimension.index_of(part)
            return index
        try:
            return self.keys_in_order.index(key)
        except ValueError:
            raise PartitionKeyRefused(
                f"{key!r} is not a partition of {definition.label()}"
            ) from None

    def contains(self, key: str) -> bool:
        try:
            self.index_of(key)
        except PartitionKeyRefused:
            return False
        return True


class PartitionsDefinition:
    """How an asset is partitioned (see the module docstring). Every
    definition is immutable, compares by value, and round-trips through
    :meth:`to_json` / :func:`partitions_from_json`."""

    kind: ClassVar[PartitionsKind]

    def to_json(self) -> dict[str, JSONValue]:
        raise NotImplementedError

    def label(self) -> str:
        raise NotImplementedError

    def space(
        self, now: datetime, dynamic: Mapping[str, Sequence[str]]
    ) -> PartitionSpace:
        """The partitions that exist at ``now``; ``dynamic`` the keys of
        every dynamic set by its name (``jorb_asset_partition``, read by the
        caller -- :func:`dynamic_names` says which ones it needs)."""
        raise NotImplementedError

    def window_of(self, key: str) -> TimeWindow | None:
        """The time window of partition ``key``: a time-window partition's
        own, a multi partition's time dimension's (when it has exactly one),
        else None. The key is parsed, never trusted."""
        return None


# =============================================================================
# Time windows
# =============================================================================


@dataclass(frozen=True, slots=True)
class TimeWindowPartitions(PartitionsDefinition):
    """One partition per complete ``unit`` window from ``start`` in
    ``timezone``. ``start`` is the first window's first local date (a day,
    week or month: a month's must be the 1st) -- or, for hours, its first
    local hour (a date: that day's midnight)."""

    unit: TimeUnit
    start: datetime
    timezone: str = "UTC"

    kind: ClassVar[PartitionsKind] = PartitionsKind.TIME_WINDOW

    @classmethod
    def of(
        cls, unit: TimeUnit, start: date | datetime, timezone: str = "UTC"
    ) -> TimeWindowPartitions:
        """A time-window definition, its start checked against its unit and
        zone (refused by name: a naive or misaligned start)."""
        zone = zone_info(timezone)
        if isinstance(start, datetime):
            if start.tzinfo is None or start.utcoffset() is None:
                raise ValueError(
                    f"a time-window start is a date or an aware datetime, got {start!r}"
                )
            local = local_reading(start, zone)
        else:
            local = datetime(start.year, start.month, start.day, tzinfo=zone)
        if unit is TimeUnit.HOUR:
            if (local.minute, local.second, local.microsecond) != (0, 0, 0):
                raise ValueError(
                    f"an hourly start is on a local hour, got {local.isoformat()}"
                )
        elif (local.hour, local.minute, local.second, local.microsecond) != (
            0,
            0,
            0,
            0,
        ):
            raise ValueError(
                f"a {unit.value}ly start is a local date (midnight), got "
                f"{local.isoformat()}"
            )
        if unit is TimeUnit.MONTH and local.day != 1:
            raise ValueError(
                f"a monthly start is the first of a month, got {local.date()}"
            )
        return cls(unit, local, timezone)

    @property
    def zone(self) -> ZoneInfo:
        return zone_info(self.timezone)

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "kind": self.kind.value,
            "unit": self.unit.value,
            "start": self.start.isoformat(),
            "timezone": self.timezone,
        }

    def label(self) -> str:
        zone = "" if self.timezone == "UTC" else f" {self.timezone}"
        first = (
            self.start.isoformat()
            if self.unit is TimeUnit.HOUR
            else str(self.start.date())
        )
        return f"{self.unit.value}ly from {first}{zone}"

    def _start_date(self) -> date:
        return self.start.date()

    def window_at(self, index: int) -> TimeWindow:
        """Window ``index`` (0 the first), whether or not it has ended."""
        clock = zone_clock(self.timezone)
        if self.unit is TimeUnit.HOUR:
            first = self.start.astimezone(UTC)
            return TimeWindow(first + index * _HOUR, first + (index + 1) * _HOUR)
        day = self._start_date()
        if self.unit is TimeUnit.DAY:
            begin, after = day + timedelta(days=index), day + timedelta(days=index + 1)
        elif self.unit is TimeUnit.WEEK:
            begin = day + timedelta(days=7 * index)
            after = day + timedelta(days=7 * (index + 1))
        else:
            begin, after = add_months(day, index), add_months(day, index + 1)
        return TimeWindow(clock.midnight(begin), clock.midnight(after))

    def key_of(self, index: int) -> str:
        """The key of window ``index``: its local start (hours, with the
        offset) or its first local date."""
        window = self.window_at(index)
        local = local_reading(window.start, self.zone)
        if self.unit is TimeUnit.HOUR:
            return local.isoformat(timespec="minutes")
        if self.unit is TimeUnit.DAY:
            return (self._start_date() + timedelta(days=index)).isoformat()
        if self.unit is TimeUnit.WEEK:
            return (self._start_date() + timedelta(days=7 * index)).isoformat()
        return add_months(self._start_date(), index).isoformat()

    def index_of_key(self, key: str) -> int:
        """The window index a key names, whether or not it has ended;
        :class:`PartitionKeyRefused` for a malformed key or one before the
        start. Parsed, then rendered back: only the canonical spelling is a
        key."""
        try:
            if self.unit is TimeUnit.HOUR:
                instant = datetime.fromisoformat(key)
                if instant.tzinfo is None:
                    raise ValueError("no offset")
                steps, rest = divmod(instant - self.start, _HOUR)
                index = steps if not rest else -1
            else:
                day = date.fromisoformat(key)
                first = self._start_date()
                if self.unit is TimeUnit.DAY:
                    index = (day - first).days
                elif self.unit is TimeUnit.WEEK:
                    weeks, rest_days = divmod((day - first).days, 7)
                    index = weeks if not rest_days else -1
                else:
                    index = (day.year - first.year) * 12 + (day.month - first.month)
        except ValueError:
            index = -1
        if index < 0 or self.key_of(index) != key:
            raise PartitionKeyRefused(
                f"{key!r} is not a partition key of {self.label()} (keys look like "
                f"{self.key_of(0)!r})"
            )
        return index

    def count_at(self, now: datetime) -> int:
        """How many windows have ended at ``now``."""
        if self.unit is TimeUnit.HOUR:
            elapsed = now.astimezone(UTC) - self.start.astimezone(UTC)
            count = max(0, elapsed // _HOUR)
        else:
            today = local_reading(now, self.zone).date()
            first = self._start_date()
            if self.unit is TimeUnit.DAY:
                count = (today - first).days + 1
            elif self.unit is TimeUnit.WEEK:
                count = (today - first).days // 7 + 1
            else:
                count = (today.year - first.year) * 12 + (today.month - first.month) + 1
            count = max(0, count)
            # The window ``today`` falls in has not ended (nor any after it).
            while count > 0 and self.window_at(count - 1).end > now:
                count -= 1
        return int(count)

    def space(
        self, now: datetime, dynamic: Mapping[str, Sequence[str]]
    ) -> PartitionSpace:
        return PartitionSpace(self, self.count_at(now))

    def window_of(self, key: str) -> TimeWindow | None:
        return self.window_at(self.index_of_key(key))

    def overlapping(self, window: TimeWindow, count: int) -> range:
        """The indexes ``< count`` of this definition's windows that overlap
        ``window``."""
        low, high = 0, count
        # The first window whose end is after window.start.
        while low < high:
            middle = (low + high) // 2
            if self.window_at(middle).end <= window.start:
                low = middle + 1
            else:
                high = middle
        first = low
        last = first
        while last < count and self.window_at(last).start < window.end:
            last += 1
        return range(first, last)


def HourlyPartitions(
    start: date | datetime, timezone: str = "UTC"
) -> TimeWindowPartitions:
    """One partition per hour from ``start`` (a date: its local midnight)."""
    return TimeWindowPartitions.of(TimeUnit.HOUR, start, timezone)


def DailyPartitions(start: date, timezone: str = "UTC") -> TimeWindowPartitions:
    """One partition per local day from ``start``."""
    return TimeWindowPartitions.of(TimeUnit.DAY, start, timezone)


def WeeklyPartitions(start: date, timezone: str = "UTC") -> TimeWindowPartitions:
    """One partition per seven local days from ``start`` (its weekday is the
    weeks' first)."""
    return TimeWindowPartitions.of(TimeUnit.WEEK, start, timezone)


def MonthlyPartitions(start: date, timezone: str = "UTC") -> TimeWindowPartitions:
    """One partition per local calendar month from ``start`` (the 1st)."""
    return TimeWindowPartitions.of(TimeUnit.MONTH, start, timezone)


# =============================================================================
# Static, dynamic, multi
# =============================================================================


@dataclass(frozen=True, slots=True)
class StaticPartitions(PartitionsDefinition):
    """A declared set of keys, in the order declared."""

    keys: tuple[str, ...]

    kind: ClassVar[PartitionsKind] = PartitionsKind.STATIC

    def __init__(self, keys: Sequence[str]) -> None:
        checked = tuple(check_partition_key(key) for key in keys)
        if not checked:
            raise ValueError("StaticPartitions declares at least one key")
        if len(set(checked)) != len(checked):
            raise ValueError(f"StaticPartitions names a key twice: {list(checked)}")
        if len(checked) > MAX_PARTITIONS:
            raise ValueError(f"StaticPartitions holds at most {MAX_PARTITIONS} keys")
        # dynamic-attr: a frozen dataclass's own __init__ storing the value it normalised (the declared field, written once)
        object.__setattr__(
            self, "keys", checked
        )  # frozen dataclass: the one write its __init__ makes

    def to_json(self) -> dict[str, JSONValue]:
        return {"kind": self.kind.value, "keys": list(self.keys)}

    def label(self) -> str:
        return f"static ({len(self.keys)} keys)"

    def space(
        self, now: datetime, dynamic: Mapping[str, Sequence[str]]
    ) -> PartitionSpace:
        return PartitionSpace(self, len(self.keys), keys_in_order=self.keys)


@dataclass(frozen=True, slots=True)
class DynamicPartitions(PartitionsDefinition):
    """A named set of keys added at run time (``jorb_asset_partition``): every
    asset partitioned by the same name shares the set."""

    name: str

    kind: ClassVar[PartitionsKind] = PartitionsKind.DYNAMIC

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or DIMENSION_NAME.match(self.name) is None:
            raise ValueError(
                "a dynamic partitions name is 1-63 letters, digits, '_' or '-', "
                f"starting with a letter or '_', got {self.name!r}"
            )

    def to_json(self) -> dict[str, JSONValue]:
        return {"kind": self.kind.value, "name": self.name}

    def label(self) -> str:
        return f"dynamic {self.name!r}"

    def space(
        self, now: datetime, dynamic: Mapping[str, Sequence[str]]
    ) -> PartitionSpace:
        keys = tuple(dynamic.get(self.name, ()))
        return PartitionSpace(self, len(keys), keys_in_order=keys)


@dataclass(frozen=True, slots=True)
class MultiPartitions(PartitionsDefinition):
    """The product of two or more definitions, one per named dimension; a key
    is the dimensions' keys joined by ``|`` in dimension-name order."""

    dimensions: tuple[tuple[str, PartitionsDefinition], ...]

    kind: ClassVar[PartitionsKind] = PartitionsKind.MULTI

    def __init__(self, **dimensions: PartitionsDefinition) -> None:
        if len(dimensions) < 2:
            raise ValueError("MultiPartitions has at least two dimensions")
        for name, definition in dimensions.items():
            if DIMENSION_NAME.match(name) is None:
                raise ValueError(f"dimension name {name!r} is not one")
            if not isinstance(definition, PartitionsDefinition) or isinstance(
                definition, MultiPartitions
            ):
                raise ValueError(
                    f"dimension {name!r} is a time-window, static or dynamic "
                    f"definition, got {definition!r}"
                )
        times = [d for d in dimensions.values() if isinstance(d, TimeWindowPartitions)]
        if len(times) > 1:
            raise ValueError("MultiPartitions has at most one time-window dimension")
        # dynamic-attr: a frozen dataclass's own __init__ storing the value it normalised (the declared field, written once)
        object.__setattr__(self, "dimensions", tuple(sorted(dimensions.items())))

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "kind": self.kind.value,
            "dimensions": [
                {"name": name, "partitions": definition.to_json()}
                for name, definition in self.dimensions
            ],
        }

    def label(self) -> str:
        return (
            "multi ("
            + ", ".join(
                f"{name}: {definition.label()}" for name, definition in self.dimensions
            )
            + ")"
        )

    def space(
        self, now: datetime, dynamic: Mapping[str, Sequence[str]]
    ) -> PartitionSpace:
        spaces = tuple(d.space(now, dynamic) for _, d in self.dimensions)
        count = 1
        for space in spaces:
            count *= space.count
        return PartitionSpace(self, count, dimensions=spaces)

    def window_of(self, key: str) -> TimeWindow | None:
        parts = key.split(MULTI_SEPARATOR)
        if len(parts) != len(self.dimensions):
            raise PartitionKeyRefused(
                f"a partition key of {self.label()} has {len(self.dimensions)} parts "
                f"joined by '|', got {key!r}"
            )
        for part, (_, definition) in zip(parts, self.dimensions, strict=True):
            if isinstance(definition, TimeWindowPartitions):
                return definition.window_of(part)
        return None


def dynamic_names(definition: PartitionsDefinition | None) -> tuple[str, ...]:
    """The dynamic sets ``definition`` reads its keys from."""
    if isinstance(definition, DynamicPartitions):
        return (definition.name,)
    if isinstance(definition, MultiPartitions):
        return tuple(
            d.name for _, d in definition.dimensions if isinstance(d, DynamicPartitions)
        )
    return ()


def partitions_from_json(document: Mapping[str, JSONValue]) -> PartitionsDefinition:
    """The definition a stored document names (:meth:`PartitionsDefinition.to_json`),
    checked as a declaration is; ValueError naming what is wrong."""
    kind = document.get("kind")
    if kind == PartitionsKind.TIME_WINDOW:
        unit, start, timezone = (
            document.get("unit"),
            document.get("start"),
            document.get("timezone"),
        )
        if not (
            isinstance(unit, str)
            and isinstance(start, str)
            and isinstance(timezone, str)
        ):
            raise ValueError(f"not a time-window partitions document: {document!r}")
        return TimeWindowPartitions.of(
            TimeUnit(unit), datetime.fromisoformat(start), timezone
        )
    if kind == PartitionsKind.STATIC:
        keys = document.get("keys")
        if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
            raise ValueError(f"not a static partitions document: {document!r}")
        return StaticPartitions([str(k) for k in keys])
    if kind == PartitionsKind.DYNAMIC:
        name = document.get("name")
        if not isinstance(name, str):
            raise ValueError(f"not a dynamic partitions document: {document!r}")
        return DynamicPartitions(name)
    if kind == PartitionsKind.MULTI:
        dimensions = document.get("dimensions")
        if not isinstance(dimensions, list):
            raise ValueError(f"not a multi partitions document: {document!r}")
        parts: dict[str, PartitionsDefinition] = {}
        for entry in dimensions:
            if not isinstance(entry, dict):
                raise ValueError(f"not a dimension: {entry!r}")
            name, inner = entry.get("name"), entry.get("partitions")
            if not isinstance(name, str) or not isinstance(inner, dict):
                raise ValueError(f"not a dimension: {entry!r}")
            parts[name] = partitions_from_json(inner)
        return MultiPartitions(**parts)
    raise ValueError(f"not a partitions document: {document!r}")


# =============================================================================
# Mappings: which upstream partitions a downstream partition reads
# =============================================================================


class MappingKind(StrEnum):
    """How a dependency maps a downstream partition to upstream partitions
    (``jorb_asset_dependency.mapping``)."""

    #: the same key (both sides partitioned the same way).
    IDENTITY = "identity"
    #: the upstream windows overlapping the downstream window shifted by
    #: ``offset`` downstream windows (both sides time windows).
    TIME_WINDOW = "time_window"
    #: every upstream partition (or the one an unpartitioned upstream has).
    ALL = "all"


@dataclass(frozen=True, slots=True)
class PartitionMapping:
    """A dependency's mapping (:class:`MappingKind`), with a time-window
    mapping's ``offset`` in downstream windows (``-1``: the previous one)."""

    kind: MappingKind = MappingKind.IDENTITY
    offset: int = 0

    def __post_init__(self) -> None:
        if self.offset and self.kind is not MappingKind.TIME_WINDOW:
            raise ValueError("only a TIME_WINDOW mapping has an offset")


#: The mappings by name, for declarations.
IDENTITY: Final = PartitionMapping(MappingKind.IDENTITY)
ALL: Final = PartitionMapping(MappingKind.ALL)


def time_window_mapping(offset: int = 0) -> PartitionMapping:
    """The upstream windows overlapping the downstream window, shifted by
    ``offset`` downstream windows."""
    return PartitionMapping(MappingKind.TIME_WINDOW, offset)


def default_mapping(
    downstream: PartitionsDefinition | None, upstream: PartitionsDefinition | None
) -> PartitionMapping:
    """The mapping a dependency gets when it names none: ALL from an
    unpartitioned upstream or into an unpartitioned downstream, IDENTITY
    between equal definitions, TIME_WINDOW between two time windows; any
    other pair is refused by name (declare the mapping)."""
    if upstream is None or downstream is None:
        return ALL
    if downstream == upstream:
        return IDENTITY
    if isinstance(downstream, TimeWindowPartitions) and isinstance(
        upstream, TimeWindowPartitions
    ):
        return time_window_mapping(0)
    raise ValueError(
        f"a dependency from {upstream.label()} into {downstream.label()} names its "
        "mapping (ALL, or an explicit one)"
    )


def check_mapping(
    mapping: PartitionMapping,
    downstream: PartitionsDefinition | None,
    upstream: PartitionsDefinition | None,
) -> None:
    """Refuse a mapping its two sides cannot carry, by name."""
    if mapping.kind is MappingKind.ALL:
        return
    if upstream is None or downstream is None:
        raise ValueError(
            f"a {mapping.kind.value} mapping needs both sides partitioned (use ALL)"
        )
    if mapping.kind is MappingKind.IDENTITY and downstream != upstream:
        raise ValueError(
            f"an identity mapping needs both sides partitioned the same way: "
            f"{downstream.label()} vs {upstream.label()}"
        )
    if mapping.kind is MappingKind.TIME_WINDOW and not (
        isinstance(downstream, TimeWindowPartitions)
        and isinstance(upstream, TimeWindowPartitions)
    ):
        raise ValueError("a time_window mapping needs two time-window definitions")


@dataclass(frozen=True, slots=True)
class MappedPartitions:
    """What a downstream partition reads of one upstream: the upstream's
    partition keys (empty with ``all_partitions`` or for an unpartitioned
    upstream, which has one), and whether it reads every one."""

    keys: tuple[str, ...]
    all_partitions: bool


def reads_one_partition(
    mapping: PartitionMapping,
    downstream: PartitionsDefinition | None,
    upstream: PartitionsDefinition | None,
) -> bool:
    """Whether each downstream partition reads at most ONE partition of the
    upstream through ``mapping``, whatever the partition: the upstream is
    unpartitioned, the mapping is IDENTITY, or it is a TIME_WINDOW offset
    between equal definitions (the same windows, shifted). What an asset
    taking the upstream's VALUE (``ins=``) depends through: a value is one
    materialization's."""
    if upstream is None or mapping.kind is MappingKind.IDENTITY:
        return True
    return mapping.kind is MappingKind.TIME_WINDOW and downstream == upstream


def map_partition(
    mapping: PartitionMapping,
    downstream: PartitionsDefinition | None,
    downstream_key: str | None,
    upstream: PartitionsDefinition | None,
    upstream_space: PartitionSpace | None,
) -> MappedPartitions:
    """The upstream partitions ``downstream_key`` reads through ``mapping``
    (``upstream_space``: the upstream's partitions now)."""
    if upstream is None:
        return MappedPartitions((), all_partitions=False)
    if mapping.kind is MappingKind.ALL or downstream_key is None:
        return MappedPartitions((), all_partitions=True)
    if mapping.kind is MappingKind.IDENTITY:
        return MappedPartitions((downstream_key,), all_partitions=False)
    assert isinstance(downstream, TimeWindowPartitions)
    assert isinstance(upstream, TimeWindowPartitions)
    assert upstream_space is not None
    index = downstream.index_of_key(downstream_key) + mapping.offset
    if index < 0:
        return MappedPartitions((), all_partitions=False)
    window = downstream.window_at(index)
    indexes = upstream.overlapping(window, upstream_space.count)
    return MappedPartitions(
        tuple(upstream.key_of(i) for i in indexes), all_partitions=False
    )


__all__ = [
    "ALL",
    "IDENTITY",
    "MAX_PARTITIONS",
    "MULTI_SEPARATOR",
    "PARTITION_KEY",
    "DailyPartitions",
    "DynamicPartitions",
    "HourlyPartitions",
    "MappedPartitions",
    "MappingKind",
    "MonthlyPartitions",
    "MultiPartitions",
    "PartitionKeyRefused",
    "PartitionMapping",
    "PartitionSpace",
    "PartitionsDefinition",
    "PartitionsKind",
    "StaticPartitions",
    "TimeUnit",
    "TimeWindow",
    "TimeWindowPartitions",
    "WeeklyPartitions",
    "check_mapping",
    "check_partition_key",
    "default_mapping",
    "dynamic_names",
    "map_partition",
    "partitions_from_json",
    "reads_one_partition",
    "time_window_mapping",
]
