"""Trace ids are minted per thread, in the native extension, from real entropy.

A root span's id is 128 bits that must be unguessable and must never repeat.
Python produced them from a per-thread byte buffer refilled by ``os.urandom``,
found through a module-level dict keyed by ``get_ident()``. The syscall was
amortised, but the dict was not free: on the free-threaded build every read of
a shared container touches its reference count, so the minting path serialised
on the one line every traced request runs. Measured at 1.2x across twenty-four
threads where a control scales past five.

Minting moved into the native extension, to a ``threadlocal`` ChaCha8 generator
seeded once per thread from the operating system. Nothing on the path is shared
with another thread, and there is no syscall after the seed.

What this proves:

  * an id is 128 bits, both halves are used, and the high bits are not always
    zero — a truncated or half-filled id would still look like an id;
  * twenty-four threads minting ten thousand each produce no duplicate, within
    a thread or between two;
  * no two threads produce the same id, which is the property the shared byte
    pool existed to guarantee and a per-thread generator has to keep;
  * the Python side does not call ``os.urandom`` on the path any more, so the
    cost that was removed is really gone rather than moved;
  * ids from one thread do not repeat across the generator's refill boundary,
    which is what a replayed keystream block would look like.

Reverting to the Python byte pool fails the ``os.urandom`` check.

Measured peak RSS: 116 MB (from the run JSON ``peak_rss_mb``).

# hyper-test: unit
"""

import os
import sys
import threading
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.telemetry.tracing import _new_trace_id  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

THREADS = 24
IDS_PER_THREAD = 10000

U64_MAX = (1 << 64) - 1


def check_one_id_is_128_bits() -> None:
    high, low = _new_trace_id()
    check(
        "an id is two u64 halves",
        isinstance(high, int) and isinstance(low, int),
        f"got {type(high).__name__}, {type(low).__name__}",
    )
    check(
        "both halves are in range and non-negative",
        0 <= high <= U64_MAX and 0 <= low <= U64_MAX,
        f"high={high} low={low}",
    )
    sample = [_new_trace_id() for _ in range(1000)]
    check(
        "the high half carries entropy, not zeros",
        sum(1 for h, _ in sample if h != 0) == len(sample)
        and len({h >> 32 for h, _ in sample}) > 900,
        "the top 32 bits of the id repeat — the id is not 128 bits of random",
    )
    check(
        "the low half carries entropy too",
        len({low for _, low in sample}) == len(sample),
        "two of a thousand ids shared a low half",
    )


def check_no_two_threads_mint_the_same_id() -> None:
    per_thread: list[set[int]] = []
    lock = threading.Lock()

    def run() -> None:
        # One int per id rather than a tuple: the same 128 bits, a third of the
        # memory, and this file mints a quarter of a million of them.
        mine = {
            (high << 64) | low
            for high, low in (_new_trace_id() for _ in range(IDS_PER_THREAD))
        }
        with lock:
            per_thread.append(mine)

    threads = [threading.Thread(target=run) for _ in range(THREADS)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    minted = THREADS * IDS_PER_THREAD
    check(
        f"{THREADS} threads each minted {IDS_PER_THREAD} distinct ids",
        all(len(s) == IDS_PER_THREAD for s in per_thread),
        f"sizes {sorted({len(s) for s in per_thread})}",
    )
    union: set[int] = set()
    union.update(*per_thread)
    check(
        f"and all {minted} are distinct across threads",
        len(union) == minted,
        f"{len(union)} distinct of {minted} — two threads shared a generator",
    )


def check_python_no_longer_reaches_for_urandom() -> None:
    with mock.patch.object(os, "urandom", wraps=os.urandom) as spy:
        for _ in range(2000):
            _new_trace_id()
        calls = spy.call_count
    check(
        "2000 ids cost the Python side no os.urandom call",
        calls == 0,
        f"{calls} calls — the byte pool is still on the path",
    )


def check_ids_do_not_repeat_across_a_refill() -> None:
    # The native generator rekeys as it refills; a replayed block would show up
    # as the same id coming back a fixed distance later.
    seen: set[int] = set()
    for _ in range(5000):
        high, low = _new_trace_id()
        seen.add((high << 64) | low)
    check(
        "5000 consecutive ids on one thread are distinct",
        len(seen) == 5000,
        f"{len(seen)} distinct — the keystream repeated",
    )


def main() -> bool:
    print("=" * 70)
    print("Trace ids: native, per-thread, and never repeated")
    print("=" * 70)
    check_one_id_is_128_bits()
    check_ids_do_not_repeat_across_a_refill()
    check_python_no_longer_reaches_for_urandom()
    check_no_two_threads_mint_the_same_id()
    return finish()


if __name__ == "__main__":
    run_main(main)
