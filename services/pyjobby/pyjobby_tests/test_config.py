"""PyJobby's configuration: a :class:`JobsConfig`, read as DATA.

The configuration loads through the platform's site-config authority:
``JOBS_<FIELD>`` environment variables over ``jobs.toml`` over the
defaults. These tests pin the whole contract: each key arrives typed, with
its default when absent; the environment overrides the file; a value of the
wrong type is refused naming the key; and the refusals the platform loader
does not make itself are made here -- an unknown key (at the top level and
inside a table), a top-level key written under a table header, a retired
key, a ``.py`` config, an oversized file. A ``${NAME}`` in
a value is the environment variable's value, an unset one refused by name.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from hyperdjango.jobs import db
from hyperdjango.jobs.config import (
    DEFAULT_CONFIG_PATH,
    KNOWN_TOP_LEVEL_KEYS,
    RETIRED_KEYS,
    ConfigError,
    JobsConfig,
    RetiredConfigKey,
    load_jobs_config,
)
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING
from hyperdjango.jobs.monitor import policy_of
from hyperdjango.jobs.retry_strategies import MAX_ATTEMPTS_CEILING
from hyperdjango.jobs.schema import describe_db_target


def write(tmp_path, text: str, name: str = "jobs.toml") -> str:
    path = tmp_path / name
    path.write_text(text)
    return str(path)


class TestLoading:
    def test_every_key_arrives_typed(self, tmp_path):
        path = write(
            tmp_path,
            """
priority_ceiling = 900
app_version = "v7"
liveness_grace_seconds = 45
""",
        )

        cfg = load_jobs_config(path)

        assert cfg.priority_ceiling == 900
        assert cfg.app_version == "v7"
        assert cfg.declared_app_version == "v7"
        assert cfg.liveness_grace_seconds == 45.0
        assert isinstance(cfg.liveness_grace_seconds, float)

    def test_absent_keys_take_their_defaults(self, tmp_path):
        """TOML has no null: an optional setting is omitted, and the default
        is the one every surface shares -- the platform ceiling and liveness
        grace, no app version pinned."""
        cfg = load_jobs_config(write(tmp_path, "\n"))

        assert cfg.priority_ceiling == DEFAULT_PRIORITY_CEILING
        assert cfg.liveness_grace_seconds == db.DEFAULT_LIVENESS_GRACE_SECONDS
        assert cfg.declared_app_version is None
        assert cfg == JobsConfig()

    def test_the_shipped_config_loads_through_the_real_loader(self):
        """The repo's own jobs.toml is the file operators copy, so it is
        checked the way a daemon checks it -- and by WHERE each setting
        landed: a ``priority_ceiling`` written under a table header once passed a
        bare ``tomllib`` check while belonging to the table."""
        shipped = Path(__file__).resolve().parent.parent / "jobs.toml"

        cfg = load_jobs_config(str(shipped))

        assert cfg.priority_ceiling == 1000
        assert cfg.liveness_grace_seconds == 60.0

    def test_the_monitor_and_scheduler_tables_are_one_declaration(
        self, tmp_path, monkeypatch
    ):
        """``[monitor]`` and ``[scheduler]`` are read like ``[worker]``: the
        file, then ``JOBS_<TABLE>_<FIELD>``; the embedded monitor policy is
        built from the same table and the deployment's liveness threshold."""
        path = tmp_path / "jobs.toml"
        path.write_text(
            "liveness_grace_seconds = 25\n"
            "[monitor]\nretention_days = 7\nclaimed_grace_seconds = 90\n"
            "[scheduler]\nscheduler_interval_seconds = 2.5\n"
        )
        monkeypatch.setenv("JOBS_MONITOR_RETENTION_DAYS", "3")
        cfg = load_jobs_config(str(path))
        assert cfg.monitor.retention_days == 3.0  # the variable over the file
        assert cfg.monitor.claimed_grace_seconds == 90.0
        assert cfg.scheduler.scheduler_interval_seconds == 2.5
        assert cfg.scheduler.ceiling(cfg) == cfg.priority_ceiling
        policy = policy_of(
            cfg.monitor, liveness_grace_seconds=cfg.liveness_grace_seconds
        )
        assert policy.retention_days == 3.0
        assert policy.claimed_grace_seconds == 90.0
        assert policy.liveness_grace_seconds == 25.0


