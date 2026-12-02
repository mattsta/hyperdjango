"""Exponential-bucket histograms (hyperdjango.sketch): exact indices, exact merges, bounded quantiles.

# hyper-test: unit

Run: uv run hyper-test test_sketch

What this holds
---------------
* **The index is exact at every boundary.** Each boundary-table entry is the
  exact ceiling it claims (checked by integer powers), and ``exp_index`` agrees
  with the integer definition ``ceil(log2(v**k)) - 1 = (v**k - 1).bit_length()
  - 1`` on the integers either side of every bucket boundary up to 2**53, at
  every scale 0..8.
* **A histogram is a function of the multiset of values.** Built by ``add`` in
  any order, by ``merge`` in any grouping, it equals a histogram computed from
  scratch (the largest scale at which the range fits, counts per bucket) —
  which is merge associativity, commutativity, and add-then-merge ==
  merge-then-add, all at once, byte for byte through ``encode``.
* **Quantiles are within the stated bound** of the exact nearest-rank quantile
  of the same values — ``|est - exact| <= alpha * exact + 1/2`` checked in
  exact integer arithmetic, ``alpha`` at the histogram's current scale — and
  monotone in ``q``.
* **Encode/decode is the identity, and decode refuses hostile bytes by name.**
  Every truncation, a byte past ``MAX_ENCODED_BYTES``, one bucket past the
  spec's ceiling, overlong and oversized varints, trailing bytes, another
  spec's bytes, untrimmed buckets, and summaries that contradict the buckets.
  Any bytes decode accepts re-encode to themselves (the encoding is
  canonical), so arbitrary and mutated inputs are fuzzed against that.

Bounded: no input is larger than MAX_ENCODED_BYTES + 1 (≈ 2.6 KiB); a
Hypothesis case holds at most 400 values. Peak RSS: ~95 MB.
"""

import random
from collections.abc import Callable
from fractions import Fraction
from math import ceil

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango.fields import HistogramField, apply_from_db, apply_to_db
from hyperdjango.sketch import (
    COST_NANO,
    LATENCY_US,
    MAX_BUCKETS,
    MAX_ENCODED_BYTES,
    MAX_SCALE,
    MAX_SPEC_VALUE,
    TOKENS,
    VALUE_CEILING,
    ExpHistogram,
    SketchDecodeError,
    SketchError,
    SketchSpec,
    SketchSpecMismatch,
    SketchValueError,
    exp_index,
)
from hyperdjango.testkit import check, finish, run_main

#: Downscales often: 16 buckets over the whole 1..2**53 range.
NARROW = SketchSpec("narrow", 3, 1, MAX_SPEC_VALUE, 16)
#: A zero threshold above 1 and an overflow bucket.
WINDOWED = SketchSpec("windowed", 3, 10, 1_000_000, 64)
SPECS: tuple[SketchSpec, ...] = (LATENCY_US, NARROW, WINDOWED, COST_NANO)

_EXAMPLES = 200
_SETTINGS = settings(
    max_examples=_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.data_too_large],
)


# ── references, in exact integer arithmetic ─────────────────────────────────


def ref_index(v: int, scale: int) -> int:
    """``ceil(log2(v) * 2**scale) - 1`` for an int ``v >= 1``, exactly."""
    return (v ** (1 << scale) - 1).bit_length() - 1


def ref_histogram(
    spec: SketchSpec, values: list[int]
) -> tuple[int, int, list[int], int, int]:
    """(scale, offset, counts, zero, overflow) a multiset must produce."""
    zero = sum(1 for v in values if v < spec.min_value)
    overflow = sum(1 for v in values if v > spec.max_value)
    idx = [
        ref_index(v, spec.scale)
        for v in values
        if spec.min_value <= v <= spec.max_value
    ]
    if not idx:
        return spec.scale, 0, [], zero, overflow
    lo, hi = min(idx), max(idx)
    d = 0
    while (hi >> d) - (lo >> d) + 1 > spec.max_buckets:
        d += 1
    counts = [0] * ((hi >> d) - (lo >> d) + 1)
    for i in idx:
        counts[(i >> d) - (lo >> d)] += 1
    return spec.scale - d, lo >> d, counts, zero, overflow


