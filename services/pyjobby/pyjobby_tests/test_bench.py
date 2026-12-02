"""Tests for the hyper jobs bench harness itself.

A benchmark nobody trusts is worse than no benchmark: it produces numbers
that get written into documents and then defended. These tests do not
measure performance — they prove the harness is HONEST at tiny N:

* every subcommand runs and emits JSON with the keys its consumers read
* ``plans`` exits non-zero on a bad plan and zero otherwise, which is the
  only reason it is safe to run in CI as a gate — and it gates EVERY sweep
  ``monitor.py`` defines, checked here rather than trusted
* the triggers ``enqueue`` disables come back even when the run explodes
  while they are off — the one failure here that would silently break a
  production install rather than just report a wrong number
* cleanup removes exactly what the run created, asserted as row counts
* the busy-database guard fires, so a benchmark cannot quietly compete with
  real work and report the contention as the platform's speed

Everything uses tiny N deliberately. Correctness at N=5 and correctness at
N=20000 are the same property here; only the runtime differs.
"""

# hyper-test-timeout: 600
# (drives real worker processes and benchmark rounds: measured 150-170 s alone)

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import signal
import subprocess
import sys
import traceback
from pathlib import Path

import pytest
from hyperdjango.database import Database
from hyperdjango.immortal import immortal
from hyperdjango.jobs import bench
from hyperdjango.jobs.procs import REPO_ROOT, STOP_GRACE_S, command_argv, wait_until
from hyperdjango.procsignal import signal_owned_group, stop_owned_group
from hyperdjango.testkit import override_setting

from pyjobby_tests.utils.cli import jobs_cli
from pyjobby_tests.utils.listening import emitted_notify_channels

#: Enough rows that the planner has a real choice. Below this a sequential
#: scan is the genuinely correct plan and the gate would pass for the wrong
#: reason (which is exactly why `plans` has a --seed at all).
PLAN_SEED = 20_000

TRIGGERS = (
    bench.TRIGGER_ENQUEUED,
    bench.TRIGGER_DONE,
    bench.TRIGGER_CANCEL,
    bench.TRIGGER_HISTORY,
)


def _invoke(database_url: str, args: tuple[str, ...]) -> tuple[int, dict, str]:
    result = jobs_cli(["bench", "--database", database_url, *args, "--json"])
    output = result.output
    payload: dict = {}
    if "{" in output:
        # raw_decode, not loads: a failing gate prints its explanation AFTER
        # the JSON document, and the document must still parse.
        payload, _ = json.JSONDecoder().raw_decode(output[output.index("{") :])
    if result.exception is not None and not isinstance(result.exception, SystemExit):
        # The in-process run reports a crash as one line; a test that fails on
        # the exit code alone is undebuggable, so carry the traceback in the
        # output.
        output += "\n" + "".join(traceback.format_exception(result.exception))
    return result.exit_code, payload, output


async def run_bench(database_url: str, *args: str) -> tuple[int, dict, str]:
    """Invoke `hyper jobs bench` through the platform dispatcher.

    Runs in a worker thread because the dispatcher drives ``asyncio.run``,
    and these tests already own an event loop. Exercising the real command
    matters more than convenience here: a command that only works
    when someone else already built the loop is not the thing an operator
    runs.

    Returns the exit code, the parsed JSON, and the combined output, so a
    test can assert on the machine-readable contract and the exit code
    together — a command that reports a failure while exiting 0 is exactly
    the bug a CI gate cannot have.
    """
    return await asyncio.to_thread(_invoke, database_url, args)


async def counts(conn: Database) -> dict[str, int]:
    """Row counts for every table hyper jobs bench can write to."""
    tables = (
        "jorb",
        "jorb_history",
        "jorb_step",
        "jorb_mailbox",
        "jorb_queue",
        "jorb_worker",
        "jorb_dag",
        "jorb_schedule",
        "jorb_schedule_log",
    )
    return {
        table: int(await conn.query_val(f"SELECT count(*) FROM {table}"))  # noqa: S608
        for table in tables
    }


async def trigger_states(conn: Database) -> dict[str, str]:
    rows = await conn.query(
        # ::text because pg_trigger.tgenabled is the internal "char" type,
        # which comes back as bytes and silently fails a == "O" comparison
        "SELECT tgname, tgenabled::text AS tgenabled FROM pg_trigger "
        "WHERE tgrelid = 'jorb'::regclass AND NOT tgisinternal"
    )
    return {r["tgname"]: r["tgenabled"] for r in rows}