class TestTheEnvironmentOverridesTheFile:
    """``JOBS_<FIELD>`` wins over the file: the platform's rule for every
    service's configuration."""

    def test_each_scalar_key_has_a_variable(self, tmp_path, monkeypatch):
        monkeypatch.setenv("JOBS_PRIORITY_CEILING", "5000")
        monkeypatch.setenv("JOBS_APP_VERSION", "2026.11.04+abc")
        monkeypatch.setenv("JOBS_LIVENESS_GRACE_SECONDS", "300")
        path = write(
            tmp_path,
            'priority_ceiling = 900\napp_version = "v1"\nliveness_grace_seconds = 45\n',
        )

        cfg = load_jobs_config(path)

        assert cfg.priority_ceiling == 5000
        assert cfg.app_version == "2026.11.04+abc"
        assert cfg.liveness_grace_seconds == 300.0

    def test_the_environment_applies_with_no_file(self, tmp_path, monkeypatch):
        """No file -- an absent default path, or a daemon given none -- is the
        environment and the defaults, not the defaults alone."""
        monkeypatch.setenv("JOBS_PRIORITY_CEILING", "42")

        assert load_jobs_config(None).priority_ceiling == 42
        absent = str(tmp_path / "absent.toml")
        assert load_jobs_config(absent, must_exist=False).priority_ceiling == 42

    def test_an_empty_app_version_variable_declares_none(self, monkeypatch):
        """``JOBS_APP_VERSION="$GIT_SHA"`` with the variable unset."""
        monkeypatch.setenv("JOBS_APP_VERSION", "")

        assert load_jobs_config(None).declared_app_version is None

    @pytest.mark.parametrize("value", ["1_000", " 5", "ten", "1.5"])
    def test_a_variable_that_is_not_an_integer_is_refused_by_name(
        self, monkeypatch, value
    ):
        monkeypatch.setenv("JOBS_PRIORITY_CEILING", value)

        with pytest.raises(ConfigError, match="JOBS_PRIORITY_CEILING"):
            load_jobs_config(None)

    @pytest.mark.parametrize("value", ["nan", "inf", "-5"])
    def test_a_grace_that_is_not_a_finite_non_negative_number_is_refused(
        self, monkeypatch, value
    ):
        monkeypatch.setenv("JOBS_LIVENESS_GRACE_SECONDS", value)

        with pytest.raises(
            ConfigError, match="LIVENESS_GRACE_SECONDS|liveness_grace_seconds"
        ):
            load_jobs_config(None)


class TestTypes:
    """The loader hands TOML values over as parsed; the config classes check
    them, so a value of the wrong type is a refusal at startup naming the key
    rather than a number compared against a string later."""

    @pytest.mark.parametrize(
        "line",
        [
            'priority_ceiling = "1000"',
            "priority_ceiling = 1.5",
            "priority_ceiling = true",
        ],
    )
    def test_a_ceiling_that_is_not_an_integer_is_refused(self, tmp_path, line):
        with pytest.raises(ConfigError, match="priority_ceiling"):
            load_jobs_config(write(tmp_path, line + "\n"))

    def test_an_unquoted_app_version_is_refused_not_coerced(self, tmp_path):
        """``app_version = 20260728`` is an integer. It is refused, never
        coerced: a version is compared for equality. The refusal is the
        platform loader's (every SiteConfig value of the wrong type is),
        naming the key, the type it must be and what was written."""
        with pytest.raises(
            ConfigError, match="`app_version` is str, got int: 20260728"
        ):
            load_jobs_config(write(tmp_path, "app_version = 20260728\n"))

    @pytest.mark.parametrize(
        "line",
        [
            'liveness_grace_seconds = "60"',
            "liveness_grace_seconds = -1",
            "liveness_grace_seconds = nan",
            "liveness_grace_seconds = inf",
            "liveness_grace_seconds = false",
        ],
    )
    def test_a_grace_that_is_not_seconds_is_refused(self, tmp_path, line):
        with pytest.raises(ConfigError, match="liveness_grace_seconds"):
            load_jobs_config(write(tmp_path, line + "\n"))

    @pytest.mark.parametrize(
        "line", ["priority_ceiling = 2147483648", "priority_ceiling = -2147483649"]
    )
    def test_a_ceiling_no_integer_column_holds_is_refused(self, tmp_path, line):
        """The claim compares jobs against the ceiling as a PostgreSQL
        integer: one outside it started a fleet whose every worker crashed on
        its first claim."""
        with pytest.raises(ConfigError, match="outside the range a priority may take"):
            load_jobs_config(write(tmp_path, line + "\n"))


