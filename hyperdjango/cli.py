"""
HyperDjango CLI — the `hyper` command.

Usage:
    hyper new myapp          # Scaffold a new project
    hyper run                # Start dev server
    hyper run --prod         # Production mode
    hyper routes             # List all routes
    hyper check              # Check feature availability
"""

import argparse
import asyncio
import code
import contextlib
import getpass
import inspect
import math
import os
import re
import readline  # noqa: F401 — enables arrow keys/history in REPL
import shutil
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import (
    parse_qsl,
    quote,
    unquote,
    urlencode,
    urlsplit,
)

import hyperdjango
from hyperdjango import graphorder
from hyperdjango._native_variant import NATIVE_MODULE, build_command
from hyperdjango.appload import (
    DEFAULT_APP_VARIABLE,
    DEFAULT_SEED_FUNCTION,
    BadImportPath,
    NotAHyperApp,
    NotCallable,
    load_app,
    load_callable,
    split_import_path,
)
from hyperdjango.cliflags import (
    BUILTIN_COMMANDS,
    add_json_flag,
    add_yes_flag,
    confirm_destructive,
)
from hyperdjango.conf import (
    SettingNotConfigured,
    SettingsError,
    get_setting,
    resolve_database_url,
    split_search_path,
    unsplit_url,
)
from hyperdjango.digits import ascii_digits
from hyperdjango.graphorder import GraphCycle
from hyperdjango.immortal_compat import immortal
from hyperdjango.logging import logger
from hyperdjango.procsignal import process_alive
from hyperdjango.runtime_files import (
    clear_pid,
    live_pid,
    prepared,
    server_log_path,
    signal_recorded,
    write_pid,
)
from hyperdjango.setup_progress import SetupProgress
lazy from hyperdjango import tachyon
lazy from hyperdjango.commands import (
    PLATFORM_COMMAND_GROUPS,
    command_module_failures,
    discover_entry_point_commands,
    echo_json,
    import_command_module,
    list_commands,
)
lazy from hyperdjango.db import OperationalError
lazy from hyperdjango.provisioning import provisioning
lazy from hyperdjango.services_registry import SERVICES
lazy from hyperdjango.services_runner import dispatch as dispatch_services
lazy from hyperdjango.services_systemd import dispatch as dispatch_systemd
lazy from hyperdjango.services_systemd import (
    load_service_environment,
    service_environment_files,
)
lazy from hyperdjango.termout import print_table

# NOTE: heavy subsystem imports (auth, database, fixtures, migrations,
# staticfiles) are intentionally NOT imported at module level. Importing
# hyperdjango.auth alone costs ~77ms and the whole set ~105ms — paid on EVERY
# `hyper version` / `hyper --help` / `hyper doctor` invocation, none of which
# touch a database. They are imported lazily inside the subcommands that use
# them so the common, DB-free commands start fast. Verify with:
#   python -X importtime -c "import hyperdjango.cli"
#
# The same deferral is what keeps this module importable when the compiled
# extension is missing, which is the ONE documented exception to imports-at-top
# in this file. Most of those subsystems reach _hyperdjango_native, so a
# module-scope import of any of them turned a fresh checkout with nothing built
# into an eight-frame ImportError traceback raised before argparse — from
# `hyper version`, from `hyper --help`, and from the `hyper doctor --category
# build` whose whole job is to report that the extension is not built. Nothing
# imported at the top of this file may reach the extension.

if TYPE_CHECKING:
    # Named only in annotations: importing the application reaches the
    # extension (see the note above).
    from hyperdjango.app import HyperApp
    from hyperdjango.database import Database

_VARCHAR_TYPE_NAMES = frozenset({"varchar", "bpchar"})


def main():
    """The `hyper` entry point, with one handler for a missing extension.

    HyperDjango has no interpreted fallback, so a command that needs the
    compiled layer cannot run without it. What it can do is say so: the
    subsystem imports are deferred into the subcommands (see the note at the
    top of this module), so every command reaches this handler, and a missing
    extension becomes the build command and the diagnosis command instead of an
    eight-frame traceback out of an import nobody asked for.
    """
    try:
        return _dispatch()
    except SettingNotConfigured as exc:
        # A secret the command needs is not configured — importing an app
        # whose SessionAuth is built at import, on a fresh checkout. The
        # refusal is written to be acted on (which variable, how to rotate,
        # the development switch); a traceback in front of it only buries it.
        logger.error("{msg}", msg=str(exc))
        sys.exit(1)
    except ImportError as exc:
        if exc.name != NATIVE_MODULE:
            raise
        logger.error(
            "the native extension is not built — HyperDjango has no fallback "
            "path.\n    Build it:   {build}\n    Diagnose:   uv run hyper "
            "doctor --category build\n    (import error: {error})",
            build=build_command(),
            error=exc,
        )
        sys.exit(2)


