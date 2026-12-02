"""A storage stores the bytes it is handed; what an upload may be is the policy's.

# hyper-test: unit

What was wrong
--------------
``FileSystemStorage.save`` applied two global settings of its own:
``MAX_UPLOAD_SIZE`` (default 10 MB) and ``ALLOWED_UPLOAD_EXTENSIONS`` (default
empty, meaning anything). That was a second upload authority beside
``UploadPolicy``, and one that could only disagree with it. A view whose policy
admitted a 20 MB PDF had it accepted at the request boundary and then refused
by the storage with a bare ``ValueError`` after the request had been judged
valid; an allowlist setting naming ``.svg`` said nothing about the policy that
decides how the file is served. ``MemoryStorage`` applied neither, so the same
code behaved differently under the storage the tests use. The size rule
counted bytes after the request had already buffered them.

What the fix is
---------------
The policy validates at the request boundary; storage stores. The two checks
are gone from ``FileSystemStorage.save`` and both settings are retired from
``DEFAULTS`` and ``SETTING_DEFINITIONS``. What storage keeps is its own safety:
a name is confined to the root (traversal and NUL refused), and the write is
atomic.

What this proves
----------------
With the retired names forced to their most restrictive values (as a deployment
that still sets them would), a filesystem storage stores an ``.exe``, a name
with no extension and a body over the forced size exactly as handed — so the
storage reads neither. Neither name is a declared setting any more. A name that
escapes the root, and one with a NUL, are still refused. A MemoryStorage and a
FileSystemStorage given the same inputs store the same bytes.

Measured peak RSS: well under 200 MB; the largest input is 4 KiB.
"""

import asyncio
import tempfile
from pathlib import Path

from hyperdjango.conf import DEFAULTS, SETTING_DEFINITIONS
from hyperdjango.storage import (
    FileSystemStorage,
    MemoryStorage,
    SuspiciousFileOperation,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

INPUTS: tuple[tuple[str, bytes], ...] = (
    ("tools/setup.exe", b"MZ" + b"\x00" * 62),
    ("notes/README", b"no extension at all"),
    ("big/blob.bin", b"\xab" * 4096),
)


async def stores_as_handed() -> None:
    print("\n── A storage reads no upload rule ──")
    with (
        tempfile.TemporaryDirectory() as root,
        override_setting("MAX_UPLOAD_SIZE", 1),
        override_setting("ALLOWED_UPLOAD_EXTENSIONS", [".png"]),
    ):
        disk = FileSystemStorage(location=root, base_url="/media/")
        memory = MemoryStorage()
        for name, data in INPUTS:
            stored = await disk.save(name, data)
            check(
                f"the filesystem stores {name} under its name",
                stored == name,
                stored,
            )
            check(
                f"the bytes on disk for {name} are exactly those handed",
                (Path(root) / stored).read_bytes() == data,
            )
            held = await memory.save(name, data)
            check(
                f"memory storage holds the same bytes for {name}",
                await memory.open(held) == await disk.open(stored),
            )


async def keeps_its_own_safety() -> None:
    print("\n── Storage keeps its own safety ──")
    with tempfile.TemporaryDirectory() as root:
        disk = FileSystemStorage(location=root, base_url="/media/")
        for name, why in (
            ("../escape.txt", "escapes the root"),
            ("a\x00b", "carries a NUL"),
        ):
            try:
                await disk.save(name, b"x")
                refused = False
            except SuspiciousFileOperation:
                refused = True
            check(f"a name that {why} is still refused", refused)


def retired() -> None:
    print("\n── The global upload settings are retired ──")
    for name in ("MAX_UPLOAD_SIZE", "ALLOWED_UPLOAD_EXTENSIONS"):
        check(
            f"{name} is not a declared setting",
            name not in DEFAULTS and name not in SETTING_DEFINITIONS,
        )


def main() -> int:
    asyncio.run(stores_as_handed())
    asyncio.run(keeps_its_own_safety())
    retired()
    return finish()


if __name__ == "__main__":
    run_main(main)
