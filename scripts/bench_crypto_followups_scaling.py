"""Thread-width microbench: the signer-key and entropy follow-ups, old shape
against new, at 1 and 8 threads.

A diagnostic, run by hand (``uv run python scripts/bench_crypto_followups_scaling.py``);
not a test and not part of the scaling registry, whose rows
(``stampede_get_hot``, ``csrf_token_mint``) the orchestrator's sweep measures.
Each pair differs in exactly the thing that changed:

* the unit draw — seven random bytes through ``int.from_bytes`` against the
  native ``random_unit``;
* the URL-safe mint — ``base64.urlsafe_b64encode`` over native bytes against
  the native ``token_urlsafe``;
* the stampede hit — the old ``get`` body (module ``time.time``/``math.log``,
  old draw) against ``StampedeProtection.get``;
* the CSRF mint — the old mint composition against ``_generate_token``;
* the cursor signature and the session auth hash — ``shared_str.encode()`` per
  call against the pinned key the signer now holds.

Every row is reported as its own speedup and as a fraction of the machine's
no-shared-state control measured in the same run. The report is written to
``logs/bench_crypto_followups_scaling.txt`` and its path printed.

First run (2026-09-24, Apple Silicon, ReleaseFast, a loaded host: control
3.78x at 8 threads), percent of control at 8 threads, old → new: unit draw
27 % → 106 % (4.2 M → 67.7 M/s at 8t), URL-safe mint 25 % → 110 %, stampede hit
84 % → 118 %, CSRF mint 112 % → 165 %, cursor signature 106 % → 149 %, session
auth hash 93 % → 148 %. Readings above 100 % are the suppressed control of a
loaded host, not super-linear scaling; the direction is what the run says.
"""

import base64
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from benchmarks.scaling.core import measure_control, measure_scaling
from benchmarks.scaling.workloads._fixtures import own_str
from hyperdjango import keyset, rest
from hyperdjango.auth.sessions import get_session_auth_hash, session_auth_hash_with_key
from hyperdjango.cache import LocMemCache
from hyperdjango.cache_adapters import StampedeProtection
from hyperdjango.native import random_bytes
from hyperdjango.native._crypto import (
    hmac_sha256_hex_truncated,
    random_unit,
    signing_key,
    token_urlsafe,
)
from hyperdjango.standalone_middleware import CSRFMiddleware

THREADS: tuple[int, ...] = (1, 8)
SECONDS = 0.5
REPEATS = 3
REPORT = Path("logs/bench_crypto_followups_scaling.txt")

SECRET = "scaling-bench-crypto-followups-0123456789abcdef"
PASSWORD_HASH = "$argon2id$v=19$m=65536,t=3,p=4$c2FsdA$aGFzaA"
CURSOR_PAYLOAD = "42:0f8e1c2a-7d3b-4f6e-9a01-5c2b8d7e6f40:1727200000.25"

#: One ordinary secret string every thread shares, built at run time so it is
#: not an interned literal — the shape the old per-call ``.encode()`` sites read.
SHARED_SECRET: str = own_str(SECRET)
#: The pinned key the new signers hold.
PINNED_KEY: bytes = signing_key(own_str(SECRET))
_UNIT_DENOMINATOR = float(1 << 53)


def old_random_unit() -> float:
    return (int.from_bytes(random_bytes(7), "big") >> 3) / _UNIT_DENOMINATOR


def old_token_urlsafe(nbytes: int) -> str:
    return base64.urlsafe_b64encode(random_bytes(nbytes)).rstrip(b"=").decode("ascii")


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


def unit_old(_index: int) -> Callable[[int], None]:
    draw = old_random_unit

    def work(_i: int) -> None:
        draw()

    return work


def unit_new(_index: int) -> Callable[[int], None]:
    draw = random_unit

    def work(_i: int) -> None:
        draw()

    return work


def urlsafe_old(_index: int) -> Callable[[int], None]:
    mint = old_token_urlsafe

    def work(_i: int) -> None:
        mint(32)

    return work


def urlsafe_new(_index: int) -> Callable[[int], None]:
    mint = token_urlsafe

    def work(_i: int) -> None:
        mint(32)

    return work


