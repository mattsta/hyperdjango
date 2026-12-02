"""Thread-width microbench: what caps HMAC-SHA256 across 1/8/24 threads.

A diagnostic, run by hand once (``uv run python scripts/bench_hmac_thread_scaling.py``);
it is not a test and not part of the scaling registry. It separates the three
things a signing call can be capped by on free-threaded 3.14t, each as a pair
of rows that differ in exactly one respect:

* **the backend** — ``_hashlib.hmac_digest`` / ``hashlib.sha256`` (OpenSSL)
  against ``_hmac.compute_digest`` / ``_sha2.sha256`` (CPython's bundled
  HACL*), both over inputs the calling thread made;
* **the ownership of the inputs** — the platform helper over bytes the calling
  thread made, over one ``bytes`` every thread shares, and over that same
  shared ``bytes`` pinned immortal;
* **the call shape of the settings-keyed sites** — ``shared_str.encode()``
  handed to the helper (CSRF, session hash, REST cursor, password reset), with
  the ``str`` ordinary and with it pinned;

plus a native one-shot (CommonCrypto ``CCHmac`` through ``ctypes``, macOS
only) as the direction a Zig FFI entry would take, and the two token paths the
platform actually serves. Every row is reported as speedup over its own
1-thread number and as a fraction of the machine's no-shared-state control
measured in the same run.

The report is written to ``logs/bench_hmac_thread_scaling.txt`` and its path
printed.

First run (2026-09-24, Apple Silicon, ReleaseFast, control 4.92x @8 / 6.27x
@24), percent of control at 24 threads: helper over own inputs 102 %, over one
shared ``bytes`` 26 %, over that ``bytes`` pinned 111 %; ``shared_str.encode()``
58 %, pinned ``str`` 111 %; builtin HACL* 113 %; OpenSSL 18 % over own inputs
and 17 % over pinned ones (its cap is inside the library, not a Python
reference count); ``_sha2.sha256`` 84 % against ``hashlib.sha256`` 10 %;
``TokenEngine`` encode 89 % and decode 99 %. ``CCHmac`` through ``ctypes`` read
13 %, which is ``ctypes``' own per-call object machinery, not CommonCrypto — it
is no evidence for or against a native entry, and none is needed while the
builtin backend runs at control.
"""

import _hashlib
import _hmac
import _sha2
import ctypes
import ctypes.util
import hashlib
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from benchmarks.scaling.core import measure_control, measure_scaling
from benchmarks.scaling.workloads._fixtures import own_bytes, own_str
from hyperdjango.immortal import immortal
from hyperdjango.native._crypto import hmac_sha256_hex
from hyperdjango.signing import SigningKey, TokenEngine

THREADS: tuple[int, ...] = (1, 8, 24)
SECONDS = 0.5
REPEATS = 3

SECRET = "scaling-bench-secret-key-not-a-real-one-0123456789"
MESSAGE = b"books:4271:2026-09-16"
REPORT = Path("logs/bench_hmac_thread_scaling.txt")

# Built at runtime so none of them is an interned (immortal) literal.
SHARED_KEY: bytes = own_bytes(SECRET.encode("utf-8"))
SHARED_MESSAGE: bytes = own_bytes(MESSAGE)
PINNED_KEY: bytes = immortal(own_bytes(SECRET.encode("utf-8")))
PINNED_MESSAGE: bytes = immortal(own_bytes(MESSAGE))
SHARED_SECRET_STR: str = own_str(SECRET)
PINNED_SECRET_STR: str = immortal(own_str(SECRET))

ENGINE = TokenEngine(keys=[SigningKey(secret=SECRET, version=1)])
TOKEN = ENGINE.encode_ref("8f14e45fceea167a5a36dedd4bea2543")

_KCC_HMAC_ALG_SHA256 = 2
_COMMON_CRYPTO_PATH = (
    ctypes.util.find_library("System") if sys.platform == "darwin" else None
)


@dataclass(frozen=True, slots=True)
class Row:
    name: str
    make_work: Callable[[int], Callable[[int], None]]


@dataclass(frozen=True, slots=True)
class Measured:
    name: str
    ops: dict[int, float]
    speedup: dict[int, float]
    of_control: dict[int, float]