class TestFleetCoherence:
    """Values that are each fine alone and wrong together, refused when the
    file loads -- before any process runs on them."""

    def test_a_grace_under_two_heartbeats_is_refused(self, tmp_path):
        """A 90 s heartbeat judged by a 60 s grace reads every live worker as
        dead between beats: the monitor requeues -- or, once the lost
        attempt spends the budget, dead-letters -- jobs still running."""
        with pytest.raises(ConfigError, match="heartbeat_interval_seconds"):
            load_jobs_config(
                write(
                    tmp_path,
                    "liveness_grace_seconds = 60\n\n"
                    "[worker]\nheartbeat_interval_seconds = 90\n",
                )
            )
        # the default heartbeat (10 s) against a grace of 15
        with pytest.raises(ConfigError, match="heartbeat_interval_seconds"):
            load_jobs_config(write(tmp_path, "liveness_grace_seconds = 15\n"))

    def test_a_grace_of_two_heartbeats_loads(self, tmp_path):
        cfg = load_jobs_config(
            write(
                tmp_path,
                "liveness_grace_seconds = 60\n\n"
                "[worker]\nheartbeat_interval_seconds = 30\n",
            )
        )
        assert cfg.worker.heartbeat_interval_seconds == 30.0

    @pytest.mark.parametrize(
        "line",
        [
            "max_attempts = -1",
            f"max_attempts = {MAX_ATTEMPTS_CEILING + 1}",
            "heartbeat_interval_seconds = 0",
        ],
    )
    def test_a_worker_value_out_of_range_is_refused(self, tmp_path, line):
        """max_attempts is what a row written without one spends: held to
        the bounds an enqueue's budget is; a heartbeat is a sleep above 0."""
        name = line.split(" = ")[0]
        with pytest.raises(ConfigError, match=name):
            load_jobs_config(write(tmp_path, f"[worker]\n{line}\n"))


class TestUnknownKeys:
    """A key :class:`JobsConfig` does not have is refused, not skipped:
    the platform loader ignores it, so ``prio_ceilng = 100`` would leave the
    ceiling at its default in every process, forever, with the file sitting
    there saying otherwise."""

    def test_an_unknown_key_is_refused_naming_it_and_the_file(self, tmp_path):
        path = write(tmp_path, "priority_ceiling = 1000\n\n[web_lissten]\nx = 1\n")

        with pytest.raises(ConfigError) as excinfo:
            load_jobs_config(path)

        message = str(excinfo.value)
        assert "web_lissten" in message, "the message must name the typo"
        assert path in message, "the message must name the file"
        for known in KNOWN_TOP_LEVEL_KEYS:
            assert known in message, "the message must list the known keys"

    def test_the_known_keys_are_the_engines_own(self):
        """The branding fields every SiteConfig carries are not the engine's:
        nothing reads them, so a file setting one is refused like a typo. Nor
        is the database a key: it is the JOB_ENGINE_DATABASE_URL setting, the one
        an application's queues read too."""
        assert {
            "app_version",
            "db_params",
            "liveness_grace_seconds",
            "priority_ceiling",
            "snapshot_interval_seconds",
            "worker",
            "monitor",
            "scheduler",
        } == KNOWN_TOP_LEVEL_KEYS

    def test_a_branding_key_is_refused(self, tmp_path):
        with pytest.raises(ConfigError, match="'name' .* is a site branding setting"):
            load_jobs_config(write(tmp_path, 'name = "Jobs"\n'))

    def test_an_uppercase_key_is_refused_with_its_spelling(self, tmp_path):
        """The platform loader matches field names exactly, so ``PRIORITY_CEILING``
        would be ignored; it is refused, and the message names the spelling
        that works."""
        with pytest.raises(ConfigError) as excinfo:
            load_jobs_config(write(tmp_path, "PRIORITY_CEILING = 7\n"))

        assert "did you mean `priority_ceiling`" in str(excinfo.value)

    def test_a_scalar_key_written_as_a_table_is_refused(self, tmp_path):
        with pytest.raises(ConfigError, match="`priority_ceiling` is int, got dict"):
            load_jobs_config(write(tmp_path, "[priority_ceiling]\nx = 1\n"))


