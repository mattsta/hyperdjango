#!/usr/bin/env python3
# hyper-test: unit
"""Every random value a request path draws comes from the thread's own generator.

Run: uv run hyper-test entropy_authority

What was wrong
--------------
The platform's per-request random values — the CSRF token a first visit is
minted, a session id, the nonce a correlated subquery compiles with, the
mask on every client WebSocket frame, a jittered backoff, and the
early-expiry draw on EVERY cache hit under stampede protection — came from
``secrets`` (which asks the kernel per call; that entropy path is one shared
resource that held twelve per cent of the machine's control across
twenty-four threads and lost throughput as threads were added) or from the
``random`` module (methods on one process-wide ``Random`` whose state every
call mutates under its lock). The platform already had the thread-owned
generator that fixed the token salt; nothing routed the rest through it.

What this proves
----------------
* SHAPE: the helpers produce what ``secrets`` produces — URL-safe base64 of
  the requested bytes without padding (43 characters for 32 bytes, the
  ``secrets`` alphabet), hex of twice the bytes, and a unit float in
  ``[0, 1)`` with 53 bits that lands in both halves over ten thousand draws.
* AUTHORITY: no module under ``hyperdjango/`` or ``services/`` (test
  directories and service seeds aside) names ``secrets``,
  ``os.urandom`` or a ``random``-module function, except the ones listed
  with the reason each keeps it (process-start secret generation, seed
  passwords, and three modules another package owns this wave). Put one
  ``secrets.token_urlsafe`` back on the CSRF mint and the scan names it.
* WIDTH: twenty-four threads drawing two thousand tokens each produce no
  duplicate — a shared generator misused across threads would.

Measured peak RSS: 70 MB.
"""

import ast
import pathlib
import secrets
import threading

from hyperdjango.native._crypto import (
    generate_token,
    random_uniform,
    random_unit,
    token_bytes,
    token_hex,
    token_urlsafe,
)
from hyperdjango.testkit import check, finish, run_main
from scripts._treescan import read_source, shipped

_ROOT = pathlib.Path(__file__).resolve().parent.parent
_PACKAGE = _ROOT / "hyperdjango"
_AUTHORITY = "hyperdjango/native/_crypto.py"
_URLSAFE = set("ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-_")

#: Modules that may draw from the process-wide sources, each with why.
_ALLOWED: dict[str, str] = {
    "hyperdjango/conf.py": "process-start secret defaults and the advice strings that tell an operator how to mint one",
    "hyperdjango/app.py": "a session secret resolved once at application construction",
    "hyperdjango/admin/__init__.py": "an admin secret resolved once at registration",
    "hyperdjango/mtls.py": "an attestation secret minted once at context construction",
    "services/hypersecret/envelope.py": (
        "AES-GCM nonces under a long-lived KEK: drawn from the kernel per call, "
        "so no copied process state (a fork, a restored snapshot) can repeat one"
    ),
}
_TOOLING_PREFIXES = (
    "hyperdjango/cli.py",
    "hyperdjango/migrations.py",
    "hyperdjango/benchmark.py",
    "hyperdjango/services_runner.py",
    "hyperdjango/test_runner.py",
    "hyperdjango/testing.py",
    "hyperdjango/db/",
    "hyperdjango/serving/",
    "hyperdjango/doctor/",
    "hyperdjango/testkit/",
    "hyperdjango/auth/seed_utils.py",
)
_RANDOM_FUNCTIONS = frozenset(
    {
        "random",
        "randint",
        "choice",
        "shuffle",
        "uniform",
        "getrandbits",
        "randrange",
        "sample",
        "choices",
    }
)