def build_parser() -> tuple[argparse.ArgumentParser, frozenset[str]]:
    """The ``hyper`` argument parser and the names of its built-in commands
    (a leading token that is none of them is a ``@command`` group's). Every
    leaf that answers in JSON declares ``--json`` itself
    (:func:`hyperdjango.cliflags.add_json_flag`), and every other option is
    declared on its verb too (shared through parent parsers): no group parser
    declares an option, so every option follows the verb."""
    parser = argparse.ArgumentParser(
        prog="hyper",
        description="HyperDjango — hypermodern web framework",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    subparsers = parser.add_subparsers(dest="command")

    # hyper new
    new_parser = subparsers.add_parser("new", help="Create a new project")
    new_parser.add_argument("name", help="Project name")
    new_parser.add_argument(
        "--with-db", action="store_true", help="Include database setup"
    )
    new_parser.add_argument(
        "--with-auth", action="store_true", help="Include auth (sessions, login)"
    )
    new_parser.add_argument(
        "--with-admin", action="store_true", help="Include admin interface"
    )
    new_parser.add_argument(
        "--full", action="store_true", help="Include everything (db + auth + admin)"
    )

    # hyper run
    run_parser = subparsers.add_parser("run", help="Start the dev server")
    # default=None so an unspecified flag falls through to the HOST/PORT setting
    # (HYPER_HOST/HYPER_PORT env or Django settings); app.run() applies the
    # 127.0.0.1:8000 literal fallback. An explicit flag still wins.
    run_parser.add_argument(
        "--host", default=None, help="Host to bind (default: HOST setting or 127.0.0.1)"
    )
    run_parser.add_argument(
        "--port",
        type=int,
        default=None,
        help="Port to bind (default: PORT setting or 8000)",
    )
    run_parser.add_argument("--prod", action="store_true", help="Production mode")
    run_parser.add_argument(
        "--app", default="app:app", help="App import path (module:variable)"
    )

    # hyper release
    release_parser = subparsers.add_parser(
        "release",
        help="Mint the next release stamp (UTC-ms version, forward-only)",
    )
    release_parser.add_argument(
        "--apply",
        action="store_true",
        help="write the minted stamp into pyproject.toml [project] version",
    )
    release_parser.add_argument(
        "--pyproject",
        default="pyproject.toml",
        help="path to the pyproject.toml to read the previous version from "
        "(and rewrite with --apply)",
    )

    # hyper routes
    routes_parser = subparsers.add_parser("routes", help="List all routes")
    routes_parser.add_argument(
        "--app", default="app:app", help="App import path (module:variable)"
    )
    routes_parser.add_argument(
        "--format",
        choices=("tabular", "stacked", "json"),
        default="tabular",
        help="Output format (default: tabular)",
    )
    routes_parser.add_argument(
        "--prefix", default=None, help="Only show routes whose pattern starts with this"
    )
    routes_parser.add_argument(
        "--unsorted",
        action="store_true",
        help="Preserve registration order (default: sorted by pattern)",
    )

    # hyper doctor
    doctor_parser = subparsers.add_parser("doctor", help="Diagnose platform health")
    doctor_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    doctor_parser.add_argument(
        "--no-db", action="store_true", help="Skip database checks"
    )
    add_json_flag(doctor_parser)
    doctor_parser.add_argument("--ci", action="store_true", help="CI-friendly output")
    doctor_parser.add_argument(
        "--verbose", action="store_true", help="Show all details"
    )
    doctor_parser.add_argument("--category", default=None, help="Run only one category")
    doctor_parser.add_argument(
        "--list",
        action="store_true",
        help="List every registered check (category, name, what it answers, "
        "what its WARN/FAIL means) instead of running them; with --json, as JSON",
    )
    doctor_parser.add_argument(
        "--opt",
        action="append",
        default=[],
        metavar="CATEGORY.NAME=VALUE",
        help="Set a plugin's declared doctor option for this run (repeatable), "
        "e.g. --opt jobs.max_depth=50000",
    )
    doctor_parser.add_argument(
        "--app",
        default=None,
        help="Import this application first (module:app): the checks see what "
        "its import loads — its site config's secrets — and the checks it "
        "registered with @app.doctor_check run with the platform's",
    )

    # hyper createsuperuser
    su_parser = subparsers.add_parser("createsuperuser", help="Create a superuser")
    su_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    su_parser.add_argument("--username", default=None, help="Username (skip prompt)")
    su_parser.add_argument("--email", default=None, help="Email (skip prompt)")
    su_parser.add_argument(
        "--noinput",
        action="store_true",
        help="Non-interactive mode (requires --username and password via env)",
    )

    # hyper makemigrations
    mm_parser = subparsers.add_parser(
        "makemigrations", help="Generate migration from model changes"
    )
    mm_parser.add_argument("--name", default="auto", help="Migration name")
    mm_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    mm_parser.add_argument(
        "--app", default=None, help="App import path to load models (module:variable)"
    )
    mm_parser.add_argument(
        "--dry-run", action="store_true", help="Show SQL without writing file"
    )
    mm_parser.add_argument("--dir", default="migrations", help="Migrations directory")

    # hyper migrate
    mig_parser = subparsers.add_parser("migrate", help="Apply pending migrations")
    mig_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    mig_parser.add_argument(
        "--app", default=None, help="App import path to load models"
    )
    mig_parser.add_argument(
        "--fake", default=None, help="Mark migration as applied without executing"
    )
    mig_parser.add_argument(
        "--dry-run", action="store_true", help="Show SQL without applying"
    )
    mig_parser.add_argument("--dir", default="migrations", help="Migrations directory")

    # hyper showmigrations
    sm_parser = subparsers.add_parser(
        "showmigrations", help="List migrations with applied status"
    )
    sm_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    sm_parser.add_argument("--dir", default="migrations", help="Migrations directory")

    # hyper rollback
    rb_parser = subparsers.add_parser("rollback", help="Rollback most recent migration")
    rb_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    rb_parser.add_argument(
        "--target", default=None, help="Rollback to this migration (exclusive)"
    )
    rb_parser.add_argument("--dir", default="migrations", help="Migrations directory")

    # hyper db <subcommand>
    db_parser = subparsers.add_parser("db", help="Database management commands")
    db_subs = db_parser.add_subparsers(dest="db_command")

    db_verify = db_subs.add_parser("verify", help="Verify models match live DB schema")
    db_verify.add_argument("--database", default=None, help="Database URL")
    db_verify.add_argument("--app", default=None, help="App import path")

    db_snapshot = db_subs.add_parser("snapshot", help="Save current schema snapshot")
    db_snapshot.add_argument("--database", default=None, help="Database URL")
    db_snapshot.add_argument("--dir", default="migrations", help="Migrations directory")

    # hyper db doctor — layered PostgreSQL environment diagnosis
    db_doctor_parser = db_subs.add_parser(
        "doctor",
        help="Diagnose the PostgreSQL environment (connectivity, auth, "
        "privileges, extensions, capacity) with exact remediation",
    )
    db_doctor_parser.add_argument("--database", default=None, help="Database URL")

    # hyper db extensions { list | ensure }
    db_ext = db_subs.add_parser(
        "extensions",
        help="Manage required PostgreSQL extensions (pgvector, pg_trgm, ...)",
    )
    db_ext_subs = db_ext.add_subparsers(dest="ext_command")
    db_ext_subs.add_parser("list", help="Print the declared extension registry")
    db_ext_ensure = db_ext_subs.add_parser(
        "ensure", help="CREATE EXTENSION IF NOT EXISTS for each declared extension"
    )
    db_ext_ensure.add_argument("--database", default=None, help="Database URL")
    db_ext_ensure.add_argument(
        "--only", nargs="*", default=None, help="Limit to specific extension names"
    )

    # hyper collectstatic
    cs_parser = subparsers.add_parser(
        "collectstatic", help="Collect static files with content hashes"
    )
    cs_parser.add_argument(
        "--static-dirs",
        nargs="+",
        default=["static"],
        help="Source directories for static files",
    )
    cs_parser.add_argument(
        "--static-root", default="staticfiles", help="Destination directory"
    )
    cs_parser.add_argument(
        "--clear", action="store_true", help="Clear static root before collecting"
    )
    cs_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Show what would be collected without writing",
    )
    cs_parser.add_argument(
        "--no-post-process", action="store_true", help="Skip CSS/JS URL rewriting"
    )
    cs_parser.add_argument(
        "--app", default=None, help="App import path to load (for static_dirs config)"
    )

    # hyper shell
    shell_parser = subparsers.add_parser(
        "shell", help="Interactive Python shell with auto-imports"
    )
    shell_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    shell_parser.add_argument(
        "--app", default=None, help="App import path to load models"
    )
    # dest must NOT be "command": the subparsers group already stores the
    # chosen subcommand name there, so a plain --command would overwrite
    # "shell" with the user's code and the dispatch below would fall through
    # to the top-level help instead of running the shell.
    shell_parser.add_argument(
        "-c",
        "--command",
        dest="exec_command",
        default=None,
        help="Execute a command and exit",
    )

    # hyper dbshell
    dbshell_parser = subparsers.add_parser(
        "dbshell", help="Open psql connected to the database"
    )
    dbshell_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )

    # hyper inspectdb
    idb_parser = subparsers.add_parser(
        "inspectdb", help="Generate Model classes from existing DB tables"
    )
    idb_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    idb_parser.add_argument(
        "--table",
        nargs="*",
        default=None,
        help="Specific tables to inspect (default: all)",
    )
    idb_parser.add_argument(
        "--schema",
        default=None,
        help="Database schema (default: the connection's current_schema())",
    )
    idb_parser.add_argument(
        "--include-views",
        action="store_true",
        help="Include views and materialized views",
    )
    idb_parser.add_argument(
        "--output", default=None, help="Write output to file instead of stdout"
    )

    # hyper dumpdata
    dump_parser = subparsers.add_parser(
        "dumpdata", help="Dump model data to JSON fixtures"
    )
    dump_parser.add_argument(
        "models", nargs="*", help="Model table names to dump (all if omitted)"
    )
    dump_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    dump_parser.add_argument(
        "--output", "-o", default=None, help="Write to file instead of stdout"
    )
    dump_parser.add_argument(
        "--indent", type=int, default=2, help="JSON indentation (default: 2)"
    )
    dump_parser.add_argument(
        "--natural-key",
        nargs="*",
        default=None,
        help="Use natural key fields instead of PKs (only with single model)",
    )

    # hyper loaddata
    load_parser = subparsers.add_parser(
        "loaddata", help="Load JSON fixtures into database"
    )
    load_parser.add_argument("fixture", help="Path to fixture JSON file")
    load_parser.add_argument(
        "--bypass-write-authority",
        action="store_true",
        help=(
            "Load rows into tables that declare Meta.write_authority (restoring "
            "a dump); without it such a fixture is refused"
        ),
    )
    load_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )

    # hyper setup
    setup_parser = subparsers.add_parser(
        "setup", help="Create tables from models and optionally seed data"
    )
    setup_parser.add_argument(
        "--app", default="app:app", help="App import path (module:variable)"
    )
    setup_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    setup_parser.add_argument(
        "--seed",
        default=None,
        help="Seed module to run after table creation (e.g., seed:run)",
    )
    setup_parser.add_argument(
        "--drop",
        action="store_true",
        help="Drop and recreate tables (DESTRUCTIVE: asks first unless --yes)",
    )
    add_yes_flag(setup_parser)

    # hyper start (daemonized)
    start_parser = subparsers.add_parser("start", help="Start server in background")
    start_parser.add_argument("--host", default="127.0.0.1", help="Host to bind")
    start_parser.add_argument("--port", type=int, default=8000, help="Port to bind")
    start_parser.add_argument("--app", default="app:app", help="App import path")
    start_parser.add_argument("--prod", action="store_true", help="Production mode")

    # hyper stop
    stop_parser = subparsers.add_parser("stop", help="Stop running server gracefully")
    stop_parser.add_argument(
        "--port", type=int, default=8000, help="Port of server to stop"
    )
    stop_parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=30,
        help="Seconds to wait before SIGKILL",
    )

    # hyper restart
    restart_parser = subparsers.add_parser(
        "restart", help="Restart server (stop + start)"
    )
    restart_parser.add_argument("--host", default="127.0.0.1", help="Host to bind")
    restart_parser.add_argument("--port", type=int, default=8000, help="Port to bind")
    restart_parser.add_argument("--app", default="app:app", help="App import path")
    restart_parser.add_argument("--prod", action="store_true", help="Production mode")
    restart_parser.add_argument(
        "--timeout-seconds",
        type=int,
        default=30,
        help="Seconds the stop waits before SIGKILL",
    )

    # hyper status
    status_parser = subparsers.add_parser("status", help="Check if server is running")
    status_parser.add_argument("--port", type=int, default=8000, help="Port to check")

    # hyper systemd
    systemd_parser = subparsers.add_parser("systemd", help="Manage systemd service")
    systemd_sub = systemd_parser.add_subparsers(dest="systemd_command")
    sd_install = systemd_sub.add_parser(
        "install", help="Generate and install systemd unit"
    )
    sd_install.add_argument("--host", default="0.0.0.0", help="Host to bind")
    sd_install.add_argument("--port", type=int, default=8000, help="Port to bind")
    sd_install.add_argument("--app", default="app:app", help="App import path")
    sd_install.add_argument(
        "--name", default=None, help="Service name (default: directory name)"
    )
    sd_install.add_argument("--user", default=None, help="Run as user")
    sd_install.add_argument(
        "--enable", action="store_true", help="Enable and start immediately"
    )
    systemd_sub.add_parser("uninstall", help="Remove systemd unit")
    systemd_sub.add_parser("status", help="Show service status")

    # hyper benchmark
    bench_parser = subparsers.add_parser(
        "benchmark", help="Run EXPLAIN ANALYZE performance benchmarks"
    )
    bench_parser.add_argument(
        "--database", default=None, help="Database URL (or set DATABASE_URL)"
    )
    bench_parser.add_argument(
        "--save-baseline",
        action="store_true",
        help="Save results as the regression baseline "
        "(benchmarks/baselines/explain.json), but only if they pass",
    )
    bench_parser.add_argument(
        "--force-baseline",
        action="store_true",
        help="Accept a REGRESSED result as the new baseline (deliberate override)",
    )
    add_json_flag(bench_parser)
    bench_parser.add_argument(
        "--threshold",
        type=float,
        default=2.0,
        help="Regression threshold multiplier (default: 2.0x)",
    )
    bench_parser.add_argument(
        "--posts",
        type=int,
        default=50000,
        help="Number of posts to seed (default: 50000)",
    )

    # hyper bench-scale
    scale_parser = subparsers.add_parser(
        "bench-scale",
        help="Thread scale-out measurement: run, compare, ledger (source checkout)",
    )
    scale_parser.add_argument(
        "scale_args",
        nargs=argparse.REMAINDER,
        help=(
            "run|compare|ledger|list and their options, passed through verbatim "
            "— see `uv run python -m benchmarks.scaling --help`"
        ),
    )

    # hyper profile
    profile_parser = subparsers.add_parser(
        "profile",
        help="Sample a running process with Tachyon (CPython 3.15's sampling profiler)",
    )
    profile_sub = profile_parser.add_subparsers(dest="profile_command")
    prof_attach = profile_sub.add_parser(
        "attach", help="Sample every thread of a running process"
    )
    prof_attach.add_argument("pid", type=int, help="Process to sample")
    prof_attach.add_argument("--seconds", type=float, default=10.0)
    prof_attach.add_argument(
        "--format", default="flamegraph", choices=sorted(tachyon.FORMATS)
    )
    prof_attach.add_argument("--mode", default="cpu", choices=sorted(tachyon.MODES))
    prof_attach.add_argument("--rate", default="1khz")
    prof_attach.add_argument(
        "--native", action="store_true", help="Show time spent in native code"
    )
    prof_attach.add_argument(
        "--opcodes",
        action="store_true",
        help="Record bytecode (specialisation) per sample; flamegraph/heatmap/gecko/binary",
    )
    prof_attach.add_argument("-o", "--output", required=True)
    prof_replay = profile_sub.add_parser(
        "replay", help="Convert a --format binary capture to another format"
    )
    prof_replay.add_argument("binary")
    prof_replay.add_argument(
        "--format",
        default="flamegraph",
        choices=sorted(set(tachyon.FORMATS) - {"binary"}),
    )
    prof_replay.add_argument("-o", "--output", required=True)

    # hyper service
    service_parser = subparsers.add_parser(
        "service", help="List, inspect and run the bundled services"
    )
    service_sub = service_parser.add_subparsers(dest="service_command")
    service_sub.add_parser("list", help="Table of every bundled service")
    svc_info = service_sub.add_parser(
        "info", help="Everything needed to run one service, manual commands included"
    )
    svc_info.add_argument("name", help="Service name (see `hyper service list`)")
    svc_run = service_sub.add_parser(
        "run", help="Set up, seed and serve a service (and its companions)"
    )
    svc_run.add_argument("name", help="Service name (see `hyper service list`)")
    svc_run.add_argument(
        "--port", type=int, default=None, help="Override the service's default port"
    )
    svc_run.add_argument(
        "--no-seed", action="store_true", help="Create tables but skip the seed data"
    )
    svc_run.add_argument(
        "--fresh",
        action="store_true",
        help="Drop and recreate tables before seeding (DESTRUCTIVE)",
    )
    svc_stop = service_sub.add_parser("stop", help="Stop a service and its companions")
    svc_stop.add_argument("name", help="Service name (see `hyper service list`)")
    svc_install = service_sub.add_parser(
        "install",
        help="Install systemd units for a service (and its companions)",
    )
    svc_install.add_argument("name", help="Service name (see `hyper service list`)")
    svc_install.add_argument(
        "--port", type=int, default=None, help="Override the service's default port"
    )
    svc_install.add_argument(
        "--host", default="127.0.0.1", help="Bind address for the unit (ExecStart)"
    )
    svc_install.add_argument(
        "--run-as", default=None, help="System account to run as (default: your user)"
    )
    svc_install.add_argument(
        "--user",
        action="store_true",
        help="Install a `systemctl --user` unit instead of a system unit (no root)",
    )
    svc_install.add_argument(
        "--enable", action="store_true", help="Enable the units to start at boot"
    )
    svc_install.add_argument(
        "--start", action="store_true", help="Start the units immediately"
    )
    svc_install.add_argument(
        "--dry-run",
        action="store_true",
        help="Print the unit files and systemctl commands; change nothing",
    )
    svc_install.add_argument(
        "--no-setup",
        action="store_true",
        help="Skip `hyper setup` (tables + seed); assume the database is ready",
    )
    svc_install.add_argument(
        "--no-seed",
        action="store_true",
        help="Create the tables but not the demo seed data (a production install)",
    )
    svc_uninstall = service_sub.add_parser(
        "uninstall", help="Remove the systemd units `service install` created"
    )
    svc_uninstall.add_argument("name", help="Service name (see `hyper service list`)")
    add_yes_flag(svc_uninstall)
    svc_uninstall.add_argument(
        "--user", action="store_true", help="Operate on `systemctl --user` units"
    )
    svc_uninstall.add_argument(
        "--dry-run",
        action="store_true",
        help="Print what would be removed; change nothing",
    )

    # hyper version
    subparsers.add_parser("version", help="Show version")

    # The verbs this parser owns are declared once (cliflags.BUILTIN_COMMANDS),
    # where the @command registry reads them to refuse a name it could never
    # run; a verb added here and not there (or left there after it moved onto
    # @command) is refused before any command line is parsed.
    owned = frozenset(subparsers.choices.keys())
    if owned != BUILTIN_COMMANDS:
        raise RuntimeError(
            "hyper's built-in verbs and cliflags.BUILTIN_COMMANDS differ: "
            f"undeclared {sorted(owned - BUILTIN_COMMANDS)}, "
            f"declared but not built {sorted(BUILTIN_COMMANDS - owned)}"
        )
    return parser, BUILTIN_COMMANDS