class TestTheRetiredWebListenTable:
    """``[web_listen]`` once started a web listener in every worker. The fleet
    is one process now, and a job class's ``web()`` is served by the
    application serving its queue (``hyperdjango.jobs.job_web``); a file that
    still carries the table is refused by name, pointing there, a setting
    written under it included (it could only ever have been the table's)."""

    def test_a_web_listen_table_is_refused_by_name(self, tmp_path):
        path = write(
            tmp_path,
            "priority_ceiling = 1000\n\n[web_listen]\nsites = [{ port = 8080 }]\n"
            "priority_ceiling = 100\n",
        )

        with pytest.raises(RetiredConfigKey) as excinfo:
            load_jobs_config(path)

        assert excinfo.value.key == "web_listen"
        message = str(excinfo.value)
        assert path in message and "retired" in message
        assert RETIRED_KEYS["web_listen"] in message
        assert "/jobs/web/<job_name>" in message


class TestTheDbParamsTable:
    """``[db_params]`` is a setting again: connection parameters merged into
    the jobs database's URL (``test_db_params.py`` holds what they do). Here:
    it is a known key, not a retired one, and the only retired key left is
    ``web_listen``."""

    def test_db_params_is_a_known_key(self):
        assert "db_params" in KNOWN_TOP_LEVEL_KEYS
        assert set(RETIRED_KEYS) == {"web_listen"}
        assert not set(RETIRED_KEYS) & KNOWN_TOP_LEVEL_KEYS

    def test_a_db_params_table_loads(self, tmp_path):
        path = write(tmp_path, 'priority_ceiling = 1000\n\n[db_params]\nhost = "h"\n')
        assert load_jobs_config(path).db_params == {"host": "h"}

    def test_an_upper_case_spelling_is_an_unknown_key(self, tmp_path):
        """DB_PARAMS is not a spelling of db_params: refused naming the near miss."""
        with pytest.raises(ConfigError, match="did you mean `db_params`"):
            load_jobs_config(write(tmp_path, 'DB_PARAMS = { host = "h" }\n'))