def within_bound(est: int, exact: int, scale: int) -> bool:
    """``|est - exact| <= alpha(scale) * exact + 1/2``, alpha = 2**(2**-(s+1)) - 1.

    Equivalently ``exact / r - 1/2 <= est <= exact * r + 1/2`` with
    ``r = 2 ** (2 ** -(scale + 1))``, raised to integer powers.
    """
    if scale >= 0:
        k = 1 << (scale + 1)
        upper = (2 * est - 1) <= 0 or (2 * est - 1) ** k <= 2 * (2 * exact) ** k
        lower = 2 * (2 * est + 1) ** k >= (2 * exact) ** k
        return upper and lower
    e = 1 << (-scale - 1)
    return (2 * est - 1) <= 2 * exact * (1 << e) and (2 * est + 1) * (
        1 << e
    ) >= 2 * exact


def nearest_rank(values: list[int], q: Fraction) -> int:
    ordered = sorted(values)
    return ordered[max(1, ceil(q * len(ordered))) - 1]


def built(spec: SketchSpec, values: list[int]) -> ExpHistogram:
    h = ExpHistogram(spec)
    for v in values:
        h.add(v)
    return h


def _refuses(label: str, exc: type[BaseException], call: Callable[[], object]) -> None:
    try:
        got = call()
    except exc as e:
        check(f"{label} — refused ({type(e).__name__}: {str(e)[:70]})", True)
        return
    check(label, False, f"accepted and gave {got!r}"[:200])


def _prop(label: str, fn: Callable[[], None]) -> None:
    try:
        fn()
    except AssertionError as exc:
        check(label, False, str(exc)[:400])
        return
    check(label, True)


# ── the index ────────────────────────────────────────────────────────────────


def test_boundary_tables_are_exact() -> None:
    bad: list[str] = []
    for s in range(MAX_SCALE + 1):
        k = 1 << s
        table = ExpHistogram(SketchSpec("t", s)).spec.boundaries
        if len(table) != k - 1:
            bad.append(f"scale {s}: {len(table)} rows")
        for j, c in enumerate(table, start=1):
            target = 1 << (52 * k + j)
            if not ((c - 1) ** k < target <= c**k):
                bad.append(f"scale {s} j {j}")
    check(
        "every boundary-table entry is the exact ceiling it claims (scales 0..8)",
        not bad,
        ", ".join(bad[:5]),
    )


def test_index_at_every_boundary() -> None:
    bad: list[str] = []
    tested = 0
    for s in range(MAX_SCALE + 1):
        k = 1 << s
        candidates: set[int] = {1, 2, 3, MAX_SPEC_VALUE, MAX_SPEC_VALUE - 1}
        for i in range(0, 53 * k + 1):
            # floor(2 ** (i / k)): the last integer at or below boundary i.
            f = int(2.0 ** (i / k))
            while f**k > 1 << i:
                f -= 1
            while (f + 1) ** k <= 1 << i:
                f += 1
            for v in (f - 1, f, f + 1, f + 2):
                if 1 <= v <= MAX_SPEC_VALUE:
                    candidates.add(v)
        for v in candidates:
            tested += 1
            if exp_index(v, s) != ref_index(v, s):
                bad.append(f"scale {s} v {v}: {exp_index(v, s)} != {ref_index(v, s)}")
    check(
        f"exp_index equals the integer definition either side of every boundary ({tested} points, scales 0..8)",
        not bad,
        "; ".join(bad[:5]),
    )
    powers = all(exp_index(1 << e, 3) == (e << 3) - 1 for e in range(54))
    check(
        "a power of two is the upper edge of its bucket: index(2**e) == 8e - 1", powers
    )
    _refuses("exp_index refuses 0", SketchValueError, lambda: exp_index(0, 3))
    _refuses(
        "exp_index refuses 2**53 + 1",
        SketchValueError,
        lambda: exp_index(MAX_SPEC_VALUE + 1, 3),
    )
    _refuses("exp_index refuses scale 9", SketchValueError, lambda: exp_index(5, 9))
    _refuses("exp_index refuses a bool", SketchValueError, lambda: exp_index(True, 3))


