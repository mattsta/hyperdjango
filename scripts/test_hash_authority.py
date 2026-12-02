#!/usr/bin/env python3
# hyper-test: unit
"""Every plain digest the platform computes goes through the one hash helper.

Run: uv run hyper-test hash_authority

What was wrong
--------------
Seventeen modules imported ``hashlib`` and hashed on their own: an API key
for its lookup on every key-authenticated request, a signed token's
reference on every verify, a response's ETag, the cache and query-cache
keys past their length bound, the feed and sitemap ETags, a template
string's cache key. ``hashlib.sha256``/``md5`` are OpenSSL's, and inside
each call is a provider fetch that is serialised process-wide — the same
ceiling the HMAC helpers were rebuilt around. The scaling bench read a
32-byte ``hashlib.sha256`` object at eight per cent of the machine's control
on twenty-four threads, and pinning its type changed nothing; the builtin
``_sha2.sha256`` with its heap type pinned read seventy-two.

What the fix is
---------------
``hyperdjango.native._crypto`` is the hash authority as it already was the
HMAC one: ``sha256_bytes``/``sha256_hex``/``sha256_hex_truncated``,
``md5_hex``/``md5_hex_truncated``/``md5_hasher``, ``sha1_bytes`` — the
builtin backend at and below the HMAC crossover, OpenSSL above it, the
builtin heap types pinned. Every site in the package and the bundled
services calls them.

What this proves
----------------
* PARITY: each helper agrees with ``hashlib`` byte for byte on inputs on
  both sides of the crossover, including the empty input and the exact
  boundary, and the truncated forms are prefixes of the full ones.
* AUTHORITY: no module under ``hyperdjango/`` or ``services/`` (test
  directories aside) other than the helper names
  ``hashlib`` or the builtin hash modules. Put one ``hashlib.sha256`` back
  anywhere and this names the file.
* SHAPE: the short path is the builtin backend (the helper's code reaches
  ``_builtin_sha256``/``_builtin_md5``, and those ARE ``_sha2.sha256`` /
  ``_md5.md5``), and every builtin hash type is immortal. Route the short
  path through OpenSSL and the first fails; drop the type pins and the
  second does.
* WIDTH: twenty-four threads hashing owned inputs concurrently each get the
  digest ``hashlib`` computes for the same bytes — a shared-state fault in
  a backend would show as a wrong digest, not an exception.

Measured peak RSS: 72 MB.
"""

import _md5
import _sha1
import _sha2
import hashlib
import pathlib
import re
import threading

from hyperdjango.immortal import is_immortal
from hyperdjango.native import _crypto
from hyperdjango.native._crypto import (
    md5_hasher,
    md5_hex,
    md5_hex_truncated,
    sha1_bytes,
    sha256_bytes,
    sha256_hex,
    sha256_hex_truncated,
)
from hyperdjango.testkit import check, finish, run_main
from scripts._treescan import read_source, shipped

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"
_AUTHORITY = _PACKAGE / "native" / "_crypto.py"
_CROSSOVER = _crypto._BUILTIN_MAX_BYTES
_SIZES = (0, 1, 21, _CROSSOVER - 1, _CROSSOVER, _CROSSOVER + 1, 1024, 70_000)
#: A NAME, not a substring: ``hmac_sha256_hex`` and ``fingerprint_sha256``
#: contain ``_sha2`` and are not a hash module.
_FORBIDDEN = re.compile(
    r"(?<![A-Za-z0-9_])(?:hashlib|_hashlib|_sha2|_md5|_sha1)(?![A-Za-z0-9_])"
)


def _inputs() -> tuple[bytes, ...]:
    return tuple(bytes((i * 7 + n) % 251 for i in range(n)) for n in _SIZES)


def check_parity() -> None:
    for data in _inputs():
        n = len(data)
        check(
            f"sha256_bytes parity at {n} bytes",
            sha256_bytes(data) == hashlib.sha256(data).digest(),
        )
        check(
            f"sha256_hex parity at {n} bytes",
            sha256_hex(data) == hashlib.sha256(data).hexdigest(),
        )
        check(
            f"sha256_hex_truncated(16) is a prefix at {n} bytes",
            sha256_hex_truncated(data, 16) == hashlib.sha256(data).hexdigest()[:16],
        )
        check(
            f"sha256_hex_truncated(31) handles an odd width at {n} bytes",
            sha256_hex_truncated(data, 31) == hashlib.sha256(data).hexdigest()[:31],
        )
        check(
            f"md5_hex parity at {n} bytes",
            md5_hex(data) == hashlib.md5(data).hexdigest(),
        )
        check(
            f"md5_hex_truncated(12) is a prefix at {n} bytes",
            md5_hex_truncated(data, 12) == hashlib.md5(data).hexdigest()[:12],
        )
        check(
            f"sha1_bytes parity at {n} bytes",
            sha1_bytes(data) == hashlib.sha1(data).digest(),
        )
    hasher = md5_hasher()
    hasher.update(b"one")
    hasher.update(b"two")
    check(
        "md5_hasher folds incrementally",
        hasher.hexdigest() == hashlib.md5(b"onetwo").hexdigest(),
    )


