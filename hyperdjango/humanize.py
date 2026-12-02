"""HyperDjango humanize module — human-friendly display of numbers, dates, and file sizes.

Replaces django.contrib.humanize. All functions work standalone or as template filters
via the HUMANIZE_FILTERS registry dict and the "humanize" template Library.

Usage:
    engine = TemplateEngine("templates")
    engine.load_library("humanize")
    html = engine.render_string("{{ 1000000|intcomma }}", {})
    # => "1,000,000"
"""

import re
import threading
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, date, datetime, timezone
from typing import TypeVar

from hyperdjango._hyperdjango_native import _time_realtime_ns
from hyperdjango.boundedmap import BoundedMap
from hyperdjango.clock import local_now, utc_now
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.limits import bounded_digits, max_render_digits
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.templating import Library
from hyperdjango.threadstate import thread_slot
from hyperdjango.timedeltas import delta_seconds, naturaldelta
from hyperdjango.timeformat import local_today, strftime_text
from hyperdjango.units import format_byte_size

# Constants
_TEEN_ORDINALS = frozenset({11, 12, 13})


@dataclass(slots=True)
class _CacheInfo:
    """Minimal cache_info shape — mirrors functools.lru_cache."""

    hits: int
    misses: int
    maxsize: int
    currsize: int


V = TypeVar("V")


def time_bucket_cached(
    *,
    bucket_seconds: int = 30,
    maxsize: int = 512,
) -> Callable[[Callable[[V], str]], TimeBucketCached[V]]:
    """Memoize a pure-of-time function within a coarse time bucket.

    For functions whose output depends on both their input and "now"
    (e.g. ``naturaltime(dt)`` rendering "5 minutes ago"), this decorator
    adds a FIFO cache keyed on ``(value, platform clock // bucket_seconds)``:
    the bucket is read off the platform's wall clock (the native nanosecond
    reading behind :func:`hyperdjango.clock.unix_time`), so a test that moves that
    clock (``testkit.clock.shifted_wall_clock``) moves into a new bucket at once
    instead of reading an answer up to ``bucket_seconds`` stale.
    Within a single ``bucket_seconds`` window the same value always
    returns the same result — correct for coarse human-readable time.

    Cache entries for stale buckets are naturally evicted by FIFO churn as
    new buckets advance the key space.

    **Why not functools.lru_cache?** Under free-threaded Python 3.14t,
    ``lru_cache`` acquires an internal lock on every call to maintain
    thread-safe doubly-linked list bookkeeping. On the hot path that's
    ~400 ns per call — comparable to the work we were trying to skip. Each
    thread keeps its own table instead (see :class:`TimeBucketCached`), so a
    call takes no lock and writes nothing another thread reads.

    Why: ``time_ago`` / ``naturaltime`` gets called dozens of times per
    request rendering any list of timestamps, with heavy input repetition
    (the same 10 items in a feed, the same user's recent posts). Profile
    evidence on hypernews ``/user/alice`` showed 570K calls per 15K
    requests = 38 calls per request.

    Args:
        bucket_seconds: Granularity of the "now" bucket. Default 30s.
            Displayed time strings may be up to ``bucket_seconds`` stale.
        maxsize: Maximum cached entries per thread. Default 512.

    Example:
        @time_bucket_cached(bucket_seconds=30)
        def naturaltime(value):
            ...
    """

    def decorator(func: Callable[[V], str]) -> TimeBucketCached[V]:
        return TimeBucketCached(func, bucket_seconds, maxsize)

    return decorator


#: This thread's :class:`_BucketTable` per bucket-cached function: a plain dict
#: keyed by the (pinned) function object, which no other thread reads.
_BUCKET_TABLES_SLOT: int = thread_slot("humanize.time_bucket_tables")


@dataclass(slots=True, init=False)
class _BucketTable[V]:
    """One thread's entries and counts for one bucket-cached function.

    Everything the call reads lives here, on an object only this thread
    touches: the function, the bucket width, the bound, the entries and the
    hit and miss counts. ``generation`` is the function's clear count these
    entries belong to; a table from before a ``cache_clear`` starts over on
    its thread's next call.
    """

    generation: int
    func: Callable[[V], str]
    bucket_ns: int
    maxsize: int
    # (value, bucket), or (naive instant, bucket, UTC) for a UTC datetime.
    entries: BoundedMap[tuple[V, int] | tuple[datetime, int, timezone], str]
    hits: int
    misses: int

    def __init__(
        self,
        generation: int,
        func: Callable[[V], str],
        bucket_ns: int,
        maxsize: int,
    ) -> None:
        self.generation = generation
        self.func = func
        self.bucket_ns = bucket_ns
        self.maxsize = maxsize
        self.entries = BoundedMap(maxsize)
        self.hits = 0
        self.misses = 0