# ── the spec ─────────────────────────────────────────────────────────────────


def test_spec_bounds() -> None:
    _refuses("a spec refuses scale 9", SketchError, lambda: SketchSpec("x", 9))
    _refuses(
        "a spec refuses 257 buckets",
        SketchError,
        lambda: SketchSpec("x", 3, 1, 10, MAX_BUCKETS + 1),
    )
    _refuses(
        "a spec refuses max_value 2**53 + 1",
        SketchError,
        lambda: SketchSpec("x", 3, 1, MAX_SPEC_VALUE + 1),
    )
    _refuses("a spec refuses min_value 0", SketchError, lambda: SketchSpec("x", 3, 0))
    _refuses(
        "a spec refuses max below min", SketchError, lambda: SketchSpec("x", 3, 10, 9)
    )
    _refuses("a spec refuses an empty name", SketchError, lambda: SketchSpec("", 3))
    check(
        "alpha at scale 3 is 2**(1/16) - 1 ≈ 4.43 %",
        abs(LATENCY_US.relative_error() - 0.044273782427413) < 1e-12,
        repr(LATENCY_US.relative_error()),
    )
    width = LATENCY_US.hi_index - LATENCY_US.lo_index + 1
    check(
        "LATENCY_US covers 1 µs .. 1 h in ≤ 256 buckets, so it never downscales",
        width <= MAX_BUCKETS,
        str(width),
    )
    check(
        "TOKENS covers 1 .. 2**31 in ≤ 256 buckets",
        TOKENS.hi_index - TOKENS.lo_index + 1 <= MAX_BUCKETS,
    )


# ── add ──────────────────────────────────────────────────────────────────────


def test_add_refusals_leave_the_histogram_unchanged() -> None:
    h = built(LATENCY_US, [5, 50, 500])
    before = h.encode()
    for label, value, n in (
        ("a negative value", -1, 1),
        ("a bool", True, 1),
        ("a float", 5.0, 1),
        ("a value past 2**63 - 1", VALUE_CEILING + 1, 1),
        ("n = 0", 5, 0),
        ("a negative n", 5, -3),
        ("a bool n", 5, True),
    ):
        _refuses(
            f"add refuses {label}", SketchValueError, lambda v=value, c=n: h.add(v, c)
        )
    big = ExpHistogram(LATENCY_US)
    big.add(7, VALUE_CEILING)
    _refuses("add refuses a count past 2**63 - 1", SketchValueError, lambda: big.add(7))
    check("a refused add leaves the histogram as it was", h.encode() == before)


def test_zero_and_overflow() -> None:
    h = built(WINDOWED, [0, 3, 9, 10, 1_000_000, 1_000_001, VALUE_CEILING])
    check("values below min_value count in the zero bucket", h.zero == 3, str(h.zero))
    check(
        "values above max_value count in the overflow bucket",
        h.overflow == 2,
        str(h.overflow),
    )
    check("in-range values are in buckets", sum(h.counts) == 2, repr(h.counts))
    check(
        "count, sum, min and max are exact over every value",
        (h.count, h.sum, h.min, h.max)
        == (
            7,
            0 + 3 + 9 + 10 + 1_000_000 + 1_000_001 + VALUE_CEILING,
            0,
            VALUE_CEILING,
        ),
    )
    check("q = 0 answers the exact min", h.quantile(Fraction(0)) == 0)
    check("q = 1 answers the exact max", h.quantile(Fraction(1)) == VALUE_CEILING)
    check("a rank in the zero bucket answers min", h.quantile(Fraction(2, 7)) == 0)
    check(
        "a rank in the overflow bucket answers max",
        h.quantile(Fraction(6, 7)) == VALUE_CEILING,
    )
    zeros = built(LATENCY_US, [0, 0, 0, 7])
    check(
        "with min_value 1 the zero bucket is exactly 0",
        zeros.quantile(Fraction(1, 2)) == 0,
    )
    check(
        "an empty histogram has no quantile",
        ExpHistogram(LATENCY_US).quantile(Fraction(1, 2)) is None,
    )
    _refuses(
        "quantile refuses q > 1", SketchValueError, lambda: h.quantile(Fraction(3, 2))
    )
    _refuses("quantile refuses a float q", SketchValueError, lambda: h.quantile(0.5))


