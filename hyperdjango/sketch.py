"""Exponential-bucket histograms: mergeable, deterministic quantile sketches.

An :class:`ExpHistogram` is the OpenTelemetry *exponential histogram* data
point (also Prometheus native-histogram schema ``scale``) restricted to the
non-negative integers the platform measures — microseconds, tokens,
milli-tokens per second, nano-currency. It answers ``count``, ``sum``,
``min``, ``max`` exactly and ``quantile(q)`` within a stated bound, and two of
them MERGE by adding bucket counts, so merging is exact, associative and
commutative: ``rollup(hour) == merge(rollup(minute) for each minute)`` holds
byte for byte, whatever order the minutes arrive in.

Buckets
-------

At scale ``s`` the base is ``b = 2 ** (2 ** -s)`` and bucket ``i`` holds the
values ``v`` with ``b**i < v <= b**(i+1)`` — the OTel convention (upper bound
inclusive), so ``index(v) = ceil(log2(v) * 2**s) - 1``. The index is computed
EXACTLY, never through a floating ``log``: ``math.frexp`` splits ``v`` (exact
for every value up to 2**53, which is the largest ``max_value`` a spec may
declare) into a 53-bit integer mantissa ``M`` and an exponent ``e``, and the
sub-bucket is the number of entries of a precomputed boundary table
``C[j] = ceil(2 ** (52 + j / 2**s))`` (``j = 1 .. 2**s - 1``, each an exact
integer root) that ``M`` reaches. A power of two lands on the boundary it is
the upper edge of. :func:`exp_index` is that function.

Around a histogram's buckets sit two counters the OTel data point also has:

* the **zero bucket** — values below ``spec.min_value`` (OTel's zero
  threshold), including 0;
* the **overflow bucket** — values above ``spec.max_value``. They count in
  ``count``, ``sum``, ``min`` and ``max`` exactly, and in no bucket.

Bounds and downscaling
----------------------

A histogram never holds more than ``spec.max_buckets`` (≤ 256) buckets. When a
value would widen the touched index range past that, the histogram DOWNSCALES
as OTel specifies: scale drops by one, bucket ``i`` becomes ``i >> 1`` (the two
buckets at scale ``s`` nest exactly in one at ``s - 1``), repeated until the
range fits. A merge takes the smaller of the two scales and downscales the same
way. The resulting scale is the largest one, not above the spec's, at which
every value observed fits — a function of the multiset of values alone — which
is why ``add`` then ``merge`` equals ``merge`` then ``add`` and merging is
associative.

Error bound
-----------

A rank that lands in a bucket is reported as that bucket's LOG-MIDPOINT
``b ** (i + 1/2)``, rounded to the nearest integer the bucket can hold and
clamped to the exact ``[min, max]``. The real log-midpoint is within a factor
``sqrt(b)`` of every value in its bucket, so with ``alpha(s) = 2 ** (2 **
-(s + 1)) - 1`` — 4.43 % at the default scale 3 —

    |quantile(q) - exact(q)| <= alpha(scale) * exact(q) + 1/2

where ``exact(q)`` is the nearest-rank quantile (the ``ceil(q * count)``-th
smallest value, the first for ``q = 0``). The ``+ 1/2`` is the integer answer:
a bucket that holds a single integer answers it exactly (every value up to 11
at scale 3), and a bucket holding two consecutive integers ``a, a + 1`` cannot
be answered closer than ``1 / (a + 1)`` relatively by ANY integer. ``q = 0``
and ``q = 1`` answer the exact ``min`` and ``max``. A rank that lands in the
zero bucket answers ``min`` (exact when ``min_value`` is 1, where the zero
bucket holds only 0); in the overflow bucket, ``max``.
:meth:`SketchSpec.relative_error` gives ``alpha`` for a scale.

Encoding
--------

:meth:`ExpHistogram.encode` writes a compact, versioned byte string — LEB128
varints, dense counts between the first and last touched bucket, a 4-byte
fingerprint of the spec — and :meth:`ExpHistogram.decode` reads it back to an
EQUAL histogram or refuses by name (:class:`SketchDecodeError`): truncated or
overlong varints, trailing bytes, another spec's fingerprint, more buckets than
the spec allows, untrimmed zero buckets, counts or values past their ceilings,
and ``min``/``max``/``sum`` that contradict the buckets. Input longer than
:data:`MAX_ENCODED_BYTES` is refused before a byte is parsed. The encoding is
canonical: equal histograms encode to equal bytes.

``HistogramField`` (:mod:`hyperdjango.fields`) stores the encoding in a
``bytea`` column.
"""

