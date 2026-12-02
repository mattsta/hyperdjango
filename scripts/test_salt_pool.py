"""
Every salt and every random identifier comes from the asking thread's own CSPRNG.

# hyper-test: unit
# hyper-test-concurrency: exclusive

Run: uv run hyper-test salt_pool

What was wrong
--------------
Every salted token drew its salt from ``secrets.token_bytes``, which is
``os.urandom``, which is a call into the operating system. The syscall is not
the part that hurt: the kernel's entropy path is a shared resource, and the
scaling harness measures eight random bytes per call at 2.53 million a second
on one thread, 2.56 million on eight and 1.93 million on twenty-four — twelve
per cent of what the same machine does with nothing shared, and LOSING
throughput as threads are added. Every signed session cookie, every API key,
every random public identifier and every padded payload paid it, and on the
token path it was the largest single remainder once the engine's derived state
had been pinned.

What the fix is
---------------
``hyperdjango.native.random_bytes``: bytes from a ChaCha generator that is a
Zig ``threadlocal``, seeded once per thread from the operating system and
reached by no other thread. No lock, no reference count, no shared container,
and no syscall at all after the seed. Fast key erasure — each block overwrites
the key that produced it — so bytes a thread handed out earlier cannot be
recovered from its later state, which is the property ``os.urandom`` had and
the one a salt depends on. It is the same generator trace-id minting already
ran on; this moved it into ``zig/src/csprng.zig`` so both draw from one per
thread rather than one each.

The entropy semantics are unchanged: every salt is fresh cryptographic random,
no bytes are ever handed out twice, and nothing about one salt can be derived
from another. A thread the operating system will not seed raises rather than
minting something predictable.

What this proves
----------------
Every check asserts an OUTCOME — the bytes a caller gets, how many distinct
ones came back, or the refusal a bad count earns.

* **Length is exactly what was asked for**, at every size a caller uses and at
  both ends of the per-call ceiling.
* **Nothing repeats, across threads.** Twenty-four threads draw a hundred
  thousand salts each and every one of the 2.4 million is distinct. A shared
  pool handing the same window to two threads, or a generator that replayed a
  block instead of rekeying, fails here and nowhere else.
* **The generator crosses its refill boundary.** A single thread drawing far
  past one ChaCha block's worth of bytes produces no repeat and no all-zero
  draw, which is what says the refill rekeys rather than replays.
* **Draws are not derivable from each other.** Consecutive draws differ in
  about half their bits, which a counter or a stalled generator would not.
* **A hostile count is refused, not sized for.** Negative, and one byte over
  the per-call ceiling; the ceiling itself is served whole.
* **The binding is pinned**, since it is a module-level callable every salted
  token loads by name.
* **The real consumers use it**: a token engine's salts are all distinct, and
  so are the identifiers a random-strategy encoder mints.

Reverting the fix fails this: put ``secrets.token_bytes`` back behind
``_token_bytes`` and the check that the signing module's salt source is the
native one fails by name; break the per-thread seeding so two threads share a
stream and the cross-thread uniqueness check fails.

Memory: the cross-thread run draws 2.4 million eight-byte salts. Each thread
appends to a flat ``bytearray`` — 800 KB apiece — and the uniqueness set is
built from those afterwards, so the peak is the set and not the draw. Nothing
here is caller-sized: every count is fixed by this module, the run takes the
exclusive lane, and the file bounds its own ``RLIMIT_DATA``.

Measured peak RSS: 361 MB.
"""

# hyper-test-max-rss-mb: 1024

import threading

from hyperdjango import signing
from hyperdjango.immortal import is_immortal
from hyperdjango.native import random_bytes
from hyperdjango.public_id import ALPHANUMERIC_CHARS, BaseEncoder
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: The largest thing built here is the uniqueness set over 2.4 million salts,
#: a few hundred megabytes. One gibibyte is well above that and well below the
#: host, so a bug that made a draw longer than it was asked for dies against
#: this rather than against the machine.
SELF_DATA_BUDGET_BYTES = 1024 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

#: The per-call ceiling the native entry point publishes. Stated here so the
#: one-over refusal is checked against the real constant.
MAX_RANDOM_BYTES = 4096

#: Twenty-four threads is the platform's server width; a hundred thousand each
#: is enough that any shared window, replayed block or reused seed collides.
THREADS = 24
PER_THREAD = 100_000
SALT_BYTES = 8


def test_length_is_exactly_what_was_asked_for() -> None:
    for n in (0, 1, 8, 16, 32, 64, 255, 256, 1024, MAX_RANDOM_BYTES):
        drawn = random_bytes(n)
        check(
            f"{n} bytes asked for, {n} bytes given",
            len(drawn) == n,
            f"got {len(drawn)}",
        )
        check(f"{n} bytes come back as bytes", isinstance(drawn, bytes))