def test_downscale() -> None:
    h = built(LATENCY_US, [1])
    h.add(3_600_000_000)
    check(
        "LATENCY_US holds 1 µs and 1 h at scale 3",
        h.scale == 3 and len(h.counts) <= 256,
        f"{h.scale} {len(h.counts)}",
    )
    c = built(COST_NANO, [1, 10**15])
    ref = ref_histogram(COST_NANO, [1, 10**15])
    check(
        "COST_NANO downscales to the largest scale where 1 .. 10**15 fits in 256 buckets",
        (c.scale, c.offset, c.counts) == ref[:3] and len(c.counts) <= 256,
        f"{c.scale} vs {ref[0]}",
    )
    n = built(NARROW, [1, MAX_SPEC_VALUE])
    check(
        "a 16-bucket spec reaches a negative scale over 1 .. 2**53",
        n.scale < 0 and len(n.counts) <= 16,
        f"{n.scale}",
    )
    check("downscaling keeps count exact", n.count == 2 and sum(n.counts) == 2)


# ── properties ───────────────────────────────────────────────────────────────

_values = st.one_of(
    st.integers(0, 40),
    st.integers(0, 10**4),
    st.integers(0, 10**9),
    st.integers(0, MAX_SPEC_VALUE),
    st.integers(0, VALUE_CEILING),
)
_lists = st.lists(_values, max_size=400)
_specs = st.sampled_from(SPECS)


def _as_ref(h: ExpHistogram) -> tuple[int, int, list[int], int, int]:
    return h.scale, h.offset, h.counts, h.zero, h.overflow


@_SETTINGS
@given(spec=_specs, values=_lists, seed=st.integers(0, 2**32))
def prop_multiset_function(spec: SketchSpec, values: list[int], seed: int) -> None:
    h = built(spec, values)
    assert _as_ref(h) == ref_histogram(spec, values), (
        _as_ref(h),
        ref_histogram(spec, values),
    )
    shuffled = list(values)
    random.Random(seed).shuffle(shuffled)
    assert built(spec, shuffled).encode() == h.encode()
    assert h.count == len(values) and h.sum == sum(values)
    assert h.min == (min(values) if values else None)
    assert h.max == (max(values) if values else None)


@_SETTINGS
@given(spec=_specs, a=_lists, b=_lists, c=_lists)
def prop_merge_associative_commutative(
    spec: SketchSpec, a: list[int], b: list[int], c: list[int]
) -> None:
    ha, hb, hc = built(spec, a), built(spec, b), built(spec, c)
    left = ha.copy()
    left.merge(hb)
    left.merge(hc)  # (a + b) + c
    bc = hb.copy()
    bc.merge(hc)
    right = ha.copy()
    right.merge(bc)  # a + (b + c)
    swapped = hc.copy()
    swapped.merge(ha)
    swapped.merge(hb)  # (c + a) + b
    whole = built(spec, a + b + c)
    assert left == right == swapped == whole
    assert left.encode() == right.encode() == swapped.encode() == whole.encode()
    ab = ha.copy()
    ab.merge(hb)
    ba = hb.copy()
    ba.merge(ha)
    assert ab.encode() == ba.encode()


@_SETTINGS
@given(spec=_specs, a=_lists, b=_lists, v=_values)
def prop_add_then_merge(spec: SketchSpec, a: list[int], b: list[int], v: int) -> None:
    first = built(spec, a)
    first.add(v)
    first.merge(built(spec, b))
    second = built(spec, a)
    second.merge(built(spec, b))
    second.add(v)
    assert first == second, (first, second)


