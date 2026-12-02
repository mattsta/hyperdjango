"""
Benchmark HMAC-SHA256 paths to confirm:
1. OpenSSL backend uses hardware SHA-NI / NEON (should be ~1GB/s on modern CPUs)
2. hmac.digest() one-shot path vs hmac.new().hexdigest() overhead
3. Whether our public_id._compute_hmac can use the fast path
4. Where the two HMAC backends CPython ships cross over by message size.

The fourth section is what sets ``_BUILTIN_MAX_BYTES`` in
``hyperdjango/native/_crypto.py``. CPython has two HMAC implementations:
``_hashlib.hmac_digest`` (OpenSSL, hardware SHA, a provider fetch per call)
and ``_hmac.compute_digest`` (the bundled HACL* code, no global state at all).
OpenSSL hashes several times faster per byte; its per-call setup is both larger
and — measured by ``benchmarks.scaling`` — serialized process-wide, so at width
the short-message call sits on a fixed ceiling no matter how many threads ask
for it. The crossover below is the message size at which OpenSSL's faster
hashing has repaid its fixed cost on ONE thread; below it the built-in is the
right backend on both axes, above it OpenSSL is.

Run: uv run python scripts/bench_hmac_paths.py
"""

import _hashlib
import _hmac
import hashlib
import hmac
import time

KEY = b"hypernews-dev-hmac-key-2026-abc123xyz456"
MESSAGE = b"hn_posts:abc123def456"  # typical short input from public_id
ITERATIONS = 1_000_000  # 1M ops at ~1μs = ~1 second per run
RUNS = 5  # median across 5 runs