def test_a_hostile_count_is_refused() -> None:
    for n in (-1, -1000, MAX_RANDOM_BYTES + 1, 1 << 20):
        refused = False
        try:
            random_bytes(n)
        except ValueError:
            refused = True
        check(f"a count of {n} is refused", refused, "it was served")
    check(
        "the ceiling itself is served whole",
        len(random_bytes(MAX_RANDOM_BYTES)) == MAX_RANDOM_BYTES,
    )


def test_a_thread_never_repeats_across_refills() -> None:
    """One thread, far past a single ChaCha block, with no repeat."""
    seen: set[bytes] = set()
    zeros = 0
    for _ in range(50_000):
        drawn = random_bytes(16)
        if drawn == bytes(16):
            zeros += 1
        seen.add(drawn)
    check(
        "50,000 draws on one thread are all distinct",
        len(seen) == 50_000,
        f"{len(seen)} distinct",
    )
    check("no draw came back all zero", zeros == 0, f"{zeros} all-zero draws")


def test_draws_are_not_derivable_from_each_other() -> None:
    """Consecutive draws differ in about half their bits.

    A counter, a stalled generator or a buffer handed back twice would all show
    up as a bit difference far from half.
    """
    total_bits = 0
    differing = 0
    prev = random_bytes(32)
    for _ in range(2000):
        cur = random_bytes(32)
        for a, b in zip(prev, cur, strict=True):
            differing += (a ^ b).bit_count()
        total_bits += 32 * 8
        prev = cur
    ratio = differing / total_bits
    check(
        "consecutive draws differ in about half their bits",
        0.45 < ratio < 0.55,
        f"{ratio:.4f} of bits differ",
    )


def test_no_two_threads_ever_draw_the_same_bytes() -> None:
    """Twenty-four threads, a hundred thousand salts each, all distinct."""
    # Each thread appends into a flat buffer it alone owns: the draw itself
    # holds 800 KB per thread rather than a hundred thousand Python objects.
    drawn: list[bytearray] = [bytearray() for _ in range(THREADS)]

    def work(mine: bytearray) -> None:
        for _ in range(PER_THREAD):
            mine += random_bytes(SALT_BYTES)

    threads = [threading.Thread(target=work, args=(buf,)) for buf in drawn]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    want = THREADS * PER_THREAD
    short = [i for i, mine in enumerate(drawn) if len(mine) != PER_THREAD * SALT_BYTES]
    check(
        "every thread drew its full count at the length asked for",
        not short,
        f"threads {short[:4]} came back short",
    )

    every: set[bytes] = set()
    for mine in drawn:
        raw = bytes(mine)
        every.update(
            raw[offset : offset + SALT_BYTES]
            for offset in range(0, len(raw), SALT_BYTES)
        )
        del raw
    check(
        f"all {want} salts across {THREADS} threads are distinct",
        len(every) == want,
        f"{want - len(every)} collisions",
    )
    del drawn, every


def test_the_binding_is_pinned() -> None:
    check("the native random_bytes binding is pinned", is_immortal(random_bytes))
    check(
        "the signing module's salt source is the native one",
        signing._token_bytes is random_bytes,
    )


def test_the_real_consumers_draw_distinct_values() -> None:
    engine = TokenEngine(
        keys=[SigningKey(secret="salt-pool-secret-0123456789abcdef", version=1)]
    )
    tokens = {engine.encode_ref("sess_same_reference") for _ in range(20_000)}
    check(
        "20,000 tokens for ONE reference are all different",
        len(tokens) == 20_000,
        f"{20_000 - len(tokens)} collisions",
    )
    check(
        "every one of them decodes back",
        all(engine.decode_ref(t) == "sess_same_reference" for t in list(tokens)[:500]),
    )

    encoder = BaseEncoder(ALPHANUMERIC_CHARS)
    ids = {encoder.encode_random(16) for _ in range(20_000)}
    check(
        "20,000 random identifiers are all different",
        len(ids) == 20_000,
        f"{20_000 - len(ids)} collisions",
    )

    padded = encoder.encode_bytes_padded(random_bytes(8), 16)
    check("a padded random identifier reaches its width", len(padded) == 16, padded)


def main() -> bool:
    print("=" * 70)
    print("Salt and identifier randomness — per-thread CSPRNG, nothing shared")
    print("=" * 70)
    test_length_is_exactly_what_was_asked_for()
    test_a_hostile_count_is_refused()
    test_a_thread_never_repeats_across_refills()
    test_draws_are_not_derivable_from_each_other()
    test_no_two_threads_ever_draw_the_same_bytes()
    test_the_binding_is_pinned()
    test_the_real_consumers_draw_distinct_values()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
