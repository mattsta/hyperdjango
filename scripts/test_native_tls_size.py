"""The native module's per-thread TLS block stays small.

# hyper-test: unit

Run: uv run hyper-test native_tls_size

What was wrong. Every `threadlocal` in the extension is part of ONE TLS block,
and in a shared library the C library allocates that whole block for every
thread that touches the module -- each Python thread too, not only the threads
the native server spawns. The block had grown to ~453 KB, 256 KiB of it the
alternate signal stack Zig's standard library gives every thread by default
(`std.options.signal_stack_size`) for a segfault handler only an executable
installs. On the first Linux CI in months that was the allocation that failed
first: Linux counts it against RLIMIT_DATA, so processes died at thread start
('cannot allocate memory for thread-local data: ABORT').

What this holds: for every native variant built in this checkout (release,
debug, releasesafe), the module's TLS block -- read from the binary itself,
ELF PT_TLS or the Mach-O thread-local sections -- is at most
NATIVE_TLS_CEILING_BYTES, and is not zero (the reader found it).
scripts/test_zig_linux_cross_build.py holds the Linux objects to the same
ceiling from any host.

Peak RSS: ~40 MB (reads load commands of a few files; imports nothing native).
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _binary_deps import tls_bytes  # noqa: E402

from hyperdjango._native_variant import (  # noqa: E402
    VARIANT_OPTIMIZE_MODES,
    extension_suffix,
    variant_filename,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The most TLS the module may ask of each thread. What remains after the
#: signal stack went is ~197 KiB on macOS (465 KB before), nearly all the
#: template engine's two per-thread name caches (2 x 96 KiB); the x86_64 Linux
#: object measures ~260 KiB, its toolchain runtime adding two unnamed 32 KiB
#: blocks. The ceiling leaves room for small additions and refuses another
#: large per-thread array, which belongs on a thread-owned heap allocation.
NATIVE_TLS_CEILING_BYTES = 288 * 1024


def main() -> bool:
    package = ROOT / "hyperdjango"
    suffix = extension_suffix()
    built = [
        (variant, package / variant_filename(variant, suffix))
        for variant in VARIANT_OPTIMIZE_MODES
    ]
    present = [(variant, path) for variant, path in built if path.exists()]
    check(
        "at least one variant is built here (CI's safety rungs build only theirs)",
        bool(present),
        str([str(path) for _, path in built]),
    )
    for variant, path in present:
        size = tls_bytes(path)
        check(
            f"{variant}: the module's per-thread TLS block is at most "
            f"{NATIVE_TLS_CEILING_BYTES // 1024} KiB",
            0 < size <= NATIVE_TLS_CEILING_BYTES,
            f"{size} bytes in {path.name}",
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
