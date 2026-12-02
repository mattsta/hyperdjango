"""
The static file cache's per-thread fronts: a process-lifetime
``StaticFilesMiddleware`` answers a thread's repeat hit from that thread's own
record, and the shared byte-budgeted store stays the one authority.

# hyper-test: unit

Run: uv run hyper-test static_cache_fronts

What this proves
----------------
* **A repeat hit is the thread's own.** After a thread's first hit on a file
  its front holds a record for it, and the next hit is answered from that
  record with the same bytes, type and tag the shared store holds.
* **The byte budget stays exact.** A front holds a record only while the
  shared store holds that very entry: an entry the budget evicts, a file
  re-read after a change, ``clear_cache`` and a re-store each drop the key
  from every thread's front -- including fronts of threads that are not the
  one storing -- so no front keeps bytes alive past the store's budget.
* **A changed file is never served stale.** A record read at another
  modification time is dropped and the file is read again.
* **Recently used stays.** Hits a front answers reach the shared store's
  recency once every ``STATIC_FRONT_REFRESH_HITS`` hits, so a file read only
  from fronts is still the most recently used when the budget evicts.
* **Only a process-lifetime middleware keeps fronts.** One that is not pinned
  answers every hit through the shared store, exact LRU by read.

Measured peak RSS: about 75 MB.
"""

import os
import shutil
import tempfile
import threading
from pathlib import Path

from hyperdjango.native import _tls_get
from hyperdjango.request import Request
from hyperdjango.staticfiles import (
    _STATIC_FRONT_SLOT,
    STATIC_FRONT_REFRESH_HITS,
    StaticFilesMiddleware,
)
from hyperdjango.testkit import check, finish, run_main

#: Each file's size: the budgets below are counted in these.
_FILE_BYTES = 100


def _request(name: str) -> Request:
    return Request(
        method="GET",
        path=f"/static/{name}",
        headers={},
        query_string="",
        body=b"",
    )


def _front(mw: StaticFilesMiddleware) -> dict[str, object]:
    """The calling thread's front for ``mw`` (empty when it has none)."""
    fronts = _tls_get(_STATIC_FRONT_SLOT)
    if fronts is None:
        return {}
    front = fronts.get(id(mw))
    return {} if front is None else dict(front)


def _middleware(root: str, files: int, *, pinned: bool) -> StaticFilesMiddleware:
    for i in range(8):
        (Path(root) / f"f{i}.txt").write_bytes(bytes([65 + i]) * _FILE_BYTES)
    mw = StaticFilesMiddleware(
        static_dirs=[root],
        prefix="/static/",
        use_cache=True,
        max_cache_bytes=files * _FILE_BYTES,
        gzip_min_size=0,
    )
    if pinned:
        mw.pin_process_lifetime()
    return mw


def _fronts_within_store(mw: StaticFilesMiddleware) -> tuple[bool, str]:
    """Every record in every thread's front names the entry the shared store
    holds under its key, the very object."""
    for front in mw._fronts:
        for key, record in dict(front).items():
            held = mw._file_cache.get(key)
            if held is None or record.shared is not held:
                return False, f"{key!r} in a front but not in the store as copied"
    return True, ""


def test_repeat_hit_is_the_threads_own(root: str) -> None:
    mw = _middleware(root, 4, pinned=True)
    first = mw.respond(_request("f0.txt"))
    check("a file is served", first is not None and first.status == 200)
    check("the first serve leaves no front record", "f0.txt" not in _front(mw))
    mw.respond(_request("f0.txt"))
    record = _front(mw).get("f0.txt")
    check("the first hit leaves this thread a front record", record is not None)
    shared = mw._file_cache.get("f0.txt")
    again = mw.respond(_request("f0.txt"))
    check(
        "the repeat hit serves the shared entry's bytes and tag",
        again is not None
        and again.status == 200
        and again.body == shared[0]
        and record.entry[3] == shared[3]
        and record.entry[0] is shared[0],
    )
    check(
        "the record's entry is the thread's own tuple, not the store's",
        record.entry is not shared,
    )


