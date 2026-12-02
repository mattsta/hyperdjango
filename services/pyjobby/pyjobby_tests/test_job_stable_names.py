"""A job's name is its own, apart from the module that defines it.

A row carries its class's ``job_name``. With only a dotted path, moving or
renaming the module strands every queued row and every schedule naming the
old path: the class is still there, under a path no row says.
``@job(name=...)`` gives the class a name of its own, and the name is what
the enqueue writes. A worker imports its declared job packages at start, so
the classes register, and resolves a BARE name from the registry only -- a
row's text never chooses a module to import, the any-import wildcard
included. A name is one class's: a second class declaring it is refused when
it registers.

The point is tested end to end: a row enqueued while the class lived in one
module runs on a worker started after the class moved to another.
"""

from __future__ import annotations

import importlib
import sys
from pathlib import Path

import pytest
from hyperdjango.jobs import job
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.config import ANY_IMPORTABLE_JOB
from hyperdjango.jobs.pj import (
    Job,
    JobClassRefused,
    JobClassResolver,
    JobPackageImportFailed,
)
from hyperdjango.jobs.queue import job_name_of
from hyperdjango.jobs.registry import DuplicateJobName, registry

from .conftest import wait_for_job_state


@job(name="p5g_named_here")
class NamedHere(Job):
    """Declares a name; rows carry the name."""

    def task(self, x: int = 0) -> int:
        return x


class NamedHereChild(NamedHere):
    """A subclass of a named job is not that job: it keeps its own path."""


@job
class UnnamedHere(Job):
    def task(self) -> None:
        return None


@job(name="p5g_named_function")
async def named_function(x: int) -> int:
    return x * 2


def _plant_module(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, module: str, body: str
) -> Path:
    """A module on sys.path with ``body``; importing it leaves a marker."""
    marker = tmp_path / f"{module}.imported"
    (tmp_path / f"{module}.py").write_text(
        "from pathlib import Path\n"
        "from hyperdjango.jobs import job\n"
        "from hyperdjango.jobs.pj import Job\n"
        f"Path({str(marker)!r}).write_text('yes')\n\n" + body
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, module, raising=False)
    return marker


# =============================================================================
# The name is what a row carries
# =============================================================================


def test_a_named_class_registers_under_its_name() -> None:
    assert registry.resolve("p5g_named_here") is NamedHere
    assert registry.name_of(NamedHere) == "p5g_named_here"
    assert job_name_of(NamedHere) == "p5g_named_here"
    # the typed enqueue writes the name
    assert NamedHere.job_name == "p5g_named_here"


def test_a_class_without_a_name_keeps_its_dotted_path() -> None:
    assert job_name_of(UnnamedHere) == f"{__name__}.UnnamedHere"
    assert UnnamedHere.job_name == f"{__name__}.UnnamedHere"


def test_a_subclass_of_a_named_job_is_not_that_job() -> None:
    assert job_name_of(NamedHereChild) == f"{__name__}.NamedHereChild"
    assert registry.resolve("p5g_named_here") is NamedHere


def test_a_named_function_job_registers_under_its_name() -> None:
    assert registry.resolve("p5g_named_function") is named_function
    assert job_name_of(named_function) == "p5g_named_function"


def test_a_name_two_classes_declare_is_refused_by_name() -> None:
    with pytest.raises(DuplicateJobName) as refused:

        @job(name="p5g_named_here")
        class Impostor(Job):
            def task(self) -> None:
                return None

    message = str(refused.value)
    assert "p5g_named_here" in message
    assert f"{__name__}.NamedHere" in message and "Impostor" in message
    # the holder keeps the name
    assert registry.resolve("p5g_named_here") is NamedHere


@pytest.mark.parametrize(
    "bad", ["", "has.dot", "with/slash", "with space", "1leading_digit", "x" * 256]
)
def test_a_name_that_is_not_one_is_refused(bad: str) -> None:
    with pytest.raises(ValueError, match="job name"):

        @job(name=bad)
        class Misnamed(Job):
            def task(self) -> None:
                return None