@_SETTINGS
@given(spec=_specs, values=_lists)
def prop_self_merge_doubles(spec: SketchSpec, values: list[int]) -> None:
    h = built(spec, values)
    h.merge(h)
    assert h == built(spec, values + values)


@_SETTINGS
@given(spec=_specs, values=_lists)
def prop_encode_decode_identity(spec: SketchSpec, values: list[int]) -> None:
    h = built(spec, values)
    raw = h.encode()
    assert len(raw) <= MAX_ENCODED_BYTES
    back = ExpHistogram.decode(spec, raw)
    assert back == h and back.encode() == raw


_in_range = st.one_of(
    st.integers(1, 40), st.integers(1, 10**6), st.integers(1, 3_600_000_000)
)


@_SETTINGS
@given(
    spec=st.sampled_from((LATENCY_US, NARROW)),
    values=st.lists(_in_range, min_size=1, max_size=400),
    qs=st.lists(
        st.fractions(min_value=0, max_value=1, max_denominator=1000),
        min_size=1,
        max_size=8,
    ),
)
def prop_quantile_error_bound(
    spec: SketchSpec, values: list[int], qs: list[Fraction]
) -> None:
    h = built(spec, values)
    answers: list[tuple[Fraction, int]] = []
    for q in sorted(qs):
        est = h.quantile(q)
        exact = nearest_rank(values, q)
        assert est is not None
        assert within_bound(est, exact, h.scale), (q, est, exact, h.scale)
        answers.append((q, est))
    ests = [e for _, e in answers]
    assert ests == sorted(ests), f"not monotone in q: {answers}"


def test_quantile_small_integers_are_exact() -> None:
    values = list(range(1, 12)) * 3
    h = built(LATENCY_US, values)
    exact = all(
        h.quantile(Fraction(r, len(values)))
        == nearest_rank(values, Fraction(r, len(values)))
        for r in range(1, len(values) + 1)
    )
    check(
        "every value up to 11 has a bucket to itself at scale 3, so its quantile is exact",
        exact,
    )
    # The bound checker bites: 4 % off passes at scale 3, 5 % and 10 % do not,
    # and the same 10 % passes at scale 0 (alpha 41 %).
    check(
        "the exact bound check accepts 104 for 100 and refuses 105 / 110 / 95 at scale 3",
        within_bound(104, 100, 3)
        and within_bound(96, 100, 3)
        and not within_bound(105, 100, 3)
        and not within_bound(110, 100, 3)
        and not within_bound(95, 100, 3)
        and within_bound(110, 100, 0),
    )
    # Every quantile of a wide spread is within alpha alone once values pass
    # the integer-granularity zone (1 / (a + 1) <= alpha for a >= 22).
    spread = [v * v for v in range(5, 4000)]
    wide = built(LATENCY_US, spread)
    alpha = LATENCY_US.relative_error()
    worst = 0.0
    for r in range(1, 101):
        q = Fraction(r, 100)
        est = wide.quantile(q)
        want = nearest_rank(spread, q)
        assert est is not None
        worst = max(worst, abs(est - want) / want)
    check(
        f"the worst relative error over 100 quantiles of 3995 squares is within alpha ({worst:.4f} <= {alpha:.4f})",
        worst <= alpha,
    )


# ── hostile decode ───────────────────────────────────────────────────────────


def _hdr(spec: SketchSpec) -> bytes:
    return bytes([1]) + spec.fingerprint