from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from math import ceil, frexp
from zlib import crc32

from hyperdjango.immortal import object_setattr, pin_class, pin_constants

__all__ = [
    "COST_NANO",
    "DEFAULT_MAX_BUCKETS",
    "DEFAULT_SCALE",
    "ENCODING_VERSION",
    "LATENCY_US",
    "MAX_BUCKETS",
    "MAX_COUNT",
    "MAX_ENCODED_BYTES",
    "MAX_SCALE",
    "MAX_SPEC_VALUE",
    "MIN_SCALE",
    "TOKENS",
    "TPS_MILLI",
    "UTIL_BPS",
    "VALUE_CEILING",
    "ExpHistogram",
    "SketchDecodeError",
    "SketchError",
    "SketchSpec",
    "SketchSpecMismatch",
    "SketchValueError",
    "checked_quantile",
    "exp_index",
    "quantile_rank",
    "sample_quantile",
]

# ── Limits ───────────────────────────────────────────────────────────────────

#: The OTel default and the analytics spec's choice: base 2**(1/8) ≈ 1.0905.
DEFAULT_SCALE = 3
#: The finest scale a spec may declare: its boundary table has 2**scale rows.
MAX_SCALE = 8
#: The coarsest scale a histogram may downscale to (OTel's floor for float64).
MIN_SCALE = -10
#: The most buckets any histogram holds — the hostile-input ceiling.
MAX_BUCKETS = 256
DEFAULT_MAX_BUCKETS = MAX_BUCKETS
#: The largest ``max_value`` a spec may declare: every value up to it is an
#: exact float, so ``frexp`` splits it without rounding.
MAX_SPEC_VALUE = 2**53
#: The largest value ``add`` takes at all (it lands in the overflow bucket).
VALUE_CEILING = 2**63 - 1
#: The largest total count a histogram may hold.
MAX_COUNT = 2**63 - 1

ENCODING_VERSION = 1
# Varint byte ceilings: a u64 is at most 10 LEB128 bytes; the sum of at most
# MAX_COUNT values of at most VALUE_CEILING is below 2**126 — 18 bytes.
_VARINT_U64_BYTES = 10
_VARINT_SUM_BYTES = 18
_SUM_CEILING = MAX_COUNT * VALUE_CEILING
# version, fingerprint, scale, zero, overflow, bucket count, offset,
# MAX_BUCKETS counts, min, max, sum.
MAX_ENCODED_BYTES = (
    1 + 4 + 6 * _VARINT_U64_BYTES + MAX_BUCKETS * _VARINT_U64_BYTES + _VARINT_SUM_BYTES
)

_TWO_52 = 2**52
_TWO_53_FLOAT = 9007199254740992.0


def _iroot_floor(n: int, k: int) -> int:
    """``floor(n ** (1/k))`` exactly, for a power of two ``n``: a float guess
    from its exponent, corrected by exact integer powers."""
    r = int(2.0 ** ((n.bit_length() - 1) / k))
    while r**k > n:
        r -= 1
    while (r + 1) ** k <= n:
        r += 1
    return r


def _boundaries(scale: int) -> tuple[int, ...]:
    """``C[j] = ceil(2 ** (52 + j / 2**scale))`` for ``j = 1 .. 2**scale - 1``.

    ``2 ** (j / k)`` is irrational for ``0 < j < k``, so the ceiling is the
    integer root's floor plus one.
    """
    k = 1 << scale
    return tuple(_iroot_floor(1 << (52 * k + j), k) + 1 for j in range(1, k))