def _dispatch():
    parser, builtin_commands = build_parser()

    # The groups and plugins are listed only when help is asked for: finding
    # the plugins imports their modules, which a command run need not pay.
    if not sys.argv[1:] or sys.argv[1] in ("-h", "--help"):
        parser.epilog = _help_epilog()

    # Custom management commands (hyperdjango.commands.@command) are not argparse
    # subcommands — argparse would reject them with "invalid choice". Intercept a
    # leading token that is not a built-in subcommand (and not a flag) and route
    # it through the command registry instead. `--help`/no-args still fall through
    # to argparse so built-in help is unaffected.
    raw_argv = sys.argv[1:]
    if (
        raw_argv
        and not raw_argv[0].startswith("-")
        and raw_argv[0] not in builtin_commands
    ):
        _dispatch_custom_command(raw_argv[0], raw_argv[1:])
        return

    args = parser.parse_args()

    if args.command == "new":
        with_db = args.with_db or args.full
        with_auth = args.with_auth or args.full
        with_admin = args.with_admin or args.full
        cmd_new(args.name, with_db=with_db, with_auth=with_auth, with_admin=with_admin)
    elif args.command == "run":
        cmd_run(args)
    elif args.command == "release":
        return cmd_release(args)
    elif args.command == "routes":
        cmd_routes(args)
    elif args.command == "doctor":
        cmd_doctor(args)
    elif args.command == "createsuperuser":
        cmd_createsuperuser(args)
    elif args.command == "makemigrations":
        cmd_makemigrations(args)
    elif args.command == "migrate":
        cmd_migrate(args)
    elif args.command == "showmigrations":
        cmd_showmigrations(args)
    elif args.command == "rollback":
        cmd_rollback(args)
    elif args.command == "db":
        cmd_db(args)
    elif args.command == "collectstatic":
        cmd_collectstatic(args)
    elif args.command == "shell":
        cmd_shell(args)
    elif args.command == "dbshell":
        cmd_dbshell(args)
    elif args.command == "inspectdb":
        cmd_inspectdb(args)
    elif args.command == "dumpdata":
        cmd_dumpdata(args)
    elif args.command == "loaddata":
        cmd_loaddata(args)
    elif args.command == "setup":
        cmd_setup(args)
    elif args.command == "start":
        cmd_start(args)
    elif args.command == "stop":
        cmd_stop(args)
    elif args.command == "restart":
        cmd_restart(args)
    elif args.command == "status":
        cmd_status(args)
    elif args.command == "systemd":
        cmd_systemd(args)
    elif args.command == "service":
        return cmd_service(args)
    elif args.command == "benchmark":
        from hyperdjango.benchmark import run_benchmark

        run_benchmark(args)
    elif args.command == "bench-scale":
        return cmd_bench_scale(args.scale_args)
    elif args.command == "profile":
        return cmd_profile(args)
    elif args.command == "version":
        cmd_version()
    else:
        parser.print_help()


def cmd_profile(args) -> int:
    """``hyper profile attach|replay`` — see :mod:`hyperdjango.tachyon`."""
    if args.profile_command == "attach":
        request = tachyon.SampleRequest(
            pid=args.pid,
            seconds=args.seconds,
            output=Path(args.output),
            output_format=args.format,
            mode=args.mode,
            native=args.native,
            opcodes=args.opcodes,
            rate=args.rate,
        )
        done = tachyon.sample(request)
        if done.stdout.strip():
            print(done.stdout.rstrip())
        logger.info("Tachyon: {output}", output=request.output)
        return 0
    if args.profile_command == "replay":
        tachyon.replay(Path(args.binary), Path(args.output), args.format)
        logger.info("Tachyon: {output}", output=args.output)
        return 0
    logger.error("hyper profile: attach or replay")
    return 2


def cmd_bench_scale(argv):
    """Run the thread scale-out harness, which lives outside the wheel.

    ``benchmarks/`` is validation infrastructure, not platform code: it ships
    in the repository and not in the distribution, because nothing an
    application serves calls it and a measurement harness has no business
    being installed on a production host. So this subcommand is a delegator
    rather than a home — the authority is
    ``uv run python -m benchmarks.scaling``, and this exists so the platform's
    own CLI lists it beside ``hyper benchmark`` and ``hyper doctor`` where
    somebody looking for it will find it.

    That also means it can legitimately be unavailable. From a wheel install
    the import fails, and the answer is a named error saying where the harness
    lives — never a silent no-op and never a partial fallback.
    """
    # Local import: benchmarks/ exists only in a source checkout, so importing
    # it at module scope would make `hyper` itself unimportable from a wheel.
    try:
        from benchmarks.scaling.__main__ import main as scaling_main
    except ImportError:
        logger.error(
            "hyper bench-scale needs the benchmarks package, which ships in a "
            "HyperDjango source checkout and not in the installed wheel. Clone "
            "the repository and run it from there: "
            "`uv run python -m benchmarks.scaling run --label next`."
        )
        return 1
    return scaling_main(list(argv))


def cmd_new(name, *, with_db=False, with_auth=False, with_admin=False):
    """Scaffold a new project.

    Presets:
        --with-db:    DATABASE_URL, models.py, migrations setup
        --with-auth:  User model, login/logout, session middleware (implies --with-db)
        --with-admin: HyperAdmin registration, admin routes (implies --with-auth)
        --full:       All of the above
    """
    # Implication chain: admin → auth → db
    if with_admin:
        with_auth = True
    if with_auth:
        with_db = True

    project_dir = Path(name)
    if project_dir.exists():
        logger.error("Directory '{name}' already exists", name=name)
        sys.exit(1)

    project_dir.mkdir()
    (project_dir / "views").mkdir()
    (project_dir / "templates").mkdir()
    (project_dir / "static").mkdir()

    # ── app.py ──
    app_imports = ["from hyperdjango import HyperApp, Response"]
    app_init_args = [
        f'    title="{name}",',
        '    views="views",',
        '    templates="templates",',
        '    static="static",',
        "    debug=True,",
    ]
    app_setup_lines = []
    app_routes = []

    if with_db:
        app_imports.append("from hyperdjango.database import Database")
        # No explicit database= — the framework resolves the connection URL from
        # DATABASE_URL / HYPER_DATABASE_URL / the libpq PG* set (see .env.example),
        # so the server, CLI, and driver all agree from one variable.

    if with_auth:
        app_imports.append("from hyperdjango.auth import SessionAuth")
        app_imports.append(
            "from hyperdjango.auth.db_sessions import DatabaseSessionStore"
        )
        app_setup_lines.extend(
            [
                "",
                "# Auth setup — db= installs the RBAC checker so @require_permission works",
                "session_store = DatabaseSessionStore(app.db)",
                "auth = SessionAuth.from_settings(store=session_store, db=app.db)",
                "app.use(auth)",
            ]
        )
        app_routes.extend(
            [
                "",
                '@app.get("/login")',
                "async def login_page(request):",
                "    return Response.html(\"<h1>Login</h1><form method='post'><input name='username'><input name='password' type='password'><button>Login</button></form>\")",
            ]
        )

    if with_admin:
        app_imports.append("from hyperdjango.admin import HyperAdmin")
        app_setup_lines.extend(
            [
                "",
                "# Admin setup",
                'admin = HyperAdmin(app, prefix="/admin")',
                "admin.register_auth_models()",
            ]
        )

    # Health checks always included
    app_setup_lines.extend(
        [
            "",
            "# Health checks",
            "app.mount_health()",
        ]
    )

    app_content = "\n".join(app_imports) + "\n\n"
    app_content += "app = HyperApp(\n" + "\n".join(app_init_args) + "\n)\n"
    app_content += "\n".join(app_setup_lines) + "\n"
    app_content += "\n\n"
    app_content += f'@app.get("/")\nasync def index(request):\n    return Response.json({{"message": "Welcome to {name}!"}})\n'
    app_content += "\n".join(app_routes) + "\n"
    app_content += '\n\nif __name__ == "__main__":\n    app.run()\n'

    (project_dir / "app.py").write_text(app_content)

    # ── views/index.py ──
    (project_dir / "views" / "index.py").write_text("""from hyperdjango import Response

async def get(request):
    return Response.html("<h1>Hello from HyperDjango!</h1>")
""")

    # ── models.py (if --with-db) ──
    if with_db:
        models_content = """from hyperdjango.models import Model, Field

# Define your models here. Example:
# class Product(Model):
#     class Meta:
#         table = "products"
#     id: int = Field(primary_key=True, auto=True)
#     name: str = Field(max_length=200)
#     price: float = Field(default=0.0)
#     is_active: bool = Field(default=True)
"""
        (project_dir / "models.py").write_text(models_content)

    # ── .env.example (if --with-db) ──
    if with_db:
        env_name = name.lower().replace("-", "_")
        (project_dir / ".env.example").write_text(
            "# Database — set ANY ONE of these; the framework resolves them in\n"
            "# order (HYPER_DATABASE_URL, then DATABASE_URL, then the libpq PG*\n"
            "# set: PGDATABASE/PGHOST/PGUSER/...) and every component agrees.\n"
            f"DATABASE_URL=postgres://localhost/{env_name}\n"
            "HYPER_DEBUG=true\n"
        )

    # ── pyproject.toml ──
    (project_dir / "pyproject.toml").write_text(f'''[project]
name = "{name}"
version = "0.1.0"
requires-python = ">=3.15"
dependencies = [
    "hyperdjango",
]

[dependency-groups]
dev = ["pytest"]
''')

    # ── .python-version ──
    (project_dir / ".python-version").write_text("3.15t\n")

    # ── Makefile ──
    makefile_lines = [
        ".PHONY: run test build\n",
        "run:",
        "\tuv run hyper run\n",
        "test:",
        "\tuv run pytest\n",
        "build:",
        "\tuv run hyper-build --install\n",
    ]
    if with_db:
        makefile_lines.extend(
            [
                "migrate:",
                "\tuv run hyper migrate\n",
                "makemigrations:",
                "\tuv run hyper makemigrations\n",
            ]
        )
    if with_auth:
        makefile_lines.extend(
            [
                "createsuperuser:",
                "\tuv run hyper createsuperuser\n",
            ]
        )
    (project_dir / "Makefile").write_text("\n".join(makefile_lines))

    # ── .gitignore ──
    (project_dir / ".gitignore").write_text(
        "__pycache__/\n*.pyc\n.env\n*.so\n.venv/\nstaticfiles/\n*.egg-info/\ndist/\nbuild/\n"
    )

    # ── README.md ──
    readme_lines = [
        f"# {name}\n",
        "Built with [HyperDjango](https://github.com/hyperdjango/hyperdjango).\n",
        "## Quick Start\n",
        "```bash",
        "uv sync",
    ]
    if with_db:
        readme_lines.extend(
            ["cp .env.example .env  # configure DATABASE_URL", "uv run hyper migrate"]
        )
    if with_auth:
        readme_lines.append("uv run hyper createsuperuser")
    readme_lines.extend(["uv run hyper run", "```\n"])
    if with_admin:
        readme_lines.append("Admin UI at http://localhost:8000/admin/\n")
    (project_dir / "README.md").write_text("\n".join(readme_lines))

    # ── templates/login.html (if --with-auth) ──
    if with_auth:
        (project_dir / "templates" / "login.html").write_text(
            "<!DOCTYPE html>\n<html>\n<head><title>Login</title></head>\n"
            '<body style="font-family:system-ui;max-width:400px;margin:4em auto;">\n'
            "<h1>Login</h1>\n"
            '<form method="post">\n'
            '  <div style="margin-bottom:1em;">\n'
            "    <label>Username</label><br>\n"
            '    <input name="username" required style="width:100%;padding:8px;">\n'
            "  </div>\n"
            '  <div style="margin-bottom:1em;">\n'
            "    <label>Password</label><br>\n"
            '    <input name="password" type="password" required style="width:100%;padding:8px;">\n'
            "  </div>\n"
            '  <button type="submit" style="padding:8px 24px;">Login</button>\n'
            "</form>\n"
            "</body>\n</html>\n"
        )

    # Print summary
    features = []
    if with_db:
        features.append("database")
    if with_auth:
        features.append("auth")
    if with_admin:
        features.append("admin")
    feature_str = f" ({', '.join(features)})" if features else ""

    logger.success(
        "Created project '{name}'{feature_str}", name=name, feature_str=feature_str
    )
    logger.opt(raw=True).info(f"  cd {name}\n")
    logger.opt(raw=True).info("  uv sync\n")
    if with_db:
        logger.opt(raw=True).info("  cp .env.example .env  # configure DATABASE_URL\n")
        logger.opt(raw=True).info("  uv run hyper migrate\n")
    if with_auth:
        logger.opt(raw=True).info("  uv run hyper createsuperuser\n")
    logger.opt(raw=True).info("  uv run hyper run\n")
    if with_admin:
        logger.opt(raw=True).info("  # Admin at http://localhost:8000/admin/\n")