#: Modules on the bootstrap spine that hash off every request path. The spine
#: must import before the native extension is built (tests/test_no_native_bootstrap.py),
#: and the helper module loads the extension, so these hash with the stdlib
#: themselves. Path -> why. An entry that no longer names a hash module fails.
_BOOTSTRAP_SPINE: dict[str, str] = {
    "hyperdjango/testkit/e2e.py": (
        "the test WebSocket client checks the server's handshake accept key "
        "(SHA-1 by RFC 6455), once per test connection, never on a request path"
    ),
}


#: The shipped trees: the package and the bundled services (their test
#: directories aside -- a parity test names hashlib on purpose).
_TREES = (_PACKAGE, _ROOT / "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})


def _scanned() -> list[pathlib.Path]:
    return [
        path
        for tree in _TREES
        for path in shipped(tree, "*.py")
        if not _TEST_DIRS & set(path.relative_to(_ROOT).parts)
    ]


def check_authority() -> None:
    offenders: list[str] = []
    spine_hashing: set[str] = set()
    for path in _scanned():
        if path == _AUTHORITY:
            continue
        relative = path.relative_to(_ROOT).as_posix()
        if relative in _BOOTSTRAP_SPINE:
            source = read_source(path)
            if source is not None and _FORBIDDEN.search(source):
                spine_hashing.add(relative)
            continue
        source = read_source(path)
        if source is None:
            continue
        for line_number, line in enumerate(source.splitlines(), 1):
            code = line.split("#", 1)[0]
            if _FORBIDDEN.search(code):
                offenders.append(f"{path.relative_to(_ROOT)}:{line_number}")
    check(
        "no module but the helper names hashlib or a builtin hash module (package and services)",
        not offenders,
        ", ".join(offenders[:8]),
    )
    stale = sorted(set(_BOOTSTRAP_SPINE) - spine_hashing)
    check(
        "every bootstrap-spine exemption still hashes (the list only shrinks)",
        not stale,
        ", ".join(stale),
    )


def check_shape() -> None:
    check(
        "the short SHA-256 path is the builtin", _crypto._builtin_sha256 is _sha2.sha256
    )
    check("the short MD5 path is the builtin", _crypto._builtin_md5 is _md5.md5)
    check("SHA-1 is the builtin", _crypto._builtin_sha1 is _sha1.sha1)
    for helper, backend in (
        (sha256_hex, "_builtin_sha256"),
        (sha256_bytes, "_builtin_sha256"),
        (sha256_hex_truncated, "_builtin_sha256"),
        (md5_hex, "_builtin_md5"),
        (md5_hex_truncated, "_builtin_md5"),
        (sha1_bytes, "_builtin_sha1"),
    ):
        check(
            f"{helper.__name__} reaches {backend}", backend in helper.__code__.co_names
        )
    for hash_type in _crypto._BUILTIN_HASH_TYPES:
        check(
            f"{hash_type.__module__}.{hash_type.__qualname__} is immortal",
            is_immortal(hash_type),
        )
    check(
        "the pinned type set is what the constructors allocate",
        {type(_sha2.sha256()), type(_md5.md5()), type(_sha1.sha1())}
        == set(_crypto._BUILTIN_HASH_TYPES),
    )


def check_width() -> None:
    failures: list[str] = []
    lock = threading.Lock()

    def worker(index: int) -> None:
        for round_number in range(400):
            data = f"thread-{index}-round-{round_number}".encode()
            if (
                sha256_hex(data) != hashlib.sha256(data).hexdigest()
                or md5_hex(data) != hashlib.md5(data).hexdigest()
            ):
                with lock:
                    failures.append(f"{index}:{round_number}")
                return

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    check(
        "24 threads × 400 rounds agree with hashlib",
        not failures,
        ", ".join(failures[:5]),
    )


def main() -> bool:
    check_parity()
    check_authority()
    check_shape()
    check_width()
    return finish()


if __name__ == "__main__":
    run_main(main)