#: One boundary table per scale, built once at import (≈ 510 exact roots).
_BOUNDARY_TABLES: tuple[tuple[int, ...], ...] = tuple(
    _boundaries(s) for s in range(MAX_SCALE + 1)
)


def exp_index(value: int, scale: int) -> int:
    """The OTel exponential-histogram bucket index of ``value`` at ``scale``.

    ``ceil(log2(value) * 2**scale) - 1``, exact, for ``1 <= value <= 2**53``
    and ``0 <= scale <= MAX_SCALE``. Coarser scales are this index shifted
    right. Raises :class:`SketchValueError` outside that domain.
    """
    if type(value) is not int or not 1 <= value <= MAX_SPEC_VALUE:
        raise SketchValueError(
            f"exp_index: value must be an int in [1, 2**53]; got {value!r}"
        )
    if type(scale) is not int or not 0 <= scale <= MAX_SCALE:
        raise SketchValueError(
            f"exp_index: scale must be an int in [0, {MAX_SCALE}]; got {scale!r}"
        )
    return _index(value, scale, _BOUNDARY_TABLES[scale])


def _index(value: int, scale: int, table: tuple[int, ...]) -> int:
    mantissa, exponent = frexp(value)
    m = int(mantissa * _TWO_53_FLOAT)  # exact: value ≤ 2**53
    if m == _TWO_52:
        return ((exponent - 1) << scale) - 1
    return ((exponent - 1) << scale) + bisect_right(table, m)


def _floor_pow(j: int, scale: int) -> int:
    """``floor(2 ** (j / 2**scale))`` for a spec-scale index ``j`` (0 below 1)."""
    if j < 0:
        return 0
    k = 1 << scale
    return _iroot_floor(1 << j, k)


# ── Errors ───────────────────────────────────────────────────────────────────


class SketchError(ValueError):
    """Base of every refusal this module raises."""


class SketchValueError(SketchError):
    """An ``add`` or ``quantile`` argument the histogram does not take."""


class SketchSpecMismatch(SketchError):
    """Two histograms of different specs were merged."""


class SketchDecodeError(SketchError):
    """Bytes that are not an encoding of a histogram of this spec."""


# ── The quantile: one definition ─────────────────────────────────────────────


def checked_quantile(q: Fraction, what: str) -> Fraction:
    """``q`` as a quantile: a :class:`~fractions.Fraction` (or the int 0 or
    1) in ``[0, 1]`` -- exact, so ``0.99 * 100`` never rounds onto the wrong
    rank -- else :class:`SketchValueError` naming ``what`` asked."""
    if type(q) is int and q in (0, 1):
        q = Fraction(q)
    if type(q) is not Fraction or not 0 <= q <= 1:
        raise SketchValueError(f"{what}: q must be a Fraction in [0, 1]; got {q!r}")
    return q


def quantile_rank(q: Fraction, count: int) -> int:
    """The 1-based NEAREST RANK of the ``q``-quantile among ``count`` values:
    ``ceil(q * count)``, at least 1. The platform's one quantile definition --
    what a histogram answers (:meth:`ExpHistogram.quantile`), what every
    dashboard and doctor check publishes as "p50"/"p99", and what
    :func:`sample_quantile` reads off a sample."""
    return max(1, ceil(q * count))


def sample_quantile(values: Sequence[float], q: Fraction) -> float | None:
    """The nearest-rank ``q``-quantile of ``values`` (:func:`quantile_rank`),
    exactly -- one of the values, never an interpolation between two. ``None``
    for an empty sample."""
    q = checked_quantile(q, "sample_quantile")
    if not values:
        return None
    ordered = sorted(values)
    return ordered[quantile_rank(q, len(ordered)) - 1]


