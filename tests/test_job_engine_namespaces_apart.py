"""Gate: the job engine's platform settings and jobs.toml's variables never share a name.

The ``JOBS_`` prefix used to name two things: the job engine's platform
settings (``JOBS_DATABASE_URL``, ``JOBS_LOG_LEVEL``, ... -- environment
``HYPER_JOBS_*``) and the ``jobs.toml`` overrides (``JOBS_<KEY>``,
``JOBS_<TABLE>_<FIELD>``). An operator who wrote the setting's own name in the
environment set something nothing read, and the two namespaces were held apart
only by a refusal (``refuse_bare_setting_variables``) every surface had to
remember to call.

One namespace per thing: the platform settings are ``JOB_ENGINE_*`` (their
environment variables ``HYPER_JOB_ENGINE_*``, like every other setting's
``HYPER_<NAME>``), and ``JOBS_*`` is ``jobs.toml``'s alone. Held here:

* no registered setting is named ``JOBS_...`` (the jobs.toml prefix);
* no jobs.toml variable is a setting's name or its ``HYPER_`` variable;
* neither prefix is a prefix of the other.
"""

from __future__ import annotations

from hyperdjango.conf import SETTING_DEFINITIONS
from hyperdjango.jobs.config import ENV_PREFIX, environment_keys
from hyperdjango.jobs.db import JOB_ENGINE_SETTING_PREFIX

TOML_PREFIX = f"{ENV_PREFIX}_"


def test_no_setting_is_named_like_a_jobs_toml_variable():
    clashing = sorted(
        name for name in SETTING_DEFINITIONS if name.startswith(TOML_PREFIX)
    )
    assert not clashing, (
        f"settings named {TOML_PREFIX}*: {clashing} -- that prefix is jobs.toml's; "
        f"the job engine's settings are {JOB_ENGINE_SETTING_PREFIX}*"
    )


def test_no_jobs_toml_variable_is_a_setting():
    settings = frozenset(SETTING_DEFINITIONS)
    variables = frozenset(f"HYPER_{name}" for name in settings)
    clashing = sorted(
        key for key in environment_keys() if key in settings or key in variables
    )
    assert not clashing, f"jobs.toml variables that are settings: {clashing}"


def test_the_engine_settings_exist_under_their_own_prefix():
    engine = sorted(
        name
        for name in SETTING_DEFINITIONS
        if name.startswith(JOB_ENGINE_SETTING_PREFIX)
    )
    assert "JOB_ENGINE_DATABASE_URL" in engine, engine


def test_neither_prefix_contains_the_other():
    assert not TOML_PREFIX.startswith(JOB_ENGINE_SETTING_PREFIX)
    assert not JOB_ENGINE_SETTING_PREFIX.startswith(TOML_PREFIX)
