"""A row's ``job_name`` never chooses what module a worker imports.

The worker resolves a row's dotted ``job_name`` through
:class:`~hyperdjango.jobs.pj.JobClassResolver`. A class the process has defined
resolves from the job registry (every ``Job`` subclass registers itself);
any other path is imported only when it lies in one of the worker's job
packages (``[worker] jobs`` / ``--jobs``) and is otherwise refused by name
-- WITHOUT importing it. Before this, the resolver ran ``pydoc.locate`` on
whatever text the row held, so anyone who could write a job row or a
schedule could make every worker import any module on its path.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from hyperdjango.command_config import CommandConfigError, Configured, build_config
from hyperdjango.jobs.config import ANY_IMPORTABLE_JOB, WorkerSettings
from hyperdjango.jobs.pj import Job, JobClassRefused, JobClassResolver
from hyperdjango.jobs.registry import registry


class RegisteredHere(Job):
    """Defined by this module, so registered when the module ran."""

    def task(self) -> None:
        return None


def _plant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, name: str) -> Path:
    """A module on sys.path that, when imported, leaves a marker file."""
    marker = tmp_path / f"{name}.imported"
    (tmp_path / f"{name}.py").write_text(
        "from pathlib import Path\n"
        "from hyperdjango.jobs.pj import Job\n"
        f"Path({str(marker)!r}).write_text('yes')\n\n"
        "class Planted(Job):\n"
        "    def task(self):\n"
        "        return None\n"
    )
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.delitem(sys.modules, name, raising=False)
    return marker


def test_every_job_subclass_registers_itself() -> None:
    assert registry.get(f"{__name__}.RegisteredHere") is RegisteredHere


def test_a_registered_class_resolves_with_no_packages_declared() -> None:
    resolver = JobClassResolver()
    assert resolver.resolve(f"{__name__}.RegisteredHere") is RegisteredHere


def test_a_path_outside_the_packages_is_refused_and_never_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = _plant(tmp_path, monkeypatch, "p5a_planted_outside")
    resolver = JobClassResolver(packages=("pyjobby_tests",))
    with pytest.raises(JobClassRefused) as refused:
        resolver.resolve("p5a_planted_outside.Planted")
    message = str(refused.value)
    assert "p5a_planted_outside.Planted" in message
    assert "[worker] jobs" in message and "--jobs" in message
    assert "pyjobby_tests" in message
    assert not marker.exists(), "the refused module was imported anyway"
    assert "p5a_planted_outside" not in sys.modules


def test_no_packages_declared_says_so() -> None:
    with pytest.raises(JobClassRefused, match="none declared"):
        JobClassResolver().resolve("os.path.join")


def test_a_path_inside_a_declared_package_is_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = _plant(tmp_path, monkeypatch, "p5a_planted_allowed")
    resolver = JobClassResolver(packages=("p5a_planted_allowed",))
    cls = resolver.resolve("p5a_planted_allowed.Planted")
    assert marker.exists()
    assert issubclass(cls, Job) and cls.__name__ == "Planted"
    registry.forget_module("p5a_planted_allowed")


def test_a_name_that_only_shares_a_prefix_is_not_inside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    marker = _plant(tmp_path, monkeypatch, "pyjobby_tests_lookalike")
    resolver = JobClassResolver(packages=("pyjobby_tests",))
    with pytest.raises(JobClassRefused):
        resolver.resolve("pyjobby_tests_lookalike.Planted")
    assert not marker.exists()


def test_an_allowed_path_that_is_not_a_job_is_still_refused() -> None:
    resolver = JobClassResolver(packages=("hyperdjango.jobs",))
    with pytest.raises(TypeError, match="not a Job subclass"):
        resolver.resolve("hyperdjango.jobs.pj.Worker")


# =============================================================================
# The opt-in back to "any importable path" (jobs = ["*"])
# =============================================================================


def test_the_wildcard_imports_a_path_no_package_declares(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``jobs = ["*"]`` is the original engine's ``pydoc.locate`` of whatever
    importable path a row names: the deployment opted in."""
    marker = _plant(tmp_path, monkeypatch, "p7_planted_anywhere")
    resolver = JobClassResolver(packages=(ANY_IMPORTABLE_JOB,))
    assert resolver.resolves_any_import
    cls = resolver.resolve("p7_planted_anywhere.Planted")
    assert marker.exists()
    assert issubclass(cls, Job) and cls.__name__ == "Planted"
    registry.forget_module("p7_planted_anywhere")


def test_the_wildcard_still_refuses_a_non_job_by_name() -> None:
    resolver = JobClassResolver(packages=(ANY_IMPORTABLE_JOB,))
    with pytest.raises(TypeError, match=r"pathlib\.PurePath is not a Job subclass"):
        resolver.resolve("pathlib.PurePath")
    with pytest.raises(FileNotFoundError, match="no_such_module_p7.Thing"):
        resolver.resolve("no_such_module_p7.Thing")


def test_the_default_stays_the_allowlist() -> None:
    assert WorkerSettings().jobs == ()
    assert not JobClassResolver().resolves_any_import
    with pytest.raises(JobClassRefused, match=r"jobs = \['\*'\]"):
        JobClassResolver().resolve("os.path.join")


@pytest.mark.parametrize(
    "packages",
    [(ANY_IMPORTABLE_JOB, "pyjobby_tests"), ("pyjobby_tests", ANY_IMPORTABLE_JOB)],
)
def test_the_wildcard_beside_a_package_is_refused(packages: tuple[str, ...]) -> None:
    with pytest.raises(ValueError, match="one or the other"):
        JobClassResolver(packages=packages)
    with pytest.raises(ValueError, match="one or the other"):
        WorkerSettings(jobs=packages)


def test_the_wildcard_named_twice_is_still_the_wildcard() -> None:
    assert JobClassResolver(packages=("*", "*")).resolves_any_import


def test_the_wildcard_reaches_a_worker_from_pyjobby_toml(tmp_path: Path) -> None:
    """The [worker] table, a JOBS_WORKER_JOBS value or --jobs: one
    declaration (hyperdjango.command_config)."""
    path = tmp_path / "jobs.toml"
    path.write_text('[worker]\njobs = ["*"]\n')
    settings = build_config(
        WorkerSettings,
        Configured(env_prefix="JOBS_WORKER", table="worker"),
        str(path),
        {},
    )
    assert settings.jobs == (ANY_IMPORTABLE_JOB,)
    path.write_text('[worker]\njobs = ["*", "myapp.jobs"]\n')
    with pytest.raises(CommandConfigError, match="one or the other"):
        build_config(
            WorkerSettings,
            Configured(env_prefix="JOBS_WORKER", table="worker"),
            str(path),
            {},
        )