# ── The spec ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class SketchSpec:
    """What a histogram measures and how finely.

    Args:
        name: The measurement, e.g. ``"latency_us"``. Part of the fingerprint.
        scale: The finest scale, 0..8 (base ``2 ** (2 ** -scale)``).
        min_value: Values below it count in the zero bucket (≥ 1).
        max_value: Values above it count in the overflow bucket (≤ 2**53).
        max_buckets: The bucket ceiling, 2..256; past it the histogram
            downscales.
    """

    name: str
    scale: int = DEFAULT_SCALE
    min_value: int = 1
    max_value: int = MAX_SPEC_VALUE
    max_buckets: int = DEFAULT_MAX_BUCKETS
    boundaries: tuple[int, ...] = field(init=False, repr=False, compare=False)
    lo_index: int = field(init=False, repr=False, compare=False)
    hi_index: int = field(init=False, repr=False, compare=False)
    fingerprint: bytes = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if not self.name or not self.name.isascii() or len(self.name) > 64:
            raise SketchError(
                f"SketchSpec.name must be 1..64 ASCII characters; got {self.name!r}"
            )
        for label, value, lo, hi in (
            ("scale", self.scale, 0, MAX_SCALE),
            ("min_value", self.min_value, 1, MAX_SPEC_VALUE),
            ("max_value", self.max_value, 1, MAX_SPEC_VALUE),
            ("max_buckets", self.max_buckets, 2, MAX_BUCKETS),
        ):
            if type(value) is not int or not lo <= value <= hi:
                raise SketchError(
                    f"SketchSpec({self.name!r}).{label} must be an int in "
                    f"[{lo}, {hi}]; got {value!r}"
                )
        if self.max_value < self.min_value:
            raise SketchError(
                f"SketchSpec({self.name!r}): max_value {self.max_value} is below "
                f"min_value {self.min_value}"
            )
        table = _BOUNDARY_TABLES[self.scale]
        key = (
            f"{self.name}|{self.scale}|{self.min_value}|{self.max_value}|"
            f"{self.max_buckets}"
        )
        # A frozen dataclass's derived fields are written once, here: there is
        # no other store for frozen=True (hyperdjango.immortal.object_setattr).
        object_setattr(self, "boundaries", table)
        object_setattr(self, "lo_index", _index(self.min_value, self.scale, table))
        object_setattr(self, "hi_index", _index(self.max_value, self.scale, table))
        object_setattr(self, "fingerprint", crc32(key.encode()).to_bytes(4, "big"))

    def relative_error(self, scale: int | None = None) -> float:
        """``alpha = 2 ** (2 ** -(scale + 1)) - 1``: the log-midpoint's bound.

        At the spec's own scale unless another (a downscaled histogram's) is
        given. 0.0443 at scale 3.
        """
        s = self.scale if scale is None else scale
        return 2.0 ** (2.0 ** -(s + 1)) - 1.0


# ── The histogram ────────────────────────────────────────────────────────────