def test_the_same_declaration_run_again_keeps_its_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``--reload`` re-runs the module: the new class takes its own name."""
    _plant_module(
        tmp_path,
        monkeypatch,
        "p5g_reloaded",
        "@job(name='p5g_reloaded_job')\n"
        "class Reloaded(Job):\n"
        "    def task(self):\n"
        "        return 1\n",
    )
    module = importlib.import_module("p5g_reloaded")
    first = registry.resolve("p5g_reloaded_job")
    importlib.reload(module)
    second = registry.resolve("p5g_reloaded_job")
    assert first is not second and second is module.Reloaded
    registry.forget_module("p5g_reloaded")
    assert registry.get("p5g_reloaded_job") is None


# =============================================================================
# A bare name resolves from the registry only
# =============================================================================


def test_a_registered_name_resolves_with_no_packages_declared() -> None:
    assert JobClassResolver().resolve("p5g_named_here") is NamedHere


@pytest.mark.parametrize("packages", [(), ("pyjobby_tests",), (ANY_IMPORTABLE_JOB,)])
def test_an_unregistered_name_is_refused_and_never_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, packages: tuple[str, ...]
) -> None:
    """Not even the wildcard imports a bare name: a top-level module of that
    name exists here and must not be imported."""
    marker = _plant_module(tmp_path, monkeypatch, "p5g_bare_module", "")
    with pytest.raises(JobClassRefused) as refused:
        JobClassResolver(packages=packages).resolve("p5g_bare_module")
    message = str(refused.value)
    assert "p5g_bare_module" in message and "[worker] jobs" in message
    assert not marker.exists(), "a bare name was imported"
    assert "p5g_bare_module" not in sys.modules


def test_the_declared_packages_are_imported_at_start_so_names_register(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = _plant_module(
        tmp_path,
        monkeypatch,
        "p5g_declares_a_name",
        "@job(name='p5g_declared_at_start')\n"
        "class DeclaredAtStart(Job):\n"
        "    def task(self):\n"
        "        return None\n",
    )
    resolver = JobClassResolver(packages=("p5g_declares_a_name",))
    with pytest.raises(JobClassRefused):
        resolver.resolve("p5g_declared_at_start")
    assert not marker.exists()

    resolver.import_declared()

    assert marker.exists()
    cls = resolver.resolve("p5g_declared_at_start")
    assert cls.__module__ == "p5g_declares_a_name"
    registry.forget_module("p5g_declares_a_name")


def test_a_declared_package_that_does_not_import_is_refused_by_name() -> None:
    resolver = JobClassResolver(packages=("p5g_no_such_package",))
    with pytest.raises(JobPackageImportFailed, match="p5g_no_such_package"):
        resolver.import_declared()


def test_the_wildcard_imports_nothing_at_start() -> None:
    JobClassResolver(packages=(ANY_IMPORTABLE_JOB,)).import_declared()


# =============================================================================
# The point: a queued row survives its class moving
# =============================================================================

_MOVING_BODY = (
    "@job(name='p5g_moving_job')\n"
    "class Moving(Job):\n"
    "    async def task(self, x: int) -> dict:\n"
    "        return {'module': __name__, 'x': x}\n"
)


@pytest.mark.asyncio
async def test_a_row_enqueued_before_its_module_moved_still_runs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    live_worker,
    unique_queue: str,
    db_pool,
) -> None:
    """Enqueued from ``p5g_jobs_before``; the module then moves to
    ``p5g_jobs_after`` (the old one gone from disk, the process and the
    registry); a worker started after the move, declaring only the new
    module, runs the queued row from it."""
    before_dir = tmp_path / "before"
    after_dir = tmp_path / "after"
    before_dir.mkdir()
    after_dir.mkdir()
    _plant_module(before_dir, monkeypatch, "p5g_jobs_before", _MOVING_BODY)
    before = importlib.import_module("p5g_jobs_before")

    job_id = await before.Moving.enqueue(JobClient(db_pool), queue=unique_queue, x=7)
    row = await db_pool.query_one("SELECT job_name FROM jorb WHERE id = $1", job_id)
    assert row["job_name"] == "p5g_moving_job"

    # the move: the old module leaves the disk, the process and the registry
    (before_dir / "p5g_jobs_before.py").unlink()
    registry.forget_module("p5g_jobs_before")
    monkeypatch.delitem(sys.modules, "p5g_jobs_before")
    assert registry.get("p5g_moving_job") is None
    after_marker = _plant_module(after_dir, monkeypatch, "p5g_jobs_after", _MOVING_BODY)
    assert not after_marker.exists()

    try:
        await live_worker(job_packages=("p5g_jobs_after", "pyjobby_tests"))
        # the worker imported its declared module at start
        assert after_marker.exists()
        finished = await wait_for_job_state(db_pool, job_id, ("finished",), timeout=20)
        assert finished["result"] == {"module": "p5g_jobs_after", "x": 7}
    finally:
        registry.forget_module("p5g_jobs_after")