def stampede_old(_index: int) -> Callable[[int], None]:
    backend = LocMemCache()
    key = own_str("_xf:hot-entry")
    backend.set(key, ({"answer": 42}, time.time() + 3600, 0.05), ttl=3600)
    beta = 1.0

    def work(_i: int) -> None:
        entry = backend.get(key)
        _value, expires_at, compute_time = entry
        now = time.time()
        remaining = expires_at - now
        if compute_time > 0 and remaining > 0:
            threshold = compute_time * beta * math.log(old_random_unit() + 1e-10)
            if now - threshold >= expires_at:
                return

    return work


def stampede_new(_index: int) -> Callable[[int], None]:
    cache = StampedeProtection(backend=LocMemCache(), beta=1.0)
    key = own_str("hot-entry")
    cache.set(key, {"answer": 42}, ttl=3600, compute_time_ms=50.0)

    def work(_i: int) -> None:
        cache.get(key)

    return work


def csrf_old(_index: int) -> Callable[[int], None]:
    key = signing_key(own_str(SECRET))
    sign = hmac_sha256_hex_truncated
    mint = old_token_urlsafe

    def work(_i: int) -> None:
        token = mint(32)
        _ = f"{token}.{sign(key, token.encode(), 16)}"

    return work


def csrf_new(_index: int) -> Callable[[int], None]:
    mint = CSRFMiddleware(secret=own_str(SECRET))._generate_token

    def work(_i: int) -> None:
        mint()

    return work


def cursor_old(_index: int) -> Callable[[int], None]:
    secret = SHARED_SECRET
    payload = own_str(CURSOR_PAYLOAD)
    sign = hmac_sha256_hex_truncated

    def work(_i: int) -> None:
        sign(secret.encode(), payload.encode(), 32)

    return work


def cursor_new(_index: int) -> Callable[[int], None]:
    sign_id = rest.sign_server_cursor_id
    payload = own_str(CURSOR_PAYLOAD)

    def work(_i: int) -> None:
        sign_id(payload)

    return work


def session_hash_old(_index: int) -> Callable[[int], None]:
    secret = SHARED_SECRET
    password_hash = own_str(PASSWORD_HASH)
    digest = get_session_auth_hash

    def work(_i: int) -> None:
        digest(password_hash, secret)

    return work


def session_hash_new(_index: int) -> Callable[[int], None]:
    key = PINNED_KEY
    password_hash = own_str(PASSWORD_HASH)
    digest = session_auth_hash_with_key

    def work(_i: int) -> None:
        digest(password_hash, key)

    return work


ROWS: tuple[Row, ...] = (
    Row("random_unit_old", unit_old),
    Row("random_unit_native", unit_new),
    Row("token_urlsafe_old", urlsafe_old),
    Row("token_urlsafe_native", urlsafe_new),
    Row("stampede_get_hot_old", stampede_old),
    Row("stampede_get_hot_new", stampede_new),
    Row("csrf_token_mint_old", csrf_old),
    Row("csrf_token_mint_new", csrf_new),
    Row("cursor_sign_shared_str", cursor_old),
    Row("cursor_sign_pinned_key", cursor_new),
    Row("session_hash_shared_str", session_hash_old),
    Row("session_hash_pinned_key", session_hash_new),
)


def main() -> int:
    keyset.cursor_signing_key()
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
    top = THREADS[-1]
    lines = [
        "control speedup: "
        + ", ".join(f"{n}t={control_speedup[n]:.2f}x" for n in THREADS),
        f"{'row':28} {'1t ops/s':>12} {f'{top}t ops/s':>12} "
        f"{f'{top}t x':>6} {f'{top}t %ctl':>8}",
    ]
    for m in results:
        lines.append(
            f"{m.name:28} {m.ops[1]:>12,.0f} {m.ops[top]:>12,.0f} "
            f"{m.speedup[top]:>6.2f} {m.of_control[top] * 100:>7.0f}%"
        )
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    REPORT.write_text("\n".join(lines) + "\n")
    print("\n".join(lines))
    print(f"report: {REPORT}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