@dataclass(slots=True, init=False)
class ExpHistogram:
    """An exponential-bucket histogram of non-negative integers.

    ``counts[j]`` is the count of bucket ``offset + j`` at ``scale``; the list
    is trimmed (its first and last entries are non-zero) and empty when no
    value fell in range, in which case ``offset`` is 0 and ``scale`` the
    spec's. ``count`` is ``zero + overflow + sum(counts)``; ``sum``, ``min``
    and ``max`` are exact over every value added (``None`` while empty).
    """

    spec: SketchSpec
    scale: int
    zero: int
    overflow: int
    offset: int
    counts: list[int]
    count: int
    sum: int
    min: int | None
    max: int | None

    def __init__(self, spec: SketchSpec) -> None:
        if type(spec) is not SketchSpec:
            raise SketchError(f"ExpHistogram needs a SketchSpec; got {spec!r}")
        self.spec = spec
        self.scale = spec.scale
        self.zero = 0
        self.overflow = 0
        self.offset = 0
        self.counts = []
        self.count = 0
        self.sum = 0
        self.min = None
        self.max = None

    # ── recording ────────────────────────────────────────────────────────────

    def add(self, value: int, n: int = 1) -> None:
        """Record ``n`` observations of ``value``.

        ``value`` is an int in ``[0, VALUE_CEILING]`` and ``n`` a positive int;
        anything else — a bool, a float, a negative — is refused by name and
        leaves the histogram unchanged, as does a total past ``MAX_COUNT``.
        """
        if type(value) is not int or not 0 <= value <= VALUE_CEILING:
            raise SketchValueError(
                f"ExpHistogram({self.spec.name}).add: value must be an int in "
                f"[0, 2**63 - 1]; got {value!r}"
            )
        if type(n) is not int or n < 1:
            raise SketchValueError(
                f"ExpHistogram({self.spec.name}).add: n must be a positive int; "
                f"got {n!r}"
            )
        total = self.count + n
        if total > MAX_COUNT:
            raise SketchValueError(
                f"ExpHistogram({self.spec.name}).add: count would pass 2**63 - 1"
            )
        spec = self.spec
        if value < spec.min_value:
            self.zero += n
        elif value > spec.max_value:
            self.overflow += n
        else:
            idx = _index(value, spec.scale, spec.boundaries) >> (
                spec.scale - self.scale
            )
            counts = self.counts
            rel = idx - self.offset
            if counts and 0 <= rel < len(counts):
                counts[rel] += n
            else:
                self._place(idx, n)
        self.count = total
        self.sum += value * n
        low = self.min
        if low is None or value < low:
            self.min = value
        high = self.max
        if high is None or value > high:
            self.max = value

    def _place(self, idx: int, n: int) -> None:
        """Put ``n`` in bucket ``idx`` (at the current scale) outside the range."""
        counts = self.counts
        if not counts:
            self.offset = idx
            self.counts = [n]
            return
        offset = self.offset
        lo = min(offset, idx)
        hi = max(offset + len(counts) - 1, idx)
        shift = 0
        limit = self.spec.max_buckets
        while (hi >> shift) - (lo >> shift) + 1 > limit:
            shift += 1
        if shift == 0:
            if idx < offset:
                self.counts = [n] + [0] * (offset - idx - 1) + counts
                self.offset = idx
            else:
                counts.extend([0] * (idx - offset - len(counts)))
                counts.append(n)
            return
        new_lo = lo >> shift
        fresh = [0] * ((hi >> shift) - new_lo + 1)
        for j, c in enumerate(counts):
            if c:
                fresh[((offset + j) >> shift) - new_lo] += c
        fresh[(idx >> shift) - new_lo] += n
        self.counts = fresh
        self.offset = new_lo
        self.scale -= shift

    def merge(self, other: ExpHistogram) -> None:
        """Add every observation of ``other`` into this histogram.

        Exact: bucket counts add, at the smaller scale, downscaled further if
        the union's range needs it. Refuses another spec's histogram
        (:class:`SketchSpecMismatch`) and a total past ``MAX_COUNT``; either
        leaves this histogram unchanged. ``h.merge(h)`` doubles ``h``.
        """
        if type(other) is not ExpHistogram:
            raise SketchError(
                f"ExpHistogram.merge needs an ExpHistogram; got {other!r}"
            )
        if other.spec is not self.spec and other.spec != self.spec:
            raise SketchSpecMismatch(
                f"cannot merge a {other.spec.name!r} histogram into a "
                f"{self.spec.name!r} one: {other.spec!r} != {self.spec!r}"
            )
        total = self.count + other.count
        if total > MAX_COUNT:
            raise SketchValueError(
                f"ExpHistogram({self.spec.name}).merge: count would pass 2**63 - 1"
            )
        o_counts = other.counts
        if o_counts:
            s_counts = self.counts
            if not s_counts:
                self.scale = other.scale
                self.offset = other.offset
                self.counts = list(o_counts)
            else:
                target = min(self.scale, other.scale)
                d_self = self.scale - target
                d_other = other.scale - target
                s_off = self.offset
                o_off = other.offset
                lo = min(s_off >> d_self, o_off >> d_other)
                hi = max(
                    (s_off + len(s_counts) - 1) >> d_self,
                    (o_off + len(o_counts) - 1) >> d_other,
                )
                shift = 0
                limit = self.spec.max_buckets
                while (hi >> shift) - (lo >> shift) + 1 > limit:
                    shift += 1
                new_lo = lo >> shift
                width = (hi >> shift) - new_lo + 1
                ds = d_self + shift
                do = d_other + shift
                if ds == 0 and new_lo == s_off and width == len(s_counts):
                    # The rollup's usual case: other lies inside this range at
                    # this scale — add in place, no new list. h.merge(h)
                    # doubles each bucket once, in order.
                    if do == 0:
                        if o_counts is s_counts:
                            for j in range(width):
                                s_counts[j] += s_counts[j]
                        else:
                            rel = o_off - s_off
                            for j, c in enumerate(o_counts):
                                s_counts[rel + j] += c
                    else:
                        for j, c in enumerate(o_counts):
                            if c:
                                s_counts[((o_off + j) >> do) - s_off] += c
                    self.zero += other.zero
                    self.overflow += other.overflow
                    self.count = total
                    self.sum += other.sum
                    self._merge_extremes(other.min, other.max)
                    return
                fresh = [0] * width
                for j, c in enumerate(s_counts):
                    if c:
                        fresh[((s_off + j) >> ds) - new_lo] += c
                for j, c in enumerate(o_counts):
                    if c:
                        fresh[((o_off + j) >> do) - new_lo] += c
                self.counts = fresh
                self.offset = new_lo
                self.scale = target - shift
        self.zero += other.zero
        self.overflow += other.overflow
        self.count = total
        self.sum += other.sum
        self._merge_extremes(other.min, other.max)

    def _merge_extremes(self, low: int | None, high: int | None) -> None:
        if low is not None and (self.min is None or low < self.min):
            self.min = low
        if high is not None and (self.max is None or high > self.max):
            self.max = high

    def copy(self) -> ExpHistogram:
        """An independent histogram equal to this one."""
        h = ExpHistogram(self.spec)
        h.scale = self.scale
        h.zero = self.zero
        h.overflow = self.overflow
        h.offset = self.offset
        h.counts = list(self.counts)
        h.count = self.count
        h.sum = self.sum
        h.min = self.min
        h.max = self.max
        return h

    # ── reading ──────────────────────────────────────────────────────────────

    def quantile(self, q: Fraction) -> int | None:
        """The nearest-rank ``q``-quantile, within the module's error bound.

        ``q`` is a :class:`~fractions.Fraction` (or the int 0 or 1) in
        ``[0, 1]``. ``None`` while the histogram is empty.
        """
        q = checked_quantile(q, "ExpHistogram.quantile")
        count = self.count
        low = self.min
        high = self.max
        if count == 0 or low is None or high is None:
            return None
        rank = quantile_rank(q, count)
        if rank == 1:
            return low
        if rank == count:
            return high
        seen = self.zero
        if rank <= seen:
            return low
        for j, c in enumerate(self.counts):
            seen += c
            if rank <= seen:
                return self._estimate(self.offset + j, low, high)
        return high

    def _estimate(self, idx: int, low: int, high: int) -> int:
        """The integer nearest bucket ``idx``'s log-midpoint it can hold."""
        spec = self.spec
        scale = self.scale
        shift = spec.scale - scale
        # The integers bucket idx holds: spec-scale buckets idx<<shift .. last.
        first = max(_floor_pow(idx << shift, spec.scale) + 1, spec.min_value)
        last = min(_floor_pow((idx + 1) << shift, spec.scale), spec.max_value)
        if scale >= 0:
            mid = 2.0 ** ((idx + 0.5) / (1 << scale))
        else:
            mid = 2.0 ** ((idx + 0.5) * (1 << -scale))
        guess = round(mid)
        if guess < first:
            guess = first
        elif guess > last:
            guess = last
        if guess < low:
            return low
        if guess > high:
            return high
        return guess

    # ── the codec ────────────────────────────────────────────────────────────

    def encode(self) -> bytes:
        """The canonical versioned byte encoding; :meth:`decode` inverts it."""
        out = bytearray()
        out.append(ENCODING_VERSION)
        out += self.spec.fingerprint
        _put(out, _zigzag(self.scale))
        _put(out, self.zero)
        _put(out, self.overflow)
        counts = self.counts
        _put(out, len(counts))
        if counts:
            _put(out, _zigzag(self.offset))
            for c in counts:
                _put(out, c)
        low = self.min
        high = self.max
        if low is not None and high is not None:
            _put(out, low)
            _put(out, high)
        _put(out, self.sum)
        return bytes(out)

    @classmethod
    def decode(cls, spec: SketchSpec, raw: bytes) -> ExpHistogram:
        """Read an :meth:`encode` result back, or refuse it by name."""
        if type(raw) is not bytes:
            raise SketchDecodeError(
                f"ExpHistogram.decode takes bytes; got {type(raw).__name__}"
            )
        if len(raw) > MAX_ENCODED_BYTES:
            raise SketchDecodeError(
                f"oversized: {len(raw)} bytes is past the {MAX_ENCODED_BYTES}-byte "
                f"ceiling of any histogram encoding"
            )
        if len(raw) < 5:
            raise SketchDecodeError("truncated: shorter than the 5-byte header")
        if raw[0] != ENCODING_VERSION:
            raise SketchDecodeError(
                f"unknown encoding version {raw[0]} (this reader knows "
                f"{ENCODING_VERSION})"
            )
        if raw[1:5] != spec.fingerprint:
            raise SketchDecodeError(
                f"spec mismatch: the bytes were not encoded under spec {spec.name!r}"
            )
        reader = _Reader(raw, 5)
        scale = _unzigzag(reader.varint("scale", _VARINT_U64_BYTES))
        zero = reader.varint("zero", _VARINT_U64_BYTES)
        overflow = reader.varint("overflow", _VARINT_U64_BYTES)
        n = reader.varint("bucket count", _VARINT_U64_BYTES)
        if not MIN_SCALE <= scale <= spec.scale:
            raise SketchDecodeError(
                f"scale {scale} is outside [{MIN_SCALE}, {spec.scale}]"
            )
        if n > spec.max_buckets:
            raise SketchDecodeError(
                f"oversized: {n} buckets is past the spec's {spec.max_buckets}"
            )
        offset = 0
        counts: list[int] = []
        if n:
            offset = _unzigzag(reader.varint("offset", _VARINT_U64_BYTES))
            # bounded: n <= spec.max_buckets <= MAX_BUCKETS, checked above.
            for _ in range(n):
                counts.append(reader.varint("bucket count value", _VARINT_U64_BYTES))
            if counts[0] == 0 or counts[-1] == 0:
                raise SketchDecodeError("non-canonical: untrimmed empty edge bucket")
            shift = spec.scale - scale
            if (
                offset < spec.lo_index >> shift
                or offset + n - 1 > spec.hi_index >> shift
            ):
                raise SketchDecodeError(
                    f"bucket range [{offset}, {offset + n - 1}] at scale {scale} is "
                    f"outside the spec's value range"
                )
        elif scale != spec.scale:
            raise SketchDecodeError(
                "non-canonical: a histogram with no buckets is at the spec's scale"
            )
        count = zero + overflow + sum(counts)
        if count > MAX_COUNT:
            raise SketchDecodeError("count is past 2**63 - 1")
        low: int | None = None
        high: int | None = None
        if count:
            low = reader.varint("min", _VARINT_U64_BYTES)
            high = reader.varint("max", _VARINT_U64_BYTES)
        total = reader.varint("sum", _VARINT_SUM_BYTES)
        if reader.pos != len(raw):
            raise SketchDecodeError(
                f"trailing bytes: {len(raw) - reader.pos} after the encoding"
            )
        _check_summary(
            spec, scale, zero, overflow, offset, counts, count, total, low, high
        )
        h = cls(spec)
        h.scale = scale
        h.zero = zero
        h.overflow = overflow
        h.offset = offset
        h.counts = counts
        h.count = count
        h.sum = total
        h.min = low
        h.max = high
        return h