class TestSubcommandsEmitDocumentedJson:
    """--json is the CI contract; these are the keys it promises."""

    async def test_enqueue(self, database_url):
        code, payload, _ = await run_bench(
            database_url,
            "enqueue",
            "--concurrency",
            "2",
            "--jobs-per-connection",
            "5",
            "--rows",
            "50",
            "--repeat",
            "1",
            "--no-warmup",
            "--allow-trigger-toggle",
        )

        assert code == 0
        assert payload["benchmark"] == "enqueue"
        assert payload["jobs"] == 10
        assert payload["jobs_per_second"] > 0
        assert set(payload["modes"]) == {
            "production",
            "serial_contrast",
            "bulk_contrast",
        }
        # the contrast modes must SAY they are contrast, in the JSON, so a
        # consumer cannot quote the bulk number as production enqueue
        assert "NOT production enqueue" in payload["modes"]["bulk_contrast"]["meaning"]
        assert "CONTRAST ONLY" in payload["modes"]["serial_contrast"]["meaning"]
        production = payload["modes"]["production"]["variants"]
        assert production["all_triggers_on"]["jobs_per_second"] > 0
        assert production["all_notify_off"]["jobs_per_second"] > 0
        lock = payload["notify_commit_lock"]
        assert lock["ratio"] is not None
        assert lock["wakeup_only_recovery_pct"] is not None
        # Every variant must name only triggers that exist. A variant naming
        # a deleted trigger fails the whole run inside ALTER TABLE, which is
        # how `hyper jobs bench enqueue --allow-trigger-toggle` broke when
        # job_state_change_notify was removed from the schema.
        assert "firehose_off" not in production
        assert "firehose_and_history_off" not in production
        assert payload["cleanup"]["jobs_deleted"] >= 0

    async def test_every_toggled_trigger_still_exists_in_the_schema(self, db_pool):
        """The variants are only meaningful if their triggers are real.

        `ALTER TABLE ... DISABLE TRIGGER` on a name that is not there is an
        error, so a stale entry in ENQUEUE_VARIANTS does not degrade the
        report — it takes the subcommand down with it.
        """
        live = set(await trigger_states(db_pool))

        named = {t for _, triggers in bench.ENQUEUE_VARIANTS for t in triggers}

        assert named <= live, named - live
        assert set(bench.NOTIFY_TRIGGERS) <= live

    async def test_enqueue_refuses_trigger_toggling_by_default(self, database_url):
        """The dangerous variants must be opt-in, and say so rather than
        silently vanishing from the report."""
        code, payload, _ = await run_bench(
            database_url,
            "enqueue",
            "--concurrency",
            "2",
            "--jobs-per-connection",
            "5",
            "--rows",
            "50",
            "--repeat",
            "1",
            "--no-warmup",
        )

        assert code == 0
        variants = payload["modes"]["production"]["variants"]
        assert variants["all_triggers_on"]["jobs_per_second"] > 0
        assert variants["all_notify_off"] == {
            "skipped": "requires --allow-trigger-toggle"
        }
        assert payload["notify_commit_lock"]["ratio"] is None

    async def test_claim(self, database_url):
        code, payload, _ = await run_bench(
            database_url,
            "claim",
            "--workers",
            "2",
            "--jobs",
            "20",
            "--repeat",
            "1",
            "--no-warmup",
        )

        assert code == 0
        assert payload["benchmark"] == "claim"
        assert payload["claims_per_second"] > 0
        for mode in ("uncapped", "capped"):
            data = payload["modes"][mode]
            assert data["claims"] == 20
            assert data["claims_per_second"]["median"] > 0
            assert 0.0 <= data["lock_miss_rate"] <= 1.0
        # NOT asserted: that the uncapped arm's empty-claim count is zero.
        # An uncapped queue never takes the advisory lock, so it cannot miss
        # it -- but that counter does not only count lock misses. It counts
        # any claim that came back empty while work was queued, and on an
        # uncapped queue that is FOR UPDATE SKIP LOCKED doing its job: every
        # remaining candidate was locked by a concurrent claimer. It is zero
        # on an idle box and nonzero on a busy one, so asserting zero tests
        # the machine rather than the code (observed: 5, on a load-10 box).
        # What matters is already asserted above -- every job was claimed
        # exactly once, and the rate is a valid fraction.

    async def test_notify(self, database_url):
        code, payload, _ = await run_bench(database_url, "notify", "--lifecycles", "5")

        assert code == 0
        assert payload["benchmark"] == "notify"

        # The arithmetic is asserted as the harness being RIGHT, not as a
        # fixed count: how many notifications a lifecycle emits is a property
        # of the schema, and a test that pinned it would fail on an
        # improvement and be silently "fixed" by editing the number, which is
        # how a benchmark stops meaning anything. What must never move is
        # that the reported figure is the count that arrived.
        lifecycles = payload["lifecycles"]
        assert lifecycles == 5
        assert set(payload["phases"]) == {"unobserved", "observed"}
        for phase in payload["phases"].values():
            assert phase["total"] == sum(phase["per_channel"].values())
            assert phase["per_lifecycle"] == phase["total"] / lifecycles
            assert phase["projected_notifications_per_second"] == pytest.approx(
                phase["per_lifecycle"] * bench.SCALE_TARGET_RATE
            )
            # every channel it counted is one the schema can actually emit on
            assert set(phase["per_channel"]) == set(bench.NOTIFY_CHANNELS)

        # There is no unqualified "per_lifecycle": the number's meaning
        # depends on who was watching, so the key has to say which.
        assert "per_lifecycle" not in payload
        assert (
            payload["per_lifecycle_unobserved"]
            == (payload["phases"]["unobserved"]["per_lifecycle"])
        )
        assert (
            payload["per_lifecycle_observed"]
            == (payload["phases"]["observed"]["per_lifecycle"])
        )

        # The demand gate, measured rather than asserted from the schema: an
        # unobserved lifecycle costs strictly less than a watched one, and
        # the difference is what the gate saves.
        assert payload["per_lifecycle_unobserved"] < payload["per_lifecycle_observed"]
        assert payload["demand_gate_saves_per_lifecycle"] == (
            payload["per_lifecycle_observed"] - payload["per_lifecycle_unobserved"]
        )

        # The claims, re-derived after job_state_change was deleted: zero for
        # a job nobody is watching (every remaining channel is gated), two
        # for a watched one (the jorb_enqueued wakeup and the jorb_done
        # completion signal, and nothing else).
        claims = payload["scale_md"]
        assert claims["claimed_unobserved"] == 0
        assert claims["claimed_observed"] == 2
        assert claims["unobserved_agrees"] == (payload["per_lifecycle_unobserved"] == 0)
        assert claims["observed_agrees"] == (payload["per_lifecycle_observed"] == 2)
        assert claims["agrees"] == (
            claims["unobserved_agrees"] and claims["observed_agrees"]
        )

        # Structural rather than tunable: history records all four row
        # writes, and the queue-usage reading is a fraction.
        assert payload["history_rows_per_lifecycle"] == 4.0
        assert claims["history_agrees"] is True
        assert 0.0 <= payload["notify_queue_usage"]["after"] <= 1.0

    async def test_notify_counts_only_channels_the_schema_emits_on(self, db_pool):
        """LISTENing on a dead channel is not harmless.

        PostgreSQL accepts LISTEN on any name, so a stale entry in
        NOTIFY_CHANNELS does not raise -- it reports a confident 0 for a
        channel that cannot exist, which is exactly how `hyper jobs bench notify`
        kept counting job_state_change after it was deleted.
        """
        emitted = await emitted_notify_channels(db_pool)

        assert emitted, "no jorb_notify triggers found; the query is wrong"
        assert set(bench.NOTIFY_CHANNELS) == emitted

    async def test_e2e(self, database_url):
        code, payload, output = await run_bench(
            database_url,
            "e2e",
            "--jobs",
            "5",
            "--workers",
            "1",
            "--repeat",
            "1",
            "--no-warmup",
            "--timeout-seconds",
            "60",
        )

        assert code == 0, output
        assert payload["benchmark"] == "e2e"
        assert payload["timed_out"] is False
        assert payload["finished"] == 5
        assert payload["jobs_per_second"]["median"] > 0
        for block in ("enqueue_to_finished", "claim_to_finished"):
            latency = payload[block]
            assert latency["count"] == 5
            assert latency["p50"] <= latency["p95"] <= latency["p99"] <= latency["max"]

    async def test_plans(self, database_url, db_pool):
        code, payload, output = await run_bench(
            database_url, "plans", "--seed", str(PLAN_SEED)
        )

        assert code == 0, output
        assert payload["benchmark"] == "plans"
        assert payload["healthy"] is True
        assert payload["seq_scan_offenders"] == []
        assert payload["discard_offenders"] == []
        assert set(payload["queries"]) == {
            "claim",
            "recv",
            "stream_append",
            "concurrency_cap",
            # the lane-limited claim path: the per-lane count that replaces
            # concurrency_cap inside the lock, and the candidate probe in
            # both of its states (nothing saturated / a saturated lane's
            # backlog sorting ahead of the row it may take)
            "lane_inflight_count",
            "lane_claim",
            "lane_claim_blocked",
            "schedule_concurrency",
            "metrics_completions",
            "metrics_arrivals",
            # every sweep, in both the caught-up and the full-backlog state
            "timed_out",
            "queued_dag_runs",
            "ready_dag_jobs",
            "dead_worker_jobs",
            "dead_worker_jobs_backlog",
            "lost_non_idempotent",
            "lost_non_idempotent_backlog",
            "stuck_claims",
            "stuck_claims_backlog",
            # the stranded-waiter sweeps take no window, so no _backlog state
            "satisfied_job_waiters",
            "satisfied_group_waiters",
            "unsatisfiable_waiters",
            # the stored-results sweeps (stored_results.py): they take the
            # stores this process declares, one case each
            "orphaned_stored",
            "unsettled_stored",
            # the parked-wait and timed-out-run sweeps: no window either
            "parked_due",
            "parked_answered",
            "timed_out_runs",
            "expired_jobs",
            "expired_jobs_backlog",
            "checkpoint_jobs",
            "checkpoint_jobs_backlog",
            "stream_jobs",
            "stream_jobs_backlog",
            "mailbox",
            "mailbox_backlog",
            "history",
            "history_backlog",
            "job_logs",
            "job_logs_backlog",
            "asset_events",
            "asset_events_backlog",
            "automation_decisions",
            "automation_decisions_backlog",
            "freshness_misses",
            "freshness_misses_backlog",
            "orphaned_dags",
            "orphaned_dags_backlog",
            "schedule_log",
            "schedule_log_backlog",
            "retired_workers",
            "retired_workers_backlog",
        }
        for key, data in payload["queries"].items():
            assert data["access_methods"], key
            assert data["buffers"] > 0, key
            assert data["seq_scans"] == [], key
            assert data["over_discard_budget"] is False, key
        # the two paths docs/SCALE.md names must reach their own index
        assert "jorb_claim_idx" in payload["queries"]["claim"]["indexes"]
        assert "jorb_retention_idx" in payload["queries"]["expired_jobs"]["indexes"]
        # recv is the hottest DXE statement; its mailbox probe must ride the
        # partial pending index (dest_job_id, topic, id) WHERE consumed_at IS
        # NULL — a scan there would grow with the whole mailbox.
        assert "jorb_mailbox_pending_idx" in payload["queries"]["recv"]["indexes"], (
            payload["queries"]["recv"]
        )
        # the append's closed-check must probe its partial index rather than
        # read the key's whole range: the discard budget above is 0, and this
        # names the index that has to be the reason.
        assert (
            "jorb_stream_closed_idx" in (payload["queries"]["stream_append"]["indexes"])
        ), payload["queries"]["stream_append"]
        # Each sweep must reach the index its own table was given for it --
        # "no seq scan" alone would be satisfied by the wrong index.
        for key, index in (
            ("expired_jobs", "jorb_retention_idx"),
            # the checkpoint sweep reaps FINISHED jobs only (dead_lettered/cancelled
            # are retryable and resume from checkpoints), on its own partial
            # index rather than the all-terminal one
            ("checkpoint_jobs", "jorb_finished_retention_idx"),
            # streams share that window and that index; the existence probe
            # into jorb_stream rides its primary key, which is why the table
            # carries no index of its own
            ("stream_jobs", "jorb_finished_retention_idx"),
            ("stream_jobs", "jorb_stream_pkey"),
            ("mailbox_backlog", "jorb_mailbox_consumed_idx"),
            ("job_logs_backlog", "jorb_log_created_at_idx"),
            # the asset-history sweep walks events by age and probes the
            # latest rows by the pointers they hold, never by a walk
            ("asset_events_backlog", "jorb_asset_event_created_idx"),
            ("asset_events_backlog", "jorb_asset_latest_event_idx"),
            ("asset_events_backlog", "jorb_asset_latest_materialization_idx"),
            ("automation_decisions_backlog", "jorb_automation_decision_created_idx"),
            ("freshness_misses_backlog", "jorb_asset_freshness_miss_created_idx"),
            ("orphaned_dags_backlog", "jorb_dag_retention_idx"),
            ("schedule_log_backlog", "jorb_schedule_log_retention_idx"),
            ("retired_workers_backlog", "jorb_worker_retention_idx"),
            ("timed_out", "jorb_timeout_idx"),
            # the stranded-waiter sweeps must reach the partial waitfor
            # indexes (WHERE state='waiting'), bounding them to parked work.
            # Their ORDER BY was dropped: a sweep needs any batch of unlocked
            # rows, not the lowest ids, and ordering by id (which the partial
            # indexes do not provide) forced a sort or a primary-key walk that
            # defeated the LIMIT.
            ("satisfied_job_waiters", "jorb_waitfor_job_idx"),
            ("satisfied_group_waiters", "jorb_waitfor_group_idx"),
        ):
            assert index in payload["queries"][key]["indexes"], (key, payload)
        # The unsatisfiable sweep's predicate is an OR across both waitfor
        # columns; the planner combines the two partial indexes (BitmapOr)
        # rather than scanning the table, so BOTH must appear.
        unsat = payload["queries"]["unsatisfiable_waiters"]["indexes"]
        assert "jorb_waitfor_job_idx" in unsat, unsat
        assert "jorb_waitfor_group_idx" in unsat, unsat
        # The concurrency-cap count runs inside the per-queue advisory lock,
        # so it is the one query here whose cost is subtracted from a capped
        # queue's entire throughput rather than from one timer. It must reach
        # an index: a scan there sets the capped ceiling by TABLE size, which
        # a capped queue's own workload does not control.
        assert payload["queries"]["concurrency_cap"]["indexes"], payload["queries"][
            "concurrency_cap"
        ]
        # the gate seeds 20k rows, plus the waiter slices for the
        # stranded-waiter sweeps, plus the lane-limited claim's saturated lane
        # and the one free-lane row parked behind it; leaving any behind would
        # poison every later measurement taken on the same database
        assert payload["cleanup"]["jobs_deleted"] == (
            PLAN_SEED
            + bench.PLAN_IN_FLIGHT
            + bench.PLAN_GROUP_WAITERS
            + bench.PLAN_LANE_BLOCKED
            + 1
        )
        assert await db_pool.query_val("SELECT count(*) FROM jorb") == 0

    async def test_resolve(self, database_url):
        code, payload, output = await run_bench(
            database_url,
            "resolve",
            "--resolutions",
            "200",
            "--reloads",
            "20",
            "--repeat",
            "2",
            "--no-warmup",
        )

        assert code == 0, output
        assert payload["benchmark"] == "resolve"
        # The JSON arms are tied to the arm definitions, so an arm added to
        # one and not the other is a failure rather than a silent gap.
        assert set(payload["arms"]) == {arm.key for arm in bench.RESOLVE_ARMS}
        for key, arm in payload["arms"].items():
            assert arm["per_resolution_us"] > 0, key
            assert arm["implied_ceiling_jobs_per_second"] > 0, key
            assert arm["seconds"]["runs"] == 2, key
            assert arm["what"] and arm["means"], key
        assert payload["arms"]["reload_fire"]["resolutions"] == 20
        assert payload["arms"]["cached"]["resolutions"] == 200
        # NOTHING here asserts that one arm is slower than another: a
        # throughput assertion cannot share a machine (docs/TESTING.md rule
        # 7), and a benchmark's own test suite is the worst possible place
        # to learn that lesson again.
        for key in ("reload_flag_cost", "cache_saving", "reload_cost"):
            assert set(payload[key]) == {
                "extra_us_per_job",
                "ratio",
                "pct_of_reference_job_budget",
            }, key

    async def test_resolve_arms_really_drive_the_branch_they_name(self, database_url):
        """The arms must be doing what the published number says they do.

        This is the assertion that keeps the reload figure honest without
        timing anything. `importlib.reload` rebuilds the class object, so a
        round that really re-imported ends holding a different class than it
        started with; re-locating a module already in `sys.modules` hands
        back the same object. A `reload_fire` arm that quietly stopped
        reloading would measure the mtime check instead and report it as the
        cost of an import — two orders of magnitude wrong, with every other
        assertion here still passing.
        """
        code, payload, output = await run_bench(
            database_url,
            "resolve",
            "--resolutions",
            "50",
            "--reloads",
            "5",
            "--repeat",
            "1",
            "--no-warmup",
        )

        assert code == 0, output
        measured = {k: v["re_imported"] for k, v in payload["arms"].items()}
        assert measured == {
            "cached": False,
            "reload_check": False,
            "uncached": False,
            "reload_fire": True,
        }
        for key, arm in payload["arms"].items():
            assert arm["re_imported"] == arm["declares_reimport"], key

    async def test_all(self, database_url):
        code, payload, _ = await run_bench(
            database_url,
            "all",
            "--concurrency",
            "2",
            "--jobs-per-connection",
            "5",
            "--rows",
            "50",
            "--claim-workers",
            "2",
            "--claim-jobs",
            "20",
            "--e2e-jobs",
            "5",
            "--e2e-workers",
            "1",
            "--lifecycles",
            "5",
            "--seed",
            str(PLAN_SEED),
            "--resolutions",
            "200",
            "--reloads",
            "20",
            "--repeat",
            "1",
            "--no-warmup",
        )

        assert code == 0, payload
        assert set(payload) >= {
            "enqueue",
            "claim",
            "e2e",
            "notify",
            "plans",
            "resolve",
            "healthy",
        }
        assert payload["healthy"] is True
        assert payload["notify"]["per_lifecycle_observed"] > 0
        assert payload["notify"]["per_lifecycle_unobserved"] == 0


