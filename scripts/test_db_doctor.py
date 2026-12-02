#!/usr/bin/env python3
"""`hyper db doctor` — layered PostgreSQL diagnosis with remediation.

Proves the two halves independently:
  * the pure connect-error classifier maps every known failure signature
    (TCP-auth rejection, missing role, missing database, refused, timeout)
    to its cause + actionable remediation — no misconfigured server needed;
  * the live probe chain runs green against the suite-provided database and
    fails with the right verdict + suggestion for a missing target database
    and an unreachable server.

One step of that chain, the create/drop round-trip, is the runner's own
operation performed once: CREATE DATABASE copies a template, DROP DATABASE
waits for locks, and both queue behind every other CREATE DATABASE on the
cluster. Run by hand it costs under four seconds. Run inside a suite that is
provisioning a hundred isolated databases at that moment it took three minutes
and finally the file's whole budget, reported as a hang with no failing check
to point at. Inside the fleet the answer is also already known: the database
these checks connect to was created by the runner, with this role, moments
before the file started. So the file declines that one probe when the runner is
driving and reports it as not run — never as a pass — and performs it in full
when a person runs the file, which is the invocation `hyper db doctor` itself
mirrors.

Usage:
    uv run hyper-test db_doctor
    DATABASE_URL=... uv run python scripts/test_db_doctor.py
"""

# hyper-test: db_isolated

import contextlib
import io
import os
import socket
import urllib.parse

from hyperdjango.db_doctor import _mask, classify_connect_error, main
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.dbsetup import PARALLEL_ENV
from hyperdjango.urlsafe import REDACTED

DB_URL = isolated_database_url()


def _in_runner_fleet() -> bool:
    """Whether the runner is driving this file, rather than a person.

    The runner provisions this file's isolated database before the file
    starts, so inside the fleet the create/drop privilege has ALREADY been
    exercised on this role, moments ago, by the thing that made the database
    the checks below connect to.
    """
    # env-boundary: the runner's own marker, published for exactly this kind
    # of decision; not a framework configuration read.
    return os.environ.get(PARALLEL_ENV) == "1"


def _run_doctor(url: str, *, create_drop_probe: bool | None = None) -> tuple[int, str]:
    """Run the doctor, declining the expensive probe inside the fleet.

    The default follows the lane rather than the probe chain, because EVERY
    live call in this file reaches step 6 — a missing TARGET database does not
    stop the chain, it fails one verdict and carries on — so a default of
    "always probe" would pay the round-trip once per live check.
    """
    probe = (not _in_runner_fleet()) if create_drop_probe is None else create_drop_probe
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = main(url, create_drop_probe=probe)
    return code, out.getvalue()


# db-url-fixture: a synthetic DSN the classifier reads role and database
# out of to compose its advice; no connection is attempted anywhere here.
def test_classifier() -> None:
    url = "postgresql://alice@localhost:5432/hd_doctor_masking"

    cause, fix = classify_connect_error("password authentication failed", url)
    check("auth failure classified", "authentication" in cause.lower(), cause)
    check("auth fix names pg_hba peer/scram trap", "pg_hba" in fix, fix)
    check("auth fix names the role", "ALTER ROLE alice" in fix, fix)

    cause, fix = classify_connect_error('FATAL: role "alice" does not exist', url)
    check("missing role classified", "does not exist" in cause, cause)
    check("missing role fix uses createuser", "createuser" in fix, fix)

    cause, fix = classify_connect_error(
        'FATAL: database "hd_doctor_masking" does not exist', url
    )
    check("missing db classified", "hd_doctor_masking" in cause, cause)
    check("missing db fix is createdb", fix == "createdb hd_doctor_masking", fix)

    cause, fix = classify_connect_error("connection refused", url)
    check("refused classified as server down", "no server" in cause, cause)

    cause, fix = classify_connect_error("connect timed out", url)
    check("timeout classified", "timed out" in cause, cause)

    cause, fix = classify_connect_error("some novel failure text", url)
    check("unknown errors surface verbatim", "novel failure" in fix, fix)


