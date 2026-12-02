"""Contract tests for `hyper-test --prune-dbs` orphan detection.

The runner names every database it creates after the creating process
(`hd_t{idx}_{pid}`, `hd_e2e_{app}_{pid}`), a test that mints one for itself
gets `hd_x_{stem}_{pid}`, and `prune_orphan_test_dbs` uses that suffix to
decide ownership. The name pattern is therefore load-bearing: if it drifts,
prune either skips real orphans (they accumulate until the PostgreSQL server
chokes on `dropdb` checkpoints) or, far worse, drops a database that a live
runner in another worktree is still using. A test's scratch directory carries
the same pid and is reclaimed by the same command, so its half is pinned here
too. These tests pin the patterns and the liveness rule without touching
PostgreSQL.
"""

import os
import shutil

import pytest

from hyperdjango.procsignal import process_alive
from hyperdjango.test_runner import (
    PruneReport,
    prune_orphan_scratch_dirs,
)
from hyperdjango.testkit.naming import (
    SCRATCH_ROOT,
    TEST_DB_NAME_RE,
    scratch_dir,
    scratch_owner_pid,
    unique_db_name,
)


@pytest.mark.parametrize(
    ("name", "pid"),
    [
        ("hd_t12_43362", 43362),
        ("hd_t0_1", 1),
        ("hd_e2e_bookstore_57118", 57118),
        ("hd_e2e_blog_platform_10672", 10672),
        # Minted by a test for itself rather than handed out by the runner.
        ("hd_x_introspect_43362", 43362),
        ("hd_x_migrate_flow_991", 991),
    ],
)
def test_runner_created_names_carry_their_owner_pid(name, pid):
    m = TEST_DB_NAME_RE.match(name)
    assert m is not None
    assert int(m.group(1)) == pid


@pytest.mark.parametrize(
    "name",
    [
        "hyper_test_setup",  # fixed-name databases are never runner-owned
        "hd_t12",  # no pid suffix — not something this runner created
        "hd_e2e_bookstore",  # e2e without pid suffix
        "hd_t12_43362_extra",  # trailing junk
        "hd_service_notes",  # `hyper service` databases live outside the runner
        "hd_x_introspect",  # minted shape without its pid suffix
        "hyperdjango_introspect_test",  # a name spelled by hand, owned by nobody
        "postgres",
    ],
)
def test_foreign_names_are_never_prune_candidates(name):
    assert TEST_DB_NAME_RE.match(name) is None


def test_a_minted_name_is_reclaimable_by_this_pid():
    """The mint and the matcher are one module, so they cannot drift apart."""
    name = unique_db_name("introspect")
    m = TEST_DB_NAME_RE.match(name)
    assert m is not None, name
    assert int(m.group(1)) == os.getpid()


def test_own_pid_counts_as_alive_and_a_dead_pid_does_not():
    assert process_alive(os.getpid()) is True
    # PID 2**22 - 1 is above the default macOS/Linux pid_max and cannot be
    # a live process on either platform.
    assert process_alive(2**22 - 1) is False


def test_prune_report_is_a_frozen_value():
    report = PruneReport(
        candidates=3, dropped=2, kept_live_pid=1, kept_connected=0, failed=0
    )
    with pytest.raises(AttributeError):
        report.dropped = 5  # type: ignore[misc]
    assert (
        report.candidates
        == report.dropped + report.kept_live_pid + report.kept_connected + report.failed
    )


@pytest.mark.parametrize(
    ("name", "pid"),
    [
        ("mtls_unit_43362", 43362),
        ("hypersecret_demo_1", 1),
    ],
)
def test_scratch_directories_carry_their_owner_pid(name, pid):
    assert scratch_owner_pid(name) == pid


@pytest.mark.parametrize(
    "name",
    [
        "mtls_unit",  # the shape this scheme replaces — no owner, never reclaimed
        "merkle_templates",
        "__pycache__",
    ],
)
def test_a_directory_without_an_owner_is_left_alone(name):
    assert scratch_owner_pid(name) is None


def test_this_process_owns_the_directory_it_is_given():
    assert scratch_owner_pid(scratch_dir("mtls_unit").name) == os.getpid()


def test_prune_removes_a_dead_owner_and_spares_a_live_one():
    """The filesystem half of the reclaim, against the real scratch root."""
    SCRATCH_ROOT.mkdir(parents=True, exist_ok=True)
    # 2**22 - 1 is above the default macOS/Linux pid_max: nothing owns it.
    dead = SCRATCH_ROOT / f"prune_probe_{2**22 - 1}"
    live = scratch_dir("prune_probe")
    dead.mkdir(exist_ok=True)
    live.mkdir(exist_ok=True)
    (dead / "fixture.pem").write_text("x")
    try:
        removed = prune_orphan_scratch_dirs()
        assert removed >= 1
        assert not dead.exists()
        assert live.is_dir()
    finally:
        shutil.rmtree(dead, ignore_errors=True)
        shutil.rmtree(live, ignore_errors=True)
