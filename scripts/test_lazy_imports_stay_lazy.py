"""What a PEP 810 lazy import defers stays deferred, and the name still works.

Since 3.15 every import that used to sit inside a function — the package's
lazy exports, the channels and OAuth2 subsystems an app only gets by
declaring them, the cache <-> cache_adapters cycle, Django as an optional
dependency — is a ``lazy`` import at its module's top (see
``scripts/test_no_nested_imports_on_request_paths.py``, whose exception list
is now empty). A lazy binding is reified by its first USE, so one module-level
use, or a new eager import elsewhere, would quietly import the module at load
again: the native extension at package init (which build tools must not
need), or the channel/OAuth2 models, which every app would then be given as
tables.

Each case imports one module in a fresh interpreter
(``scripts/_lazy_import_probe.py``) and checks the deferred modules are not
loaded; then, in this process, that using the names gives the real objects.

# hyper-test: unit
"""

import json
import subprocess
import sys
from pathlib import Path

import hyperdjango
import hyperdjango.jobs
import hyperdjango.orgs
from hyperdjango.testkit import check, finish, run_main

_PROBE = Path(__file__).resolve().parent / "_lazy_import_probe.py"

#: The job engine proper: its client, registry, models and worker runtime.
_JOB_ENGINE: tuple[str, ...] = (
    "hyperdjango.jobs.client",
    "hyperdjango.jobs.registry",
    "hyperdjango.jobs.models",
    "hyperdjango.jobs.pj",
)

#: module imported → modules that importing it must NOT load.
CASES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "hyperdjango",
        ("hyperdjango.app", "hyperdjango.models", "hyperdjango._hyperdjango_native"),
    ),
    (
        "hyperdjango.app",
        (
            "hyperdjango.channels",
            "hyperdjango.auth.oauth2",
            "hyperdjango.auth.sessions",
        ),
    ),
    ("hyperdjango.orgs", ("hyperdjango.orgs.routes", "hyperdjango.orgs.admin")),
    ("hyperdjango.conf", ("django.conf", "django.test.signals")),
    ("hyperdjango.cache", ("hyperdjango.cache_adapters",)),
    # The `hyper` CLI builds its parser from tachyon's tables and must start
    # with no native extension built (`hyper doctor` reports that).
    ("hyperdjango.tachyon", ("hyperdjango._hyperdjango_native",)),
    # The subsystems that keep a job queue (hyperdjango.queueing.Queue) load
    # none of the engine: its models would join every application's schema
    # (the doctor judged the engine's functions in apps without jobs), and its
    # worker runtime every application's import. The engine loads when the
    # application builds a JobQueue. The package itself may load: its
    # exports are lazy, and the in-process task queue reads the enqueue rules
    # and the retry delay from its two leaf modules.
    *(
        (module, _JOB_ENGINE)
        for module in (
            "hyperdjango.changefeed",
            "hyperdjango.notifications",
            "hyperdjango.webhooks",
            "hyperdjango.outcalls",
            "hyperdjango.messaging",
            "hyperdjango.tasks",
            "hyperdjango.jobs",
            "hyperdjango.jobs.enqueue_rules",
            "hyperdjango.jobs.retry_strategies",
        )
    ),
    (
        "hyperdjango.validation",
        (
            "hyperdjango.validation.forms",
            "hyperdjango.validation.serializers",
            "hyperdjango.validation.model_validation",
        ),
    ),
)


def _loaded(module: str, watched: tuple[str, ...]) -> list[str]:
    done = subprocess.run(
        [sys.executable, str(_PROBE), module, *watched],
        capture_output=True,
        text=True,
        timeout=120,
        check=True,
    )
    return json.loads(done.stdout.strip().splitlines()[-1])["loaded"]


def test_deferred_modules_are_not_loaded() -> None:
    for module, watched in CASES:
        loaded = _loaded(module, watched)
        check(
            f"importing {module} loads none of {', '.join(watched)}", not loaded, loaded
        )


def test_the_names_resolve_on_use() -> None:
    check("hyperdjango.HyperApp is the class", isinstance(hyperdjango.HyperApp, type))
    # dynamic-attr: each exported name, read off the package by the name __all__
    # lists it under — the reification of a lazy binding is what is checked.
    unresolved = [n for n in hyperdjango.__all__ if getattr(hyperdjango, n) is None]
    check("every name in __all__ resolves", not unresolved, unresolved)
    # dynamic-attr: the same reification, over the job engine's lazy exports.
    unresolved_jobs = [
        n for n in hyperdjango.jobs.__all__ if getattr(hyperdjango.jobs, n) is None
    ]
    check(
        "every name in hyperdjango.jobs.__all__ resolves",
        not unresolved_jobs,
        unresolved_jobs,
    )
    check(
        "hyperdjango.jobs.JobClient is the class",
        isinstance(hyperdjango.jobs.JobClient, type),
    )
    check(
        "hyperdjango.orgs.orgs_router is callable",
        callable(hyperdjango.orgs.orgs_router),
    )
    check(
        "register_org_admin is callable", callable(hyperdjango.orgs.register_org_admin)
    )


def main() -> bool:
    test_deferred_modules_are_not_loaded()
    test_the_names_resolve_on_use()
    return finish()


if __name__ == "__main__":
    run_main(main)