def test_budget_drops_fronts_everywhere(root: str) -> None:
    mw = _middleware(root, 3, pinned=True)
    for name in ("f0.txt", "f1.txt", "f2.txt"):
        mw.respond(_request(name))
        mw.respond(_request(name))
    seen: list[list[str]] = []

    def other() -> None:
        for name in ("f0.txt", "f1.txt", "f2.txt"):
            mw.respond(_request(name))
        seen.append(sorted(_front(mw)))

    worker = threading.Thread(target=other)
    worker.start()
    worker.join()
    check(
        "another thread holds its own front for the same files",
        seen == [["f0.txt", "f1.txt", "f2.txt"]],
        f"{seen}",
    )
    for name in ("f3.txt", "f4.txt", "f5.txt"):
        mw.respond(_request(name))
    check(
        "the store holds its budget",
        mw._file_cache.total_bytes <= 3 * _FILE_BYTES,
        f"{mw._file_cache.total_bytes}",
    )
    ok, detail = _fronts_within_store(mw)
    check("every front record is an entry the store still holds", ok, detail)
    check(
        "the evicted files left every front, this thread's too",
        not {"f0.txt", "f1.txt", "f2.txt"} & set(_front(mw)),
        f"{sorted(_front(mw))}",
    )
    check(
        "and every other thread's front, though those threads stored nothing",
        len(mw._fronts) == 2
        and all(
            not {"f0.txt", "f1.txt", "f2.txt"} & set(front) for front in mw._fronts
        ),
        f"{[sorted(front) for front in mw._fronts]}",
    )


def test_changed_file_is_read_again(root: str) -> None:
    mw = _middleware(root, 4, pinned=True)
    mw.respond(_request("f0.txt"))
    mw.respond(_request("f0.txt"))
    check("the record is held", "f0.txt" in _front(mw))
    path = Path(root) / "f0.txt"
    path.write_bytes(b"changed" * 10)
    stat = path.stat()
    os.utime(path, (stat.st_atime, stat.st_mtime + 5))
    fresh = mw.respond(_request("f0.txt"))
    check(
        "a changed file is served from disk, not from the front",
        fresh is not None and fresh.body == b"changed" * 10,
        f"{None if fresh is None else fresh.body[:20]!r}",
    )
    ok, detail = _fronts_within_store(mw)
    check("no front keeps the old entry", ok, detail)


def test_clear_and_restore_drop_fronts(root: str) -> None:
    mw = _middleware(root, 4, pinned=True)
    mw.respond(_request("f1.txt"))
    mw.respond(_request("f1.txt"))
    check("the record is held", "f1.txt" in _front(mw))
    mw.clear_cache()
    check(
        "clear_cache empties the store and every front",
        len(mw._file_cache) == 0 and not _front(mw),
    )
    mw.respond(_request("f1.txt"))
    mw.respond(_request("f1.txt"))
    shared = mw._file_cache.get("f1.txt")
    mw._store_file("f1.txt", b"z" * 10, None, "text/plain", "tag", shared[4])
    check("a re-store drops the key from the fronts", "f1.txt" not in _front(mw))
    ok, detail = _fronts_within_store(mw)
    check("and every record left is the store's", ok, detail)


def test_recently_used_stays(root: str) -> None:
    mw = _middleware(root, 3, pinned=True)
    for name in ("f0.txt", "f1.txt", "f2.txt"):
        mw.respond(_request(name))
    mw.respond(_request("f0.txt"))  # the first hit: promoted, front filled
    mw.respond(_request("f3.txt"))  # evicts f1, the least recently used
    mw.respond(_request("f4.txt"))  # evicts f2: f0 is now the oldest
    check(
        "f0 is now the store's least recently used",
        next(iter(mw._file_cache)) == "f0.txt",
        f"{list(mw._file_cache)}",
    )
    for _ in range(STATIC_FRONT_REFRESH_HITS):
        mw.respond(_request("f0.txt"))
    mw.respond(_request("f5.txt"))
    check(
        "a file read only from a front stays: its hits reached the store",
        "f0.txt" in mw._file_cache and "f3.txt" not in mw._file_cache,
        f"{list(mw._file_cache)}",
    )


def test_unpinned_keeps_no_fronts(root: str) -> None:
    mw = _middleware(root, 3, pinned=False)
    for _ in range(3):
        mw.respond(_request("f0.txt"))
    check("a middleware that is not pinned keeps no front", not _front(mw))
    check("and registers none", mw._fronts == [])


def main() -> bool:
    print("=" * 70)
    print("StaticFilesMiddleware — per-thread fronts over the shared store")
    print("=" * 70)
    for test in (
        test_repeat_hit_is_the_threads_own,
        test_budget_drops_fronts_everywhere,
        test_changed_file_is_read_again,
        test_clear_and_restore_drop_fronts,
        test_recently_used_stays,
        test_unpinned_keeps_no_fronts,
    ):
        root = tempfile.mkdtemp(prefix="hyper_static_fronts_")
        try:
            test(root)
        finally:
            shutil.rmtree(root)
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