def _check_summary(
    spec: SketchSpec,
    scale: int,
    zero: int,
    overflow: int,
    offset: int,
    counts: list[int],
    count: int,
    total: int,
    low: int | None,
    high: int | None,
) -> None:
    """Refuse a min/max/sum the buckets contradict."""
    if low is None or high is None:
        if total != 0:
            raise SketchDecodeError("sum is non-zero in an empty histogram")
        return
    if not low <= high <= VALUE_CEILING:
        raise SketchDecodeError(
            f"min {low} / max {high} are not an ordered pair of values"
        )
    if (zero > 0) != (low < spec.min_value):
        raise SketchDecodeError("min contradicts the zero bucket")
    if (overflow > 0) != (high > spec.max_value):
        raise SketchDecodeError("max contradicts the overflow bucket")
    shift = spec.scale - scale
    if counts:
        if low > spec.max_value or high < spec.min_value:
            raise SketchDecodeError("min / max leave no value inside the buckets")
        if zero == 0 and (_index(low, spec.scale, spec.boundaries) >> shift) != offset:
            raise SketchDecodeError("min is not in the first bucket")
        last = offset + len(counts) - 1
        if (
            overflow == 0
            and (_index(high, spec.scale, spec.boundaries) >> shift) != last
        ):
            raise SketchDecodeError("max is not in the last bucket")
    if total > _SUM_CEILING or not (
        high + low * (count - 1) <= total <= low + high * (count - 1)
    ):
        raise SketchDecodeError("sum is outside what min, max and count allow")