def cmd_run(args):
    """Start the development server.

    A refusal to boot on a bad setting is an answer, not a crash: the
    validator's message already names the setting and what to do about it, so
    print it and exit non-zero instead of burying it under a traceback of
    framework frames the operator cannot act on.
    """
    app = _load_app(args.app)
    try:
        app.run(host=args.host, port=args.port, prod=args.prod)
    except SettingsError as exc:
        logger.error("{message}", message=str(exc))
        sys.exit(1)


# ── Server lifecycle commands ─────────────────────────────────────────────


# How long `hyper start` waits for the background server to prove it is alive
# before reporting success. It returns as soon as the port answers, so this is
# only the ceiling for a slow boot (schema checks, startup hooks); a process
# that is still starting after it is reported as started, since it has not
# failed.
_START_PROBE_TIMEOUT_S = 10.0
_START_PROBE_INTERVAL_S = 0.05
# Lines of the server's own log to quote when it dies during startup.
_START_FAILURE_LOG_LINES = 20


def _await_startup(proc: subprocess.Popen, host: str, port: int) -> bool:
    """True once the server accepts a connection; False if it exited first.

    A wildcard bind is probed on the loopback address — the server is listening
    on every interface including that one, and connecting to 0.0.0.0 is not
    portable.
    """
    target = "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host
    deadline = time.monotonic() + _START_PROBE_TIMEOUT_S
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return False
        try:
            with socket.create_connection((target, port), timeout=0.5):
                return True
        except OSError:
            time.sleep(_START_PROBE_INTERVAL_S)
    # Still not answering and still alive: a slow boot is not a failure, and
    # `hyper status` / the log are how an operator follows it from here.
    return proc.poll() is None


def _log_tail(path: Path, lines: int = _START_FAILURE_LOG_LINES) -> list[str]:
    """The last lines of a server log, for quoting a startup failure."""
    if not path.is_file():
        return ["(no log output)"]
    return path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]


def cmd_start(args):
    """Start the server in the background (daemonized)."""
    existing = live_pid(args.port)
    if existing:
        logger.error(
            "Server already running on port {port} (PID {pid})",
            port=args.port,
            pid=existing,
        )
        sys.exit(1)

    cmd = [
        sys.executable,
        "-m",
        "hyperdjango.cli",
        "run",
        "--host",
        args.host,
        "--port",
        str(args.port),
        "--app",
        args.app,
    ]
    if args.prod:
        cmd.append("--prod")

    log_path = prepared(server_log_path(args.port))
    log_file = log_path.open("a")
    proc = subprocess.Popen(
        cmd,
        stdout=log_file,
        stderr=subprocess.STDOUT,
        start_new_session=True,
    )

    # Wait out the startup window before claiming anything started. This used
    # to write the PID file and report success the instant Popen returned, so
    # a server that refused to boot — a missing SECRET_KEY with DEBUG off, a
    # knob outside its declared range — was reported as running, left a PID
    # file pointing at a dead process, and said nothing about why. The child
    # writes its diagnosis to the log; when it is gone, that is what the
    # operator gets, on the terminal they typed the command into.
    if not _await_startup(proc, args.host, args.port):
        log_file.close()
        logger.error("Server exited during startup (code {code})", code=proc.returncode)
        for line in _log_tail(log_path):
            logger.opt(raw=True).error(f"    {line}\n")
        logger.info("Full log: {log_path}", log_path=log_path.resolve())
        sys.exit(1)

    write_pid(args.port, proc.pid)
    logger.success(
        "Started HyperDjango on {host}:{port} (PID {pid})",
        host=args.host,
        port=args.port,
        pid=proc.pid,
    )
    logger.info("Log: {log_path}", log_path=log_path.resolve())


def cmd_stop(args):
    """Stop a running server gracefully via SIGTERM."""
    pid = live_pid(args.port)
    if not pid:
        logger.error("No server running on port {port}", port=args.port)
        sys.exit(1)

    logger.info("Stopping server (PID {pid})...", pid=pid)
    # Each signal goes only to the process recorded, judged again right
    # before it is sent: a pid the server left behind and another process
    # took is never signalled.
    if not signal_recorded(args.port, signal.SIGTERM, group=False):
        clear_pid(args.port)
        logger.success("Server already stopped.")
        return

    deadline = time.monotonic() + args.timeout_seconds
    while time.monotonic() < deadline:
        if not process_alive(pid):
            clear_pid(args.port)
            logger.success("Server stopped gracefully.")
            return
        time.sleep(0.2)

    logger.warning(
        "Timeout ({timeout}s) — sending SIGKILL", timeout=args.timeout_seconds
    )
    signal_recorded(args.port, signal.SIGKILL, group=False)
    time.sleep(0.5)
    clear_pid(args.port)
    logger.info("Server killed.")


def cmd_restart(args):
    """Stop and start the server."""
    pid = live_pid(args.port)
    if pid:
        args_stop = type(
            "Args", (), {"port": args.port, "timeout_seconds": args.timeout_seconds}
        )()
        cmd_stop(args_stop)
        time.sleep(0.5)
    cmd_start(args)


def cmd_status(args):
    """Check if a server is running."""
    pid = live_pid(args.port)  # a dead server's pid file is removed here
    if pid:
        logger.info(
            "Server running on port {port} (PID {pid})", port=args.port, pid=pid
        )
    else:
        logger.info("No server running on port {port}", port=args.port)
        sys.exit(1)


def cmd_systemd(args):
    """Manage systemd service integration.

    A generation that refuses is an answer, not a crash: the refusal names the
    setting to fix and states that nothing was written, so it is printed and
    the command exits non-zero rather than burying the sentence under a
    traceback of framework frames — the same treatment ``hyper run`` gives a
    settings refusal.
    """
    from hyperdjango.systemd import (
        UnitRefused,
        systemd_install,
        systemd_status,
        systemd_uninstall,
    )

    if args.systemd_command == "install":
        try:
            systemd_install(args)
        except UnitRefused as exc:
            logger.error("{message}", message=str(exc))
            sys.exit(1)
    elif args.systemd_command == "uninstall":
        systemd_uninstall(args)
    elif args.systemd_command == "status":
        systemd_status(args)
    else:
        logger.error("Usage: hyper systemd {{install|uninstall|status}}")
        sys.exit(1)


@dataclass(slots=True)
class RouteInfo:
    """Resolved metadata for a single registered route (CLI / JSON output)."""

    method: str
    pattern: str
    name: str
    view: str

    def to_dict(self) -> dict[str, str]:
        """Serialize to a plain dict for JSON output."""
        return {
            "method": self.method,
            "pattern": self.pattern,
            "name": self.name,
            "view": self.view,
        }


def collect_route_info(
    app, *, prefix: str | None = None, unsorted: bool = False
) -> list[RouteInfo]:
    """Build the resolved route list for an app.

    Resolves each route's view path, filters by pattern prefix, and orders the
    result (sorted by pattern unless ``unsorted`` preserves registration order).
    """
    if app.views_dir:
        app.discover_routes()

    routes = app.router.routes()
    if not unsorted:
        routes = sorted(routes, key=lambda r: r.pattern)

    infos: list[RouteInfo] = []
    for route in routes:
        if prefix is not None and not route.pattern.startswith(prefix):
            continue
        infos.append(
            RouteInfo(
                method=route.method,
                pattern=route.pattern,
                name=route.name or "",
                view=route.view_path,
            )
        )
    return infos


def cmd_routes(args):
    """List all registered routes."""
    app = _load_app(args.app)
    infos = collect_route_info(app, prefix=args.prefix, unsorted=args.unsorted)

    # The listing is this command's payload, so it is written to stdout
    # directly rather than through the logger: a caller doing
    # `hyper routes --format json | jq` or `hyper routes > routes.txt` gets the
    # routes and nothing else, while every diagnostic the run emits stays on
    # stderr where it cannot corrupt them.
    if args.format == "json":
        payload = [info.to_dict() for info in infos]
        echo_json(payload)
        return

    if not infos:
        logger.info("No routes registered.")
        return

    if args.format == "stacked":
        for info in infos:
            sys.stdout.write(f"{info.method} {info.pattern}\n")
            sys.stdout.write(f"    name: {info.name or '-'}\n")
            sys.stdout.write(f"    view: {info.view}\n")
        return

    # tabular (default)
    print_table(
        ["METHOD", "PATTERN", "NAME", "VIEW"],
        [[info.method, info.pattern, info.name, info.view] for info in infos],
        max_width=120,
    )


def cmd_doctor_list(args) -> None:
    """``hyper doctor --list``: every registered check, from the registry."""
    from hyperdjango.doctor import list_checks

    # --app lists the application's own checks (@app.doctor_check) beside the
    # platform's, as a run with --app would execute them; without it the
    # listing would silently leave them out.
    app_checks = None
    if args.app:
        try:
            loaded = _load_app(args.app)
        except SettingNotConfigured as exc:
            # Unlike a run, a listing has nothing to report past a refused
            # import: its whole answer is the application's checks.
            logger.error(
                "loading {app} was refused, so its checks cannot be listed: {msg}",
                app=args.app,
                msg=str(exc),
            )
            sys.exit(2)
        app_checks = loaded.doctor_checks.snapshot()
    listing = list_checks(args.category or "", app_checks)
    if args.json:
        echo_json(
            {
                "checks": [
                    {
                        "category": c.category,
                        "name": c.name,
                        "summary": c.summary,
                        "detail": c.detail,
                        "module": c.module,
                    }
                    for c in listing.checks
                ],
                "failures": [
                    {"name": f.name, "message": f.message} for f in listing.failures
                ],
            }
        )
        return
    category = ""
    for check in listing.checks:
        if check.category != category:
            category = check.category
            sys.stdout.write(f"\n{category}\n")
        sys.stdout.write(f"  {check.category}/{check.name}  {check.summary}\n")
    for failure in listing.failures:
        sys.stdout.write(f"\nnot loaded: {failure.name}: {failure.message}\n")
    sys.stdout.write(
        f"\n{len(listing.checks)} check(s). `hyper doctor --list --json` carries "
        "each check's full description.\n"
    )


def cmd_doctor(args):
    """Run platform health diagnostics."""
    from hyperdjango.doctor import DoctorOptionError, parse_option_arguments, run_doctor

    if args.list:
        cmd_doctor_list(args)
        return
    from hyperdjango.doctor._registry import (
        CheckStatus,
        DoctorCheckConflict,
        UnknownCategoryError,
    )

    db_url = args.database or resolve_database_url()
    output_format = "json" if args.json else ("ci" if args.ci else "terminal")

    app: HyperApp | None = None
    if args.app:
        # Importing the application is what loads its site config, and each
        # load records its secret fields' readings for security/site_secrets.
        # A refusal at import (a weak site secret or SECRET_KEY with DEBUG
        # off) is itself a finding: said here, and the diagnosis goes on so
        # the report shows the rest.
        try:
            loaded = _load_app(args.app)
        except SettingNotConfigured as exc:
            logger.error("loading {app} was refused: {msg}", app=args.app, msg=str(exc))
        else:
            # The application's own checks (@app.doctor_check) run with the
            # platform's; --app naming something that is not a HyperApp is
            # refused by the loader (exit 2), never ignored.
            app = loaded

    try:
        report = run_doctor(
            database_url=db_url,
            database_url_explicit=bool(args.database),
            verbose=args.verbose,
            skip_db=args.no_db,
            output_format=output_format,
            category_filter=args.category or "",
            app=app,
            app_package=_app_package(args.app) if app is not None else "",
            options=parse_option_arguments(args.opt),
        )
    except DoctorOptionError as exc:
        # A usage error, like an unknown category: a typo'd threshold must
        # not silently keep the default.
        logger.error("{reason}", reason=str(exc))
        sys.exit(2)
    except UnknownCategoryError as exc:
        # Exit 2, the usage-error code, because this is a mistake in the
        # command line and not a finding about the deployment: a scoped run
        # that names nothing must never be mistaken for a clean one.
        logger.error("{reason}", reason=str(exc))
        sys.exit(2)
    except DoctorCheckConflict as exc:
        # An application check sharing its qualified name with an installed
        # plugin's: a declaration mistake, refused before anything ran.
        logger.error("{reason}", reason=str(exc))
        sys.exit(2)

    if args.ci:
        # A security misconfiguration is only ever a WARN (weak/absent secret,
        # insecure cookies, missing CSRF), so gating CI on total_failed alone
        # let insecure deployments pass green. Treat any non-PASS security check
        # as a hard CI failure so misconfig actually blocks the pipeline.
        security_issues = [
            chk
            for cat in report.categories
            if cat.name == "security"
            for chk in cat.checks
            if chk.status in (CheckStatus.WARN, CheckStatus.FAIL)
        ]
        if report.total_failed > 0 or security_issues:
            # Say WHY the gate tripped — a summary line reading "0 failed"
            # followed by a silent exit 1 is indistinguishable from a crash.
            if security_issues:
                names = ", ".join(chk.name for chk in security_issues)
                logger.error(
                    f"CI gate: {len(security_issues)} security check(s) below "
                    f"PASS block the pipeline: {names}. Security warnings are "
                    "hard failures under --ci; fix the config (see hints "
                    "above) to proceed."
                )
            if report.total_failed > 0:
                logger.error(f"CI gate: {report.total_failed} check(s) FAILED.")
            sys.exit(1)


