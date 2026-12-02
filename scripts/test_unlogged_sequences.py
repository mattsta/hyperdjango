"""An UNLOGGED table's own sequences are LOGGED, so its inserts survive a failover.

What was wrong: ``Meta.unlogged`` tables (sessions, caches, rate limits, the
security log, the slow-query log) own unlogged serial sequences, and on
PostgreSQL 18.3 an unlogged sequence a standby received through WAL comes
back zero-filled when the standby is promoted: every insert then failed
``bad magic number in sequence ... 00000000``, for good. The HyperPager
failover drill found it in the security log.

What this proves:

- ``hyper setup``'s DDL for an unlogged model follows its CREATE with the
  statement that makes its sequences logged; a logged model's DDL has none;
- live: the model's table is unlogged and its sequence logged; the doctor's
  ``database/unlogged_sequences`` passes, names a hand-made unlogged table's
  unlogged sequence as a FAIL, and passes again once the statement ran
  (which is a no-op the second time);
- on a throwaway primary and a streaming standby: a table created the way
  ``hyper setup`` creates it, AFTER the standby's base backup, takes inserts
  on the standby once it is promoted -- and a bare unlogged serial beside it,
  the control, is refused with the zero-filled sequence where the server has
  the defect (18.3 does; the newest 18.x the CI runners install does not,
  and takes the insert -- the platform's table is checked on both).

Peak RSS: ~120 MB (two small clusters, a handful of rows).

Run: uv run hyper-test unlogged_sequences
"""

# hyper-test: db_isolated
# hyper-test-concurrency: exclusive

from __future__ import annotations

import shutil
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _db_close_pool,
    _db_configure,
    _db_execute,
    _db_query,
)

from hyperdjango.doctor._checks_database import check_unlogged_sequences  # noqa: E402
from hyperdjango.doctor._registry import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.mixins import TimestampMixin  # noqa: E402
from hyperdjango.models import Field, Model, generate_ddl_for_model  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.pgcluster import (  # noqa: E402
    Cluster,
    common_conf,
    initdb,
    make_socket_dir,
    pg_bindir,
    run,
    socket_dir,
    stop_leftovers,
)
from hyperdjango.unlogged_sequences import logged_sequences_sql  # noqa: E402

DB_URL = isolated_database_url()
ROOT = Path(__file__).resolve().parent.parent
WORK = ROOT / "logs" / "pg_unlogged"
SOCKET_DIR = socket_dir(WORK)
SUPERUSER = "hdunlogged"
CONNECT_TIMEOUT_MS = 10_000
#: How long the standby may take to replay the primary's last WAL.
REPLAY_POLLS = 400


class UnloggedProbe(TimestampMixin, Model):
    id: int = Field(primary_key=True, auto=True)
    note: str = ""

    class Meta:
        table = "unlogged_probe"
        unlogged = True


class LoggedProbe(TimestampMixin, Model):
    id: int = Field(primary_key=True, auto=True)
    note: str = ""

    class Meta:
        table = "logged_probe"


def _sql(model: type[Model]) -> list[str]:
    return generate_ddl_for_model(model)


def test_the_ddl() -> None:
    unlogged = _sql(UnloggedProbe)
    create = next(i for i, sql in enumerate(unlogged) if "CREATE UNLOGGED TABLE" in sql)
    check(
        "ddl: an unlogged model's CREATE is followed by its sequences made logged",
        unlogged[create + 1] == logged_sequences_sql("unlogged_probe"),
        unlogged[create + 1][:80],
    )
    check(
        "ddl: a logged model's has no such statement",
        not any("SET LOGGED" in sql for sql in _sql(LoggedProbe)),
    )


def _doctor(handle: int) -> CheckStatus:
    (result,) = check_unlogged_sequences(DoctorContext(db_handle=handle))
    return result.status


def test_live() -> None:
    handle = _db_configure(DB_URL, 2, CONNECT_TIMEOUT_MS, 0, None, None, 0, None)
    try:
        for table in ("unlogged_probe", "hand_made_unlogged"):
            _db_execute(handle, f"DROP TABLE IF EXISTS {table}", [])
        for statement in _sql(UnloggedProbe):
            _db_execute(handle, statement, [])
        persistence = dict(
            _db_query(
                handle,
                "SELECT relname, relpersistence::text FROM pg_class "
                "WHERE relname IN ('unlogged_probe', 'unlogged_probe_id_seq') "
                "AND relnamespace = current_schema()::regnamespace",
                [],
            )
        )
        check(
            "live: the table is unlogged and its sequence logged",
            persistence == {"unlogged_probe": "u", "unlogged_probe_id_seq": "p"},
            repr(persistence),
        )
        check("live: the doctor passes", _doctor(handle) is CheckStatus.PASS)

        _db_execute(
            handle, "CREATE UNLOGGED TABLE hand_made_unlogged (id serial, v text)", []
        )
        (result,) = check_unlogged_sequences(DoctorContext(db_handle=handle))
        check(
            "live: a hand-made unlogged sequence is a FAIL naming it",
            result.status is CheckStatus.FAIL
            and "hand_made_unlogged_id_seq (hand_made_unlogged)" in result.message,
            result.message,
        )
        _db_execute(handle, logged_sequences_sql("hand_made_unlogged"), [])
        _db_execute(handle, logged_sequences_sql("hand_made_unlogged"), [])
        check(
            "live: the statement repairs it, and runs again as a no-op",
            _doctor(handle) is CheckStatus.PASS,
        )
    finally:
        for table in ("unlogged_probe", "hand_made_unlogged"):
            _db_execute(handle, f"DROP TABLE IF EXISTS {table}", [])
        _db_close_pool(handle)


