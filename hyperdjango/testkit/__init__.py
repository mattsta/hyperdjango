"""HyperDjango test toolkit — the shared surface for the standalone test suite.

This package is framework surface (like ``django.test``). It gives every
``scripts/test_*.py`` program one import path for four things: the assertion
harness (:class:`TestRun`, :func:`check`, :func:`finish`, :func:`run_main`), the
determinism helpers (:func:`wait_until`, :func:`await_until`, :func:`tamper`),
the end-to-end HTTP/WebSocket primitives (:class:`AppRunner`,
:class:`Session`, :class:`E2EResponse`, ``http_*``, :func:`sse_post`,
:func:`build_multipart`), and schema provisioning (:func:`hyper_setup`) — the
one way a test or benchmark runs ``hyper setup``, with its timeout derived from
the runner's published per-file budget instead of a hand-written literal.

Test-environment contract (AUTHORITATIVE)
-----------------------------------------
The test runner OWNS each subprocess's environment. The ambient shell / CI
environment is NOT passed through, except a documented allowlist for reaching
Postgres: ``PGHOST``, ``PGUSER``, ``PGPORT``, ``PGPASSWORD``. Everything a test
observes about configuration is therefore what the runner set — never what the
invoking shell happened to export.

Database locators are assigned per resource kind, never inherited:

- ``unit`` and ``db_shared`` tests get DB locators SCRUBBED
  (``DATABASE_URL``, ``HYPER_DATABASE_URL``, ``PGDATABASE`` removed), so they
  see the same clean environment as a fresh developer machine. A ``unit`` test
  that unexpectedly reaches the database takes the deterministic "no database
  configured" path instead of silently connecting to a foreign CI database;
  ``db_shared`` falls back to its hardcoded ``hyperdjango_test``.
- ``db_isolated`` and ``e2e`` tests receive an EXPLICIT per-run isolated
  ``DATABASE_URL`` (and matching ``HYPER_DATABASE_URL`` / ``PGDATABASE``) so
  concurrent files never share schema or rows.

Deployment-tuning variables (``HYPER_POOL_SIZE``, ``HYPER_THREAD_POOL_SIZE``)
are NEVER injected, so a test can assert the framework's built-in defaults.

Marker taxonomy
---------------
Every ``scripts/test_*.py`` declares exactly ONE resource kind, on its own line:

    # hyper-test: <kind>

where ``<kind>`` is one of — a RESOURCE contract only, not a scheduling hint:

- ``unit`` — no database, no native server.
- ``db_isolated`` — needs a private, per-run database.
- ``db_django`` — needs the Django-integration database.
- ``db_shared`` — uses the shared ``hyperdjango_test`` database.
- ``e2e`` — starts a live app server (``AppRunner``).

Scheduling and reliability concerns ride on orthogonal markers, one per line:

- ``# hyper-test-timeout: <seconds>`` — per-file override of the global budget,
  for a genuinely heavy file rather than raising the budget for everyone.
- ``# hyper-test-concurrency: low`` — schedule with reduced parallelism, for a
  starvation-sensitive file.
- ``# hyper-test-flaky: <reason>`` — quarantine with a mandatory reason; the
  file still runs, retries once, and is counted in a visible flaky tally.
"""

from __future__ import annotations

from .dbrelease import (
    DEFERRED_DROPS_ENV,
    DropLedger,
    ReleaseOutcome,
    drop_now,
    release_database,
)
from .dbsetup import (
    HyperSetupError,
    SetupAttempt,
    SetupFailure,
    SetupFailureKind,
    SetupStallPolicy,
    file_budget_seconds,
    hyper_setup,
    resolve_policy,
    setup_command,
)
from .determinism import (
    EventNeverSignalled,
    await_event,
    await_until,
    event_wait_ceiling,
    tamper,
    wait_until,
)
from .e2e import (
    AppRunner,
    E2EResponse,
    PortHeldElsewhereError,
    PortHolder,
    Session,
    build_multipart,
    connect_with_retry,
    http_delete,
    http_get,
    http_post,
    http_put,
    reclaim_port,
    sse_post,
    test_port_offset,
    wait_for_port_free,
)
from .harness import TestRun, check, finish, run_main
from .isolation import (
    SHARED_DATABASES,
    database_name,
    isolated_database_locator,
    isolated_database_url,
)
from .naming import (
    MAX_IDENT,
    SCRATCH_ROOT,
    SCRIPTS_DIR_ENV,
    TEST_DB_NAME_RE,
    e2e_schema_name,
    normalize_stem,
    runner_schema_name,
    scratch_dir,
    stub_scripts_dir,
    unique_db_name,
)
from .property import CI_PROFILE, DEV_PROFILE, run_property
from .reads import E2EContractError
from .settings import override_setting

# Lazy: the command runner imports hyperdjango.commands, which loads the
# native extension, and this package is on the test runner's and the build's
# bootstrap spine, which must import with no (or a stale) native build.
lazy from .commands import CommandRun, invoke_command

__all__ = [
    "CI_PROFILE",
    "DEFERRED_DROPS_ENV",
    "DEV_PROFILE",
    "MAX_IDENT",
    "SCRATCH_ROOT",
    "SCRIPTS_DIR_ENV",
    "SHARED_DATABASES",
    "TEST_DB_NAME_RE",
    "AppRunner",
    "CommandRun",
    "DropLedger",
    "E2EContractError",
    "E2EResponse",
    "EventNeverSignalled",
    "PortHeldElsewhereError",
    "PortHolder",
    "ReleaseOutcome",
    "HyperSetupError",
    "Session",
    "SetupAttempt",
    "SetupFailure",
    "SetupFailureKind",
    "SetupStallPolicy",
    "TestRun",
    "await_event",
    "await_until",
    "build_multipart",
    "check",
    "database_name",
    "drop_now",
    "connect_with_retry",
    "e2e_schema_name",
    "event_wait_ceiling",
    "finish",
    "http_delete",
    "http_get",
    "http_post",
    "http_put",
    "file_budget_seconds",
    "hyper_setup",
    "invoke_command",
    "isolated_database_locator",
    "isolated_database_url",
    "normalize_stem",
    "override_setting",
    "reclaim_port",
    "release_database",
    "resolve_policy",
    "run_main",
    "run_property",
    "runner_schema_name",
    "scratch_dir",
    "stub_scripts_dir",
    "setup_command",
    "sse_post",
    "test_port_offset",
    "tamper",
    "unique_db_name",
    "wait_for_port_free",
    "wait_until",
]