def cmd_createsuperuser(args):
    """Create a superuser interactively or via args."""
    from hyperdjango.auth.passwords import hash_password
    from hyperdjango.auth.user import ensure_rbac_tables
    from hyperdjango.auth.validators import validate_password
    from hyperdjango.database import Database, set_db

    db_url = args.database or resolve_database_url()
    if not db_url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        sys.exit(1)

    async def _create():
        db = Database(db_url)
        await db.connect()
        set_db(db)

        # Ensure auth tables exist (ORM-based DDL from Model definitions)
        await ensure_rbac_tables(db=db)

        # Gather input
        username = args.username
        email = args.email

        if not args.noinput:
            if not username:
                username = input("Username: ").strip()
                if not username:
                    logger.error("Username cannot be blank.")
                    sys.exit(1)

            if not email:
                email = input("Email address: ").strip()

            # Check if username already exists
            existing = await db.query_one(
                "SELECT id FROM hyper_users WHERE username = $1", username
            )
            if existing:
                logger.error("User '{username}' already exists.", username=username)
                sys.exit(1)

            # Password prompt with validation
            while True:
                password = getpass.getpass("Password: ")
                password2 = getpass.getpass("Password (again): ")
                if password != password2:
                    logger.error("Passwords don't match. Try again.")
                    continue

                errors = validate_password(password)
                if errors:
                    logger.error("Password validation errors:")
                    for e in errors:
                        logger.opt(raw=True).info(f"  - {e}\n")
                    bypass = input("Bypass password validation? [y/N] ").strip().lower()
                    if bypass == "y":
                        break
                    continue
                break
        else:
            # Non-interactive mode
            if not username:
                logger.error("--username required with --noinput")
                sys.exit(1)
            email = email or ""
            password = str(get_setting("SUPERUSER_PASSWORD") or "")
            if not password:
                logger.error("Set HYPER_SUPERUSER_PASSWORD env var with --noinput")
                sys.exit(1)
            # No prompt to offer a bypass on: a superuser created unattended
            # meets the validators the interactive path asks about.
            errors = validate_password(password)
            if errors:
                logger.error(
                    "HYPER_SUPERUSER_PASSWORD is refused: {errors}",
                    errors="; ".join(errors),
                )
                sys.exit(1)

        # Create the user via ORM
        from hyperdjango.auth.permissions import PermissionChecker
        from hyperdjango.auth.user import User

        user = User(
            username=username,
            email=email or "",
            password_hash=hash_password(password),
            is_active=True,
            is_staff=True,
            is_superuser=True,
        )
        await user.save()

        # Assign to RBAC groups (authoritative for access control)
        checker = PermissionChecker(db)
        staff_group = await checker.ensure_group("staff")
        su_group = await checker.ensure_group("superuser")
        await checker.add_user_to_group(user.id, staff_group.id)
        await checker.add_user_to_group(user.id, su_group.id)

        logger.success(
            "Superuser '{username}' created successfully.", username=username
        )
        await db.disconnect()

    asyncio.run(_create())


def _get_db_url(args) -> str:
    """Get database URL from args or environment."""
    # dynamic-attr: args is an argparse.Namespace shared across subcommands — "database" is only set by subparsers that define --database
    db_url = getattr(args, "database", None) or resolve_database_url()
    if not db_url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        sys.exit(1)
    return db_url


def cmd_makemigrations(args):
    """Generate migration from model changes vs live DB."""
    from hyperdjango.database import Database, set_db
    from hyperdjango.migrations import MigrationEngine, MigrationRefused

    db_url = _get_db_url(args)

    # Load app to register models
    if args.app:
        _load_app(args.app)

    async def _run():
        db = Database(db_url)
        await db.connect()
        set_db(db)

        engine = MigrationEngine(args.dir)
        # A change only an operator can decide is the command's result, named,
        # with a non-zero exit — no migration file is written.
        try:
            result = await engine.makemigrations(
                db, name=args.name, dry_run=args.dry_run
            )
        except MigrationRefused as refused:
            logger.error("{error}", error=str(refused))
            await db.disconnect()
            sys.exit(1)

        if not result["operations"]:
            logger.info(
                "{message}", message=result.get("message", "No changes detected.")
            )
        else:
            # Show operations
            logger.info("Operations ({count}):", count=len(result["operations"]))
            for op in result["operations"]:
                logger.opt(raw=True).info(f"  - {op.description()}\n")

            # Show safety warnings
            for report in result.get("safety", []):
                logger.warning("  {operation}", operation=report["operation"])
                for w in report["warnings"]:
                    logger.opt(raw=True).info(f"    {w}\n")

            # Show SQL preview
            if args.dry_run:
                logger.opt(raw=True).info("\n-- SQL Preview (dry run) --\n")
                for sql in result["sql"]:
                    logger.opt(raw=True).info(f"  {sql}\n")
            else:
                logger.success("{message}", message=result["message"])

        await db.disconnect()

    asyncio.run(_run())


def cmd_migrate(args):
    """Apply pending migrations."""
    from hyperdjango.database import Database, set_db
    from hyperdjango.migrations import MigrationEngine, MigrationStateManager

    db_url = _get_db_url(args)

    if args.app:
        _load_app(args.app)

    async def _run():
        db = Database(db_url)
        await db.connect()
        set_db(db)

        engine = MigrationEngine(args.dir)

        if args.fake:
            # Mark a specific migration as applied

            await MigrationStateManager.ensure_table(db)
            await MigrationStateManager.record_applied(db, args.fake)
            logger.info("Marked {migration} as applied (fake).", migration=args.fake)
        else:
            applied = await engine.migrate(db, dry_run=args.dry_run)
            if applied:
                for name in applied:
                    prefix = "[DRY RUN] " if args.dry_run else ""
                    logger.opt(raw=True).info(f"  {prefix}Applied: {name}\n")
                logger.success("{count} migration(s) applied.", count=len(applied))
            else:
                logger.info("No pending migrations.")

        await db.disconnect()

    asyncio.run(_run())


def cmd_showmigrations(args):
    """List all migrations with applied status."""
    from hyperdjango.database import Database
    from hyperdjango.migrations import MigrationEngine

    db_url = _get_db_url(args)

    async def _run():
        db = Database(db_url)
        await db.connect()

        engine = MigrationEngine(args.dir)
        migrations = await engine.showmigrations(db)

        if not migrations:
            logger.info("No migrations found.")
        else:
            for m in migrations:
                mark = "[X]" if m["applied"] else "[ ]"
                logger.opt(raw=True).info(f"  {mark} {m['name']}\n")

        await db.disconnect()

    asyncio.run(_run())


def cmd_rollback(args):
    """Rollback most recent migration."""
    from hyperdjango.database import Database, set_db
    from hyperdjango.migrations import MigrationEngine

    db_url = _get_db_url(args)

    async def _run():
        db = Database(db_url)
        await db.connect()
        set_db(db)

        engine = MigrationEngine(args.dir)
        rolled_back = await engine.rollback(db, target=args.target)

        if rolled_back:
            for name in rolled_back:
                logger.opt(raw=True).info(f"  Rolled back: {name}\n")
            logger.success("{count} migration(s) rolled back.", count=len(rolled_back))
        else:
            logger.info("Nothing to rollback.")

        await db.disconnect()

    asyncio.run(_run())


def cmd_db(args):
    """Database management subcommands."""
    from hyperdjango.database import Database, set_db
    from hyperdjango.migrations import MigrationEngine

    if args.db_command == "verify":
        db_url = _get_db_url(args)
        if args.app:
            _load_app(args.app)

        async def _run():
            db = Database(db_url)
            await db.connect()
            set_db(db)

            engine = MigrationEngine()
            result = await engine.verify(db)

            if result["matches"]:
                logger.success("Schema matches models. No drift detected.")
            else:
                logger.warning(
                    "Schema drift detected ({count} issues):",
                    count=len(result["drift"]),
                )
                for issue in result["drift"]:
                    logger.opt(raw=True).info(f"  - {issue}\n")

            await db.disconnect()

        asyncio.run(_run())

    elif args.db_command == "snapshot":
        db_url = _get_db_url(args)

        async def _run():
            db = Database(db_url)
            await db.connect()

            engine = MigrationEngine(args.dir)
            filepath = await engine.snapshot(db)
            logger.success("Snapshot saved: {filepath}", filepath=filepath)

            await db.disconnect()

        asyncio.run(_run())

    elif args.db_command == "extensions":
        from hyperdjango import db_extensions

        # dynamic-attr: args is an argparse.Namespace — "ext_command" is only set when the extensions subparser ran
        if getattr(args, "ext_command", None) == "list":
            sys.exit(db_extensions.cli_list())
        # dynamic-attr: args is an argparse.Namespace — "ext_command" is only set when the extensions subparser ran
        elif getattr(args, "ext_command", None) == "ensure":
            db_url = _get_db_url(args)
            only = tuple(args.only) if args.only else None
            sys.exit(db_extensions.cli_ensure(db_url, only=only))
        else:
            logger.error("Usage: hyper db extensions {{list|ensure}}")
            sys.exit(1)

    elif args.db_command == "doctor":
        from hyperdjango import db_doctor

        sys.exit(db_doctor.main(args.database))

    else:
        logger.error("Usage: hyper db {{verify|snapshot|extensions|doctor}}")
        sys.exit(1)


def cmd_collectstatic(args):
    """Collect static files with content-hash filenames."""
    from hyperdjango.staticfiles import (
        ManifestStaticFilesStorage,
        set_manifest_storage,
    )

    # If app specified, load it to get static_dirs config
    static_dirs = args.static_dirs
    if args.app:
        app = _load_app(args.app)
        if hasattr(app, "static_dir") and app.static_dir:
            static_dirs = [app.static_dir]

    storage = ManifestStaticFilesStorage(
        static_dirs=static_dirs,
        static_root=args.static_root,
        max_post_process_passes=0 if args.no_post_process else 5,
    )

    logger.info("Collecting static files from: {dirs}", dirs=", ".join(static_dirs))
    logger.info("Destination: {dest}", dest=str(Path(args.static_root).resolve()))
    if args.dry_run:
        logger.info("(dry run — no files will be written)")
    elif args.clear:
        logger.info("(clearing destination first)")

    result = storage.collectstatic(clear=args.clear, dry_run=args.dry_run)

    logger.opt(raw=True).info(f"  Copied:         {result['copied']} files\n")
    logger.opt(raw=True).info(f"  Post-processed: {result['post_processed']} passes\n")

    if result["errors"]:
        logger.error("  Errors:         {count}", count=len(result["errors"]))
        for err in result["errors"]:
            logger.opt(raw=True).info(f"    - {err}\n")

    if not args.dry_run:
        manifest_path = str(Path(args.static_root).resolve() / "staticfiles.json")
        logger.opt(raw=True).info(f"\n  Manifest: {manifest_path}\n")
        manifest = storage.load_manifest()
        logger.opt(raw=True).info(f"  Entries:  {len(manifest)}\n")

    set_manifest_storage(storage)
    logger.success("Done.")


