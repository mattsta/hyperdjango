"""The pg driver's own test suite (`zig build test-pg`) runs with every test run.

What was wrong: the vendored pg driver carries ~190 Zig tests of its own —
the wire reader, type encoders and decoders, the JSON row writer, the pool —
in an artifact rooted at ``zig/src/pg/test_all.zig`` that ``zig build test``
never collects (build.zig wires it as the separate ``test-pg`` step because it
needs a live PostgreSQL). Nothing ran that step: not ``hyper-test``, not CI,
not the doctor. So when the JSON writers were made to render every pgvector
element as the float4 it is (``[1.0]``, the text ``fast_json_dumps`` writes
for the object path's float, which reads back as a float), the driver test
that still expected ``[1]`` failed silently for as long as nobody typed the
command, and any real regression in the driver would have hidden the same way.

Why it mattered: a failing test that no run executes is not a test. The
driver is the layer every query goes through; its own tests are the only ones
that exercise its encoders and decoders directly, below the Python surface.

What this proves: ``zig build test-pg`` builds and runs against a database of
this file's own (the runner's provisioned locator, handed to the driver's
harness as PGHOST/PGPORT/PGUSER/PGPASSWORD/PGDATABASE — ``zig/src/pg/t.zig``
seeds its fixture schema there), at the optimize mode of the native build this
run loads (``--build=debug`` runs the driver tests under Debug, where Zig's
safety checks trap), exits 0, and its build summary reports tests passed and
none failed — so a run where nothing executed cannot pass either. Tests that
need the upstream driver's special fixture server (TLS certs, extra roles,
PostGIS) skip unless ``PGZ_FIXTURE=1``, as they always have.

Setup: a PostgreSQL reachable at the runner's ``DATABASE_URL`` (the runner
creates the database) and a Zig toolchain the build script can find.

Peak RSS from the run JSON: 855 MB (the Zig compiler building the test artifact).

Run: uv run hyper-test zig_pg_driver
"""

# hyper-test: db_isolated
# hyper-test-isolation: database  # the driver's harness creates and drops its fixture tables in public
# hyper-test-timeout: 900
# hyper-test-concurrency: low

from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import unquote, urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _zig_build_test import (  # noqa: E402
    run_zig_test_step,
    transcript_path,
    zig_test_command,
    zig_toolchain,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.isolation import isolated_database_url  # noqa: E402


@dataclass(frozen=True, slots=True)
class PgEnv:
    """The libpq-style variables the driver's test harness reads."""

    host: str
    port: str
    user: str
    password: str
    database: str

    def as_env(self) -> dict[str, str]:
        env = {
            "PGHOST": self.host,
            "PGPORT": self.port,
            "PGUSER": self.user,
            "PGDATABASE": self.database,
        }
        if self.password:
            env["PGPASSWORD"] = self.password
        return env


def pg_env_from_url(url: str) -> PgEnv:
    parts = urlsplit(url)
    return PgEnv(
        host=parts.hostname or "localhost",
        port=str(parts.port or 5432),
        user=unquote(parts.username or os.environ.get("USER", "postgres")),
        password=unquote(parts.password or ""),
        database=unquote(parts.path.lstrip("/")),
    )


def main() -> bool:
    print("=" * 70)
    print("pg driver tests: zig build test-pg against this run's database")
    print("=" * 70)

    zig = zig_toolchain()
    check("a Zig toolchain is available", zig is not None, "zig not found")
    if zig is None:
        return finish()

    pg = pg_env_from_url(isolated_database_url())
    cmd = zig_test_command(zig, "test-pg")
    # env-boundary: the Zig build and the driver's harness read the process
    # environment; the libpq variables name this file's database.
    env = {**os.environ, **pg.as_env()}
    env.pop("PGZ_FIXTURE", None)
    print(f"  database: {pg.database} on {pg.host}:{pg.port}")
    print(f"  command:  {' '.join(cmd)}")
    run = run_zig_test_step(cmd, env=env, log_path=transcript_path("zig_pg_driver"))
    print(f"  transcript: {run.log_path}")

    check("zig build test-pg exits 0", run.returncode == 0, run.tail)
    check(
        "the driver's tests ran and passed (a run that executed none cannot pass)",
        run.passed > 0,
        run.tail,
    )
    check(
        "no driver test failed",
        all(n == 0 for n in run.failed_counts),
        run.tail,
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
