"""``[db_params]`` and ``JobClient.create(host=..., **connect_params)``: the
connection surface of the jobs database, through the platform.

Every key is a libpq connection parameter merged into the jobs database's
URL (the ``JOB_ENGINE_DATABASE_URL`` setting, else the platform's) by the one
platform helper (``hyperdjango.connparams``): ``sslmode``, ``sslrootcert``,
``target_session_attrs``, ``passfile``, ``service``, ``options`` ... One
spelling per parameter: another driver's name for one (``ssl``,
``direct_tls``, ``server_settings``, ``command_timeout``, ``database``) is
refused naming the libpq parameter to write. The table refines the
connection; it never names another database -- an address contradicting the
URL is refused. What each parameter DOES on a connection is held by
``scripts/test_db_connect_tls_socket_failover.py`` against real clusters;
these tests hold the jobs surfaces: what reaches the URL (read back through
the native parser, ``connparams.describe_connection_url``), what is refused by
name, and that a client built from parts connects.

Measured peak RSS: 190 MB (one Database per client test).
"""

from __future__ import annotations

from urllib.parse import parse_qsl, urlsplit

import pytest
from hyperdjango.connparams import (
    USE_INSTEAD,
    ConnectionParameterError,
    connect_parameters,
    describe_connection_url,
)
from hyperdjango.jobs import db
from hyperdjango.jobs.client import JobClient, SyncJobClient
from hyperdjango.jobs.config import ConfigError, load_jobs_config
from hyperdjango.testkit import override_setting

#: The jobs database the table is merged into, for the resolution tests.
JOBS_URL = "postgresql://jobs@db.internal/pyjobby"


def write(tmp_path, text: str) -> str:
    path = tmp_path / "jobs.toml"
    path.write_text(text)
    return str(path)


def resolved(path: str, url: str = JOBS_URL) -> str:
    config = load_jobs_config(path)
    with override_setting("JOB_ENGINE_DATABASE_URL", url):
        return db.jobs_database_url(None, config.db_params)


class TestTheTable:
    def test_libpq_keys_build_the_url(self, tmp_path):
        url = resolved(
            write(
                tmp_path,
                "priority_ceiling = 1000\n\n[db_params]\n"
                'sslmode = "verify-full"\nsslrootcert = "/etc/pj/ca.crt"\n'
                'target_session_attrs = "read-write"\nload_balance_hosts = "random"\n'
                'options = "-c application_name=pj -c work_mem=8MB '
                '-c statement_timeout=30000"\n',
            )
        )
        target = describe_connection_url(url)
        assert (target.database, target.user) == ("pyjobby", "jobs")
        assert target.sslmode == "verify-full"
        assert target.sslrootcert == "/etc/pj/ca.crt"
        assert target.target_session_attrs == "read-write"
        assert target.load_balance_hosts == "random"
        assert target.settings["application_name"] == "pj"
        assert target.settings["work_mem"] == "8MB"
        assert target.settings["statement_timeout"] == "30000"

    def test_env_references_expand_inside_the_table(self, tmp_path, monkeypatch):
        monkeypatch.setenv("PJ_TEST_DB_PASSWORD", "s3cr:t@")
        url = resolved(
            write(tmp_path, '[db_params]\npassword = "${PJ_TEST_DB_PASSWORD}"\n')
        )
        assert describe_connection_url(url).has_password is True

    def test_an_unset_reference_is_refused_by_name(self, tmp_path, monkeypatch):
        monkeypatch.delenv("PJ_TEST_UNSET", raising=False)
        with pytest.raises(ConfigError, match="PJ_TEST_UNSET"):
            load_jobs_config(
                write(tmp_path, '[db_params]\npassword = "${PJ_TEST_UNSET}"\n')
            )

    @pytest.mark.parametrize("key", sorted(USE_INSTEAD))
    def test_another_drivers_spelling_names_the_libpq_parameter(self, tmp_path, key):
        with pytest.raises(ConfigError) as excinfo:
            load_jobs_config(write(tmp_path, f'[db_params]\n{key} = "x"\n'))
        said = str(excinfo.value)
        assert "[db_params]" in said
        assert f"'{key}' is not a libpq connection parameter" in said
        assert USE_INSTEAD[key] in said

    @pytest.mark.parametrize(
        ("line", "named"),
        [
            (
                "statement_cache_size = 100",
                "'statement_cache_size' is not a connection parameter",
            ),
            ('requirepeer = "postgres"', "'requirepeer'"),
            ('dsn = "postgresql://h/d"', "'dsn'"),
            ("connect_timeout = 5", "'connect_timeout' is not read from the URL"),
            ('sslmode = "fastest"', "'sslmode' is not one of"),
            ('sslkeylogfile = "/x.log"', "'sslkeylogfile' is not supported"),
        ],
    )
    def test_what_is_not_a_parameter_is_refused_by_name(self, tmp_path, line, named):
        with pytest.raises(ConfigError) as excinfo:
            load_jobs_config(write(tmp_path, f"[db_params]\n{line}\n"))
        assert "[db_params]" in str(excinfo.value)
        assert named in str(excinfo.value)

    def test_a_table_value_is_refused(self):
        with pytest.raises(ConnectionParameterError, match="'options'"):
            connect_parameters({"options": {"work_mem": "8MB"}})

    def test_a_top_level_setting_under_the_table_is_named(self, tmp_path):
        with pytest.raises(ConfigError, match="TOP-LEVEL jobs setting"):
            load_jobs_config(write(tmp_path, "[db_params]\npriority_ceiling = 900\n"))

    def test_parameters_merge_into_the_jobs_database(self, tmp_path):
        url = resolved(
            write(tmp_path, '[db_params]\nsslmode = "require"\ndbname = "pyjobby"\n')
        )
        assert url == "postgresql://jobs@db.internal/pyjobby?sslmode=require"

    def test_the_table_cannot_name_another_database(self, tmp_path):
        path = write(tmp_path, '[db_params]\ndbname = "elsewhere"\n')
        with pytest.raises(
            ConnectionParameterError, match="'dbname'.*give it in one place"
        ):
            resolved(path)

    def test_without_a_table_the_url_is_unchanged(self, tmp_path):
        assert resolved(write(tmp_path, "priority_ceiling = 900\n")) == JOBS_URL