def test_hostile_decode() -> None:
    h = built(LATENCY_US, [0, 5, 7, 900, 12345, 3_600_000_001])
    raw = h.encode()
    truncations = []
    for cut in range(len(raw)):
        try:
            ExpHistogram.decode(LATENCY_US, raw[:cut])
        except SketchDecodeError:
            continue
        truncations.append(cut)
    check(
        f"every truncation of a valid encoding is refused ({len(raw)} prefixes)",
        not truncations,
        repr(truncations),
    )
    _refuses(
        "a trailing byte is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, raw + b"\x00"),
    )
    _refuses(
        "another spec's bytes are refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(TOKENS, raw),
    )
    _refuses(
        "an unknown version is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, b"\x02" + raw[1:]),
    )
    _refuses(
        "one byte past MAX_ENCODED_BYTES is refused before parsing",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, b"\x01" * (MAX_ENCODED_BYTES + 1)),
    )
    _refuses(
        "a str is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, "abc"),
    )  # type: ignore[arg-type]
    _refuses(
        "a bytearray is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, bytearray(raw)),
    )  # type: ignore[arg-type]
    # scale 3 (zigzag 6), zero 0, overflow 0, then the bucket count.
    one_over = (
        _hdr(NARROW)
        + bytes([6, 0, 0])
        + bytes([NARROW.max_buckets + 1])
        + bytes([0])
        + b"\x01" * 17
    )
    _refuses(
        "one bucket past the spec's ceiling is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(NARROW, one_over),
    )
    over_max = _hdr(LATENCY_US) + bytes([6, 0, 0]) + b"\x81\x02"
    _refuses(
        "257 buckets is refused (one over MAX_BUCKETS)",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, over_max),
    )
    overlong = _hdr(LATENCY_US) + bytes([6, 0x80, 0x00, 0, 0, 0])
    _refuses(
        "an overlong varint is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, overlong),
    )
    eleven = _hdr(LATENCY_US) + bytes([6]) + b"\xff" * 10 + b"\x01" + bytes([0, 0, 0])
    _refuses(
        "an 11-byte u64 varint is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, eleven),
    )
    # one value 5: bucket index of 5 at scale 3 is 18 (zigzag 36).
    idx5 = exp_index(5, 3)
    good = _hdr(LATENCY_US) + bytes([6, 0, 0, 1, 2 * idx5, 1, 5, 5, 5])
    check(
        "a hand-built encoding of one 5 decodes",
        ExpHistogram.decode(LATENCY_US, good) == built(LATENCY_US, [5]),
    )
    untrimmed = _hdr(LATENCY_US) + bytes([6, 0, 0, 2, 2 * idx5, 1, 0, 5, 5, 5])
    _refuses(
        "an untrimmed empty edge bucket is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, untrimmed),
    )
    bad_sum = _hdr(LATENCY_US) + bytes([6, 0, 0, 1, 2 * idx5, 1, 5, 5, 6])
    _refuses(
        "a sum the values cannot make is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, bad_sum),
    )
    bad_min = _hdr(LATENCY_US) + bytes([6, 0, 0, 1, 2 * idx5, 1, 9, 9, 9])
    _refuses(
        "a min outside its bucket is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, bad_min),
    )
    wrong_scale = _hdr(LATENCY_US) + bytes([4, 0, 0, 0, 0])
    _refuses(
        "an empty histogram below the spec's scale is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, wrong_scale),
    )
    finer = _hdr(LATENCY_US) + bytes([8, 0, 0, 0, 0])
    _refuses(
        "a scale finer than the spec's is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, finer),
    )
    far = _hdr(LATENCY_US) + bytes([6, 0, 0, 1]) + b"\xe8\x07" + bytes([1, 5, 5, 5])
    _refuses(
        "a bucket outside the spec's value range is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, far),
    )
    nonzero_sum = _hdr(LATENCY_US) + bytes([6, 0, 0, 0, 3])
    _refuses(
        "a sum in an empty histogram is refused",
        SketchDecodeError,
        lambda: ExpHistogram.decode(LATENCY_US, nonzero_sum),
    )


@_SETTINGS
@given(body=st.binary(max_size=64))
def prop_fuzz_decode_is_canonical_or_refused(body: bytes) -> None:
    for spec in (LATENCY_US, NARROW):
        raw = _hdr(spec) + body
        try:
            h = ExpHistogram.decode(spec, raw)
        except SketchDecodeError:
            continue
        assert h.encode() == raw, (raw, h)


