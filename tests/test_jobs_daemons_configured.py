"""Gate: every ``hyper jobs`` daemon takes its whole configuration as one ``Configured`` table.

``hyper jobs worker`` read its configuration as one ``WorkerSettings``
(``hyperdjango.command_config.Configured``: the ``[worker]`` table, a
``JOBS_WORKER_<FIELD>`` variable, the flag, ``--print-config``). Beside it the
monitor and the scheduler took loose flags: the monitor merged flag over
variable over file by hand for its liveness threshold (and documented the
flag as the footgun), and none of its retention knobs could be written in the
file at all. Both now take ``MonitorSettings`` / ``SchedulerSettings`` the way
the worker does -- the ``[monitor]`` and ``[scheduler]`` tables of
``COMMAND_TABLES`` -- and the liveness threshold is the deployment's one key.

Held here: each daemon command's parameters are the group's ``options`` and
exactly one ``Configured`` parameter whose class is its ``COMMAND_TABLES``
entry and whose table, environment prefix and default file are that table's.
A loose flag on a daemon fails.
"""

from __future__ import annotations

import inspect
import typing

from hyperdjango.command_config import Configured
from hyperdjango.jobs.commandline import JobsOptions
from hyperdjango.jobs.config import COMMAND_TABLES, DEFAULT_CONFIG_PATH, ENV_PREFIX
from hyperdjango.jobs.fleet import worker
from hyperdjango.jobs.monitor import monitor_command
from hyperdjango.jobs.scheduler import scheduler_command

DAEMONS = {"worker": worker, "monitor": monitor_command, "scheduler": scheduler_command}


def _configured(annotation: object) -> Configured | None:
    if typing.get_origin(annotation) is not typing.Annotated:
        return None
    return next((m for m in annotation.__metadata__ if isinstance(m, Configured)), None)


def test_every_daemon_parameter_is_a_configured_table() -> None:
    assert set(DAEMONS) == set(COMMAND_TABLES), (
        "every command table has a daemon and every daemon a table"
    )
    problems: list[str] = []
    for table, command in DAEMONS.items():
        hints = typing.get_type_hints(command, include_extras=True)
        for name in inspect.signature(command).parameters:
            annotation = hints[name]
            if annotation is JobsOptions:
                continue
            how = _configured(annotation)
            if how is None:
                problems.append(
                    f"hyper jobs {table}: parameter {name!r} is a loose flag, "
                    f"not a field of the [{table}] table"
                )
                continue
            cls = typing.get_args(annotation)[0]
            if cls is not COMMAND_TABLES[table]:
                problems.append(
                    f"hyper jobs {table}: configured as {cls.__name__}, not "
                    f"{COMMAND_TABLES[table].__name__}"
                )
            if (how.table, how.env_prefix, how.default_file) != (
                table,
                f"{ENV_PREFIX}_{table.upper()}",
                DEFAULT_CONFIG_PATH,
            ):
                problems.append(f"hyper jobs {table}: Configured is {how!r}")
    assert not problems, "\n".join(problems)