class TestEnvironmentReferences:
    """A ``${NAME}`` in a string value is the environment variable's value
    (the platform loader's ``expand_env_references``, which every config file
    goes through): the whole value or part of one. An unset variable is
    refused by name -- never an empty string, which would pin a fleet to no
    version or connect with no secret -- and ``$${`` is a literal ``${``."""

    def test_a_reference_is_the_variables_value(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_SHA", "a1b2c3d")
        path = write(tmp_path, 'app_version = "${GIT_SHA}"\n')

        assert load_jobs_config(path).app_version == "a1b2c3d"

    def test_part_of_a_value_is_substituted_too(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_SHA", "a1b2c3d")
        path = write(tmp_path, 'app_version = "2026.11.06+${GIT_SHA}"\n')

        assert load_jobs_config(path).app_version == "2026.11.06+a1b2c3d"

    def test_a_reference_inside_a_table_is_substituted(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PJ_TEST_QUEUE", "mail")
        path = write(tmp_path, '[worker]\nqueue = ["${PJ_TEST_QUEUE}"]\n')

        assert load_jobs_config(path).worker.queue == ("mail",)

    def test_an_unset_variable_is_refused_by_name(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PJ_TEST_UNSET_SHA", raising=False)
        path = write(tmp_path, 'app_version = "${PJ_TEST_UNSET_SHA}"\n')

        with pytest.raises(ConfigError) as excinfo:
            load_jobs_config(path)

        message = str(excinfo.value)
        assert "PJ_TEST_UNSET_SHA" in message and "not set" in message
        assert "app_version" in message

    def test_a_doubled_dollar_is_a_literal(self, tmp_path, monkeypatch):
        monkeypatch.setenv("GIT_SHA", "a1b2c3d")
        path = write(tmp_path, 'app_version = "$${GIT_SHA}"\n')

        assert load_jobs_config(path).app_version == "${GIT_SHA}"

    def test_the_keys_own_variable_still_wins_over_the_file(
        self, tmp_path, monkeypatch
    ):
        monkeypatch.setenv("GIT_SHA", "from-reference")
        monkeypatch.setenv("JOBS_APP_VERSION", "from-override")
        path = write(tmp_path, 'app_version = "${GIT_SHA}"\n')

        assert load_jobs_config(path).app_version == "from-override"


class TestOptionalFile:
    """``must_exist=False``: what a daemon whose file is optional reads."""

    def test_a_default_path_with_no_file_is_the_defaults(self, tmp_path):
        cfg = load_jobs_config(str(tmp_path / "absent.toml"), must_exist=False)

        assert cfg == JobsConfig()

    def test_a_named_path_with_no_file_is_an_error(self, tmp_path):
        with pytest.raises(ConfigError, match="doesn't exist"):
            load_jobs_config(str(tmp_path / "absent.toml"))

    def test_the_default_path_is_the_one_every_daemon_names(self):
        assert DEFAULT_CONFIG_PATH == "./jobs.toml"


class TestDescribeDbTarget:
    """Operator-facing messages name the database and never the password."""

    def test_a_url_keeps_where_it_points_and_withholds_the_password(self):
        described = describe_db_target("postgresql://pj:hunter2@db.internal:5432/pj")

        assert "hunter2" not in described
        assert "db.internal:5432/pj" in described
        assert "pj:" in described, "the user is not a secret and stays"

    def test_a_keyword_form_password_is_withheld_too(self):
        described = describe_db_target(
            "host=db.internal port=5432 dbname=pj password=hunter2"
        )

        assert "hunter2" not in described
        assert "db.internal" in described

    def test_a_url_with_no_password_is_unchanged(self):
        assert (
            describe_db_target("postgresql://pj@db.internal:5432/pj")
            == "postgresql://pj@db.internal:5432/pj"
        )

    def test_no_url_still_describes_something(self):
        assert describe_db_target(None) == "the platform's database (none configured)"
        assert describe_db_target("") == "the platform's database (none configured)"


class TestFailureModes:
    def test_invalid_toml_is_a_parse_error(self, tmp_path):
        with pytest.raises(ConfigError, match="Failed to parse config file"):
            load_jobs_config(write(tmp_path, "= not toml\n"))

    def test_a_python_config_is_refused_by_name(self, tmp_path):
        """The refusal happens BEFORE the file is opened, proven by an
        observable side effect: the payload would create a sentinel file if
        it ran, so its ABSENCE shows the code never executed."""
        sentinel = tmp_path / "payload-ran"
        path = write(
            tmp_path,
            f"import pathlib; pathlib.Path({str(sentinel)!r}).write_text('ran')\n",
            name="pyjobby.conf.py",
        )

        with pytest.raises(ConfigError, match="never executed"):
            load_jobs_config(path)

        assert not sentinel.exists(), "the .py config was executed before refusal"

    def test_config_errors_are_runtime_errors(self, tmp_path):
        """Callers catching RuntimeError (every CLI entry point) keep
        working."""
        with pytest.raises(RuntimeError):
            load_jobs_config(str(tmp_path / "absent.toml"))

    def test_a_non_utf8_file_is_a_config_error_not_a_raw_traceback(self, tmp_path):
        path = tmp_path / "bad.toml"
        path.write_bytes(b'app_version = "\xff\xfe not utf-8"\n')

        with pytest.raises(ConfigError):
            load_jobs_config(str(path))

    def test_an_oversized_file_is_refused_unread(self, tmp_path):
        path = tmp_path / "huge.toml"
        path.write_text("priority_ceiling = 1\n" + "# padding\n" * 200_000)

        with pytest.raises(ConfigError, match="refused above"):
            load_jobs_config(str(path))