class TestPlansGate:
    """`plans` is only usable in CI if its exit code is trustworthy."""

    async def test_exits_non_zero_when_a_seq_scan_happens(self, database_url):
        """Forced through the planner, not through a too-small table, so the
        failure is deterministic rather than a statistics accident."""
        code, payload, output = await run_bench(
            database_url,
            "plans",
            "--seed",
            "500",
            "--planner-setting",
            "enable_indexscan=off",
            "--planner-setting",
            "enable_bitmapscan=off",
        )

        assert code == 1
        assert payload["healthy"] is False
        assert "expired_jobs" in payload["seq_scan_offenders"]
        assert payload["queries"]["expired_jobs"]["seq_scans"]
        assert "sequential scan in" in output
        # ...and the tables the newer sweeps read are gated too, not just
        # jorb. This is the check that would have failed before those three
        # sweeps were added to the gate at all.
        for key in ("orphaned_dags", "schedule_log", "retired_workers", "mailbox"):
            assert key in payload["seq_scan_offenders"], (key, payload)

    async def test_every_sweep_monitor_defines_is_gated(self):
        """The coverage claim, checked instead of trusted.

        Retention grew three sweeps and none of them reached the gate, which
        went on reporting success — a gap that is worse than no gate, because
        a green gate is believed. The roster is now DERIVED from monitor.py,
        and this is the assertion that says so.
        """
        gated = {q.sweep for q in bench.hot_queries() if q.sweep}

        assert gated == set(bench.monitor_sweeps())
        assert gated == set(bench.SWEEP_GATES)
        # not vacuously true: the sweeps that prompted this must be in there
        assert {
            "SWEEP_ORPHANED_DAGS_SQL",
            "SWEEP_SCHEDULE_LOG_SQL",
            "SWEEP_RETIRED_WORKERS_SQL",
            "SWEEP_MAILBOX_SQL",
        } <= gated

    async def test_a_sweep_with_no_gate_entry_is_an_error_not_a_gap(self, monkeypatch):
        """Adding a sweep and forgetting the gate must FAIL the run.

        The whole failure this replaced was silent: the list did not mention
        the new sweeps, so the gate skipped them and said everything was fine.
        """
        monkeypatch.setattr(
            bench.monitor, "SWEEP_INVENTED_FOR_THIS_TEST_SQL", "SELECT 1", raising=False
        )

        with pytest.raises(RuntimeError, match="SWEEP_INVENTED_FOR_THIS_TEST_SQL"):
            bench.sweep_queries()

    async def test_a_gate_entry_for_a_deleted_sweep_is_also_an_error(self, monkeypatch):
        """...and so is coverage of a statement nobody runs, which reads
        exactly like coverage to whoever sees the output."""
        # SWEEP_GATES is a frozendict: the test swaps in a copy with the stale
        # entry rather than writing into the table every thread reads
        monkeypatch.setattr(
            bench,
            "SWEEP_GATES",
            frozendict(
                {
                    **bench.SWEEP_GATES,
                    "SWEEP_DELETED_SQL": bench.SweepGate("gone", ("jorb",)),
                }
            ),
        )

        with pytest.raises(RuntimeError, match="SWEEP_DELETED_SQL"):
            bench.sweep_queries()

    async def test_the_gate_uses_the_monitors_own_statements(self):
        """A copy passes review, drifts on the next edit, and then certifies
        a statement nobody executes."""
        from hyperdjango.jobs import monitor

        by_sweep = {q.sweep: q.sql for q in bench.hot_queries() if q.sweep}

        assert by_sweep["SWEEP_MAILBOX_SQL"] is monitor.SWEEP_MAILBOX_SQL
        assert by_sweep["SWEEP_ORPHANED_DAGS_SQL"] is monitor.SWEEP_ORPHANED_DAGS_SQL

    def test_an_index_scan_that_discards_everything_still_fails(self):
        """The failure a seq-scan gate cannot see.

        This plan uses an index, has no Seq Scan node anywhere, and reads a
        table's worth of rows to return none. It costs the same as the scan
        and must fail the same way.
        """
        query = bench.HotQuery(
            "probe", "", "SELECT 1", lambda _q: [], max_rows_removed=1000
        )

        summary = bench.summarize_plan(
            {
                "Plan": {
                    "Node Type": "Index Scan",
                    "Relation Name": "jorb",
                    "Index Name": "jorb_pkey",
                    "Actual Rows": 0,
                    "Actual Loops": 1,
                    "Rows Removed by Filter": 20_000,
                    "Shared Hit Blocks": 465,
                }
            },
            query,
        )

        assert summary["seq_scans"] == []
        assert summary["rows_removed_by_filter"] == 20_000
        assert summary["over_discard_budget"] is True

    def test_rows_discarded_are_counted_per_loop_and_not_per_plan(self):
        """EXPLAIN reports these PER LOOP.

        The inner side of a nested loop that throws away one row on each of
        two hundred passes reports "1", and a budget compared against that
        reads two hundred times cheaper than the work actually done.
        """
        query = bench.HotQuery("probe", "", "SELECT 1", lambda _q: [])

        summary = bench.summarize_plan(
            {
                "Plan": {
                    "Node Type": "Nested Loop",
                    "Shared Hit Blocks": 10,
                    "Plans": [
                        {
                            "Node Type": "Index Scan",
                            "Relation Name": "jorb",
                            "Index Name": "jorb_pkey",
                            "Actual Rows": 1,
                            "Actual Loops": 200,
                            "Rows Removed by Filter": 3,
                        }
                    ],
                }
            },
            query,
        )

        assert summary["rows_removed_by_filter"] == 600
        assert summary["scans"][0]["actual_rows"] == 200

    @pytest.mark.parametrize(
        "key",
        [
            "Rows Removed by Filter",
            "Rows Removed by Index Recheck",
            "Rows Removed by Join Filter",
        ],
    )
    def test_every_name_explain_gives_a_discard_counts_as_one(self, key):
        """ "Read it and threw it away" arrives under three different keys.

        A bitmap heap scan that had to re-check the index condition against
        the heap reports "Rows Removed by Index Recheck"; a join node reports
        "Rows Removed by Join Filter". A budget that only knew the first name
        was satisfied by a plan discarding the whole table under either of the
        other two -- the exact failure this number exists to catch, arriving
        under a name nobody was reading.
        """
        query = bench.HotQuery(
            "probe", "", "SELECT 1", lambda _q: [], max_rows_removed=1000
        )

        summary = bench.summarize_plan(
            {
                "Plan": {
                    "Node Type": "Bitmap Heap Scan",
                    "Relation Name": "jorb",
                    "Actual Rows": 0,
                    "Actual Loops": 1,
                    key: 20_000,
                    "Shared Hit Blocks": 465,
                }
            },
            query,
        )

        assert summary["rows_removed_by_filter"] == 20_000
        assert summary["over_discard_budget"] is True

    def test_a_scan_of_a_table_this_query_does_not_gate_is_not_a_failure(self):
        """The gate is per-query, because the tables are.

        A sweep that reads jorb_dag is not excused by jorb being fine, and a
        query that legitimately scans something small must not be failed for
        it either.
        """
        document = {
            "Plan": {
                "Node Type": "Seq Scan",
                "Relation Name": "jorb_dag",
                "Actual Rows": 20_000,
                "Actual Loops": 1,
                "Shared Hit Blocks": 331,
            }
        }
        gated = bench.HotQuery(
            "dags", "", "SELECT 1", lambda _q: [], tables=("jorb_dag",)
        )
        ungated = bench.HotQuery("jobs", "", "SELECT 1", lambda _q: [])

        assert bench.summarize_plan(document, gated)["seq_scans"] == [
            "Seq Scan on jorb_dag"
        ]
        assert bench.summarize_plan(document, ungated)["seq_scans"] == []

    async def test_rejects_a_malformed_planner_setting(self, database_url):
        code, _, output = await run_bench(
            database_url,
            "plans",
            "--seed",
            "10",
            "--planner-setting",
            "enable_indexscan = off; DROP TABLE jorb",
        )

        assert code == 1
        assert "Invalid --planner-setting" in output