pin_class(_BucketTable)


@dataclass(eq=False, init=False)
class TimeBucketCached[V]:
    """A function memoised per (value, time bucket), one cache per thread.

    The cache used to be one ``OrderedDict`` and one ``[hits, misses]`` list
    per decorated function, read and written by every call from every thread:
    shared objects whose reference counts and dict locks every rendering
    thread wrote, which held ``naturaltime`` at 8-13 % of the machine's
    control across 24 threads. Each thread now keeps its own table
    (:class:`_BucketTable`, reached through a native thread slot), so a call
    touches only the thread's own objects and this pinned instance.

    What changes with it: the bound is per thread (``maxsize`` entries on
    each), and a value one thread computed is computed again the first time
    another thread asks — the answer is the same, since the function is pure
    within its bucket. ``cache_info`` sums every thread's current table;
    ``cache_clear`` moves a generation every table checks on its next call,
    so no thread writes another thread's entries.

    An instance is pinned when it is built: a decorated function is defined
    once, at import, and lives for the process.
    """

    _func: Callable[[V], str]
    _bucket_seconds: float
    _maxsize: int
    _generation: int
    _tables: list[_BucketTable[V]]
    _lock: threading.Lock

    def __init__(
        self, func: Callable[[V], str], bucket_seconds: float, maxsize: int
    ) -> None:
        self.__wrapped__ = func
        self.__name__ = func.__name__
        self.__doc__ = func.__doc__
        self._func = immortal(func)
        self._bucket_seconds = bucket_seconds
        if type(maxsize) is not int or maxsize < 1:
            # Refused at decoration: a thread's first call is too late to
            # learn the bound was never a bound.
            raise ValueError(
                f"time_bucket_cached maxsize must be >= 1, got {maxsize!r}"
            )
        self._maxsize = maxsize
        self._generation = 0
        self._tables = []
        self._lock = threading.Lock()
        immortal(self)

    def __call__(self, value: V) -> str:
        tables = _tls_get(_BUCKET_TABLES_SLOT)
        table = tables.get(self) if tables is not None else None
        if table is None or table.generation != self._generation:
            table = self._open_table(tables, table)
        bucket = _time_realtime_ns() // table.bucket_ns
        if type(value) is datetime and value.tzinfo is UTC:
            # Hashing an aware datetime asks its tzinfo for the offset through
            # a method looked up by a name built per call, and that lookup
            # queues every thread on one reference-count merge lock (HyperNews
            # /forums: 1,288 lock waits, every one under this dict.get). The
            # same instant, naive, hashes without asking; the three-item key
            # never equals a two-item one, so no other input can collide.
            key = (value.replace(tzinfo=None), bucket, UTC)
        else:
            key = (value, bucket)
        entries = table.entries
        try:
            cached = entries.get(key)
        except TypeError:
            # Unhashable input (e.g. a list) can't be a cache key — skip
            # the cache and compute directly instead of raising.
            return table.func(value)
        if cached is not None:
            table.hits += 1
            return cached
        table.misses += 1
        result = table.func(value)
        # The map holds itself to the bound (FIFO): this thread's own map.
        entries[key] = result
        return result

    def _open_table(
        self,
        tables: dict[TimeBucketCached[V], _BucketTable[V]] | None,
        table: _BucketTable[V] | None,
    ) -> _BucketTable[V]:
        """This thread's table, created on its first call or started over
        after a ``cache_clear``."""
        generation = self._generation
        if table is not None:
            table.entries = BoundedMap(table.maxsize)
            table.hits = 0
            table.misses = 0
            table.generation = generation
            return table
        if tables is None:
            tables = {}
            _tls_set(_BUCKET_TABLES_SLOT, tables)
        # int(...) / `+ 0`: this thread's own copies of the width (in
        # nanoseconds of the platform clock) and the bound.
        table = _BucketTable(
            generation,
            self._func,
            max(1, int(self._bucket_seconds * 1_000_000_000)),
            self._maxsize + 0,
        )
        with self._lock:
            self._tables.append(table)
        tables[self] = table
        return table

    def cache_info(self) -> _CacheInfo:
        """Every thread's hits, misses and entries since the last clear."""
        generation = self._generation
        with self._lock:
            current = [t for t in self._tables if t.generation == generation]
        return _CacheInfo(
            hits=sum(t.hits for t in current),
            misses=sum(t.misses for t in current),
            maxsize=self._maxsize,
            currsize=sum(len(t.entries) for t in current),
        )

    def cache_clear(self) -> None:
        """Forget every thread's entries and counts. Each thread's table
        starts over on its next call; nothing another thread holds is written
        here."""
        with self._lock:
            self._generation = immortal(self._generation + 1)


