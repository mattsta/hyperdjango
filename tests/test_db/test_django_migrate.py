"""Test Django manage.py migrate works with hyperdjango.db backend.

Tests the full migration pipeline: creating tables, applying migrations,
running syncdb, and verifying the resulting schema.

The file owns a whole database, provisioned by the test runner: Django's
connection is configured by database name alone, and every test resets the
``public`` schema, which in the run's shared database would belong to every
file. It used to create and drop that database itself with no timeout.

Run: uv run hyper-test pytest:db:test_django_migrate
"""

# hyper-test-isolation: database

import contextlib
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_execute,
    _db_query,
)

from hyperdjango.testkit import scratch_dir
from tests.test_db.pgtarget import PgTarget, configure_pool, pg_target

# Module-level pool for the migrate test database
_mig_pool_handle = None

# The generated settings module lives in this process's scratch directory (the
# pid is in its name, so a concurrent run never reads a settings file this one
# is rewriting), which the Django subprocess gets on its PYTHONPATH. Never in
# the repository's scripts/, where every tree-scanning gate would read it.
SETTINGS_DIR = scratch_dir("django_migrate_settings")
SETTINGS_MODULE = "_migrate_test_settings"
SETTINGS_PATH = SETTINGS_DIR / f"{SETTINGS_MODULE}.py"


def _settings_env() -> dict[str, str]:
    """The subprocess environment: this one, with the settings dir importable."""
    inherited = os.environ.get("PYTHONPATH", "")
    path = str(SETTINGS_DIR) + (os.pathsep + inherited if inherited else "")
    return {**os.environ, "PYTHONPATH": path}


def _target() -> PgTarget:
    target = pg_target()
    if target.search_path:
        raise RuntimeError(
            "test_django_migrate needs a database of its own; declare "
            "'# hyper-test-isolation: database' so the runner provisions one"
        )
    return target


@pytest.fixture(scope="module", autouse=True)
def db_setup():
    global _mig_pool_handle
    _mig_pool_handle = configure_pool(2)
    yield
    _db_close_pool(_mig_pool_handle)
    shutil.rmtree(SETTINGS_DIR, ignore_errors=True)


@pytest.fixture(autouse=True)
def clean_schema():
    """Reset schema before each test."""
    _db_execute(_mig_pool_handle, "DROP SCHEMA IF EXISTS public CASCADE", [])
    _db_execute(_mig_pool_handle, "CREATE SCHEMA public", [])
    yield


class TestDjangoMigrateCommand:
    """Test that Django's migrate command works through our backend."""

    def _run_migrate(self, extra_args=None):
        """Run manage.py migrate via subprocess with our backend."""
        target = _target()
        settings_content = f"""
import os
SECRET_KEY = 'migrate-test'
INSTALLED_APPS = ['django.contrib.contenttypes', 'django.contrib.auth']
DATABASES = {{
    'default': {{
        'ENGINE': 'hyperdjango.db',
        'NAME': '{target.dbname}',
        'USER': '{target.user}',
        'HOST': '{target.host}',
        'PORT': '{target.port}',
    }}
}}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
USE_TZ = True
"""
        settings_path = SETTINGS_PATH
        SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(settings_content)

        cmd = [
            "uv",
            "run",
            "python",
            "-m",
            "django",
            "migrate",
            f"--settings={SETTINGS_MODULE}",
            "--verbosity=0",
        ]
        if extra_args:
            cmd.extend(extra_args)

        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
            cwd=str(Path(__file__).parent.parent.parent),
            env=_settings_env(),
        )

        with contextlib.suppress(OSError):
            settings_path.unlink()

        return result

    def test_migrate_creates_auth_tables(self):
        """manage.py migrate should create Django's auth tables."""
        result = self._run_migrate()
        assert result.returncode == 0, (
            f"migrate failed:\nstdout: {result.stdout}\nstderr: {result.stderr}"
        )

        # Verify key tables exist
        for table in [
            "auth_user",
            "auth_group",
            "auth_permission",
            "django_content_type",
            "django_migrations",
        ]:
            rows = _db_query(
                _mig_pool_handle,
                "SELECT table_name FROM information_schema.tables "
                "WHERE table_name = $1 AND table_schema = $2",
                [table, "public"],
            )
            assert len(rows) == 1, f"Table {table} not found after migrate"

    def test_migrate_creates_migration_records(self):
        """migrate should record applied migrations in django_migrations."""
        result = self._run_migrate()
        assert result.returncode == 0, f"migrate failed:\nstderr: {result.stderr}"

        rows = _db_query(
            _mig_pool_handle, "SELECT app, name FROM django_migrations ORDER BY id", []
        )
        assert len(rows) > 0, "No migration records found"

        # Should have contenttypes and auth migrations
        apps = {r[0] for r in rows}
        assert "contenttypes" in apps
        assert "auth" in apps

    def test_migrate_idempotent(self):
        """Running migrate twice should succeed (no errors)."""
        result1 = self._run_migrate()
        assert result1.returncode == 0, (
            f"First migrate failed:\nstderr: {result1.stderr}"
        )

        result2 = self._run_migrate()
        assert result2.returncode == 0, (
            f"Second migrate failed:\nstderr: {result2.stderr}"
        )

    def test_migrate_showmigrations(self):
        """manage.py showmigrations should work after migrate."""
        self._run_migrate()
        target = _target()
        settings_path = SETTINGS_PATH
        SETTINGS_DIR.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(f"""
import os
SECRET_KEY = 'test'
INSTALLED_APPS = ['django.contrib.contenttypes', 'django.contrib.auth']
DATABASES = {{'default': {{'ENGINE': 'hyperdjango.db', 'NAME': '{target.dbname}', 'USER': '{target.user}', 'HOST': '{target.host}', 'PORT': '{target.port}'}}}}
DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'
USE_TZ = True
""")
        result = subprocess.run(
            [
                "uv",
                "run",
                "python",
                "-m",
                "django",
                "showmigrations",
                f"--settings={SETTINGS_MODULE}",
            ],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(Path(__file__).parent.parent.parent),
            env=_settings_env(),
        )
        with contextlib.suppress(OSError):
            settings_path.unlink()

        assert result.returncode == 0, (
            f"showmigrations failed:\nstderr: {result.stderr}"
        )
        assert "[X]" in result.stdout, "No applied migrations shown"