def cmd_shell(args):
    """Start an interactive Python shell with auto-imported HyperDjango modules."""
    from hyperdjango.database import Database, set_db

    db_url = args.database or resolve_database_url()

    # Build namespace with auto-imports
    namespace = {}

    # Core framework
    namespace["HyperApp"] = hyperdjango.HyperApp
    namespace["Request"] = hyperdjango.Request
    namespace["Response"] = hyperdjango.Response

    # Models and ORM
    from hyperdjango.models import Field, ManyToManyField, Model

    namespace["Model"] = Model
    namespace["Field"] = Field
    namespace["ManyToManyField"] = ManyToManyField

    # Database
    namespace["Database"] = Database
    namespace["set_db"] = set_db

    # Expressions
    from hyperdjango.expressions import (
        Avg,
        Case,
        Count,
        F,
        Max,
        Min,
        Sum,
        Value,
        When,
    )

    namespace.update(
        {
            "F": F,
            "Value": Value,
            "Count": Count,
            "Sum": Sum,
            "Avg": Avg,
            "Max": Max,
            "Min": Min,
            "Case": Case,
            "When": When,
        }
    )

    # Forms
    from hyperdjango.forms import Form, ModelForm

    namespace["Form"] = Form
    namespace["ModelForm"] = ModelForm

    # Auth
    from hyperdjango.auth.user import User

    namespace["User"] = User

    # Cache
    from hyperdjango.cache import LocMemCache
    from hyperdjango.database_cache import DatabaseCache

    namespace["LocMemCache"] = LocMemCache
    namespace["DatabaseCache"] = DatabaseCache

    # Signals
    from hyperdjango.signals import (
        Signal,
        post_delete,
        post_save,
        pre_delete,
        pre_save,
    )

    namespace.update(
        {
            "Signal": Signal,
            "pre_save": pre_save,
            "post_save": post_save,
            "pre_delete": pre_delete,
            "post_delete": post_delete,
        }
    )

    # Paginator
    from hyperdjango.paginator import Paginator

    namespace["Paginator"] = Paginator

    # Logger
    namespace["logger"] = logger

    # Load app if specified (registers models)
    if args.app:
        app = _load_app(args.app)
        namespace["app"] = app

    # Connect database if URL available
    db = None
    if db_url:
        try:
            db = Database(db_url)
            asyncio.run(db.connect())
            set_db(db)
            namespace["db"] = db
            logger.info(
                "Database connected: {db_display}",
                db_display=db_url.split("@")[-1] if "@" in db_url else db_url,
            )
        # blind-except: interactive shell must still open when the database is unreachable; the failure is logged and the shell continues without db
        except Exception as e:
            logger.warning("Database connection failed: {error}", error=e)
            logger.info("Shell opened without database connection.")

    # The whole point of the shell namespace is that awaiting works, so asyncio
    # belongs in it before ANY code runs against it — including -c, which used
    # to execute one step too early and raise NameError on the very call the
    # banner tells the user to make.
    namespace["asyncio"] = asyncio

    # Execute command if -c flag
    if args.exec_command:
        exec(args.exec_command, namespace)  # noqa: S102
        if db:
            asyncio.run(db.disconnect())
        return

    banner = (
        f"HyperDjango {hyperdjango.__version__} interactive shell\n"
        f"Auto-imported: {', '.join(sorted(namespace.keys()))}\n"
        f"Use asyncio.run() for async operations."
    )

    # IPython is the only genuinely OPTIONAL import here — a third-party
    # convenience, not part of the framework. Everything else above is
    # first-party and must fail loudly if it cannot be imported.
    try:
        from IPython import start_ipython

        logger.opt(raw=True).info(f"{banner}\n")
        start_ipython(argv=[], user_ns=namespace, display_banner=False)
    except ImportError:
        code.interact(banner=banner, local=namespace)

    if db:
        asyncio.run(db.disconnect())


def cmd_dbshell(args):
    """Open psql connected to the database."""
    db_url = args.database or resolve_database_url()
    if not db_url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        sys.exit(1)

    # Check psql is available
    psql = shutil.which("psql")
    if not psql:
        logger.error("psql not found. Install PostgreSQL client tools.")
        sys.exit(1)

    # psql is handed the URL itself, as its connection string, so libpq reads
    # every parameter on it exactly as it would for any other client: the
    # schema in `options`, `sslmode`, `application_name`, and a refusal by name
    # for anything it does not know. The URL used to be taken apart into -h/-p/
    # -U flags, which dropped its whole query string on the way. Two things are
    # changed first. The password moves to PGPASSWORD, decoded, so it is not on
    # a command line every process on the host can read. And this framework's
    # own `search_path=` spelling — which libpq would refuse — is moved into
    # `options`, appended last so it wins over a `-c search_path` already there,
    # the precedence the native driver and `split_search_path` both use.
    located = split_search_path(db_url)
    parts = urlsplit(located.url)
    # Inherit the current environment to hand down to the spawned `psql` process.
    # env-boundary: subprocess-env propagation (+PGPASSWORD below), not a config read.
    env = dict(os.environ)
    if parts.password:
        env["PGPASSWORD"] = unquote(parts.password)
    userinfo, at, hostport = parts.netloc.rpartition("@")
    netloc = f"{userinfo.partition(':')[0]}@{hostport}" if at else hostport
    query = parts.query
    if located.url != db_url and located.search_path:
        pairs = parse_qsl(query, keep_blank_values=True)
        options = [value for key, value in pairs if key == "options"]
        kept = [(key, value) for key, value in pairs if key != "options"]
        merged = " ".join([*options, f"-csearch_path={located.search_path}"])
        query = urlencode([*kept, ("options", merged)], quote_via=quote)
    conninfo = unsplit_url(parts._replace(netloc=netloc, query=query))
    cmd = [psql, "--dbname", conninfo]

    host = parts.hostname or "localhost"
    port = parts.port or 5432
    dbname = unquote(parts.path.lstrip("/")) if parts.path else ""
    logger.info(
        "Connecting to {host}:{port}/{dbname}", host=host, port=port, dbname=dbname
    )
    try:
        result = subprocess.run(cmd, env=env)
        sys.exit(result.returncode)
    except KeyboardInterrupt:
        pass


def _topological_sort_tables(tables: dict) -> list[str]:
    """Sort table names by FK dependencies (referenced tables first).

    Ordered by the platform's graph order (``hyperdjango.graphorder``).
    Ensures generated model file has referenced models defined before
    models that reference them via foreign keys.
    """
    # Build dependency graph: each table depends on its FK targets
    graph = {}
    for name, table in tables.items():
        deps = set()
        for con in table.constraints:
            if con.type == "f" and con.fk_table and con.fk_table in tables:
                deps.add(con.fk_table)
        graph[name] = deps

    try:
        return graphorder.order(graph)
    except GraphCycle as found:
        # Tables on a FK cycle follow the rest alphabetically: a generated
        # model file can only reference one of them forward.
        return [*found.placed, *sorted(str(name) for name in found.unplaced)]


def cmd_inspectdb(args):
    """Generate HyperApp Model classes from existing database tables."""
    from hyperdjango.database import Database
    from hyperdjango.migrations import DatabaseIntrospector

    db_url = _get_db_url(args)

    async def _run():
        db = Database(db_url)
        await db.connect()

        # dynamic-attr: args is an argparse.Namespace — "include_views" is only set by subparsers that define the flag
        include_views = getattr(args, "include_views", False)
        snapshot = await DatabaseIntrospector.introspect(
            db,
            schema=args.schema,
            include_views=include_views,
        )

        # Filter tables if specified
        tables = snapshot.tables
        if args.table:
            tables = {name: t for name, t in tables.items() if name in args.table}

        if not tables:
            logger.info("No tables found.")
            await db.disconnect()
            return

        # Determine which types are used for dynamic imports
        used_types = set()
        for table in tables.values():
            for col in table.columns.values():
                py_type = _pg_to_python_type(col.type_name)
                used_types.add(py_type)

        # Topological sort by FK dependencies (referenced tables first)
        sorted_names = _topological_sort_tables(tables)

        # Redirect output to file if --output specified
        # dynamic-attr: args is an argparse.Namespace — "output" is only set by subparsers that define --output
        output_file = getattr(args, "output", None)
        original_stdout = sys.stdout
        if output_file:
            sys.stdout = Path(output_file).open("w", encoding="utf-8")  # noqa: SIM115 — intentionally bare; replaces sys.stdout, closed in finally block

        try:
            # Generate model code (writes to stdout, which may be redirected to --output file)
            sys.stdout.write('"""\n')
            sys.stdout.write("# Auto-generated by `hyper inspectdb`\n")
            sys.stdout.write(f"# Schema: {args.schema}\n")
            sys.stdout.write(f"# Tables: {len(tables)}\n")
            if include_views:
                sys.stdout.write("# Includes views and materialized views\n")
            sys.stdout.write('"""\n')
            sys.stdout.write("\n")
            sys.stdout.write("from hyperdjango.models import Model, Field\n")
            if "datetime" in used_types or "date" in used_types or "time" in used_types:
                dt_imports = []
                if "datetime" in used_types:
                    dt_imports.append("datetime")
                if "date" in used_types:
                    dt_imports.append("date")
                if "time" in used_types:
                    dt_imports.append("time")
                sys.stdout.write(f"from datetime import {', '.join(dt_imports)}\n")
            if "Decimal" in used_types:
                sys.stdout.write("from decimal import Decimal\n")
            sys.stdout.write("\n")

            for table_name in sorted_names:
                if table_name in tables:
                    _generate_model(table_name, tables[table_name])
        finally:
            if output_file:
                sys.stdout.close()
                sys.stdout = original_stdout
                logger.success("Written to {output_file}", output_file=output_file)

        await db.disconnect()

    asyncio.run(_run())


# Python reserved words — column names matching these get a trailing underscore
_PYTHON_RESERVED = frozenset(
    {
        "and",
        "as",
        "assert",
        "async",
        "await",
        "break",
        "class",
        "continue",
        "def",
        "del",
        "elif",
        "else",
        "except",
        "finally",
        "for",
        "from",
        "global",
        "if",
        "import",
        "in",
        "is",
        "lambda",
        "nonlocal",
        "not",
        "or",
        "pass",
        "raise",
        "return",
        "try",
        "while",
        "with",
        "yield",
        "False",
        "None",
        "True",
        # Soft keywords (3.10+) and problematic builtins
        "match",
        "case",
        "type",
    }
)

# PostgreSQL type → Python type mapping for inspectdb
_PG_TYPE_MAP = frozendict(
    {
        # Integer types
        "int2": "int",
        "int4": "int",
        "int8": "int",
        "smallint": "int",
        "integer": "int",
        "bigint": "int",
        "serial": "int",
        "bigserial": "int",
        # Float types
        "float4": "float",
        "float8": "float",
        "real": "float",
        # Precision types (Decimal for accuracy)
        "numeric": "Decimal",
        "decimal": "Decimal",
        "money": "Decimal",
        # Boolean
        "bool": "bool",
        "boolean": "bool",
        # String types
        "text": "str",
        "varchar": "str",
        "bpchar": "str",
        "char": "str",
        "name": "str",
        # Structured string types
        "uuid": "str",
        "json": "str",
        "jsonb": "str",
        "xml": "str",
        "inet": "str",
        "cidr": "str",
        "macaddr": "str",
        # Date/time types
        "timestamptz": "datetime",
        "timestamp": "datetime",
        "date": "date",
        "time": "time",
        "timetz": "time",
        "interval": "str",
        # Binary
        "bytea": "bytes",
        # Array types (PostgreSQL reports these with _ prefix)
        "_int2": "list",
        "_int4": "list",
        "_int8": "list",
        "_float4": "list",
        "_float8": "list",
        "_bool": "list",
        "_text": "list",
        "_varchar": "list",
        "_name": "list",
        "_uuid": "list",
        "_jsonb": "list",
        # Full-text search
        "tsvector": "str",
        "tsquery": "str",
        # Range types
        "int4range": "str",
        "int8range": "str",
        "numrange": "str",
        "tsrange": "str",
        "tstzrange": "str",
        "daterange": "str",
        # Bit types
        "bit": "str",
        "varbit": "str",
        # Geometry
        "point": "str",
        "line": "str",
        "lseg": "str",
        "box": "str",
        "path": "str",
        "polygon": "str",
        "circle": "str",
        # System
        "pg_lsn": "str",
        "oid": "int",
    }
)