def _parts(database_url: str) -> dict[str, str | int]:
    parts = urlsplit(database_url)
    out: dict[str, str | int] = {
        "host": parts.hostname or "localhost",
        "port": parts.port or 5432,
        "dbname": parts.path.lstrip("/"),
        "user": parts.username or "",
    }
    if parts.password:
        out["password"] = parts.password
    for key, value in parse_qsl(parts.query, keep_blank_values=True):
        out[key] = value
    return out


class TestClientKeywords:
    async def test_create_by_parts_opens_the_same_database(self, database_url):
        expected_schema = describe_connection_url(database_url).settings.get(
            "search_path"
        )
        parts = _parts(database_url)
        parts["options"] = f"{parts.get('options', '')} -c work_mem=7MB".strip()
        client = await JobClient.create(min_size=1, max_size=2, **parts)
        try:
            assert await client.db.query_val("SHOW work_mem") == "7MB"
            if expected_schema:
                assert (
                    await client.db.query_val("SELECT current_schema()")
                    == expected_schema.split(",")[0]
                )
        finally:
            await client.close()

    async def test_a_keyword_contradicting_the_url_is_refused(self, database_url):
        with pytest.raises(ConnectionParameterError, match="'dbname'"):
            await JobClient.create(
                database_url, dbname="some_other_db", min_size=1, max_size=2
            )

    async def test_an_unsupported_keyword_is_refused_by_name(self, database_url):
        with pytest.raises(
            ConnectionParameterError, match="'statement_cache_size' is not a connection"
        ):
            await JobClient.create(
                database_url, statement_cache_size=0, min_size=1, max_size=2
            )

    def test_the_sync_client_takes_the_same_keywords(self, database_url):
        """Built from parts (the schema riding as ``options``), it reaches the
        jobs tables: a queue nothing was enqueued on is empty, not missing."""
        with SyncJobClient(min_size=1, max_size=2, **_parts(database_url)) as client:
            assert client.queue_depth("pj-db-params-empty") == 0

    async def test_another_drivers_keyword_names_the_libpq_parameter(
        self, database_url
    ):
        with pytest.raises(ConnectionParameterError, match="write sslmode"):
            await JobClient.create(database_url, ssl=True, min_size=1, max_size=2)