# ── Varints ──────────────────────────────────────────────────────────────────


def _zigzag(v: int) -> int:
    return (v << 1) if v >= 0 else ((-v << 1) - 1)


def _unzigzag(u: int) -> int:
    return (u >> 1) if not u & 1 else -((u + 1) >> 1)


def _put(out: bytearray, v: int) -> None:
    while v >= 0x80:
        out.append((v & 0x7F) | 0x80)
        v >>= 7
    out.append(v)


@dataclass(slots=True)
class _Reader:
    raw: bytes
    pos: int

    def varint(self, label: str, max_bytes: int) -> int:
        raw = self.raw
        pos = self.pos
        end = len(raw)
        value = 0
        shift = 0
        # bounded: max_bytes is one of the two varint byte ceilings above.
        for i in range(max_bytes):
            if pos >= end:
                raise SketchDecodeError(f"truncated: {label} runs past the end")
            byte = raw[pos]
            pos += 1
            value |= (byte & 0x7F) << shift
            shift += 7
            if not byte & 0x80:
                if byte == 0 and i > 0:
                    raise SketchDecodeError(
                        f"non-canonical: overlong varint for {label}"
                    )
                self.pos = pos
                return value
        raise SketchDecodeError(
            f"oversized: {label} varint is longer than {max_bytes} bytes"
        )