class _RollBack(Exception):
    """Raised out of a transaction block to roll it back on purpose."""


#: A plan node and how many times it ran, from EXPLAIN ANALYZE text.
_NODE_LOOPS_RE = immortal(
    re.compile(
        r"->\s+(?P<node>[A-Za-z][A-Za-z ]*?)(?: using \S+)?(?: on (?P<rel>\S+))?"
        r"(?:\s+\S+)?\s+\(cost=[^)]*\)\s+\(actual [^)]*loops=(?P<loops>\d+)\)"
    )
)


class TestPlanSeedIsLinearWhateverTheStatistics:
    """`plans` seeds 20,000 jobs and DAGs and then pairs them; the pairing
    statement must cost the rows it pairs however stale the statistics are.

    It ran 121 s on the CPU inside a loaded suite (45.7 s alone): numbered
    with row_number() and JOINed on the number, both sides were estimated at
    one row from statistics another seed left behind, and the planner re-ran
    jorb_dag's window aggregate once per job. The tell is a node other than
    the per-pair primary-key probe that runs more than once -- that is what
    is asserted, against the seed's own ``DAG_PAIRING_SQL`` under statistics
    deliberately describing another queue."""

    ROWS = 2_000

    async def test_the_dag_pairing_never_rescans_a_side(self, db_pool):
        insert_jobs = """INSERT INTO jorb (job_name, kwargs, queue, state)
                         SELECT 'b', '{}'::jsonb, $1, 'finished'
                           FROM generate_series(1, $2::int)"""
        insert_dags = """INSERT INTO jorb_dag (name)
                         SELECT $1 FROM generate_series(1, $2::int)"""
        # statistics that describe a queue and DAG name this seed does not use
        await db_pool.execute(insert_jobs, "plan_other", 500)
        await db_pool.execute(insert_dags, "plan_other", 500)
        await db_pool.execute("ANALYZE jorb")
        await db_pool.execute("ANALYZE jorb_dag")
        await db_pool.execute("DELETE FROM jorb")
        await db_pool.execute("DELETE FROM jorb_dag")
        await db_pool.execute(insert_jobs, "plan_seed", self.ROWS)
        await db_pool.execute(insert_dags, "plan_seed", self.ROWS)

        plan: list[str] = []
        with contextlib.suppress(_RollBack):
            async with db_pool.transaction():
                rows = await db_pool.query(
                    "EXPLAIN (ANALYZE, TIMING OFF) " + bench.DAG_PAIRING_SQL,
                    "plan_seed",
                    bench.PLAN_DAG_EVERY,
                    bench.PLAN_AGE_DAYS,
                )
                plan = [r["QUERY PLAN"] for r in rows]
                raise _RollBack
        text = "\n".join(plan)

        # every pair joined, so the statement did the work it is judged on
        paired = sum(
            1
            for n in range(1, self.ROWS + 1)
            if (n // bench.PLAN_AGE_DAYS) % bench.PLAN_DAG_EVERY != 0
        )
        assert plan[0].startswith("Update on jorb"), text
        assert f"actual rows={paired}.00 loops=1)" in plan[0], text
        rescanned = [
            m.group(0)
            for m in _NODE_LOOPS_RE.finditer(text)
            if int(m.group("loops")) > 1
            and not (
                m.group("node").strip()
                in ("Index Scan", "Bitmap Heap Scan", "Bitmap Index Scan")
                and m.group("rel") in ("jorb", "jorb_pkey")
            )
        ]
        assert rescanned == [], (
            "the pairing re-runs a node per row instead of costing the rows "
            f"it pairs:\n{text}"
        )


class TestTriggerRestoration:
    """Leaving a jorb trigger disabled is the one failure here that breaks
    the install rather than the measurement."""

    async def test_triggers_are_restored_after_a_normal_run(
        self, database_url, db_pool
    ):
        before = await trigger_states(db_pool)
        assert set(TRIGGERS) <= set(before)

        code, _, _ = await run_bench(
            database_url,
            "enqueue",
            "--concurrency",
            "2",
            "--jobs-per-connection",
            "5",
            "--rows",
            "50",
            "--repeat",
            "1",
            "--no-warmup",
            "--allow-trigger-toggle",
        )

        assert code == 0
        assert await trigger_states(db_pool) == before

    async def test_triggers_are_restored_when_the_run_raises_mid_flight(
        self, database_url, db_pool, monkeypatch
    ):
        """Simulate a failure while triggers are DISABLED.

        The failure is injected exactly when something is disabled rather
        than on a fixed call number, so reordering the variant list cannot
        turn this into a test of the untoggled path.
        """
        before = await trigger_states(db_pool)
        real_repeat_timed = bench.repeat_timed

        async def explode(*args, **kwargs):
            if bench._PENDING_RESTORE:
                raise RuntimeError("simulated mid-run failure")
            return await real_repeat_timed(*args, **kwargs)

        monkeypatch.setattr(bench, "repeat_timed", explode)

        code, _, _ = await run_bench(
            database_url,
            "enqueue",
            "--concurrency",
            "2",
            "--jobs-per-connection",
            "5",
            "--rows",
            "50",
            "--repeat",
            "1",
            "--no-warmup",
            "--allow-trigger-toggle",
        )

        assert code != 0
        assert await trigger_states(db_pool) == before
        assert all(state == "O" for state in (await trigger_states(db_pool)).values())
        # nothing left for the atexit hook to rescue
        assert bench._PENDING_RESTORE == []

    async def test_triggers_are_restored_after_ctrl_c(self, database_url, db_pool):
        """SIGINT a REAL hyper jobs bench process while a trigger is disabled.

        The in-process failure test above cannot reach this path: Ctrl-C
        unwinds through a cancelled event loop, where the ``finally``'s own
        awaits raise immediately, so the restore has to come from the atexit
        hook opening a fresh connection. That is the difference between "the
        benchmark crashed" and "the install stopped recording history until
        someone noticed", so it is worth a real process to prove.
        """
        before = await trigger_states(db_pool)

        # The command launched the way an installed one runs (the `hyper`
        # script), in its own process group so the SIGINT
        # below reaches it the way a terminal's Ctrl-C does.
        proc = subprocess.Popen(
            command_argv(
                "bench",
                "--database",
                database_url,
                "enqueue",
                "--concurrency",
                "4",
                "--jobs-per-connection",
                "4000",
                "--rows",
                "2000",
                "--repeat",
                "1",
                "--no-warmup",
                "--allow-trigger-toggle",
            ),
            cwd=REPO_ROOT,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )
        try:
            # interrupt only once something is actually disabled, rather
            # than after a sleep that could land anywhere
            disabled = await wait_until(
                lambda: _disabled_triggers(db_pool),
                timeout=60,
                interval=0.02,
                what="a jorb trigger being disabled",
            )
            assert set(disabled) <= set(TRIGGERS), disabled
            signal_owned_group(proc, signal.SIGINT)
            proc.wait(timeout=30)
        finally:
            stop_owned_group(proc, grace_s=STOP_GRACE_S, kill_wait_s=STOP_GRACE_S)

        assert proc.returncode != 0
        assert await trigger_states(db_pool) == before

    async def test_the_rescue_path_re_enables_on_a_fresh_connection(
        self, database_url, db_pool
    ):
        """The last-resort restore, exercised on its own.

        It has to work from a connection the run no longer owns, which is
        the case the in-band ``finally`` cannot cover — a benchmark whose
        connection died with a trigger disabled. It also must NOT be left to
        an atexit hook: by then ``concurrent.futures`` has shut down and the
        ``asyncio.run`` this needs raises "cannot schedule new futures after
        interpreter shutdown", which is exactly how a disabled trigger
        survives a benchmark.
        """
        before = await trigger_states(db_pool)
        await db_pool.execute(
            f"ALTER TABLE jorb DISABLE TRIGGER {bench.TRIGGER_HISTORY}"
        )
        assert await _disabled_triggers(db_pool) == [bench.TRIGGER_HISTORY]

        bench._PENDING_RESTORE.append((database_url, (bench.TRIGGER_HISTORY,)))
        try:
            await asyncio.to_thread(bench._restore_pending_triggers)
        finally:
            bench._PENDING_RESTORE.clear()
            await db_pool.execute(
                f"ALTER TABLE jorb ENABLE TRIGGER {bench.TRIGGER_HISTORY}"
            )

        assert await trigger_states(db_pool) == before
        assert bench._PENDING_RESTORE == []


async def _disabled_triggers(pool: Database) -> list[str]:
    states = await trigger_states(pool)
    return [name for name, state in states.items() if state != "O"]


class TestCleanup:
    """Every subcommand must leave the database exactly as it found it."""

    @pytest.mark.parametrize(
        "args",
        [
            pytest.param(
                [
                    "enqueue",
                    "--concurrency",
                    "2",
                    "--jobs-per-connection",
                    "5",
                    "--rows",
                    "50",
                    "--repeat",
                    "1",
                    "--no-warmup",
                    "--allow-trigger-toggle",
                ],
                id="enqueue",
            ),
            pytest.param(
                [
                    "claim",
                    "--workers",
                    "2",
                    "--jobs",
                    "20",
                    "--repeat",
                    "1",
                    "--no-warmup",
                ],
                id="claim",
            ),
            pytest.param(["notify", "--lifecycles", "5"], id="notify"),
            pytest.param(["plans", "--seed", "500"], id="plans"),
            pytest.param(
                [
                    "resolve",
                    "--resolutions",
                    "50",
                    "--reloads",
                    "5",
                    "--repeat",
                    "1",
                    "--no-warmup",
                ],
                id="resolve",
            ),
        ],
    )
    async def test_leaves_no_rows_behind(self, database_url, db_pool, args):
        before = await counts(db_pool)
        assert before == dict.fromkeys(before, 0)

        await run_bench(database_url, *args)

        assert await counts(db_pool) == before

    async def test_e2e_also_removes_the_worker_registry_rows_it_created(
        self, database_url, db_pool
    ):
        """The worker processes register themselves; the queue name they
        register under is this run's, so cleanup can reach them exactly."""
        before = await counts(db_pool)

        code, payload, _ = await run_bench(
            database_url,
            "e2e",
            "--jobs",
            "5",
            "--workers",
            "1",
            "--repeat",
            "1",
            "--no-warmup",
            "--timeout-seconds",
            "60",
        )

        assert code == 0
        assert payload["cleanup"]["workers_deleted"] >= 1
        assert await counts(db_pool) == before

    async def test_resolve_removes_the_jobs_module_it_generated(self, database_url):
        """`resolve` is the one subcommand whose leak would be in the
        PROCESS, not the database: a temp directory, a `sys.path` entry and
        an imported module. All three are checked here in the interpreter
        that ran it — `run_bench` drives the real command dispatcher in a
        worker thread of this process, so the leak would be visible right
        here rather than only in a claim in the JSON.
        """
        before = list(sys.path)

        code, payload, output = await run_bench(
            database_url,
            "resolve",
            "--resolutions",
            "50",
            "--reloads",
            "5",
            "--repeat",
            "1",
            "--no-warmup",
        )

        assert code == 0, output
        cleanup = payload["cleanup"]
        assert cleanup["job_module_removed"] is True
        assert cleanup["off_sys_path"] is True
        assert cleanup["out_of_sys_modules"] is True
        assert cleanup["out_of_job_registry"] is True
        # and independently of what the run says about itself
        assert not Path(cleanup["job_module_dir"]).exists()
        assert sys.path == before
        module_name = payload["job_name"].split(".")[0]
        assert module_name not in sys.modules
        # it writes no rows at all, so it claims none
        assert cleanup["jobs_deleted"] == 0
        assert cleanup["workers_deleted"] == 0

    async def test_a_run_never_touches_rows_it_did_not_create(
        self, database_url, db_pool
    ):
        """Someone else's jobs survive a benchmark untouched."""
        await db_pool.execute(
            "INSERT INTO jorb (job_name, kwargs, queue) "
            "SELECT 'other.Job', '{}'::jsonb, 'someone_elses_queue' "
            "FROM generate_series(1, 7)"
        )

        code, _, _ = await run_bench(
            database_url,
            "claim",
            "--workers",
            "2",
            "--jobs",
            "20",
            "--repeat",
            "1",
            "--no-warmup",
            "--max-existing-jobs",
            "10",
        )

        assert code == 0
        assert (
            await db_pool.query_val(
                "SELECT count(*) FROM jorb WHERE queue = 'someone_elses_queue'"
            )
            == 7
        )
        assert await db_pool.query_val("SELECT count(*) FROM jorb") == 7


class TestBusyDatabaseGuard:
    """A benchmark that silently competes with real work reports garbage."""

    async def test_refuses_a_populated_database_and_names_the_count(
        self, database_url, db_pool
    ):
        await db_pool.execute(
            "INSERT INTO jorb (job_name, kwargs, queue) "
            "SELECT 'other.Job', '{}'::jsonb, 'busy' FROM generate_series(1, 5)"
        )

        code, _, output = await run_bench(
            database_url,
            "notify",
            "--lifecycles",
            "3",
            "--max-existing-jobs",
            "2",
        )

        assert code == 1
        assert "already holds 5 jobs" in output
        assert "--force" in output

    async def test_force_overrides_and_still_cleans_up(self, database_url, db_pool):
        await db_pool.execute(
            "INSERT INTO jorb (job_name, kwargs, queue) "
            "SELECT 'other.Job', '{}'::jsonb, 'busy' FROM generate_series(1, 5)"
        )

        code, payload, _ = await run_bench(
            database_url,
            "notify",
            "--lifecycles",
            "3",
            "--max-existing-jobs",
            "2",
            "--force",
        )

        assert code == 0
        assert payload["guard"]["existing_jobs"] == 5
        # The observed phase is the one that must have produced traffic: an
        # unobserved lifecycle legitimately emits nothing, so asserting on it
        # would only prove the run happened, not that it measured anything.
        assert payload["per_lifecycle_observed"] > 0
        assert await db_pool.query_val("SELECT count(*) FROM jorb") == 5

    async def test_resolve_is_guarded_too_even_though_it_writes_nothing(
        self, database_url, db_pool
    ):
        """It is a CPU measurement, and a database doing real work is a box
        whose CPU it competes for — which lands on the ratio exactly as row
        contention would. So the guard applies, and `--force` still
        overrides it."""
        await db_pool.execute(
            "INSERT INTO jorb (job_name, kwargs, queue) "
            "SELECT 'other.Job', '{}'::jsonb, 'busy' FROM generate_series(1, 5)"
        )
        args = (
            "resolve",
            "--resolutions",
            "50",
            "--reloads",
            "5",
            "--repeat",
            "1",
            "--no-warmup",
            "--max-existing-jobs",
            "2",
        )

        code, _, output = await run_bench(database_url, *args)

        assert code == 1
        assert "already holds 5 jobs" in output

        code, payload, output = await run_bench(database_url, *args, "--force")

        assert code == 0, output
        assert payload["guard"]["existing_jobs"] == 5
        assert payload["arms"]["cached"]["per_resolution_us"] > 0
        assert await db_pool.query_val("SELECT count(*) FROM jorb") == 5


class TestStatisticsHelpers:
    """The numbers the harness reports about its own numbers."""

    def test_summarize_reports_the_median_and_the_spread(self):
        summary = bench.summarize([1.0, 2.0, 9.0])

        assert summary["median"] == 2.0
        assert summary["min"] == 1.0
        assert summary["max"] == 9.0
        assert summary["spread"] == 8.0
        assert summary["runs"] == 3
        # a 400% spread is the signal that the median means nothing
        assert summary["spread_pct"] == pytest.approx(400.0)

    def test_summarize_of_nothing_is_zero_not_an_error(self):
        assert bench.summarize([])["runs"] == 0

    def test_percentiles_are_the_nearest_rank(self):
        values = [float(i) for i in range(1, 101)]

        block = bench._latency_block(values)
        assert (block["p50"], block["p95"], block["p99"]) == (50.0, 95.0, 99.0)
        assert bench._latency_block([])["p99"] == 0.0

    async def test_warmup_is_reported_but_not_measured(self):
        calls: list[int] = []

        async def work() -> None:
            calls.append(1)

        summary = await bench.repeat_timed(work, repeat=3, warmup=True)

        assert len(calls) == 4  # 1 warm-up + 3 measured
        assert summary["runs"] == 3
        assert summary["warmup_seconds"] is not None

    async def test_setup_runs_before_each_measured_run_and_is_not_timed(self):
        order: list[str] = []

        async def setup() -> None:
            order.append("setup")

        async def work() -> None:
            order.append("work")

        await bench.repeat_timed(work, repeat=2, warmup=False, setup=setup)

        assert order == ["setup", "work", "setup", "work"]


class TestTargetResolution:
    """--database/--config resolve the way the rest of the platform does."""

    def test_the_label_names_the_database_and_never_the_password(self):
        target = bench.Target("postgresql://user:p%40ss@db.example:6543/jobs")

        assert target.label == "db.example:6543/jobs"
        assert "p%40ss" not in target.label and "p@ss" not in target.label

    def test_the_database_url_flag_is_the_target(self, tmp_path, monkeypatch):
        """No config at the default path: the flag's URL is measured as given."""
        monkeypatch.chdir(tmp_path)
        url = "postgresql://user@db.example:6543/jobs?application_name=bench"

        assert bench.resolve_target(None, url) == bench.Target(url)

    def test_a_db_params_key_the_driver_cannot_honour_is_refused_by_name(
        self, tmp_path
    ):
        """A config whose connection table cannot be honoured must not look
        like it configures the database being measured: refused, as a config
        problem, before any database is opened."""
        config = tmp_path / "jobs.toml"
        config.write_text("[db_params]\nstatement_cache_size = 100\n")

        with pytest.raises(bench.ConfigProblem):
            bench.resolve_target(str(config), "postgresql://user@db.example/jobs")

    def test_db_params_reach_the_configured_target(self, tmp_path):
        """With no flag, the JOB_ENGINE_DATABASE_URL setting is measured with the
        file's [db_params] merged in."""
        config = tmp_path / "jobs.toml"
        config.write_text('[db_params]\nsslmode = "require"\n')

        with override_setting(
            "JOB_ENGINE_DATABASE_URL", "postgresql://user@db.example:6543/jobs"
        ):
            target = bench.resolve_target(str(config), None)
        assert target == bench.Target(
            "postgresql://user@db.example:6543/jobs?sslmode=require"
        )

    def test_a_missing_config_is_a_config_problem_not_a_database_problem(self):
        with pytest.raises(bench.ConfigProblem):
            bench.resolve_target("/nonexistent/jobs.toml", None)