def time_fn(name: str, fn: object) -> tuple[float, list[float]]:
    """Run `fn` ITERATIONS × RUNS times, report (median_ns, per_run_ns).

    Warmup before each measurement; median across multiple runs filters
    CPU jitter. Single-run micro-benchmarks at 200K iters have been
    observed to vary ±30% between invocations due to CPU frequency
    scaling, GC, and scheduler noise.
    """
    # Warmup
    for _ in range(10_000):
        fn()
    run_ns: list[float] = []
    for _ in range(RUNS):
        start = time.perf_counter_ns()
        for _ in range(ITERATIONS):
            fn()
        elapsed = time.perf_counter_ns() - start
        run_ns.append(elapsed / ITERATIONS)
    median = sorted(run_ns)[len(run_ns) // 2]
    return median, run_ns


def _old_hmac_hexdigest():
    """Current pattern before unification — hmac.new() + hexdigest()[:16]."""
    mac = hmac.new(KEY, MESSAGE, hashlib.sha256)
    return mac.hexdigest()[:16]


def _digest_hex_slice():
    """hmac.digest() + .hex()[:16] — one-shot via _hashlib."""
    return hmac.digest(KEY, MESSAGE, "sha256").hex()[:16]


def _digest_slice_then_hex():
    """hmac.digest()[:8].hex() — slice bytes first, then hex-encode."""
    return hmac.digest(KEY, MESSAGE, "sha256")[:8].hex()


def _raw_sha256():
    """Raw hashlib.sha256 — no HMAC, just hashing."""
    return hashlib.sha256(MESSAGE).hexdigest()


def main() -> None:
    print("=" * 70)
    print("  HMAC-SHA256 path benchmark")
    print(f"  Iterations: {ITERATIONS:,} × {RUNS} runs (median reported)")
    print(f"  Key: {len(KEY)} bytes")
    print(f"  Message: {len(MESSAGE)} bytes")
    print("=" * 70)

    import ssl

    print(f"\n  OpenSSL: {ssl.OPENSSL_VERSION}")
    print(
        f"  Hardware SHA (SHA-NI/NEON) via OpenSSL: "
        f"{'likely ENABLED (OpenSSL 3.x on modern CPU)' if ssl.OPENSSL_VERSION.startswith('OpenSSL 3') else 'unknown'}"
    )

    paths = [
        ("hmac.new(...).hexdigest()[:16] (old)", _old_hmac_hexdigest),
        ("hmac.digest(...).hex()[:16] (one-shot)", _digest_hex_slice),
        ("hmac.digest(...)[:8].hex() (slice first)", _digest_slice_then_hex),
        ("hashlib.sha256(...).hexdigest() (no hmac)", _raw_sha256),
    ]

    print(f"\n  {'Path':<45} {'ns/op':>10} {'jitter':>10}  per-run(ns)")
    print("  " + "-" * 82)

    results: dict[str, float] = {}
    for label, fn in paths:
        median, per_run = time_fn(label, fn)
        results[label] = median
        lo, hi = min(per_run), max(per_run)
        jitter_pct = ((hi - lo) / median * 100 / 2) if median else 0
        per_run_str = " ".join(f"{r:.0f}" for r in per_run)
        print(f"  {label:<45} {median:>10.0f} ±{jitter_pct:>8.1f}%  [{per_run_str}]")

    print("\n  Throughput test (1 MB blocks, 1,000 iters):")
    # Longer throughput test for stable GB/s number
    data = b"A" * (1024 * 1024)
    iters = 1000
    start = time.perf_counter_ns()
    for _ in range(iters):
        hashlib.sha256(data).digest()
    elapsed_s = (time.perf_counter_ns() - start) / 1e9
    gbs = iters / (elapsed_s * 1024)
    print(f"    hashlib.sha256: {gbs:.2f} GB/s over {elapsed_s:.3f}s ({iters} iters)")
    print(
        f"    {'(>=1 GB/s = hardware SHA-NI active)' if gbs >= 1.0 else '(software fallback)'}"
    )

    print("\n" + "=" * 70)
    old_ns = results["hmac.new(...).hexdigest()[:16] (old)"]
    fast_ns = results["hmac.digest(...).hex()[:16] (one-shot)"]
    speedup = old_ns / fast_ns if fast_ns else 0
    saved_per_call = old_ns - fast_ns
    print(
        f"  hmac.digest() fast path is {speedup:.2f}x faster "
        f"({saved_per_call:.0f}ns saved per call)"
    )

    crossover()


#: Message sizes the crossover sweep measures, in bytes. The platform's own
#: HMAC inputs — a public id, a token prefix, a cursor, a session reference —
#: all live in the first two or three rows; the large ones are there to show
#: the per-byte slope each backend runs at.
CROSSOVER_SIZES: tuple[int, ...] = (16, 32, 64, 96, 128, 192, 256, 512, 4096, 65536)

#: Iterations per size. Enough that the loop runs for milliseconds even at the
#: largest size, few enough that the whole sweep stays under a minute.
CROSSOVER_ITERATIONS: tuple[int, ...] = (
    200_000,
    200_000,
    200_000,
    200_000,
    200_000,
    200_000,
    200_000,
    100_000,
    20_000,
    2_000,
)


def _time_backend(fn: object, key: bytes, message: bytes, iterations: int) -> float:
    """Median ns/op over three runs of ``iterations`` calls."""
    for _ in range(1000):
        fn(key, message, "sha256")
    samples: list[float] = []
    for _ in range(3):
        start = time.perf_counter_ns()
        for _ in range(iterations):
            fn(key, message, "sha256")
        samples.append((time.perf_counter_ns() - start) / iterations)
    return sorted(samples)[1]


def crossover() -> None:
    """Print ns/op for both backends at each size, and where they cross."""
    print("\n" + "=" * 70)
    print("  Backend crossover — _hmac.compute_digest vs _hashlib.hmac_digest")
    print("=" * 70)
    print(f"\n  {'bytes':>7} {'builtin ns':>12} {'openssl ns':>12} {'winner':>10}")
    print("  " + "-" * 45)
    crossing: int | None = None
    for size, iterations in zip(CROSSOVER_SIZES, CROSSOVER_ITERATIONS, strict=True):
        message = bytes(size)
        builtin_ns = _time_backend(_hmac.compute_digest, KEY, message, iterations)
        openssl_ns = _time_backend(_hashlib.hmac_digest, KEY, message, iterations)
        winner = "builtin" if builtin_ns < openssl_ns else "openssl"
        if crossing is None and winner == "openssl":
            crossing = size
        print(f"  {size:>7} {builtin_ns:>12.0f} {openssl_ns:>12.0f} {winner:>10}")
    if crossing is None:
        print("\n  The built-in wins at every size measured.")
    else:
        print(
            f"\n  OpenSSL first wins at {crossing} bytes: set _BUILTIN_MAX_BYTES "
            f"to the size below it."
        )


if __name__ == "__main__":
    main()