pin_class(TimeBucketCached)


pin_class(TimeBucketCached)
pin_class(_BucketTable)


def _renderable(value: object, *, name: str) -> object:
    """Refuse an integer too large to render, and pass everything else through.

    A JSON body may carry an integer of any size, and a number that reached a
    template came from somewhere outside this process. str() of a large enough
    int is quadratic and CPython refuses it above int_max_str_digits, while
    float() of one raises OverflowError — so without this the filter, not the
    number, is what ends the response, with a message about interpreter
    internals. The ceiling runs before the conversion, and only for an int:
    every other type is the caller's to format and is left alone.
    """
    if isinstance(value, int) and not isinstance(value, bool):
        bounded_digits(value, name=name, hi=max_render_digits())
    return value


def ordinal(value: int) -> str:
    """Convert an integer to its ordinal string. 1->'1st', 2->'2nd', 11->'11th', etc."""
    _renderable(value, name="ordinal")
    try:
        value = int(value)
    except TypeError, ValueError:
        return str(value)
    if value < 0:
        return str(value)
    if value % 100 in _TEEN_ORDINALS:
        suffix = "th"
    else:
        last_digit = value % 10
        if last_digit == 1:
            suffix = "st"
        elif last_digit == 2:
            suffix = "nd"
        elif last_digit == 3:
            suffix = "rd"
        else:
            suffix = "th"
    return f"{value}{suffix}"


def intcomma(value: int | float | str) -> str:
    """Add commas every three digits. 1000->'1,000', 1234567.89->'1,234,567.89'."""
    _renderable(value, name="intcomma")
    result = str(value)
    match = re.match(r"-?\d+", result)
    if match:
        prefix = match[0]
        prefix_with_commas = re.sub(r"\d{3}", r"\g<0>,", prefix[::-1])[::-1]
        # Remove a leading comma if needed (e.g. ",123" -> "123" or "-,123" -> "-123").
        prefix_with_commas = re.sub(r"^(-?),", r"\1", prefix_with_commas)
        result = prefix_with_commas + result[len(prefix) :]
    return result


_INTWORD_SCALES: list[tuple[int, str]] = [
    (6, "million"),
    (9, "billion"),
    (12, "trillion"),
    (15, "quadrillion"),
]


def intword(value: int | float) -> str:
    """Convert large integers to friendly text. 1000000->'1.0 million'."""
    _renderable(value, name="intword")
    try:
        value = int(value)
    except TypeError, ValueError:
        return str(value)

    abs_value = abs(value)
    if abs_value < 1_000_000:
        return str(value)

    for exponent, word in _INTWORD_SCALES:
        large_number = 10**exponent
        if abs_value < large_number * 1000:
            new_value = value / large_number
            # Format with 1 decimal place, strip trailing .0
            formatted = f"{new_value:.1f}"
            formatted = formatted.removesuffix(".0")
            return f"{formatted} {word}"

    return str(value)


#: The relative-time buckets, smallest first: (span in seconds the bucket is
#: counted in, how many of them close it, its long word, its compact unit).
#: Days, weeks, months and years count whole days (a month is 30, a year 365).
_RELATIVE_BUCKETS: tuple[tuple[int, int, str, str], ...] = (
    (1, 60, "second", "s"),
    (60, 60, "minute", "m"),
    (3_600, 24, "hour", "h"),
    (86_400, 7, "day", "d"),
    (604_800, 5, "week", "w"),
    (2_592_000, 12, "month", "mo"),
)


def _relative(value: datetime, compact: bool) -> str:
    """``value`` relative to the platform clock: ``3 hours ago`` / ``in 3
    hours``, or compact ``3h ago`` / ``in 3h``.

    Elapsed time is a difference of instants, read off the platform clock
    (the one a test moves). An aware value is compared with UTC now, so no
    zone reading is taken at all: ``datetime.now(value.tzinfo)`` read the zone
    through zoneinfo's fromutc, which misreads Casablanca's footer years at
    every Dec 31 22:00-24:00Z (see ``civil.local_reading``), and the
    same-tzinfo subtraction that followed compared WALLS, off by the offset
    change across any transition. A naive value is a local wall clock (the
    platform's one naive rule for display: it names no instant, so it is read
    where a person reading it stands), compared with the local wall libc
    reads for the platform clock.
    """
    now = local_now().replace(tzinfo=None) if value.tzinfo is None else utc_now()
    future = value > now
    delta = value - now if future else now - value
    seconds = int(delta_seconds(delta))
    if seconds < 10:
        return "just now"
    count, word, unit = delta.days // 365, "year", "y"
    for size, closes, long_word, short_unit in _RELATIVE_BUCKETS:
        whole = seconds // size
        if whole < closes:
            count, word, unit = whole, long_word, short_unit
            break
    if compact:
        text = f"{count}{unit}"
    else:
        text = f"{count} {word}" if count == 1 else f"{count} {word}s"
    return f"in {text}" if future else f"{text} ago"


