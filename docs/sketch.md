# Histogram Sketches -- Mergeable Exponential Histograms

`hyperdjango.sketch` records distributions of non-negative integers --
latencies in microseconds, token counts, milli-tokens per second, costs in
nano-currency units -- into an OpenTelemetry **exponential histogram**. It
answers `count`, `sum`, `min` and `max` exactly and any quantile within a
stated bound, and two histograms of the same spec **merge exactly** by adding
bucket counts. That makes rollups testable to the byte: an hour's histogram
is equal to the merge of its sixty minutes, in any order and any grouping.

```python
from fractions import Fraction

from hyperdjango.sketch import LATENCY_US, ExpHistogram

minute = ExpHistogram(LATENCY_US)
for micros in (820, 910, 1_450, 12_000):
    minute.add(micros)

hour = ExpHistogram(LATENCY_US)
hour.merge(minute)

p95 = hour.quantile(Fraction(95, 100))  # an int, within the bound below
raw = hour.encode()  # compact, versioned, canonical bytes
same = ExpHistogram.decode(LATENCY_US, raw)
assert same == hour
```

## Specs

A `SketchSpec` names the measurement and fixes how finely it is bucketed:

| Field         | Meaning                                                              | Default |
| ------------- | -------------------------------------------------------------------- | ------- |
| `name`        | the measurement, part of the encoding's fingerprint                  | --      |
| `scale`       | finest scale, 0..8; base `2 ** (2 ** -scale)`                         | `3`     |
| `min_value`   | values below it count in the zero bucket                             | `1`     |
| `max_value`   | values above it count in the overflow bucket (at most `2**53`)       | `2**53` |
| `max_buckets` | bucket ceiling (2..256); past it the histogram downscales            | `256`   |

The module ships the analytics specs, pinned for the life of the process:

| Spec         | Unit                      | Range         |
| ------------ | ------------------------- | ------------- |
| `LATENCY_US` | microseconds              | 1 µs .. 1 h   |
| `TPS_MILLI`  | milli-tokens per second   | 1 .. 10**9    |
| `TOKENS`     | tokens                    | 1 .. 2**31    |
| `UTIL_BPS`   | basis points              | 1 .. 20000    |
| `COST_NANO`  | 1e-9 currency units       | 1 .. 10**15   |

`LATENCY_US`, `TPS_MILLI`, `TOKENS` and `UTIL_BPS` fit their whole range in 256
buckets at scale 3, so they never downscale; `COST_NANO` downscales when one
histogram's costs spread across more than about nine decimal orders.

## Buckets, zero and overflow

At scale `s` bucket `i` holds the values `v` with `b**i < v <= b**(i+1)`,
`b = 2 ** (2 ** -s)` -- the OTel convention, the same one Prometheus native
histograms use as schema `s`, so an export needs no conversion. The index
`ceil(log2(v) * 2**s) - 1` is computed exactly: `math.frexp` splits the value
into a 53-bit integer mantissa and an exponent, and the sub-bucket is found in
a precomputed table of exact integer boundaries. No floating `log` is taken, so
no value near a boundary lands in the wrong bucket (`exp_index` is the function,
and the test suite checks it on both sides of every boundary at every scale).

Values below `min_value` count in the **zero bucket**; values above `max_value`
count in the **overflow bucket**. Both are included in `count`, `sum`, `min`
and `max` exactly. `add` takes ints from 0 to `2**63 - 1`; a negative, a bool, a
float or anything past that ceiling is refused with `SketchValueError` and the
histogram is left unchanged.

## Downscaling

A histogram never holds more than `spec.max_buckets` buckets. When a value
would widen its range past that, it downscales as OTel specifies: the scale
drops by one and bucket `i` becomes `i >> 1` (two buckets nest exactly into
one), until the range fits. A merge works at the smaller of the two scales and
downscales the same way. The scale a histogram ends at is the largest one, not
above the spec's, at which all of its values fit -- a function of the values
alone -- which is why merging is associative and commutative and why adding a
value before or after a merge gives the same histogram.

## Error bound

A quantile is the nearest-rank quantile (the `ceil(q * count)`-th smallest
value). When its rank lands in a bucket, the answer is the bucket's
log-midpoint `b ** (i + 1/2)`, rounded to the nearest integer the bucket can
hold and clamped to the exact `[min, max]`. With
`alpha(s) = 2 ** (2 ** -(s + 1)) - 1` -- **4.43 % at scale 3** --

```text
|quantile(q) - exact(q)| <= alpha(scale) * exact(q) + 1/2
```

The `+ 1/2` is the price of an integer answer -- at most `1 / (2 * exact)`
relatively -- and matters only for small values: every value up to 11 has a
scale-3 bucket to itself and is answered exactly, and a bucket holding two
consecutive integers `a, a + 1` cannot be answered closer than `1 / (a + 1)` by
any integer. `q = 0` and
`q = 1` answer the exact `min` and `max`; a rank in the zero bucket answers
`min` (exact when `min_value` is 1, where that bucket holds only zeros), and a
rank in the overflow bucket answers `max`. A downscaled histogram's bound is
`alpha` at its own scale: `spec.relative_error(h.scale)`.

## Encoding

`encode()` writes version byte, a 4-byte fingerprint of the spec, then LEB128
varints: scale, zero count, overflow count, the number of buckets, the first
bucket's index and every count between the first and last non-empty bucket,
`min`, `max` and `sum`. It is canonical -- equal histograms encode to equal
bytes -- and at most `MAX_ENCODED_BYTES` long (≈ 2.6 KiB).

`decode(spec, raw)` gives back an equal histogram or raises
`SketchDecodeError` naming what is wrong: input past `MAX_ENCODED_BYTES`
(refused before parsing), an unknown version, another spec's fingerprint,
truncated, overlong or oversized varints, trailing bytes, more buckets than the
spec allows, an untrimmed empty edge bucket, a bucket outside the spec's range,
or a `min`/`max`/`sum` the buckets contradict. Merging histograms of different
specs raises `SketchSpecMismatch`; every error is a `SketchError`, which is a
`ValueError`.

## Storing histograms

`HistogramField` stores a histogram in a `bytea` column, so rollup tables keep
one per cell and merge them on read:

```python
from hyperdjango.fields import HistogramField, create_field
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.sketch import LATENCY_US, ExpHistogram


class LatencyRollup(TimestampMixin, Model):
    class Meta:
        table = "latency_rollups"

    id: int = Field(primary_key=True, auto=True)
    cell: str = Field(max_length=200)
    h_ttft: ExpHistogram = create_field(HistogramField(spec=LATENCY_US))
```

The column holds the canonical encoding, so a row's bytes are equal exactly
when its histograms are. It answers only `isnull`; a question about counts or
quantiles is answered by decoding. The API form (`to_representation`) is that
encoding in base64 text, and `to_internal_value` refuses anything that is not
base64 of an encoding under the field's spec.

## Performance

`add` is about 0.55 µs and `merge` of a 1000-value minute into an hour about
5 µs on the development host, and both scale across threads (the
`sketch_add` and `sketch_merge` rows in `benchmarks/scaling`, 113 % and 147 %
of the machine's control at 8 threads): each thread owns its histograms, and
the spec and its boundary table are pinned.
