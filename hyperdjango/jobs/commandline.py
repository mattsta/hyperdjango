"""The ``hyper jobs`` command group: the options every jobs command
takes, and the one answer every one of them gives a missing schema.

Every jobs surface an operator runs is a ``hyper jobs ...`` command on
the platform's command framework (:mod:`hyperdjango.commands`): the operator
verbs, the worker fleet, the scheduler, the monitor, the standalone servers
and the benchmarks. The platform's
``hyperdjango.commands.PLATFORM_COMMAND_GROUPS`` names
:mod:`hyperdjango.jobs.commands`, whose ``COMMAND_MODULES`` are the modules
that declare them; ``hyper jobs --help`` lists every command, and the command
reference in ``docs/cli.md`` is generated from the same registry.

THE GROUP'S OPTIONS ARE ONE DECLARATION. ``-c/--config`` and
``--database`` mean the same thing to every command -- the deployment's
configuration file and the database it runs on -- so they are declared once,
here, and accepted before the command's words or after them::

    hyper jobs -c prod.toml --database "$URL" jobs list
    hyper jobs jobs list -c prod.toml

A file NAMED with ``-c`` must exist; without one, ``./jobs.toml`` is read
when it exists and the ``JOBS_*`` environment and the defaults otherwise.
That is one rule for every process (it used to be four: the worker required a
file, the scheduler read none by default, the admin CLI read the default path
when present, the monitor something else).

A MISSING SCHEMA IS ANSWERED ONCE. Every command opens a connection and
queries a table, column or function ``hyper setup`` creates. When one is
absent the driver raises from deep inside a query and the operator would read
a traceback whose last line is ``column "job_threads" does not exist`` --
true, and useless: it names a column nobody asked for, does not say the schema
is out of date, and does not name the command that fixes it. The group's
``on_error`` (:func:`answer_schema_error`) turns it into that answer for every
command, including one added later, which cannot forget to opt in. A
missing-object error is recognised by its SQLSTATE
(``schema.is_schema_error``); every other error keeps its own report.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from hyperdjango.commands import Option, command_group
from hyperdjango.db import DatabaseError
from hyperdjango.termout import DatabaseProblem, fail

from . import db, schema
from .config import DEFAULT_CONFIG_PATH, JobsConfig, load_deployment_config

#: The group every jobs command is under: ``hyper jobs <words>``.
GROUP = "jobs"


@dataclass(frozen=True, slots=True)
class JobsOptions:
    """The deployment a ``hyper jobs`` command runs against.

    ``config`` None means "not named": the default path is read when it
    exists. ``database`` (``--database``, the platform CLI's one spelling)
    None means the jobs database :meth:`jobs_database_url` resolves.
    """

    config: Annotated[
        str | None,
        Option(
            f"Config file path (default {DEFAULT_CONFIG_PATH}, when it exists): "
            "priority_ceiling, liveness_grace_seconds, app_version, "
            "snapshot_interval_seconds, [db_params] (connection "
            "parameters) and [worker] (what `hyper jobs worker` runs: "
            "--print-config shows it); the JOBS_* environment variables "
            "override it. A file named here must exist.",
            short="c",
        ),
    ] = None
    database: Annotated[
        str | None,
        Option(
            "PostgreSQL URL of the jobs database, used as given. Defaults to "
            "the JOB_ENGINE_DATABASE_URL setting (HYPER_JOB_ENGINE_DATABASE_URL), else the "
            "platform's database (HYPER_DATABASE_URL / DATABASE_URL / the PG* "
            "set), with the config file's [db_params] merged in"
        ),
    ] = None

    @property
    def config_path(self) -> str:
        """The file this run reads: the one named, else the default path."""
        return self.config if self.config is not None else DEFAULT_CONFIG_PATH

    @property
    def config_named(self) -> bool:
        """Whether the operator named the file (which then must exist)."""
        return self.config is not None

    def jobs_database_url(self, config: JobsConfig | None = None) -> str:
        """The database this run uses (``db.jobs_database_url``):
        ``--database``, else the ``JOB_ENGINE_DATABASE_URL`` setting, else the
        platform's -- with ``[db_params]`` merged into either but the flag.
        The setting is the one an application's ``JobQueue`` reads, so a
        command and the application it serves never split across two
        databases.
        ``config`` is the deployment config when the command already loaded
        it; otherwise it is loaded here (only when no flag was given), and a
        file that cannot be used is the ``ConfigError`` naming it."""
        if self.database:
            return self.database
        if config is None:
            config = load_deployment_config(self.config_path, named=self.config_named)
        return db.jobs_database_url(None, config.db_params)


def answer_schema_error(exc: Exception) -> None:
    """The group's ``on_error``: a missing or stale schema, named with its
    remedy, exit 1; any other exception is left to its own report."""
    if schema.is_schema_error(exc):
        said = (
            exc.operator_message("The database schema is missing or out of date")
            if isinstance(exc, DatabaseError)
            else f"The database schema is missing or out of date: {exc}"
        )
        fail(
            said,
            f"Install it ({schema.SETUP_REMEDY}), then confirm with "
            "`hyper jobs doctor`.",
            problem=DatabaseProblem,
        )


# Its help is PLATFORM_COMMAND_GROUPS["jobs"]'s, the one `hyper --help` shows.
command_group(
    GROUP,
    options=JobsOptions,
    on_error=answer_schema_error,
)