def helper_own(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(MESSAGE)
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(key, message)

    return work


def helper_shared(_index: int) -> Callable[[int], None]:
    key = SHARED_KEY
    message = SHARED_MESSAGE
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(key, message)

    return work


def helper_shared_pinned(_index: int) -> Callable[[int], None]:
    key = PINNED_KEY
    message = PINNED_MESSAGE
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(key, message)

    return work


def helper_shared_str_encode(_index: int) -> Callable[[int], None]:
    secret = SHARED_SECRET_STR
    message = own_bytes(MESSAGE)
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(secret.encode(), message)

    return work


def helper_pinned_str_encode(_index: int) -> Callable[[int], None]:
    secret = PINNED_SECRET_STR
    message = own_bytes(MESSAGE)
    digest = hmac_sha256_hex

    def work(_i: int) -> None:
        digest(secret.encode(), message)

    return work


def builtin_own(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(MESSAGE)
    digest = _hmac.compute_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def openssl_own(_index: int) -> Callable[[int], None]:
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(MESSAGE)
    digest = _hashlib.hmac_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def openssl_pinned(_index: int) -> Callable[[int], None]:
    key = PINNED_KEY
    message = PINNED_MESSAGE
    digest = _hashlib.hmac_digest

    def work(_i: int) -> None:
        digest(key, message, "sha256")

    return work


def sha256_builtin_own(_index: int) -> Callable[[int], None]:
    message = own_bytes(MESSAGE)
    sha256 = _sha2.sha256

    def work(_i: int) -> None:
        sha256(message).digest()

    return work


def sha256_openssl_own(_index: int) -> Callable[[int], None]:
    message = own_bytes(MESSAGE)
    sha256 = hashlib.sha256

    def work(_i: int) -> None:
        sha256(message).digest()

    return work


def native_cchmac_own(_index: int) -> Callable[[int], None]:
    library = ctypes.CDLL(_COMMON_CRYPTO_PATH)
    cchmac = library.CCHmac
    cchmac.restype = None
    cchmac.argtypes = [
        ctypes.c_uint32,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_char_p,
        ctypes.c_size_t,
        ctypes.c_void_p,
    ]
    key = own_bytes(SECRET.encode("utf-8"))
    message = own_bytes(MESSAGE)
    out = ctypes.create_string_buffer(32)
    key_len = len(key)
    message_len = len(message)

    def work(_i: int) -> None:
        cchmac(_KCC_HMAC_ALG_SHA256, key, key_len, message, message_len, out)

    return work


def token_encode(_index: int) -> Callable[[int], None]:
    encode = ENGINE.encode_ref
    reference = own_str("8f14e45fceea167a5a36dedd4bea2543")

    def work(_i: int) -> None:
        encode(reference)

    return work


def token_decode(_index: int) -> Callable[[int], None]:
    decode = ENGINE.decode_ref
    token = own_str(TOKEN)

    def work(_i: int) -> None:
        decode(token)

    return work


ROWS: tuple[Row, ...] = (
    Row("helper_own_inputs", helper_own),
    Row("helper_shared_inputs", helper_shared),
    Row("helper_shared_inputs_pinned", helper_shared_pinned),
    Row("helper_shared_str_encode", helper_shared_str_encode),
    Row("helper_pinned_str_encode", helper_pinned_str_encode),
    Row("builtin_hmac_own", builtin_own),
    Row("openssl_hmac_own", openssl_own),
    Row("openssl_hmac_pinned", openssl_pinned),
    Row("sha256_builtin_own", sha256_builtin_own),
    Row("sha256_openssl_own", sha256_openssl_own),
    Row("token_encode_ref", token_encode),
    Row("token_decode_ref", token_decode),
) + (
    (Row("native_cchmac_ctypes_own", native_cchmac_own),) if _COMMON_CRYPTO_PATH else ()
)


def main() -> int:
    control = measure_control(THREADS, SECONDS)
    control_speedup = {n: control.speedup_at(n) for n in THREADS}
    results: list[Measured] = []
    for row in ROWS:
        result = measure_scaling(
            row.make_work, THREADS, SECONDS, label=row.name, repeats=REPEATS
        )
        speedup = {n: result.speedup_at(n) for n in THREADS}
        ops = {p.threads: p.ops_per_sec for p in result.points}
        results.append(
            Measured(
                name=row.name,
                ops=ops,
                speedup=speedup,
                of_control={n: speedup[n] / control_speedup[n] for n in THREADS},
            )
        )
    lines = [
        f"control speedup: "
        + ", ".join(f"{n}t={control_speedup[n]:.2f}x" for n in THREADS),
        f"{'row':32} {'1t ops/s':>12} {'8t ops/s':>12} {'24t ops/s':>12} "
        f"{'8t x':>6} {'24t x':>6} {'24t %ctl':>8}",
    ]
    for m in results:
        lines.append(
            f"{m.name:32} {m.ops[1]:>12,.0f} {m.ops[8]:>12,.0f} {m.ops[24]:>12,.0f} "
            f"{m.speedup[8]:>6.2f} {m.speedup[24]:>6.2f} {m.of_control[24] * 100:>7.0f}%"
        )
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"report: {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
