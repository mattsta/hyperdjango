"""The runner's half of change-driven selection: flags, candidates, the pass
cache's reads and writes.

``hyper-test --affected [BASE]`` asks :mod:`hyperdjango.testkit.affected`
which of the discovered test files the change since ``BASE`` reaches, then
skips each one whose inputs are unchanged since its last pass
(:mod:`hyperdjango.testkit.passcache`; ``--no-cache`` runs them anyway). Every
run that is not nested inside another records its passes, so the cache warms
from milestone full runs as much as from iteration.

``BASE``: ``--affected=<rev>``, or ``--affected <rev>`` when the word after the
flag names a commit; otherwise, off the trunk (``next``), the merge-base of the
trunk and HEAD, and on the trunk ``HEAD~1`` — in both cases plus every
uncommitted and untracked change in the working tree.

Two environment overrides exist for the runner's own tests:
``HYPER_TEST_AFFECTED_ROOT`` (the repository the graph is built from and the
diff taken in; default the project) and ``HYPER_TEST_PASS_CACHE`` (the cache
file; naming one also enables recording inside a nested run).
"""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path

from hyperdjango.testkit.affected import (
    AffectedError,
    ChangeSet,
    Chosen,
    Json,
    RepoGraph,
    Selection,
    changed_paths,
    default_base,
    explicit_base,
    is_commit,
    select,
)
from hyperdjango.testkit.hostlanes import HELD_ENV
from hyperdjango.testkit.passcache import (
    PASS_CACHE_RELPATH,
    KeyContext,
    PassCache,
    input_key,
    key_context,
    native_extension_path,
)

AFFECTED_FLAG = "--affected"
NO_CACHE_FLAG = "--no-cache"
GENTLE_FLAG = "--gentle"

#: The repository the graph is built from and the diff is taken in.
AFFECTED_ROOT_ENV = "HYPER_TEST_AFFECTED_ROOT"

#: The pass cache file; naming one enables recording in a nested run too.
PASS_CACHE_ENV = "HYPER_TEST_PASS_CACHE"


@dataclass(frozen=True, slots=True)
class AffectedArgs:
    """What the change-driven flags asked for, and the arguments left."""

    affected: bool
    base_rev: str
    no_cache: bool
    gentle: bool
    rest: tuple[str, ...]


def parse_affected_args(raw_args: Sequence[str], root: Path) -> AffectedArgs:
    """Read ``--affected[=REV]``, ``--affected REV``, ``--no-cache`` and
    ``--gentle`` out of the arguments.

    The word after a bare ``--affected`` is taken as its base only when it
    names a commit, so ``hyper-test --affected rest`` still filters by the
    pattern ``rest``.
    """
    affected = False
    base = ""
    rest: list[str] = []
    skip_next = False
    for i, arg in enumerate(raw_args):
        if skip_next:
            skip_next = False
            continue
        if arg == AFFECTED_FLAG:
            affected = True
            following = raw_args[i + 1] if i + 1 < len(raw_args) else ""
            if (
                following
                and not following.startswith("-")
                and is_commit(root, following)
            ):
                base = following
                skip_next = True
            continue
        if arg.startswith(AFFECTED_FLAG + "="):
            affected = True
            base = arg.split("=", 1)[1].strip()
            continue
        rest.append(arg)
    return AffectedArgs(
        affected=affected,
        base_rev=base,
        no_cache=NO_CACHE_FLAG in rest,
        gentle=GENTLE_FLAG in rest,
        rest=tuple(rest),
    )


def affected_root(project_dir: Path) -> Path:
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(AFFECTED_ROOT_ENV, "").strip()
    return Path(raw).resolve() if raw else project_dir.resolve()


def pass_cache_path(project_dir: Path) -> Path:
    # env-boundary: suite-local runner knob, not a framework setting.
    raw = os.environ.get(PASS_CACHE_ENV, "").strip()
    return Path(raw) if raw else project_dir / PASS_CACHE_RELPATH


def recording_enabled() -> bool:
    """Whether this run writes its passes: not when nested inside another
    run's lane (its files are the parent's stubs), unless a cache is named."""
    # env-boundary: suite-local runner knobs, not framework settings.
    return bool(os.environ.get(PASS_CACHE_ENV, "").strip()) or not os.environ.get(
        HELD_ENV
    )


@dataclass(frozen=True, slots=True)
class Candidate:
    """One runnable file: the name its result carries, and its path in the
    graph (``""`` when it lies outside the graph's repository)."""

    job: str
    path: str


def candidate_path(file: Path, root: Path) -> str:
    """``file`` relative to ``root``, or "" when it is not under it."""
    try:
        return file.resolve().relative_to(root).as_posix()
    except ValueError:
        return ""


@dataclass(frozen=True, slots=True)
class Skipped:
    """A selected file not run: its inputs equal those of its last pass."""

    job: str
    path: str
    passed_at: str
    run: str


