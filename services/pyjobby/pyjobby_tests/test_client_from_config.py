"""`JobClient.from_config` / `SyncJobClient.from_config`: a producer built
from the deployment's `jobs.toml`.

The file every `hyper jobs` daemon reads declares the fleet's priority
ceiling and the app version its workers advertise; a client built from it
refuses work above that ceiling and stamps that version, so the two halves of
a version pin read one declaration. An argument given wins over the file, a
`JOBS_*` variable over the file as it does for every daemon, and a file
that is missing or invalid is refused by name -- never a client built from
defaults nobody wrote.

Measured peak RSS: 190 MB (one Database per client, a row per test).
"""

from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
from hyperdjango.jobs.client import JobClient, SyncJobClient
from hyperdjango.jobs.config import ConfigError
from hyperdjango.jobs.enqueue_rules import DEFAULT_PRIORITY_CEILING

OK = "pyjobby_tests.dxe_jobs.OkJob"


def write(tmp_path: Path, text: str) -> str:
    path = tmp_path / "jobs.toml"
    path.write_text(text, encoding="utf-8")
    return str(path)


class TestJobClientFromConfig:
    async def test_the_files_ceiling_and_version_reach_the_client_and_its_rows(
        self, tmp_path: Path, database_url: str, unique_queue: str
    ):
        path = write(
            tmp_path, 'priority_ceiling = 500\napp_version = "2026.11.06+abc"\n'
        )
        async with await JobClient.from_config(
            path, url=database_url, min_size=1, max_size=2
        ) as client:
            assert client.priority_ceiling == 500
            assert client.app_version == "2026.11.06+abc"
            job_id = await client.enqueue(OK, queue=unique_queue)
            stamped = await client.db.query_val(
                "SELECT app_version FROM jorb WHERE id = $1", job_id
            )
            assert stamped == "2026.11.06+abc"
            with pytest.raises(ValueError, match="500"):
                await client.enqueue(OK, queue=unique_queue, priority=600)

    async def test_a_file_declaring_neither_is_the_defaults(
        self, tmp_path: Path, database_url: str
    ):
        path = write(tmp_path, "liveness_grace_seconds = 30\n")
        async with await JobClient.from_config(
            path, url=database_url, min_size=1, max_size=2
        ) as client:
            assert client.priority_ceiling == DEFAULT_PRIORITY_CEILING
            assert client.app_version is None

    async def test_an_argument_wins_over_the_file(
        self, tmp_path: Path, database_url: str
    ):
        path = write(tmp_path, 'priority_ceiling = 500\napp_version = "from-file"\n')
        async with await JobClient.from_config(
            path,
            url=database_url,
            min_size=1,
            max_size=2,
            priority_ceiling=0,
            app_version="from-arg",
        ) as client:
            # 0 is a ceiling, not "unset"
            assert client.priority_ceiling == 0
            assert client.app_version == "from-arg"

    async def test_the_environment_overrides_the_file_as_for_every_daemon(
        self, tmp_path: Path, database_url: str, monkeypatch: pytest.MonkeyPatch
    ):
        path = write(tmp_path, 'priority_ceiling = 500\napp_version = "from-file"\n')
        monkeypatch.setenv("JOBS_PRIORITY_CEILING", "700")
        monkeypatch.setenv("JOBS_APP_VERSION", "from-env")
        async with await JobClient.from_config(
            path, url=database_url, min_size=1, max_size=2
        ) as client:
            assert client.priority_ceiling == 700
            assert client.app_version == "from-env"

    async def test_a_missing_file_is_refused_by_name(self, tmp_path: Path):
        missing = str(tmp_path / "absent.toml")
        with pytest.raises(ConfigError, match="absent.toml"):
            await JobClient.from_config(missing)

    async def test_an_invalid_value_is_refused_by_name(self, tmp_path: Path):
        path = write(tmp_path, 'priority_ceiling = "high"\n')
        with pytest.raises(ConfigError, match="priority_ceiling"):
            await JobClient.from_config(path)


class TestSyncJobClientFromConfig:
    async def test_the_files_ceiling_and_version_reach_the_sync_client(
        self, tmp_path: Path, database_url: str, unique_queue: str
    ):
        path = write(tmp_path, 'priority_ceiling = 400\napp_version = "sync-v"\n')

        def drive() -> tuple[int, str | None, str | None]:
            with SyncJobClient.from_config(
                path, url=database_url, min_size=1, max_size=2
            ) as client:
                job_id = client.enqueue(OK, queue=unique_queue)
                inner = client._client
                stamped: str | None = client._run(
                    inner.db.query_val(
                        "SELECT app_version FROM jorb WHERE id = $1", job_id
                    )
                )
                return inner.priority_ceiling, inner.app_version, stamped

        assert await asyncio.to_thread(drive) == (400, "sync-v", "sync-v")

    async def test_a_missing_file_is_refused_by_name(self, tmp_path: Path):
        missing = str(tmp_path / "absent.toml")

        def build() -> None:
            SyncJobClient.from_config(missing)

        with pytest.raises(ConfigError, match="absent.toml"):
            await asyncio.to_thread(build)