# ── The analytics specs (10_performance_analytics_spec §4) ───────────────────

#: Durations in microseconds, 1 µs .. 1 h (255 buckets at scale 3).
LATENCY_US = SketchSpec("latency_us", DEFAULT_SCALE, 1, 3_600_000_000)
#: Output throughput in milli-tokens per second, up to 10**9.
TPS_MILLI = SketchSpec("tps_milli", DEFAULT_SCALE, 1, 1_000_000_000)
#: Token counts (context length, generated tokens), up to 2**31.
TOKENS = SketchSpec("tokens", DEFAULT_SCALE, 1, 2**31)
#: Context utilisation in basis points, up to 20000 (200 %).
UTIL_BPS = SketchSpec("util_bps", DEFAULT_SCALE, 1, 20_000)
#: Per-request cost in 1e-9 currency units, up to 10**15; downscales past a
#: 2**32 spread of costs.
COST_NANO = SketchSpec("cost_nano", DEFAULT_SCALE, 1, 10**15)

# Every add reads the spec's boundary table and fields from every recording
# thread, and every histogram is an instance of a class built per request
# path: pinned (hyperdjango.immortal, rules 1, 5 and 6).
pin_class(SketchSpec)
pin_class(ExpHistogram)
pin_constants(
    globals(),
    (
        "_BOUNDARY_TABLES",
        "LATENCY_US",
        "TPS_MILLI",
        "TOKENS",
        "UTIL_BPS",
        "COST_NANO",
    ),
)