@time_bucket_cached(bucket_seconds=30)
def naturaltime(value: datetime) -> str:
    """Show relative time from now. Past: '2 hours ago', future: 'in 2 hours'.

    Results are cached within a 30-second bucket so repeated calls with
    the same timestamp (common when rendering a list of items) skip the
    formatting work. Staleness is bounded at ``bucket_seconds``. A naive value
    is read as a local wall clock (see :func:`_relative`).
    """
    if not isinstance(value, datetime):
        return str(value)
    return _relative(value, False)


@time_bucket_cached(bucket_seconds=30)
def naturaltime_compact(value: datetime) -> str:
    """:func:`naturaltime` in short units: ``5m ago``, ``3h ago``, ``in 2d``,
    ``1mo ago`` -- for dense lists and operator tables."""
    if not isinstance(value, datetime):
        return str(value)
    return _relative(value, True)


def naturalday(value: date) -> str:
    """Return 'today', 'yesterday', 'tomorrow', or a formatted date string."""
    if not isinstance(value, date):
        return str(value)
    # If it's a datetime, extract just the date part
    if isinstance(value, datetime):
        value = value.date()
    # The native once-a-second local date: date.today() runs localtime_r under
    # libc's zone lock per call (9 % of control at 24 threads).
    today = local_today()
    delta_days = (value - today).days
    if delta_days == 0:
        return "today"
    if delta_days == 1:
        return "tomorrow"
    if delta_days == -1:
        return "yesterday"
    # `%b` through the native formatter: the C locale's English month
    # abbreviation, which is what strftime writes in this process (the
    # interpreter sets only LC_CTYPE, and nothing in the platform sets
    # LC_TIME — localised dates go through formats/i18n, not libc). Called once
    # per rendered value; strftime there ran at ~12 % of control at width.
    return strftime_text(value, "%b %d, %Y")


def naturaldate(value: date) -> str:
    """Alias for naturalday (Django compat)."""
    return naturalday(value)


def filesizeformat(value: int | float, binary: bool = False) -> str:
    """Format a byte count for a person: ``10_000_000`` → ``'10.0 MB'``,
    ``filesizeformat(10_485_760, binary=True)`` → ``'10.0 MiB'``.

    The platform's one byte-size formatter, :func:`hyperdjango.units.
    format_byte_size`: SI prefixes are decimal and IEC prefixes binary, as the
    data dimension defines them, so a label always names the divisor. (This
    filter used to divide by 1024 and print ``MB``, so ten million bytes read
    ``9.5 MB``.) A value that is not a number is rendered as itself.
    """
    _renderable(value, name="filesizeformat")
    try:
        number = float(value)
    except TypeError, ValueError:
        return str(value)
    return format_byte_size(number, binary=binary)


_AP_NUMBERS: list[str] = [
    "zero",
    "one",
    "two",
    "three",
    "four",
    "five",
    "six",
    "seven",
    "eight",
    "nine",
]


def apnumber(value: int) -> str:
    """AP style: spell out 0-9, return digits for 10+."""
    _renderable(value, name="apnumber")
    try:
        value = int(value)
    except TypeError, ValueError:
        return str(value)
    if 0 <= value <= 9:
        return _AP_NUMBERS[value]
    return str(value)


HUMANIZE_FILTERS: frozendict[str, Callable[..., str]] = frozendict(
    {
        "ordinal": ordinal,
        "intcomma": intcomma,
        "intword": intword,
        "naturaltime": naturaltime,
        "naturaltime_compact": naturaltime_compact,
        "naturaldelta": naturaldelta,
        "naturalday": naturalday,
        "filesizeformat": filesizeformat,
        "apnumber": apnumber,
    }
)

# ── Template Library Registration ────────────────────────────────────────────
# Creates a "humanize" Library so engine.load_library("humanize") works.

register = Library("humanize")

for _filter_name, _filter_func in HUMANIZE_FILTERS.items():
    register.filters[_filter_name] = _filter_func