@_SETTINGS
@given(values=_lists, pos=st.integers(0, 10**6), byte=st.integers(0, 255))
def prop_mutated_encoding_is_canonical_or_refused(
    values: list[int], pos: int, byte: int
) -> None:
    raw = bytearray(built(NARROW, values).encode())
    raw[pos % len(raw)] = byte
    try:
        h = ExpHistogram.decode(NARROW, bytes(raw))
    except SketchDecodeError:
        return
    assert h.encode() == bytes(raw)


# ── merge refusals and the field ─────────────────────────────────────────────


def test_merge_refusals() -> None:
    a = built(LATENCY_US, [5])
    _refuses(
        "merge refuses another spec's histogram",
        SketchSpecMismatch,
        lambda: a.merge(built(TOKENS, [5])),
    )
    big = ExpHistogram(LATENCY_US)
    big.add(3, VALUE_CEILING)
    before = a.encode()
    _refuses(
        "merge refuses a count past 2**63 - 1", SketchValueError, lambda: a.merge(big)
    )
    check("a refused merge leaves the histogram as it was", a.encode() == before)
    equal_spec = SketchSpec("latency_us", 3, 1, 3_600_000_000)
    b = built(equal_spec, [7])
    a.merge(b)
    check("an equal spec built separately merges", a.count == 2)


def test_histogram_field() -> None:
    f = HistogramField(spec=LATENCY_US)
    check("HistogramField stores bytea", f.db_type() == "bytea")
    h = built(LATENCY_US, [1, 2, 3, 1000, 0])
    stored = apply_to_db(f, h)
    check("the column holds the canonical encoding", stored == h.encode())
    check("the column reads back equal", apply_from_db(f, stored) == h)
    check(
        "None stores and reads as None",
        apply_to_db(f, None) is None and apply_from_db(f, None) is None,
    )
    served = f.to_representation(h)
    check("the API form reads back equal", f.to_internal_value(served) == h)
    _refuses(
        "the field refuses another spec's histogram",
        ValueError,
        lambda: f.validate(built(TOKENS, [1])),
    )
    _refuses("the field refuses a non-histogram", TypeError, lambda: f.validate(5))
    _refuses(
        "the field refuses non-base64 text",
        SketchDecodeError,
        lambda: f.to_internal_value("not base64!"),
    )
    _refuses(
        "the field refuses oversized text before decoding",
        SketchDecodeError,
        lambda: f.to_internal_value("A" * 10_000),
    )
    _refuses(
        "the field refuses a str from the column",
        TypeError,
        lambda: apply_from_db(f, "abc"),
    )


def main() -> bool:
    test_boundary_tables_are_exact()
    test_index_at_every_boundary()
    test_spec_bounds()
    test_add_refusals_leave_the_histogram_unchanged()
    test_zero_and_overflow()
    test_downscale()
    test_quantile_small_integers_are_exact()
    test_hostile_decode()
    test_merge_refusals()
    test_histogram_field()
    for label, prop in (
        (
            "a histogram is a function of the multiset of values (any add order)",
            prop_multiset_function,
        ),
        (
            "merge is associative and commutative, byte for byte",
            prop_merge_associative_commutative,
        ),
        ("add then merge equals merge then add", prop_add_then_merge),
        ("merging a histogram into itself doubles it", prop_self_merge_doubles),
        (
            "decode(encode(h)) == h, within MAX_ENCODED_BYTES",
            prop_encode_decode_identity,
        ),
        (
            "quantile within alpha*exact + 1/2 of the nearest-rank quantile, monotone in q",
            prop_quantile_error_bound,
        ),
        (
            "arbitrary bytes decode to a canonical histogram or are refused by name",
            prop_fuzz_decode_is_canonical_or_refused,
        ),
        (
            "a mutated encoding decodes canonically or is refused by name",
            prop_mutated_encoding_is_canonical_or_refused,
        ),
    ):
        _prop(f"{label} ({_EXAMPLES} examples)", prop)
    return finish()


if __name__ == "__main__":
    run_main(main)