def _generate_model(table_name: str, table):
    """Generate a HyperApp Model class from a DbTable."""
    class_name = _table_to_class_name(table_name)

    pk_columns = table.get_pk_columns()
    fk_map = {}
    unique_columns = set()

    # Build FK and unique maps from constraints
    for con in table.constraints:
        if con.type == "f" and len(con.columns) == 1 and con.fk_table:
            fk_map[con.columns[0]] = con.fk_table
        if con.type == "u" and len(con.columns) == 1:
            unique_columns.add(con.columns[0])

    # Composite PK: all columns in the composite key get primary_key=True
    # The ORM uses pk_fields (derived from fields with primary_key=True)
    # to build multi-field WHERE clauses for save/update/delete.
    if len(pk_columns) > 1:
        sys.stdout.write(f"# Composite primary key: ({', '.join(pk_columns)})\n")

    sys.stdout.write(f"class {class_name}(Model):\n")
    sys.stdout.write("    class Meta:\n")
    sys.stdout.write(f'        table = "{table_name}"\n')
    sys.stdout.write("\n")

    for col_name, col in table.columns.items():
        field_args = []
        python_type = _pg_to_python_type(col.type_name)

        # Escape Python reserved words
        safe_name = col_name
        rename_comment = ""
        if col_name in _PYTHON_RESERVED:
            safe_name = f"{col_name}_"
            rename_comment = f"  # Column '{col_name}' renamed — Python keyword"

        # Primary key
        if col_name in pk_columns:
            field_args.append("primary_key=True")
            if col.is_serial:
                field_args.append("auto=True")

        # Foreign key
        if col_name in fk_map:
            fk_table = fk_map[col_name]
            field_args.append(f'foreign_key="{fk_table}"')

        # Preserve max_length from existing schema VARCHAR(N) columns
        if col.char_max_length and col.type_name in _VARCHAR_TYPE_NAMES:
            field_args.append(f"max_length={col.char_max_length}")

        # Unique
        if col_name in unique_columns and col_name not in pk_columns:
            field_args.append("unique=True")

        # Nullable
        if col.nullable:
            python_type = f"{python_type} | None"
            if not col.has_default:
                field_args.append("default=None")

        # Default value (non-serial, non-null)
        comment = rename_comment
        if col.has_default and not col.is_serial and not col.nullable:
            default_expr = col.default_expr or ""
            if default_expr == "true":
                field_args.append("default=True")
            elif default_expr == "false":
                field_args.append("default=False")
            elif default_expr.startswith("'") and default_expr.endswith("'"):
                inner = default_expr[1:-1].replace("''", "'")
                field_args.append(f'default="{inner}"')
            elif _is_numeric_literal(default_expr):
                field_args.append(f"default={default_expr}")
            else:
                comment = f"  # DB default: {default_expr}"
                if rename_comment:
                    comment = rename_comment + comment
        elif rename_comment:
            comment = rename_comment

        args_str = ", ".join(field_args)
        sys.stdout.write(
            f"    {safe_name}: {python_type} = Field({args_str}){comment}\n"
        )

    sys.stdout.write("\n")
    sys.stdout.write("\n")


def _is_numeric_literal(s: str) -> bool:
    """Check if a string is a valid finite numeric literal (int or float, possibly negative).

    Rejects NaN, inf, -inf which are valid for float() but not valid Python defaults.
    """
    try:
        val = float(s)
        return math.isfinite(val)
    except ValueError, TypeError:
        return False


def _table_to_class_name(table_name: str) -> str:
    """Convert table_name to PascalCase class name.

    Handles leading digits by prefixing with 'Table'.
    """
    parts = table_name.replace("-", "_").split("_")
    name = "".join(p.capitalize() for p in parts if p)
    # Ensure valid Python identifier (no leading digit)
    if name and ascii_digits(name[0]):
        name = f"Table{name}"
    return name or "UnnamedTable"


def _pg_to_python_type(type_name: str) -> str:
    """Map PostgreSQL type name to Python type annotation."""
    return _PG_TYPE_MAP.get(type_name, "str")


_PYPROJECT_VERSION_RE = immortal(
    re.compile(
        r'^(?P<prefix>version\s*=\s*")(?P<version>[^"]*)(?P<suffix>")\s*$',
        re.MULTILINE,
    )
)

_DUNDER_VERSION_RE = immortal(
    re.compile(
        r'^(?P<prefix>__version__\s*=\s*")(?P<version>[^"]*)(?P<suffix>")\s*$',
        re.MULTILINE,
    )
)


@dataclass(frozen=True, slots=True)
class VersionAuthority:
    """One file that states this package's version, and where it states it.

    A release has to move every one of these together. ``--apply`` used to
    rewrite ``pyproject.toml`` alone while ``hyperdjango/__init__.py`` kept a
    literal ``__version__`` — and that literal is what ``hyper version``, the
    shell banner and every doctor report an operator attaches to a bug print.
    After a release the running process reported the PREVIOUS version, in the
    one place a version number has to be right.
    """

    label: str
    path: Path
    content: str
    start: int
    end: int
    prefix: str
    version: str
    suffix: str

    def rewritten(self, version: str) -> str:
        """This file's text with its version line set to *version*."""
        return (
            self.content[: self.start]
            + self.prefix
            + version
            + self.suffix
            + self.content[self.end :]
        )


def _read_version_authority(
    label: str, path: Path, pattern: re.Pattern[str]
) -> VersionAuthority | None:
    """The authority *path* states, or None when the file or its line is absent."""
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return None
    found = pattern.search(content)
    if found is None:
        return None
    return VersionAuthority(
        label=label,
        path=path,
        content=content,
        start=found.start(),
        end=found.end(),
        prefix=found.group("prefix"),
        version=found.group("version"),
        suffix=found.group("suffix"),
    )


def collect_version_authorities(pyproject: Path) -> list[VersionAuthority]:
    """Every file that states the version, pyproject first.

    The package ``__init__`` is included when it is there, so a release run
    against a scratch pyproject (a template, a packaging test) still works and
    a release run against the real tree moves both.
    """
    root = pyproject.resolve().parent
    found: list[VersionAuthority] = []
    head = _read_version_authority("pyproject.toml", pyproject, _PYPROJECT_VERSION_RE)
    if head is not None:
        found.append(head)
    dunder = _read_version_authority(
        "hyperdjango/__init__.py __version__",
        root / "hyperdjango" / "__init__.py",
        _DUNDER_VERSION_RE,
    )
    if dunder is not None:
        found.append(dunder)
    return found


def cmd_release(args) -> int:
    """Mint the next canonical release stamp (YYYYMMDDHHMMSSmmm, UTC).

    Reads the previous version from pyproject.toml so the forward-only guard
    has its floor; prints the stamp, its human rendering, and the current git
    commit (for APP_BUILD_COMMIT in the deploy environment). With --apply every
    file that states the version is rewritten together, and a set of files that
    do not already agree is refused before anything is minted or written.
    """
    from hyperdjango.versioning import mint_release_stamp, release_stamp_display

    pyproject = Path(args.pyproject)
    if not pyproject.exists():
        logger.error("Cannot read {path}: no such file", path=pyproject)
        return 1

    authorities = collect_version_authorities(pyproject)
    if not authorities or authorities[0].label != "pyproject.toml":
        logger.error('No `version = "..."` line found in {path}', path=pyproject)
        return 1

    stated = {authority.version for authority in authorities}
    if len(stated) > 1:
        logger.error(
            "The version authorities disagree — reconcile them by hand before "
            "releasing, so the release has one version to move forward from:"
        )
        for authority in authorities:
            logger.error(
                "  {label} ({path}) says {version}",
                label=authority.label,
                path=authority.path,
                version=authority.version,
            )
        return 1

    previous = authorities[0].version
    stamp = mint_release_stamp(last=previous)

    commit = ""
    git = subprocess.run(
        ["git", "rev-parse", "--short", "HEAD"],
        capture_output=True,
        text=True,
        cwd=pyproject.resolve().parent,
    )
    if git.returncode == 0:
        commit = git.stdout.strip()

    print(f"release stamp: {stamp}")
    print(f"released at:   {release_stamp_display(stamp)}")
    print(f"previous:      {previous}")
    if commit:
        print(f"commit:        {commit}  (export HYPER_APP_BUILD_COMMIT={commit})")

    for authority in authorities:
        print(f"authority:     {authority.label} ({authority.path})")

    if args.apply:
        for authority in authorities:
            authority.path.write_text(authority.rewritten(stamp), encoding="utf-8")
            print(f"applied:       {authority.path} version {previous} -> {stamp}")
    else:
        print("(dry run — pass --apply to write every version authority)")
    return 0


def cmd_setup(args):
    """Create tables from app models and optionally seed data.

    Introspects all Model subclasses loaded by the app, generates
    CREATE TABLE IF NOT EXISTS SQL for each, and executes it.

    Usage:
        cd services/hypernews
        hyper setup --app app:app
        hyper setup --app app:app --seed seed:run
        hyper setup --app app:app --drop  # DESTRUCTIVE: drops and recreates
    """
    from hyperdjango.database import Database, ensure_database_exists, set_db
    from hyperdjango.query import _model_registry

    db_url = args.database or resolve_database_url()

    # A harness that asked for progress gets a line per step (see
    # hyperdjango/setup_progress.py); nobody else gets anything.
    progress = SetupProgress.from_environment()
    if progress is not None:
        progress.mark(f"loading {args.app}")

    # Load the app module — this registers all Model subclasses
    if args.yes and not args.drop:
        logger.error("hyper setup: --yes answers --drop's question; there is none")
        sys.exit(2)
    if args.drop and not confirm_destructive(
        f"Drop and recreate every table of {args.app}? Their rows are lost",
        yes=args.yes,
    ):
        print("Cancelled")
        return
    app_obj = _load_app(args.app)
    # The seed is loaded now, through the same loader, so a path that names
    # nothing is refused before any table is created.
    seed_func = _load_seed(args.seed) if args.seed else None

    if not db_url:
        db_url = app_obj.database_url if hasattr(app_obj, "database_url") else ""
    if not db_url:
        logger.error("No database URL. Set DATABASE_URL or use --database.")
        sys.exit(1)

    async def _run():
        db = Database(db_url)
        try:
            await db.connect()
        except OperationalError as connect_exc:
            # setup is the DDL authority — a missing target database is DDL
            # it owns. Provision via the maintenance DB and retry; when the
            # database already existed the failure was something else
            # (auth, server down), so surface the ORIGINAL error.
            try:
                created = await ensure_database_exists(db_url)
            except Exception:
                raise connect_exc from None
            if not created:
                raise
            logger.info("Created missing database for {url}", url=db_url)
            db = Database(db_url)
            await db.connect()
        set_db(db)
        # Every statement from here on is a progress mark. Held open for the
        # rest of the command, which ends with it.
        statements = contextlib.ExitStack()
        if progress is not None:
            progress.mark("connected")
            statements.enter_context(db.execute_wrapper(progress.statement))

        models = list(_model_registry.values())
        if not models:
            logger.warning("No models found. Make sure your app imports its models.")
            await db.disconnect()
            return

        logger.info(
            "Found {count} model(s): {names}",
            count=len(models),
            names=", ".join(m.__name__ for m in models),
        )

        # Everything setup does to the schema is hyperdjango.schema_setup's:
        # extensions, drops, tables in FK order, the repair of tables an older
        # release created, and the declared functions, triggers and views.
        from hyperdjango.db.pgzig_connection import DatabaseError
        from hyperdjango.lockwait import DdlLockTimeout
        from hyperdjango.migrations import SchemaRepairRefused
        from hyperdjango.schema_setup import SchemaSetupFailed, setup_schema

        try:
            report = await setup_schema(models, db=db, drop=args.drop)
        # A table PostgreSQL refused, a repair only an operator can decide, a
        # lock waited out, a declared object refused: each is the command's
        # result, named, with a non-zero exit, never a success line.
        except (SchemaSetupFailed, SchemaRepairRefused, DdlLockTimeout) as refused:
            logger.error("{error}", error=str(refused))
            await db.disconnect()
            sys.exit(1)
        except DatabaseError as e:
            # dynamic-attr: ``__notes__`` is CPython's optional exception-note list — it exists only once add_note() has been called, and there is no non-reflective way to ask
            notes = getattr(e, "__notes__", ())
            logger.error("{error}", error="\n".join((str(e), *notes)))
            await db.disconnect()
            sys.exit(1)
        logger.success("{count} table(s) created.", count=len(report.tables))
        if report.functions or report.triggers or report.views:
            logger.success(
                "  {functions} function(s), {triggers} trigger(s), {views} view(s) "
                "as declared",
                functions=report.functions,
                triggers=report.triggers,
                views=report.views,
            )

        # Ensure default RBAC groups exist if auth tables are present
        rbac_tables = set(report.tables)
        if "hyper_groups" in rbac_tables:
            from hyperdjango.auth.permissions import GroupSpec, PermissionChecker

            checker = PermissionChecker(db)
            await checker.ensure_groups([GroupSpec("staff"), GroupSpec("superuser")])
            logger.success("  RBAC groups ensured: staff, superuser")

        # Run seed function if specified
        if seed_func is not None:
            logger.info("Running seed...")
            if progress is not None:
                progress.mark(f"seed {args.seed}")
            # A seed that boots the application's lifespan starts what the
            # server starts; the serving deployment's clock-driven work (the
            # job fleet's scheduler, monitor and idle jobs) stays the serving processes'
            # (hyperdjango.provisioning), so what a seed run writes does not
            # depend on the minute it ran.
            with provisioning():
                if inspect.iscoroutinefunction(seed_func):
                    await seed_func(db)
                else:
                    seed_func(db)
            logger.success("Seed complete.")

        statements.close()
        await db.disconnect()
        logger.success("Setup complete!")

    asyncio.run(_run())