def test_mask() -> None:
    # Synthetic URLs, NOT the ambient DB_URL: whether the suite-provided
    # DATABASE_URL carries a password is an environment property (CI uses
    # postgres:postgres@..., a local dev box usually has none), so asserting
    # on its shape would pass on one machine and fail on the other.
    # db-url-fixture: synthetic inputs for the masker, never dialed.
    masked = _mask("postgresql://u:secretpw@h:5432/d")
    check(
        "password masked",
        "secretpw" not in masked and f":{REDACTED}@" in masked,
        masked,
    )
    # db-url-fixture: synthetic passwordless URL, never dialed.
    passwordless = "postgres://localhost:5432/somedb"
    check(
        "no-password URL unchanged",
        _mask(passwordless) == passwordless,
        _mask(passwordless),
    )


def test_probe_happy_path() -> None:
    probe_create_drop = not _in_runner_fleet()
    code, out = _run_doctor(DB_URL)
    check("doctor exits 0 against the suite database", code == 0, out)
    for expected in (
        "TCP reachability",
        "Authentication (TCP)",
        "Target database",
        "CREATEDB privilege",
    ):
        check(f"probe ran: {expected}", f"✓ {expected}" in out, out)
    if probe_create_drop:
        check(
            "probe ran: Create/drop round-trip", "✓ Create/drop round-trip" in out, out
        )
    else:
        check(
            "create/drop round-trip is reported as not run inside the fleet",
            "– Create/drop round-trip" in out,
            out,
        )


def test_create_drop_probe_is_optional() -> None:
    """The one probe that queues behind the whole cluster can be declined.

    CREATE DATABASE copies a template and DROP DATABASE waits for locks, and
    both queue behind every other CREATE DATABASE on the server. Run inside a
    suite provisioning a hundred isolated databases, this single round-trip
    took three minutes and spent the file's entire budget re-proving a
    privilege the runner had just used to build this file's own database.
    """
    code, out = _run_doctor(DB_URL, create_drop_probe=False)
    check("declining the round-trip still exits 0", code == 0, out)
    check(
        "the declined step is neither a pass nor a failure",
        "– Create/drop round-trip" in out
        and "✓ Create/drop round-trip" not in out
        and "✗ Create/drop round-trip" not in out,
        out,
    )
    check(
        "and it says why it did not run",
        "not run:" in out and "CREATE/DROP" in out,
        out,
    )
    check(
        "every other step still ran",
        "✓ CREATEDB privilege" in out and "✓ Authentication (TCP)" in out,
        out,
    )


def test_probe_missing_database() -> None:
    parts = urllib.parse.urlsplit(DB_URL)
    missing = urllib.parse.urlunsplit(parts._replace(path="/hd_doctor_missing_db"))
    code, out = _run_doctor(missing)
    check("missing target db fails doctor", code == 1, out)
    check(
        "missing target db suggests createdb",
        "createdb hd_doctor_missing_db" in out,
        out,
    )
    check(
        "auth still reported OK (missing db does not mask auth)",
        "✓ Authentication (TCP)" in out,
        out,
    )


def test_probe_unreachable_server() -> None:
    # A port we hold bound but never listen on: the kernel refuses every
    # connection to it, and holding it means no other process can start
    # listening there mid-test. Naming a fixed port instead put the probe
    # inside the ephemeral range, where a busy parallel run really does have
    # something listening — the connect then succeeded and the doctor spent the
    # file's entire budget retrying a handshake against a stranger.
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as closed:
        closed.bind(("127.0.0.1", 0))
        port = closed.getsockname()[1]
        # db-url-fixture: a port this test just closed, so the doctor's TCP
        # probe has nothing to reach and reports the failure being asserted.
        code, out = _run_doctor(f"postgresql://nobody@localhost:{port}/x")
    check("unreachable server fails doctor", code == 1, out)
    check("unreachable verdict is TCP-level", "✗ TCP reachability" in out, out)
    check("start hint present", ("systemctl" in out) or ("brew services" in out), out)


def main_tests() -> bool:
    print("=" * 64)
    print("hyper db doctor — classifier + live probe chain")
    print("=" * 64)
    test_classifier()
    test_mask()
    test_probe_happy_path()
    test_create_drop_probe_is_optional()
    test_probe_missing_database()
    test_probe_unreachable_server()
    print()
    return finish()


if __name__ == "__main__":
    run_main(main_tests)
