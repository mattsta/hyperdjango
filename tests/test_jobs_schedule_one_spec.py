"""Gate: a schedule is declared one way, ``ScheduleSpec``, on every surface.

A schedule was declared four ways with four subsets of its options: code
(``JobQueue.schedule``) had no priority or capability, the front's form no
arguments, capability, timezone or DAG target, the CLI no tenant, and
``AdminAPI.create_schedule`` took the union as loose keywords. And one value
had two names: a DAG run's input is ``params`` everywhere a run is started
(``@dag(params=)``, ``trigger_dag``, a backfill, ``dags trigger --params``)
but ``kwargs`` on a DAG schedule.

Now ``hyperdjango.jobs.schedule_spec.ScheduleSpec`` is the shape: every
surface builds it and ``AdminAPI.create_schedule(spec, *, created_by)``
takes it; a DAG target's input is ``params`` and a job's ``kwargs``, each
refusing the other.

Held here: each surface can set every spec field (``COVERS`` maps a surface's
spelling of a field that is not literally the field: the target, the
tenant, the enabled switch, the queue a JobQueue is); the create verb's
signature; the old ``DeclaredSchedule`` gone; ``params``/``kwargs`` refused
across targets; positional arguments taken by code and the CLI alike
(``args``, bound by ``queue.named_arguments`` -- the CLI over the class a
worker resolves); the page's form has its ``kwargs`` / ``params`` inputs.
"""

from __future__ import annotations

import dataclasses
import inspect
import sys
from pathlib import Path

import pytest

from hyperdjango.jobs import cli as jobs_cli
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.jobs.schedule_spec import ScheduleSpec
from hyperdjango.jobs.web_admin import ScheduleIn

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

SPEC_FIELDS = frozenset(f.name for f in dataclasses.fields(ScheduleSpec))

#: How each surface spells a spec field that is not literally the field.
COVERS: dict[str, dict[str, frozenset[str]]] = {
    "JobQueue.schedule": {
        # the target is a Job / async function / @dag, its name derived
        "job_name": frozenset({"target"}),
        "dag_name": frozenset({"target"}),
        # the queue is the JobQueue's own
        "queue": frozenset({"self"}),
        # whether a declared schedule is enabled is operational state: an
        # operator disabling it, the engine disabling it -- a declaration in
        # code never sets it (and a sync never re-enables one)
        "enabled": frozenset({"self"}),
    },
    "ScheduleIn": {
        "tenant": frozenset({"tenant_kind", "tenant_id"}),
    },
    "schedules add": {
        # the positional target, a DAG with --dag
        "job_name": frozenset({"job_name"}),
        "dag_name": frozenset({"dag"}),
        "tenant": frozenset({"tenant_kind", "tenant_id"}),
        "enabled": frozenset({"disabled"}),
    },
}


def _covered(surface: str, names: frozenset[str]) -> list[str]:
    spelled = COVERS[surface]
    return sorted(
        field
        for field in SPEC_FIELDS
        if field not in names and not (spelled.get(field, frozenset()) & names)
    )


def test_code_declares_every_option() -> None:
    names = frozenset(inspect.signature(JobQueue.schedule).parameters)
    assert not _covered("JobQueue.schedule", names), _covered(
        "JobQueue.schedule", names
    )


def test_the_front_declares_every_option() -> None:
    names = frozenset(ScheduleIn.__dhi_field_names__)
    assert not _covered("ScheduleIn", names), _covered("ScheduleIn", names)


def test_the_cli_declares_every_option() -> None:
    names = frozenset(inspect.signature(jobs_cli.schedule_add).parameters)
    assert not _covered("schedules add", names), _covered("schedules add", names)


def test_the_create_verb_takes_the_spec() -> None:
    parameters = inspect.signature(AdminAPI.create_schedule).parameters
    assert list(parameters) == ["self", "spec", "created_by"], list(parameters)
    assert parameters["created_by"].kind is inspect.Parameter.KEYWORD_ONLY


def test_a_dag_run_takes_params_and_a_job_kwargs() -> None:
    with pytest.raises(ValueError, match="params="):
        ScheduleSpec(
            name="d", dag_name="etl.nightly", cron="0 2 * * *", kwargs={"a": 1}
        )
    with pytest.raises(ValueError, match="kwargs="):
        ScheduleSpec(name="j", job_name="m.J", cron="0 2 * * *", params={"a": 1})
    dag = ScheduleSpec(
        name="d", dag_name="etl.nightly", cron="0 2 * * *", params={"a": 1}
    )
    assert dag.arguments == {"a": 1}


def test_the_old_declaration_is_gone() -> None:
    offenders: list[str] = []
    for tree in ("hyperdjango", "services/pyjobby"):
        for pattern in ("*.py", "*.md"):
            for path in shipped(ROOT / tree, pattern):
                text = read_source(path)
                if text is not None and "DeclaredSchedule" in text:
                    offenders.append(path.relative_to(ROOT).as_posix())
    assert not offenders, "a schedule is a ScheduleSpec: " + ", ".join(offenders)


#: The surfaces that take a job's arguments by POSITION, each bound to names
#: by the one binding (``queue.named_arguments``) over the job's class.
POSITIONAL_SURFACES: dict[str, Path] = {
    "JobQueue.schedule": ROOT / "hyperdjango" / "jobs" / "queue.py",
    "schedules add": ROOT / "hyperdjango" / "jobs" / "cli.py",
}
SCHEDULES_PAGE = ROOT / "hyperdjango" / "jobs" / "templates" / "schedules.html"


def test_positions_are_taken_where_code_takes_them() -> None:
    assert "args" in inspect.signature(JobQueue.schedule).parameters
    assert "args" in inspect.signature(jobs_cli.schedule_add).parameters
    for surface, path in POSITIONAL_SURFACES.items():
        text = read_source(path)
        assert text is not None and "named_arguments(" in text, (
            f"{surface} binds positions with queue.named_arguments"
        )


def test_the_page_form_takes_the_arguments() -> None:
    text = read_source(SCHEDULES_PAGE)
    assert text is not None
    missing = [field for field in ("kwargs", "params") if f'name="{field}"' not in text]
    assert not missing, f"the schedule form has no input for {missing}"