@dataclass(slots=True)
class RunSelection:
    """What ``--affected`` chose, what it skipped, and every key computed."""

    root: Path
    graph: RepoGraph
    context: KeyContext
    changes: ChangeSet | None = None
    selection: Selection | None = None
    chosen: dict[str, Chosen] = field(default_factory=dict)
    outside: list[str] = field(default_factory=list)
    skipped: list[Skipped] = field(default_factory=list)
    keys: dict[str, str] = field(default_factory=dict)
    paths: dict[str, str] = field(default_factory=dict)
    considered: int = 0
    graph_ms: float = 0.0
    keys_ms: float = 0.0

    @staticmethod
    def build(project_dir: Path) -> RunSelection:
        root = affected_root(project_dir)
        started = time.perf_counter()
        graph = RepoGraph.build(root)
        return RunSelection(
            root=root,
            graph=graph,
            context=key_context(project_dir),
            graph_ms=(time.perf_counter() - started) * 1000,
        )

    def take_changes(self, base_rev: str) -> ChangeSet:
        base = (
            explicit_base(self.root, base_rev) if base_rev else default_base(self.root)
        )
        self.changes = changed_paths(self.root, base)
        return self.changes

    def new_test_stems(self, scripts_dir: Path) -> list[str]:
        """Stems of changed test files in ``scripts_dir`` — the untracked ones
        among them are run only when named, so they are named."""
        if self.changes is None:
            return []
        rel = candidate_path(scripts_dir, self.root)
        stems: list[str] = []
        for path in self.changes.paths:
            head, _, name = path.rpartition("/")
            if head == rel and name.startswith("test_") and name.endswith(".py"):
                stems.append(name[:-3])
        return stems

    def choose(self, candidates: Sequence[Candidate]) -> frozenset[str]:
        """The jobs the change set reaches; a file outside the graph is
        always chosen (nothing can say it is unaffected)."""
        if self.changes is None:
            raise AffectedError("choose() needs take_changes() first")
        self.considered = len(candidates)
        in_graph = [c for c in candidates if c.path and c.path in self.graph.files]
        self.selection = select(self.graph, self.changes, [c.path for c in in_graph])
        by_path = {c.path: c for c in in_graph}
        for chosen in self.selection.chosen:
            self.chosen[by_path[chosen.test].job] = chosen
        self.outside = sorted(
            c.job for c in candidates if not c.path or c.path not in self.graph.files
        )
        return frozenset([*self.chosen, *self.outside])

    def compute_keys(self, candidates: Sequence[Candidate]) -> None:
        """The pass-cache key of every candidate in the graph, now — before
        anything runs, so a file edited mid-run is never recorded as passing
        against inputs it did not run with."""
        started = time.perf_counter()
        for c in candidates:
            if c.path and c.path in self.graph.files:
                self.keys[c.job] = input_key(self.graph.inputs(c.path), self.context)
                self.paths[c.job] = c.path
        self.keys_ms += (time.perf_counter() - started) * 1000

    def skip_passed(self, jobs: Sequence[str], cache: PassCache) -> frozenset[str]:
        """The jobs among ``jobs`` that still have to run; the rest are
        recorded as skipped."""
        run: list[str] = []
        for job in jobs:
            key = self.keys.get(job)
            record = cache.lookup(job, key) if key is not None else None
            if record is None:
                run.append(job)
            else:
                self.skipped.append(
                    Skipped(
                        job=job,
                        path=self.paths[job],
                        passed_at=record.passed_at,
                        run=record.run,
                    )
                )
        return frozenset(run)

    def native_stale(self, project_dir: Path) -> bool:
        """Whether a changed native source is newer than the extension the
        children load (the change is not in the build yet)."""
        if self.selection is None or not self.selection.native_changed:
            return False
        extension = native_extension_path(project_dir, self.context.native_build)
        try:
            built = extension.stat().st_mtime
        except OSError:
            return True
        assert self.changes is not None
        for path in self.changes.paths:
            if path.startswith("zig/"):
                try:
                    if (self.root / path).stat().st_mtime > built:
                        return True
                except OSError:
                    continue
        return False

    def to_json(self) -> Json:
        changes = self.changes
        selection = self.selection
        return {
            "root": str(self.root),
            "base": "" if changes is None else changes.base.rev,
            "base_sha": "" if changes is None else changes.base.sha,
            "base_rule": "" if changes is None else changes.base.rule,
            "changed": [] if changes is None else list(changes.paths),
            "considered": self.considered,
            "selected": [
                {"test": job, "path": c.test, "reason": c.reason, "via": c.via}
                for job, c in sorted(self.chosen.items())
            ],
            "outside_graph": list(self.outside),
            "skipped_unchanged": [
                {"test": s.job, "path": s.path, "passed_at": s.passed_at, "run": s.run}
                for s in self.skipped
            ],
            "unreached": [] if selection is None else list(selection.unreached),
            "native_changed": False if selection is None else selection.native_changed,
            "global_changed": []
            if selection is None
            else list(selection.global_changed),
            "graph_ms": round(self.graph_ms, 1),
            "keys_ms": round(self.keys_ms, 1),
            "context": self.context.describe(),
        }
