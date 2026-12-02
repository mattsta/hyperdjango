"""The pass cache: which test files passed, and against exactly what.

A file's PASS is recorded under the hash of everything its outcome depends on
(:meth:`hyperdjango.testkit.affected.RepoGraph.inputs` — its own source, every
file in its transitive closure, the package data and scanned files that
closure reaches, the root configuration) together with the run's context: the
interpreter's version, the native extension the children load (its file's
hash and its build variant) and the ``HYPER_*`` / ``PG*`` environment that is
not a runner knob. ``hyper-test --affected`` skips a selected file whose
current key equals the key of its last pass; ``--no-cache`` runs it anyway.

Only passes are recorded — a failure, a crash or a timeout never enters the
cache, and a file that fails after an earlier pass loses its entry, so the
next ``--affected`` run selects it again even with nothing changed. Every run
records its passes (a full milestone run warms the cache for everybody's
iteration), but only ``--affected`` reads it to skip: a full run is the
authority and always runs everything.

The cache is ``.hyper/test-pass-cache.json`` (gitignored). Concurrent runners
merge under an ``flock`` on a sibling lock file: each writer re-reads the file
under the lock, applies its own changes, and replaces it atomically.
"""

from __future__ import annotations

import contextlib
import fcntl
import json
import os
import platform
import sys
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango._native_variant import (
    BUILD_ENV_VAR,
    extension_suffix,
    requested_variant,
    variant_filename,
)
lazy from hyperdjango.clock import local_now
lazy from hyperdjango.native._crypto import sha256_hex

#: Where the cache lives, relative to the project root.
PASS_CACHE_RELPATH = ".hyper/test-pass-cache.json"

#: Bumped when the key's recipe changes, so no old pass is read as current.
KEY_VERSION = 1

#: Environment prefixes that can change what a test does. Runner knobs
#: (``HYPER_TEST_*``) change only how files are scheduled, never their
#: outcome, and are left out so a gentle run can use a full run's passes.
_ENV_PREFIXES = ("HYPER_", "PG", "DATABASE_URL", "DJANGO_SETTINGS_MODULE")
_ENV_EXCLUDED_PREFIXES = ("HYPER_TEST_",)


@dataclass(frozen=True, slots=True)
class KeyContext:
    """What a pass depends on besides the repository's files."""

    python: str
    native_build: str
    native_sha: str
    environment: tuple[tuple[str, str], ...]

    def describe(self) -> str:
        return (
            f"python {self.python}, native {self.native_build} "
            f"({self.native_sha[:12]}), {len(self.environment)} env value(s)"
        )


def native_extension_path(project_dir: Path, variant: str) -> Path:
    """The extension file a child running ``variant`` loads."""
    return project_dir / "hyperdjango" / variant_filename(variant, extension_suffix())


def _file_sha(path: Path) -> str:
    try:
        return sha256_hex(path.read_bytes())
    except OSError:
        return "missing"


def relevant_environment(environ: Mapping[str, str]) -> tuple[tuple[str, str], ...]:
    """The environment values a test's outcome can depend on, sorted."""
    return tuple(
        sorted(
            (k, v)
            for k, v in environ.items()
            if k.startswith(_ENV_PREFIXES) and not k.startswith(_ENV_EXCLUDED_PREFIXES)
        )
    )


def key_context(
    project_dir: Path, environ: Mapping[str, str] | None = None
) -> KeyContext:
    """The context of a run in ``project_dir`` under ``environ``."""
    # env-boundary: the environment a test child inherits is an input of its
    # outcome; it is hashed, not read as configuration.
    env = os.environ if environ is None else environ
    variant = requested_variant(dict(env))
    return KeyContext(
        python=f"{platform.python_implementation()} {sys.version} {sys.abiflags}",
        native_build=variant,
        native_sha=_file_sha(native_extension_path(project_dir, variant)),
        environment=relevant_environment(
            {k: v for k, v in env.items() if k != BUILD_ENV_VAR}
        ),
    )


def input_key(inputs: Iterable[tuple[str, str]], context: KeyContext) -> str:
    """One file's cache key: its inputs and the run's context, hashed."""
    lines = [
        f"v{KEY_VERSION}",
        f"python\0{context.python}",
        f"native\0{context.native_build}\0{context.native_sha}",
        *(f"env\0{name}\0{value}" for name, value in context.environment),
        *(f"in\0{path}\0{sha}" for path, sha in inputs),
    ]
    return sha256_hex("\n".join(lines).encode())


@dataclass(frozen=True, slots=True)
class PassRecord:
    """One file's last pass: under which key, when, in which run."""

    key: str
    passed_at: str
    run: str


@dataclass(slots=True)
class PassCache:
    """The cache file and this run's pending changes to it."""

    path: Path
    records: dict[str, PassRecord] = field(default_factory=dict)
    _passed: dict[str, PassRecord] = field(default_factory=dict)
    _forgotten: set[str] = field(default_factory=set)

    @staticmethod
    def load(path: Path) -> PassCache:
        cache = PassCache(path=path)
        cache.records = _read(path)
        return cache

    def lookup(self, test: str, key: str) -> PassRecord | None:
        """The pass this exact key earned, or None."""
        record = self.records.get(test)
        if record is not None and record.key == key:
            return record
        return None

    def record_pass(self, test: str, key: str, run: str) -> None:
        stamp = local_now().isoformat(timespec="seconds")
        self._passed[test] = PassRecord(key=key, passed_at=stamp, run=run)
        self._forgotten.discard(test)

    def forget(self, test: str) -> None:
        """A file that did not pass: no earlier pass of it stands."""
        self._forgotten.add(test)
        self._passed.pop(test, None)

    @property
    def pending(self) -> int:
        return len(self._passed)

    def save(self) -> int:
        """Merge this run's changes into the file under its lock; how many
        passes were written."""
        if not self._passed and not self._forgotten:
            return 0
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with _locked(self.path.with_name(self.path.name + ".lock")):
            current = _read(self.path)
            for test in self._forgotten:
                current.pop(test, None)
            current.update(self._passed)
            payload = {
                "version": KEY_VERSION,
                "passes": {
                    t: {"key": r.key, "passed_at": r.passed_at, "run": r.run}
                    for t, r in sorted(current.items())
                },
            }
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, indent=1))
            Path(tmp).replace(self.path)
            self.records = current
        written = len(self._passed)
        self._passed.clear()
        self._forgotten.clear()
        return written


@contextlib.contextmanager
def _locked(lock_path: Path) -> Iterator[None]:
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


def _read(path: Path) -> dict[str, PassRecord]:
    """The cache's records; empty when absent, unreadable or of another
    version (an unreadable cache costs a re-run, never a wrong skip)."""
    try:
        raw = json.loads(path.read_text())
    except OSError, ValueError:
        return {}
    if not isinstance(raw, dict) or raw.get("version") != KEY_VERSION:
        return {}
    passes = raw.get("passes")
    if not isinstance(passes, dict):
        return {}
    out: dict[str, PassRecord] = {}
    for test, row in passes.items():
        if not isinstance(row, dict):
            continue
        key, when, run = row.get("key"), row.get("passed_at"), row.get("run")
        if isinstance(key, str) and isinstance(when, str) and isinstance(run, str):
            out[test] = PassRecord(key=key, passed_at=when, run=run)
    return out