def cmd_service(args) -> int:
    """Run `hyper service <verb>`.

    The orchestration (subprocess supervision, secret persistence, companion
    wiring) lives in :mod:`hyperdjango.services_runner`, and the systemd verbs
    in :mod:`hyperdjango.services_systemd`, both lazy imports at the top of
    this module (bound on first use), matching
    this module's rule that DB-free commands never pay for subsystems they do
    not touch.

    Routing the systemd verbs from HERE rather than from the runner's own
    dispatch is what keeps the dependency acyclic: ``services_systemd`` builds
    on ``services_runner`` (it reuses its secret resolution and its setup
    driver), so the runner must not import back.
    """
    if args.service_command in ("install", "uninstall"):
        return dispatch_systemd(args)
    return dispatch_services(args)


def cmd_version():
    # The version string is the payload of this command — scripts read it off
    # stdout — so it is written there rather than logged to stderr.
    sys.stdout.write(f"hyperdjango {hyperdjango.__version__}\n")


def _discover_custom_commands(group: str | None = None, *, warn: bool = True) -> None:
    """Import modules that may register @command handlers.

    Sources, in order:
      0. The platform's command group ``group`` names (every one when None,
         none when "") and the ``hyperdjango.commands`` entry points.
      1. HYPER_COMMANDS env — comma-separated module paths (explicit, documented).
      2. A top-level ``commands`` module/package in the project root (convention).

    The convention ``commands`` module, when absent, stays quiet; any other
    module that fails to import is recorded
    (``commands.command_module_failures``) and warned about here, at
    discovery, naming the module and its reason (absent, or the missing
    dependency it names) -- the command the operator ran may resolve
    from another module, so the warning is the one notice they get. The
    unknown-command answer and ``hyper --help`` name it too; ``warn=False``
    is for the help, whose epilog already lists it to the same reader. A
    bundled service's command module (``services.<name>.…``) reads the
    service's environment first -- the installed unit's EnvironmentFile,
    else its ``.env.local`` -- so its secrets need not be exported by hand.
    """
    # Failures are append-only and recorded once per module: the ones past
    # this mark are this discovery's, warned below.
    known_failures = len(command_module_failures())
    # Installed packages name their command modules in the
    # `hyperdjango.commands` entry-point group (as the doctor's plugins do).
    discover_entry_point_commands(group)

    cwd = str(Path.cwd())
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    module_paths: list[str] = []
    env_mods = str(get_setting("COMMANDS") or "")
    for mod in env_mods.split(","):
        mod = mod.strip()
        if mod and mod not in module_paths:
            module_paths.append(mod)
    if "commands" not in module_paths:
        module_paths.append("commands")

    for path in module_paths:
        parts = path.split(".")
        hint = ""
        if len(parts) > 2 and parts[0] == "services" and parts[1] in SERVICES:
            environment = load_service_environment(parts[1])
            hint = (
                f"its service's settings were read from {environment.path}"
                if environment is not None
                else "its service's settings are read from the installed unit's "
                "environment file or the service's .env.local "
                f"({', '.join(str(f) for f in service_environment_files(parts[1]))}); "
                "none was readable, so export them, or run the command as the "
                "account the unit runs as"
            )
        import_command_module(path, absent_is_quiet=path == "commands", hint=hint)

    if warn:
        for failure in command_module_failures()[known_failures:]:
            logger.warning(
                "Command module '{module}' failed to import: {reason}. Its "
                "commands are NOT registered.",
                module=failure.module,
                reason=failure.reason,
            )


def _help_epilog() -> str:
    """``hyper --help``'s closing section: the platform's command groups and
    every plugin command (HYPER_COMMANDS, a project ``commands`` module, the
    ``hyperdjango.commands`` entry points), with any command module that
    failed to import named beside its reason."""
    _discover_custom_commands("", warn=False)
    lines = ["Command groups (`hyper <group>` lists their commands):"]
    width = max(len(word) for word in PLATFORM_COMMAND_GROUPS)
    for word, group in PLATFORM_COMMAND_GROUPS.items():
        lines.append(f"  {word.ljust(width)}  {group.help}")
    plugins = sorted(
        (
            c
            for c in list_commands()
            if c.name.split()[0] not in PLATFORM_COMMAND_GROUPS
        ),
        key=lambda c: c.name,
    )
    lines.append("")
    if plugins:
        lines.append("Plugin commands (`hyper <name> --help` for options):")
        pwidth = max(len(c.name) for c in plugins)
        for c in plugins:
            first = c.help.splitlines()[0] if c.help else ""
            lines.append(f"  {c.name.ljust(pwidth)}  {first}".rstrip())
    else:
        lines.append(
            "Plugin commands: none registered. Register with "
            "@hyperdjango.commands.command and point HYPER_COMMANDS at a "
            "comma-separated list of modules (or keep them in a top-level "
            "`commands` module, or name one in the 'hyperdjango.commands' "
            "entry points)."
        )
    for failure in command_module_failures():
        lines.append(
            f"command module {failure.module} failed to import: {failure.reason}"
        )
    return "\n".join(lines)


def _dispatch_custom_command(name: str, rest: list[str]) -> None:
    """Look up and run a custom @command, exiting with its status code.

    A command's name may be a path (``jobs queues list``): the longest
    registered path the leading words name is run with the rest; words that
    name a group print the group's commands."""
    from hyperdjango.commands import dispatch

    _discover_custom_commands(name)

    sys.exit(dispatch([name, *rest]).exit_code)


def _app_package(import_path: str) -> str:
    """The package an application import path loads from: ``services.rest_api``
    for ``services.rest_api.app:app``, ``app`` for a top-level ``app:app`` —
    which registered models are the application's own."""
    module_name = split_import_path(import_path, default=DEFAULT_APP_VARIABLE).module
    return module_name.rpartition(".")[0] or module_name


def _load_app(import_path):
    """Load a HyperApp from an import path like 'app:app' or
    'services.rest_api.app:app' (``hyperdjango.appload.load_app``, the one
    loader); a path that does not name one is logged and exits 1."""
    try:
        return load_app(import_path)
    except (NotAHyperApp, BadImportPath) as e:
        # A startup precondition: the path names something, and it is not an
        # application -- exit 2, as every command refusing its arguments does.
        logger.error("--app {error}", error=e)
        sys.exit(2)
    except (ImportError, AttributeError) as e:
        logger.error(
            "Error loading app '{import_path}': {error}",
            import_path=import_path,
            error=e,
        )
        sys.exit(1)


def _load_seed(import_path: str) -> Callable[[Database], Awaitable[None] | None]:
    """The ``--seed`` function (``seed:run``; a bare module calls ``run``),
    through :func:`hyperdjango.appload.load_callable`, the loader ``--app``
    uses. A path that does not name a function is logged and exits 2, as
    every command refusing its arguments does."""
    try:
        return load_callable(import_path, default=DEFAULT_SEED_FUNCTION)
    except (BadImportPath, NotCallable, ImportError, AttributeError) as e:
        logger.error("--seed {error}", error=e)
        sys.exit(2)


def cmd_dumpdata(args):
    """Dump model data to JSON fixtures."""
    from hyperdjango.database import Database, set_db
    from hyperdjango.fixtures import (
        dumpdata,
        dumpdata_natural,
        write_dump,
        write_dump_natural,
    )
    from hyperdjango.query import _model_registry

    # Require an explicit target. Defaulting to postgres://localhost/hyperdjango
    # silently pointed dumps at the WRONG database.
    # dynamic-attr: args is an argparse.Namespace shared across subcommands — "database" is only set by subparsers that define --database
    db_url = getattr(args, "database", None) or resolve_database_url()
    if not db_url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        sys.exit(1)
    db = Database(db_url)

    async def _run():
        await db.connect()
        set_db(db)
        try:
            if args.models:
                model_classes = []
                for name in args.models:
                    model_cls = _model_registry.get(name)
                    if model_cls is None:
                        logger.error("Unknown model table '{name}'", name=name)
                        logger.info(
                            "Available: {available}",
                            available=", ".join(sorted(_model_registry.keys())),
                        )
                        sys.exit(1)
                    model_classes.append(model_cls)
            else:
                model_classes = list(_model_registry.values())

            # Streamed either way — into the file, or straight onto stdout —
            # so a dump never holds a table's rows or its JSON text whole.
            if args.natural_key is not None:
                if len(model_classes) != 1:
                    logger.error("--natural-key requires exactly one model")
                    sys.exit(1)
                if args.output:
                    await dumpdata_natural(
                        model_classes[0],
                        args.natural_key,
                        indent=args.indent,
                        output_path=args.output,
                    )
                else:
                    await write_dump_natural(
                        model_classes[0],
                        args.natural_key,
                        sys.stdout,
                        indent=args.indent,
                    )
            elif args.output:
                await dumpdata(
                    model_classes, output_path=args.output, indent=args.indent
                )
            else:
                await write_dump(model_classes, sys.stdout, indent=args.indent)

            if args.output:
                logger.success("Dumped to {output}", output=args.output)
            else:
                sys.stdout.write("\n")
        finally:
            await db.disconnect()

    asyncio.run(_run())


def cmd_loaddata(args):
    """Load JSON fixtures into database."""
    from hyperdjango.database import Database, set_db
    from hyperdjango.fixtures import loaddata

    fixture_path = args.fixture
    if not Path(fixture_path).is_file():
        logger.error("Fixture file not found: {path}", path=fixture_path)
        sys.exit(1)

    # Require an explicit target. Defaulting to postgres://localhost/hyperdjango
    # silently loaded fixtures into the WRONG database.
    # dynamic-attr: args is an argparse.Namespace shared across subcommands — "database" is only set by subparsers that define --database
    db_url = getattr(args, "database", None) or resolve_database_url()
    if not db_url:
        logger.error("No database URL. Pass --database or set DATABASE_URL.")
        sys.exit(1)
    db = Database(db_url)

    async def _run():
        await db.connect()
        set_db(db)
        try:
            result = await loaddata(
                fixture_path,
                db=db,
                bypass_write_authority=args.bypass_write_authority,
            )
            logger.info("Created: {created}", created=result.created)
            logger.info("Updated: {updated}", updated=result.updated)
            if result.skipped:
                logger.info("Skipped: {skipped}", skipped=result.skipped)
            if result.errors:
                logger.error("Errors ({count}):", count=len(result.errors))
                for err in result.errors:
                    logger.opt(raw=True).info(f"  - {err}\n")
            if not result.errors:
                logger.success("Fixtures loaded successfully.")
            sys.exit(1 if result.errors else 0)
        finally:
            await db.disconnect()

    asyncio.run(_run())


if __name__ == "__main__":
    # Propagate the exit code: subcommands that `return` a status (release,
    # service) are also invoked via `python -m hyperdjango.cli`, and dropping
    # the return value there made a failure look like a success.
    sys.exit(main())