def _insert(cluster: Cluster, table: str) -> str:
    try:
        return "ok " + cluster.query_value(
            f"INSERT INTO {table} (note) VALUES ('after promotion') RETURNING id"
        )
    except RuntimeError as refused:
        return str(refused)


def test_a_promoted_standby_takes_inserts() -> None:
    bindir = pg_bindir()
    check("promotion: PostgreSQL's binaries are found", bindir is not None)
    if bindir is None:
        return
    stop_leftovers(bindir, WORK)
    if WORK.exists():
        shutil.rmtree(WORK)
    make_socket_dir(SOCKET_DIR)
    primary = Cluster(
        "primary",
        TEST_PORTS["pg_unlogged_primary"],
        bindir,
        WORK,
        SOCKET_DIR,
        SUPERUSER,
    )
    standby = Cluster(
        "standby",
        TEST_PORTS["pg_unlogged_standby"],
        bindir,
        WORK,
        SOCKET_DIR,
        SUPERUSER,
    )
    initdb(bindir, primary.data, superuser=SUPERUSER, password=SUPERUSER)
    common_conf(primary.data, "synchronous_commit = on\n")
    with (primary.data / "pg_hba.conf").open("a") as hba:
        hba.write("local replication all trust\n")
    try:
        primary.start()
        run(
            [
                str(bindir / "pg_basebackup"),
                "-h",
                str(SOCKET_DIR),
                "-p",
                str(primary.port),
                "-U",
                SUPERUSER,
                "-D",
                str(standby.data),
                "-R",
                "-X",
                "stream",
            ]
        )
        standby.start()
        # After the base backup: the case that broke. The platform's DDL for
        # an unlogged model, and a bare unlogged serial as the control.
        for statement in _sql(UnloggedProbe):
            primary.psql(statement)
        primary.psql("CREATE UNLOGGED TABLE bare_unlogged (id serial, note text)")
        for table in ("unlogged_probe", "bare_unlogged"):
            primary.psql(f"INSERT INTO {table} (note) VALUES ('before')")
        lsn = primary.query_value("SELECT pg_current_wal_lsn()")
        replayed = False
        for _ in range(REPLAY_POLLS):
            replayed = (
                standby.query_value(
                    f"SELECT pg_last_wal_replay_lsn() >= '{lsn}'::pg_lsn"
                )
                == "t"
            )
            if replayed:
                break
            standby.query_value("SELECT pg_sleep(0.05)")
        check("promotion: the standby replayed the primary's WAL", replayed)
        standby.promote()

        got = _insert(standby, "unlogged_probe")
        check(
            "promotion: the platform's unlogged table takes inserts",
            got.startswith("ok "),
            got,
        )
        # The control shows whether THIS server has the defect the platform
        # guards against. A server that still has it (18.3 does) refuses the
        # bare serial; a later minor release takes it (the CI runners install
        # the newest 18.x, and they do). Either way it is an answer, never an
        # error of another kind -- and the platform's table above takes
        # inserts on both, which is the guarantee.
        control = _insert(standby, "bare_unlogged")
        version = standby.query_value("SHOW server_version")
        print(
            f"  PostgreSQL {version}: the bare unlogged serial "
            + (
                "is refused (the defect is live)"
                if "bad magic number" in control
                else "takes inserts (no defect)"
            )
        )
        check(
            "promotion: the control is either refused with PostgreSQL's 'bad magic "
            "number' or takes the insert -- nothing else",
            "bad magic number" in control or control.startswith("ok "),
            control,
        )
    finally:
        standby.stop()
        primary.stop()
        # The data directories stay under logs/ for a reader; the sockets'
        # directory (under the user's socket root) goes with the clusters.
        shutil.rmtree(SOCKET_DIR, ignore_errors=True)


def run_tests() -> bool:
    test_the_ddl()
    test_live()
    test_a_promoted_standby_takes_inserts()
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