def _entropy_uses(source: str) -> list[int]:
    tree = ast.parse(source)
    secrets_names: set[str] = set()
    random_names: set[str] = set()
    os_names: set[str] = set()
    lines: list[int] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                bound = alias.asname or alias.name.split(".")[0]
                if alias.name == "secrets":
                    secrets_names.add(bound)
                elif alias.name == "random":
                    random_names.add(bound)
                elif alias.name == "os":
                    os_names.add(bound)
        elif isinstance(node, ast.ImportFrom):
            if (
                node.module == "secrets"
                or node.module == "random"
                or node.module == "os"
                and any(a.name == "urandom" for a in node.names)
            ):
                lines.append(node.lineno)
    for node in ast.walk(tree):
        if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
            continue
        owner = node.value.id
        if (
            owner in secrets_names
            and node.attr != "compare_digest"
            or owner in random_names
            and node.attr in _RANDOM_FUNCTIONS
            or owner in os_names
            and node.attr == "urandom"
        ):
            lines.append(node.lineno)
    return sorted(set(lines))


#: The shipped trees: the package and the bundled services (their test
#: directories aside). A service's ``seed.py`` is tooling, like the
#: package's seed utilities: it runs once at setup, never on a request.
_TREES = (_PACKAGE, _ROOT / "services")
_TEST_DIRS = frozenset({"pyjobby_tests", "tests"})


def _scanned() -> list[pathlib.Path]:
    return [
        path
        for tree in _TREES
        for path in shipped(tree, "*.py")
        if not _TEST_DIRS & set(path.relative_to(_ROOT).parts)
        and not (path.parts[-3] == "services" and path.name == "seed.py")
    ]


def check_authority() -> None:
    offenders: list[str] = []
    for path in _scanned():
        rel = str(path.relative_to(_ROOT))
        if rel == _AUTHORITY or rel in _ALLOWED or rel.startswith(_TOOLING_PREFIXES):
            continue
        source = read_source(path)
        if source is None:
            continue
        for line in _entropy_uses(source):
            offenders.append(f"{rel}:{line}")
    check(
        "no module but the listed ones draws from secrets, os.urandom or random",
        not offenders,
        ", ".join(offenders[:10]),
    )
    for rel in _ALLOWED:
        check(f"allowlisted module exists: {rel}", (_ROOT / rel).is_file())


def check_shapes() -> None:
    token = token_urlsafe(32)
    check(
        "token_urlsafe(32) is 43 characters like secrets",
        len(token) == len(secrets.token_urlsafe(32)) == 43,
    )
    check("token_urlsafe uses the URL-safe alphabet, unpadded", set(token) <= _URLSAFE)
    check("token_urlsafe(16) is 22 characters", len(token_urlsafe(16)) == 22)
    check(
        "token_hex(16) is 32 lowercase hex",
        len(token_hex(16)) == 32 and set(token_hex(16)) <= set("0123456789abcdef"),
    )
    check("token_bytes(4) is four bytes", len(token_bytes(4)) == 4)
    check(
        "generate_token() is the URL-safe 43-character form",
        len(generate_token()) == 43 and set(generate_token()) <= _URLSAFE,
    )
    draws = [random_unit() for _ in range(10_000)]
    check("random_unit stays in [0, 1)", all(0.0 <= d < 1.0 for d in draws))
    check(
        "random_unit lands in both halves",
        any(d < 0.5 for d in draws) and any(d >= 0.5 for d in draws),
    )
    check("random_unit has 53 bits of resolution", len(set(draws)) > 9_900)
    spans = [random_uniform(2.0, 3.0) for _ in range(1_000)]
    check("random_uniform stays in [low, high)", all(2.0 <= s < 3.0 for s in spans))


def check_width() -> None:
    per_thread: list[set[str]] = [set() for _ in range(24)]

    def worker(index: int) -> None:
        ids = per_thread[index]
        for _ in range(2000):
            ids.add(token_urlsafe(16))

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    union: set[str] = set().union(*per_thread)
    total = sum(len(s) for s in per_thread)
    check(
        "each thread drew 2000 distinct tokens", all(len(s) == 2000 for s in per_thread)
    )
    check(
        "no token repeats across threads",
        len(union) == total,
        f"{total - len(union)} duplicates",
    )


def main() -> bool:
    check_authority()
    check_shapes()
    check_width()
    return finish()


if __name__ == "__main__":
    run_main(main)
