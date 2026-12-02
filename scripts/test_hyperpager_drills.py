#!/usr/bin/env python3
"""HyperPager's failure drills, on a running deployment (plan row H5).

The deployment: two HyperPager replicas -- native servers, every background
loop of each running (the deadline sweeper; the message, outbound and
maintenance job queues and their monitors; the LISTEN/NOTIFY channel layer)
-- behind ONE database URL naming two hosts with
``target_session_attrs=read-write``: a throwaway PostgreSQL primary and a hot
standby streaming from it synchronously (``synchronous_standby_names = '*'``).
This file initdb's, restarts, kills and promotes those clusters itself
(``testkit.pgcluster``); the host's shared server is never touched. Pages
leave through a message channel installed the way a deployment installs a
provider -- an entry point (``testkit.http_channel``) -- whose provider is a
receiver this file runs: each message one POST carrying its idempotency key,
which a provider deduplicates on. Webhooks go to the same receiver.

The traffic is real: events in through ``/v2/enqueue`` with a service's
integration key, alternating replicas as a load balancer would, each retried
under its ``Idempotency-Key`` until answered 202 (an integration retries);
pages out through the channel. Every claim is read back from the database --
the event log, the deadline ledger, the escalation runs and their pages, the
message deliveries and their attempts, the webhook deliveries -- each claim
in ONE statement, so it reads one snapshot; never from a sleep.

The claims (PagerPlan section 6):

* I13 durable before 202 -- every event answered 202 is in ``hp_events``
  afterwards, and every key triggered is exactly one alert;
* I5 no incident silently stuck -- every triggered incident has a running
  escalation whose next step is pending in the ledger, or one that ended
  exhausted with its fallback paged; no pager deadline FAILED; no run still
  paging an incident that left triggered;
* I6 deadlines fire once -- every run's pages are its policy's walk, each
  step once and none before its level's timeout; every page is one message
  delivery (unique by its idempotency key) with exactly one sent attempt, and
  the provider was handed exactly the keys that were sent.

The drills, each named by what it breaks and what it holds:

1. PostgreSQL restarts mid-traffic (``pg_ctl restart -m immediate``: a crash
   and its recovery) while events are ingested and a batch of escalation
   steps is firing: I13, I5, I6; both replicas ready again with no restart of
   their own.
2. Failover mid-traffic: the primary is killed and the standby promoted while
   the next batch's steps fire; the replicas follow the multi-host URL to it:
   I13 (replication is synchronous, so a 202 is on the standby), I5, I6, ready
   again with no restart.
3. kill -9 of the replica with a page in flight (the receiver holds the
   POST, so the kill lands mid-send): the other replica's job monitor
   reclaims the send; the delivery is SENT with exactly one sent attempt, the
   provider was handed its key twice and keeps one message; I5, I6.
4. A partition to an outbound target: a webhook endpoint whose receiver
   accepts and never answers. Every attempt ends at the timeout, the retries
   stop at ``WEBHOOK_MAX_ATTEMPTS`` and the delivery is a dead letter; the
   incident's page still goes out and nothing is stuck; when the target
   answers again a new delivery is delivered and the dead letter redelivers.
5. The clock steps: a third replica -- this process, its wall clock moved
   through the platform's one seam (``hyperdjango.clock.utc_now``, moved by
   ``testkit.clock``) -- sweeps the shared ledger (``deadlines.run_due()``)
   while the deployment's sweepers keep real time. Stepped forward past
   several deadlines, each fires once, in due order; stepped back, nothing
   fires and the ledger is unchanged; forward again to the same instant,
   nothing fires twice; on past the next level, each fallback fires once.

At the end every incident of every drill has ended -- acknowledged, resolved
or exhausted with its fallback paged (I5) -- and the whole history is held to
I6 once more.

Peak RSS: 1043 MB measured (run JSON ``peak_rss_mb``: the runner samples the
file's process tree -- this process with the service imported for the third
replica, and the two replicas). Runtime about 210 s, most of it the two
one-minute escalation timeouts the restart and the failover land on.

Run: uv run hyper-test hyperpager_drills
"""

# hyper-test: unit
# hyper-test-concurrency: low
# hyper-test-timeout: 900

import asyncio
import http.client
import os
import re
import secrets
import signal
import sys
import threading
import time
from collections.abc import Coroutine
from contextlib import ExitStack
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.db.pgzig_connection import (  # noqa: E402
    DatabaseError,
    OperationalError,
)
from hyperdjango.deadlines import run_due  # noqa: E402
from hyperdjango.messaging import register_channel  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
    scratch_dir,
    wait_until,
)
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402
from hyperdjango.testkit.e2e import http_get, http_post  # noqa: E402
from hyperdjango.testkit.http_channel import (  # noqa: E402
    RELAY_CHANNEL,
    URL_SETTING,
    RelayChannel,
    write_plugin_site,
)
from hyperdjango.testkit.pgcluster import (  # noqa: E402
    Cluster,
    common_conf,
    initdb,
    make_socket_dir,
    pg_bindir,
    remove_work,
    run,
    socket_dir,
    stop_leftovers,
)
from hyperdjango.testkit.reads import field as read  # noqa: E402
from hyperdjango.testkit.reads import objs, parse_json_object  # noqa: E402
from hyperdjango.testkit.webhook_receiver import (  # noqa: E402
    LOOPBACK_NETWORK,
    Answer,
    Receiver,
)
from hyperdjango.threadstart import platform_thread  # noqa: E402
from hyperdjango.types import JSONObject  # noqa: E402

# The third replica (drill 5) is this process. The service module reads its
# database and secret when it is imported, so it is imported on first use --
# after main() has pointed those settings at the drill's cluster.
lazy from services.hyperpager.app import app as pager_app  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
#: The clusters' data, under logs/; their Unix sockets under the short
#: per-user root (``pgcluster.SOCKET_ROOT``: a socket path has a hundred-odd
#: bytes, which a worktree's logs/ passes).
WORK = ROOT / "logs" / "pg_hpdrill"
SOCKET_DIR = socket_dir(WORK)
SUPERUSER = "hpdrill"
#: The throwaway clusters' own superuser password; nothing else uses it.
PASSWORD = "hp-drill-cluster-pw"
DB = "hpdrill"
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")
PRIMARY_PORT = TEST_PORTS["pg_hpdrill_primary"]
STANDBY_PORT = TEST_PORTS["pg_hpdrill_standby"]
RECEIVER_PORT = TEST_PORTS["hyperpager_drills_receiver"]
REPLICAS = ("a", "b")
REPLICA_PORTS = {
    "a": TEST_PORTS["hyperpager_drills_a"],
    "b": TEST_PORTS["hyperpager_drills_b"],
}
#: What every process of the deployment connects to: both hosts, the one that
#: takes writes chosen (libpq's rule, the native driver's dsn.zig).
DATABASE_URL = (
    f"postgresql://{SUPERUSER}:{PASSWORD}@127.0.0.1:{PRIMARY_PORT},"
    f"127.0.0.1:{STANDBY_PORT}/{DB}?target_session_attrs=read-write&sslmode=disable"
)

CLUSTER_CONF = (
    # A commit is acknowledged once its WAL is written -- and, once the
    # primary names its standby synchronous, once the standby has it too.
    "synchronous_commit = on\n"
    # Two replicas' pools, job workers and listeners, and this process.
    "max_connections = 400\n"
)
HBA = """\
local     all          all                       trust
host      replication  hpdrill    127.0.0.1/32   trust
host      all          all        127.0.0.1/32   scram-sha-256
"""

IN_ACME = {"x-org-id": "acme"}
PEOPLE = ("maya", "tom", "ines")
FALLBACK = "maya"
PAGE_PURPOSE = "pager.page"
STEP_KIND = "pager.escalation_step"
RUN_SUBJECT = "escalation_run"
#: Webhook attempts: each ends here when the target never answers.
WEBHOOK_TIMEOUT_S = 1
WEBHOOK_ATTEMPTS = 3
#: Triggers in each traffic batch, and resolves of the batch before.
BATCH = 12
RESOLVES = 4
#: Between one event of a batch and the next: a batch's steps then come due
#: over several seconds, long enough for the database to break among them.
PACE_S = 0.4
#: The fast policy's level timeout: the restart and the failover land while
#: the previous batch's steps fire, this long after their triggers.
FAST = timedelta(minutes=1)
#: The slow policies' level timeout: longer than the whole file, so only the
#: stepped clock of drill 5 reaches those steps.
SLOW = timedelta(minutes=30)
#: The pause between an event's tries while the deployment cannot answer.
RETRY_PAUSE_S = 0.2
#: How long before a batch's first step comes due its successor starts.
LEAD = timedelta(seconds=2)

# timing-window: failure bounds only -- each wait ends the moment its
# condition holds, and these say how long a condition may take before the
# drill reports that it never held.
INGEST_GIVE_UP_S = 120.0
READY_WAIT_S = 120.0
SETTLE_WAIT_S = 180.0
#: A worker killed mid-send is found once its heartbeat is older than the job
#: monitor's liveness grace (60 s) and the monitor sweeps (every 10 s).
RECLAIM_WAIT_S = 240.0
#: A batch's steps come due one FAST timeout after it.
DUE_WAIT_S = 150.0

_CODE = re.compile(r"verification code is (\d+)")

type Cell = str | int | float | bool | datetime | None
type Row = dict[str, Cell]


def num(row: Row, column: str) -> int:
    value = row[column]
    if isinstance(value, bool) or not isinstance(value, int):
        raise TypeError(f"column {column} is {value!r}, not an integer")
    return value


def text(row: Row, column: str) -> str:
    value = row[column]
    if not isinstance(value, str):
        raise TypeError(f"column {column} is {value!r}, not text")
    return value


def flag(row: Row, column: str) -> bool:
    value = row[column]
    if not isinstance(value, bool):
        raise TypeError(f"column {column} is {value!r}, not a boolean")
    return value


def instant(row: Row, column: str) -> datetime:
    value = row[column]
    if not isinstance(value, datetime):
        raise TypeError(f"column {column} is {value!r}, not an instant")
    return value


# ── what the drill reads ─────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class PolicySpec:
    """One of the drill's escalation policies: a level per person named,
    each waiting ``timeout``, then the fallback; no repeats."""

    name: str
    levels: tuple[str, ...]
    timeout: timedelta

    def body(self, users: dict[str, int]) -> JSONObject:
        minutes = int(self.timeout.total_seconds() // 60)
        return {
            "name": self.name,
            "repeat_count": 0,
            "levels": [
                {
                    "timeout_minutes": minutes,
                    "targets": [{"kind": "user", "id": users[p]}],
                }
                for p in self.levels
            ],
            "fallback": [{"kind": "user", "id": users[FALLBACK]}],
        }

    def walk(self, users: dict[str, int]) -> Walk:
        steps = tuple((n, users[p]) for n, p in enumerate(self.levels, start=1))
        return Walk(steps + ((0, users[FALLBACK]),), self.timeout)


POLICIES = {
    "fast": PolicySpec("Drill fast", ("tom",), FAST),
    "slow-one": PolicySpec("Drill slow", ("ines",), SLOW),
    "slow-two": PolicySpec("Drill clock", ("tom", "ines"), SLOW),
}


@dataclass(frozen=True, slots=True)
class Walk:
    """A policy's pages, in order -- (level, user) each step, the fallback
    level 0 last -- and the timeout waited after each level."""

    steps: tuple[tuple[int, int], ...]
    timeout: timedelta


@dataclass(frozen=True, slots=True)
class Sent:
    """An event the deployment answered 202."""

    key: str
    action: str
    replica: str
    tries: int


@dataclass(frozen=True, slots=True)
class IncidentReading:
    incident_id: int
    state: str
    run_id: int | None
    run_state: str | None
    pending: bool
    fallback_paged: bool

    def stuck(self) -> str:
        """Why this incident is silently stuck, or "" (I5)."""
        if self.state == "triggered":
            if self.run_id is None:
                return "triggered with no escalation"
            if self.run_state == "running":
                return "" if self.pending else "running with no step pending"
            if self.run_state == "exhausted":
                return "" if self.fallback_paged else "exhausted, fallback not paged"
            return f"triggered, its run {self.run_state}"
        if self.run_state == "running":
            return f"{self.state}, its run still paging"
        return ""


@dataclass(frozen=True, slots=True)
class PageReading:
    run_id: int
    policy_id: int
    run_state: str
    run_step: int
    step: int
    level: int
    user_id: int
    at: datetime


@dataclass(frozen=True, slots=True)
class DeliveryReading:
    key: str
    state: str
    sent_attempts: int


@dataclass(frozen=True, slots=True)
class DeadlineReading:
    id: int
    kind: str
    state: str
    attempts: int
    due_at: datetime


@dataclass(slots=True)
class Fleet:
    """The deployment, and this process's handle on its database."""

    primary: Cluster
    standby: Cluster
    receiver: Receiver
    env: dict[str, str]
    stack: ExitStack
    loop: asyncio.AbstractEventLoop
    db: Database
    replicas: dict[str, AppRunner] = field(default_factory=dict)
    users: dict[str, int] = field(default_factory=dict)
    services: dict[str, int] = field(default_factory=dict)
    keys: dict[int, str] = field(default_factory=dict)
    policies: dict[str, int] = field(default_factory=dict)
    walks: dict[int, Walk] = field(default_factory=dict)
    sent: list[Sent] = field(default_factory=list)

    def base(self, name: str) -> str:
        return self.replicas[name].url()

    def live(self) -> tuple[str, ...]:
        return tuple(n for n in REPLICAS if n in self.replicas)

    def start_replica(self, name: str) -> None:
        runner = AppRunner(
            APP, port=REPLICA_PORTS[name], readiness_path="/health", env=self.env
        )
        self.stack.callback(runner.stop)
        runner.start()
        self.replicas[name] = runner

    def run[T](self, work: Coroutine[None, None, T]) -> T:
        return self.loop.run_until_complete(work)

    def rows(self, sql: str, *params: Cell | list[str] | list[int]) -> list[Row]:
        """One statement's rows. A connection a drill broke is replaced on the
        next try, as the driver does for every caller."""
        give_up = time.monotonic() + READY_WAIT_S
        while True:
            try:
                return self.run(self.db.query(sql, *params))
            except OperationalError:
                if time.monotonic() >= give_up:
                    raise
                time.sleep(RETRY_PAUSE_S)


@dataclass(slots=True)
class Traffic:
    """Events sent on a thread of their own while a drill breaks something:
    each retried until answered 202, alternating replicas, ``PACE_S`` apart."""

    fleet: Fleet
    plan: list[tuple[int, str, str]]
    sent: list[Sent] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)
    _lock: threading.Lock = field(default_factory=threading.Lock)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        def go() -> None:
            for service_id, action, key in self.plan:
                try:
                    done = ingest(self.fleet, service_id, action, key)
                except TimeoutError as exc:
                    with self._lock:
                        self.errors.append(str(exc))
                    continue
                with self._lock:
                    self.sent.append(done)
                time.sleep(PACE_S)

        self._thread = platform_thread(go, name="drill-traffic")
        self._thread.start()

    def answered(self) -> int:
        with self._lock:
            return len(self.sent) + len(self.errors)

    def join(self) -> None:
        assert self._thread is not None
        # Every event's tries are bounded by INGEST_GIVE_UP_S.
        self._thread.join(INGEST_GIVE_UP_S * len(self.plan))


# ── the clusters ─────────────────────────────────────────────────────────────


def start_clusters(bindir: Path, stack: ExitStack) -> tuple[Cluster, Cluster]:
    primary = Cluster("primary", PRIMARY_PORT, bindir, WORK, SOCKET_DIR, SUPERUSER)
    standby = Cluster("standby", STANDBY_PORT, bindir, WORK, SOCKET_DIR, SUPERUSER)
    stack.callback(primary.stop)
    stack.callback(standby.stop)
    initdb(bindir, primary.data, superuser=SUPERUSER, password=PASSWORD)
    common_conf(primary.data, CLUSTER_CONF)
    (primary.data / "pg_hba.conf").write_text(HBA)
    primary.start()
    primary.psql(f"CREATE DATABASE {DB}")
    run(
        [
            str(bindir / "pg_basebackup"),
            "-h",
            "127.0.0.1",
            "-p",
            str(PRIMARY_PORT),
            "-U",
            SUPERUSER,
            "-D",
            str(standby.data),
            "-R",
            "-X",
            "stream",
            "--no-sync",
            "--checkpoint=fast",
        ]
    )
    standby.start()
    # Synchronous from here on. The standby's copy of the configuration was
    # taken before this, so once promoted it waits for no standby of its own.
    primary.psql("ALTER SYSTEM SET synchronous_standby_names = '*'")
    primary.psql("SELECT pg_reload_conf()")
    return primary, standby


# ── traffic ──────────────────────────────────────────────────────────────────


def ingest(fleet: Fleet, service_id: int, action: str, key: str) -> Sent:
    """One event, sent as an integration sends it: to the replicas in turn,
    retried under its Idempotency-Key until one answers 202."""
    body: JSONObject = {
        "routing_key": fleet.keys[service_id],
        "event_action": action,
        "dedup_key": key,
        "payload": {
            "summary": f"drill {key}",
            "source": "drills",
            "severity": "critical",
        },
    }
    headers = {"idempotency-key": f'"{action}-{key}"'}
    give_up = time.monotonic() + INGEST_GIVE_UP_S
    tries = 0
    last = "no answer"
    while True:
        live = fleet.live()
        name = live[tries % len(live)]
        tries += 1
        try:
            resp = http_post(fleet.base(name) + "/v2/enqueue", body, headers)
        except (OSError, http.client.HTTPException) as exc:
            last = f"{type(exc).__name__}: {exc}"
        else:
            if resp.status == 202:
                return Sent(key, action, name, tries)
            last = f"{resp.status} {resp.body[:120]}"
        if time.monotonic() >= give_up:
            raise TimeoutError(f"{action} {key}: no 202 after {tries} tries ({last})")
        time.sleep(RETRY_PAUSE_S)


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    signed = client.post("/login", {"username": username, "password": SEED_PASSWORD})
    signed.expect(200)
    return client


def relay_bodies(receiver: Receiver, person: str) -> list[JSONObject]:
    return [parse_json_object(h.body.decode()) for h in receiver.at(f"/send/{person}")]


def relay_keys(receiver: Receiver) -> list[str]:
    """Every page message's idempotency key the provider was handed, in
    arrival order: a key twice is a message handed twice."""
    return [
        key
        for person in PEOPLE
        for body in relay_bodies(receiver, person)
        if (key := read(body, "idempotency_key", str)).startswith("page:")
    ]


# ── the claims, each read in one statement ───────────────────────────────────

_INCIDENTS_SQL = f"""
SELECT i.id AS incident_id, i.state, r.id AS run_id, r.state AS run_state,
  EXISTS (SELECT 1 FROM hyper_deadlines d WHERE d.kind = '{STEP_KIND}'
          AND d.subject_type = '{RUN_SUBJECT}' AND d.subject_id = r.id
          AND d.state = 'queued') AS pending,
  EXISTS (SELECT 1 FROM hp_pages p WHERE p.run_id = r.id AND p.level = 0)
    AS fallback_paged,
  (SELECT count(*) FROM hyper_deadlines d WHERE d.kind LIKE 'pager.%'
   AND d.state = 'dead_lettered') AS dead_lettered_deadlines
FROM hp_incidents i LEFT JOIN hp_escalation_runs r ON r.incident_id = i.id
ORDER BY i.id
"""

_PAGES_SQL = """
SELECT r.id AS run_id, r.policy_id, r.state AS run_state, r.step AS run_step,
       p.step, p.level, p.user_id, p.at
FROM hp_escalation_runs r JOIN hp_pages p ON p.run_id = r.id
ORDER BY r.id, p.step, p.id
"""

_DELIVERIES_SQL = f"""
SELECT d.idempotency_key AS key, d.state,
  (SELECT count(*) FROM hyper_message_attempts a
   WHERE a.delivery_id = d.id AND a.outcome = 'sent') AS sent_attempts,
  (SELECT count(*) FROM hp_pages) AS pages
FROM hyper_message_deliveries d WHERE d.purpose = '{PAGE_PURPOSE}'
ORDER BY d.id
"""

_DEADLINES_SQL = (
    "SELECT id, kind, state, attempts, due_at FROM hyper_deadlines ORDER BY id"
)


def check_i5(fleet: Fleet, label: str, *, ended: bool = False) -> None:
    rows = fleet.rows(_INCIDENTS_SQL)
    failed = num(rows[0], "dead_lettered_deadlines") if rows else 0
    readings = [
        IncidentReading(
            incident_id=num(r, "incident_id"),
            state=text(r, "state"),
            run_id=None if r["run_id"] is None else num(r, "run_id"),
            run_state=None if r["run_state"] is None else text(r, "run_state"),
            pending=flag(r, "pending"),
            fallback_paged=flag(r, "fallback_paged"),
        )
        for r in rows
    ]
    bad = [(r.incident_id, why) for r in readings if (why := r.stuck())]
    check(
        f"{label}: I5 -- every incident is paging with its next step pending, "
        f"or ended (acknowledged, resolved, exhausted with its fallback paged); "
        f"no pager deadline failed ({len(readings)} incidents)",
        bad == [] and failed == 0 and readings != [],
        f"stuck {bad[:5]}, failed deadlines {failed}",
    )
    if ended:
        paging = [r.incident_id for r in readings if r.run_state == "running"]
        check(f"{label}: every incident has ended", paging == [], str(paging[:10]))


def walk_fault(fleet: Fleet, run_pages: list[PageReading]) -> str:
    """How one run's pages differ from its policy's walk, or ""."""
    first = run_pages[0]
    walk = fleet.walks.get(first.policy_id)
    if walk is None:
        return f"policy {first.policy_id} is not one of the drill's"
    steps = [p.step for p in run_pages]
    if steps != list(range(1, len(steps) + 1)):
        return f"steps {steps}: each step once, in order"
    got = tuple((p.level, p.user_id) for p in run_pages)
    if got != walk.steps[: len(got)]:
        return f"paged {got}, the walk is {walk.steps}"
    if first.run_state == "exhausted" and len(got) != len(walk.steps):
        return f"exhausted after {len(got)} of {len(walk.steps)} steps"
    if first.run_state == "running" and first.run_step != len(got):
        return f"running at step {first.run_step} with {len(got)} paged"
    for before, after in zip(run_pages, run_pages[1:], strict=False):
        if after.at - before.at < walk.timeout:
            return f"step {after.step} {after.at - before.at} after step {before.step}"
    return ""


def deliveries(fleet: Fleet) -> tuple[list[DeliveryReading], int]:
    """Every page message, and how many pages there are (one snapshot)."""
    rows = fleet.rows(_DELIVERIES_SQL)
    page_count = num(rows[0], "pages") if rows else 0
    return [
        DeliveryReading(
            key=text(r, "key"),
            state=text(r, "state"),
            sent_attempts=num(r, "sent_attempts"),
        )
        for r in rows
    ], page_count


def check_i6(fleet: Fleet, label: str) -> None:
    by_run: dict[int, list[PageReading]] = {}
    for r in fleet.rows(_PAGES_SQL):
        page = PageReading(
            run_id=num(r, "run_id"),
            policy_id=num(r, "policy_id"),
            run_state=text(r, "run_state"),
            run_step=num(r, "run_step"),
            step=num(r, "step"),
            level=num(r, "level"),
            user_id=num(r, "user_id"),
            at=instant(r, "at"),
        )
        by_run.setdefault(page.run_id, []).append(page)
    faults = {run: f for run, ps in by_run.items() if (f := walk_fault(fleet, ps))}
    paged = sum(len(ps) for ps in by_run.values())
    check(
        f"{label}: I6 -- every run's pages are its policy's walk, each step once "
        f"and none before its level's timeout ({len(by_run)} runs, {paged} pages)",
        faults == {} and paged > 0,
        str(list(faults.items())[:5]),
    )

    def all_sent() -> bool:
        found, _ = deliveries(fleet)
        return all(d.state in ("sent", "delivered") for d in found)

    wait_until(all_sent, SETTLE_WAIT_S, desc=f"{label}: every page's message sent")
    found, page_count = deliveries(fleet)
    keys = [d.key for d in found]
    twice = [d for d in found if d.sent_attempts != 1]
    check(
        f"{label}: I6 -- one message per page, each sent exactly once "
        f"({len(found)} messages)",
        len(found) == page_count and twice == [] and len(set(keys)) == len(keys),
        f"{page_count} pages, {len(found)} messages, not once: {twice[:5]}",
    )
    handed = relay_keys(fleet.receiver)
    check(
        f"{label}: the provider was handed exactly the keys sent ({len(handed)} "
        f"handings of {len(set(handed))} keys)",
        set(handed) == set(keys),
        f"never handed {sorted(set(keys) - set(handed))[:5]}, "
        f"handed but not sent {sorted(set(handed) - set(keys))[:5]}",
    )


def check_i13(fleet: Fleet, label: str) -> None:
    sent = fleet.sent
    keys = sorted({s.key for s in sent})
    recorded = {
        (text(e, "dedup_key"), text(e, "action"))
        for e in fleet.rows(
            "SELECT dedup_key, action FROM hp_events WHERE dedup_key = ANY($1)", keys
        )
    }
    missing = [s for s in sent if (s.key, s.action) not in recorded]
    triggered = sorted({s.key for s in sent if s.action == "trigger"})
    per_key = {
        text(a, "dedup_key"): num(a, "n")
        for a in fleet.rows(
            "SELECT dedup_key, count(*) AS n FROM hp_alerts WHERE dedup_key = ANY($1) "
            "GROUP BY dedup_key",
            triggered,
        )
    }
    retried = sum(1 for s in sent if s.tries > 1)
    check(
        f"{label}: I13 -- every event answered 202 is recorded ({len(sent)} "
        f"events so far, {retried} answered only after a retry)",
        missing == [],
        str(missing[:5]),
    )
    check(
        f"{label}: every key triggered is exactly one alert",
        all(per_key.get(k) == 1 for k in triggered),
        str({k: per_key.get(k) for k in triggered if per_key.get(k) != 1}),
    )


def await_ready(fleet: Fleet, label: str) -> None:
    """Every live replica answers its readiness probe -- its pool, sweeper,
    queues and listener working again -- with no restart of its own."""

    #: The last replica found unready and what its probe answered: what a
    #: timeout names, so the failing check is in the failure itself.
    unready: list[str] = []

    def ready() -> bool:
        for name in fleet.live():
            try:
                answer = http_get(fleet.base(name) + "/ready")
            except (OSError, http.client.HTTPException) as refused:
                unready[:] = [f"{name}: {refused!r}"]
                return False
            if answer.status != 200:
                unready[:] = [f"{name}: {answer.status} {answer.body[:2000]}"]
                return False
        return True

    try:
        wait_until(ready, READY_WAIT_S, desc=f"{label}: replicas ready")
    except TimeoutError as stuck:
        raise TimeoutError(f"{stuck}; last unready: {unready}") from stuck
    check(f"{label}: every replica is ready again, none restarted", True)


def count(fleet: Fleet, sql: str, *params: Cell | list[str] | list[int]) -> int:
    return num(fleet.rows(sql, *params)[0], "n")


def await_due_fired(fleet: Fleet, label: str) -> None:
    """Every escalation step due by now has fired: the deployment's sweepers
    catch up on what came due while the database was away."""
    at = utc_now()
    sql = (
        "SELECT count(*) AS n FROM hyper_deadlines WHERE kind = $1 "
        "AND state = 'queued' AND due_at <= $2"
    )
    wait_until(
        lambda: count(fleet, sql, STEP_KIND, at) == 0,
        SETTLE_WAIT_S,
        desc=f"{label}: due steps fired",
    )


def runs_of(fleet: Fleet, keys: list[str]) -> list[int]:
    """The escalation runs of these keys' alerts, in the order triggered."""
    rows = fleet.rows(
        "SELECT r.id FROM hp_alerts a JOIN hp_escalation_runs r "
        "ON r.incident_id = a.incident_id WHERE a.dedup_key = ANY($1) ORDER BY a.id",
        keys,
    )
    return [num(r, "id") for r in rows]


def first_due(fleet: Fleet, keys: list[str]) -> datetime:
    """When the first pending step of these keys' runs comes due."""
    rows = fleet.rows(
        "SELECT min(due_at) AS due FROM hyper_deadlines WHERE kind = $1 "
        "AND subject_id = ANY($2) AND state = 'queued'",
        STEP_KIND,
        runs_of(fleet, keys),
    )
    return instant(rows[0], "due")


def fired_steps(fleet: Fleet, keys: list[str]) -> int:
    return count(
        fleet,
        "SELECT count(*) AS n FROM hyper_deadlines WHERE kind = $1 "
        "AND subject_id = ANY($2) AND state = 'fired'",
        STEP_KIND,
        runs_of(fleet, keys),
    )


def ledger(fleet: Fleet) -> list[DeadlineReading]:
    return [
        DeadlineReading(
            id=num(r, "id"),
            kind=text(r, "kind"),
            state=text(r, "state"),
            attempts=num(r, "attempts"),
            due_at=instant(r, "due_at"),
        )
        for r in fleet.rows(_DEADLINES_SQL)
    ]


# ── setting up ───────────────────────────────────────────────────────────────


def replica_env(secret: str, site: Path, receiver: Receiver) -> dict[str, str]:
    # env-boundary: the replicas' import path is this process's with the
    # plugin site in front -- a deployment's installed distributions.
    inherited = os.environ.get("PYTHONPATH", "")
    return {
        "HYPER_DATABASE_URL": DATABASE_URL,
        "HYPER_SECRET_KEY": secret,
        "PYTHONPATH": os.pathsep.join(p for p in (str(site), inherited) if p),
        f"HYPER_{URL_SETTING}": receiver.url("/send"),
        "HYPER_EMAIL_BACKEND": "memory",
        "HYPER_WEBHOOK_ALLOW_HTTP": "1",
        "HYPER_WEBHOOK_ALLOWED_PRIVATE_NETWORKS": LOOPBACK_NETWORK,
        "HYPER_WEBHOOK_TIMEOUT_SECONDS": str(WEBHOOK_TIMEOUT_S),
        "HYPER_WEBHOOK_MAX_ATTEMPTS": str(WEBHOOK_ATTEMPTS),
        "HYPER_WEBHOOK_RETRY_BASE_SECONDS": "0.2",
        "HYPER_WEBHOOK_RETRY_MAX_SECONDS": "0.5",
    }


def verify_contact(fleet: Fleet, person: str) -> None:
    """``person`` adds a relay contact and types back the code the channel
    carried to them."""
    me = sign_in(fleet.base("a"), person)
    fleet.users[person] = read(me.get("/api/me").expect(200), "id", int)
    made = me.post(
        "/api/me/contacts",
        {"channel": RELAY_CHANNEL, "address": person},
        headers=IN_ACME,
    )
    contact = read(made.expect(201), "id", int)
    me.post(f"/api/me/contacts/{contact}/verify", {}, headers=IN_ACME).expect(202)

    def code() -> str:
        for body in relay_bodies(fleet.receiver, person):
            found = _CODE.search(read(body, "body", str))
            if found:
                return found.group(1)
        return ""

    wait_until(lambda: code() != "", SETTLE_WAIT_S, desc=f"{person}'s code")
    me.post(
        f"/api/me/contacts/{contact}/confirm", {"code": code()}, headers=IN_ACME
    ).expect(200)


def assign(fleet: Fleet, service: str, policy: str) -> None:
    sign_in(fleet.base(fleet.live()[0]), "maya").put(
        f"/api/services/{fleet.services[service]}/escalation-policy",
        {"policy_id": fleet.policies[policy]},
        headers=IN_ACME,
    ).expect(200)


def set_up(fleet: Fleet) -> bool:
    """Every responder verifies a relay contact; the drill's three policies;
    an integration key per service; Payments fast, the database slow."""
    for person in PEOPLE:
        verify_contact(fleet, person)
    lead = sign_in(fleet.base("a"), "maya")
    for name, spec in POLICIES.items():
        made = lead.post(
            "/api/escalation-policies", spec.body(fleet.users), headers=IN_ACME
        )
        policy_id = read(made.expect(201), "id", int)
        fleet.policies[name] = policy_id
        fleet.walks[policy_id] = spec.walk(fleet.users)
    listed = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    by_name = {read(s, "name", str): read(s, "id", int) for s in listed}
    fleet.services = {
        "payments": by_name["Payments API"],
        "database": by_name["Primary database"],
    }
    for service_id in fleet.services.values():
        minted = lead.post(
            f"/api/services/{service_id}/keys", {"name": "drills"}, headers=IN_ACME
        )
        fleet.keys[service_id] = read(minted.expect(201), "key", str)
    assign(fleet, "payments", "fast")
    assign(fleet, "database", "slow-one")
    return check(
        "the deployment is up: two replicas, every responder reachable through "
        "the channel plugin, the drill's policies assigned",
        len(fleet.users) == len(PEOPLE) and len(fleet.walks) == len(POLICIES),
    )


# ── the drills ───────────────────────────────────────────────────────────────


def break_mid_traffic(
    fleet: Fleet, label: str, previous: list[str], prefix: str, breaking: str
) -> list[str]:
    """Once ``previous``'s steps begin to fire, with the next batch's events
    flowing (new triggers, resolves of some of ``previous``), break the
    database. Returns the new batch's trigger keys."""
    due = first_due(fleet, previous)
    wait_until(lambda: utc_now() >= due - LEAD, DUE_WAIT_S, desc=f"{label}: due")
    payments = fleet.services["payments"]
    plan: list[tuple[int, str, str]] = []
    for n in range(BATCH):
        plan.append((payments, "trigger", f"{prefix}-{n}"))
        if n < RESOLVES:
            plan.append((payments, "resolve", previous[n]))
    traffic = Traffic(fleet, plan)
    traffic.start()
    wait_until(
        lambda: (
            fired_steps(fleet, previous) >= 1 and traffic.answered() >= len(plan) // 3
        ),
        DUE_WAIT_S,
        desc=f"{label}: steps firing, traffic flowing",
    )
    fired_before = fired_steps(fleet, previous)
    if breaking == "restart":
        fleet.primary.restart("immediate")
    else:
        sync = fleet.primary.query_value(
            "SELECT string_agg(sync_state, ',') FROM pg_stat_replication"
        )
        check(f"{label}: the standby is synchronous", sync == "sync", sync)
        fleet.primary.stop()
        fleet.standby.promote()
    traffic.join()
    fleet.sent += traffic.sent
    check(
        f"{label}: every event of the batch answered 202, retried through the "
        f"outage ({sum(1 for s in traffic.sent if s.tries > 1)} needed a retry)",
        traffic.errors == [] and len(traffic.sent) == len(plan),
        str(traffic.errors[:3]),
    )
    await_ready(fleet, label)
    await_due_fired(fleet, label)
    after = fired_steps(fleet, previous)
    check(
        f"{label}: the break landed among the steps firing ({fired_before} "
        f"had fired before it, {after} by the time the sweepers caught up)",
        0 < fired_before <= after,
        f"{fired_before} {after}",
    )
    return [f"{prefix}-{n}" for n in range(BATCH)]


def drill_restart(fleet: Fleet) -> list[str]:
    label = "restart"
    print("\n── Drill 1: PostgreSQL restarts mid-traffic ──")
    payments = fleet.services["payments"]
    first = []
    for n in range(BATCH):
        fleet.sent.append(ingest(fleet, payments, "trigger", f"r1-{n}"))
        first.append(f"r1-{n}")
        time.sleep(PACE_S)
    batch = break_mid_traffic(fleet, label, first, "r2", "restart")
    check_i13(fleet, label)
    check_i5(fleet, label)
    check_i6(fleet, label)
    return batch


#: The sequences the unlogged tables of this schema own (serial: 'a',
#: identity: 'i').
UNLOGGED_TABLE_SEQUENCES_SQL = """
    SELECT s.relname AS seq
      FROM pg_class t
      JOIN pg_depend d ON d.refobjid = t.oid AND d.deptype IN ('a', 'i')
                      AND d.classid = 'pg_class'::regclass
      JOIN pg_class s ON s.oid = d.objid AND s.relkind = 'S'
     WHERE t.relpersistence = 'u'
       AND t.relnamespace = current_schema()::regnamespace
     ORDER BY s.relname
"""


def drill_failover(fleet: Fleet, previous: list[str]) -> None:
    label = "failover"
    print("\n── Drill 2: failover to the standby mid-traffic ──")
    break_mid_traffic(fleet, label, previous, "r3", "failover")
    served = fleet.rows(
        "SELECT inet_server_port() AS port, pg_is_in_recovery() AS standby"
    )[0]
    check(
        f"{label}: the deployment writes to the promoted standby",
        num(served, "port") == STANDBY_PORT and flag(served, "standby") is False,
        str(served),
    )
    # Every unlogged table's own sequence still answers on the promoted
    # standby: an unlogged one that arrived through WAL comes back zero-filled
    # and refuses every insert (sessions, the security log -- this drill
    # found it there); hyper setup makes them logged.
    sequences = [text(row, "seq") for row in fleet.rows(UNLOGGED_TABLE_SEQUENCES_SQL)]
    refused: list[str] = []
    for sequence in sequences:
        try:
            fleet.rows(f"SELECT nextval('{sequence}') AS v")
        except DatabaseError as error:
            refused.append(f"{sequence}: {error}")
    check(
        f"{label}: every unlogged table's sequence answers on the promoted standby "
        f"({len(sequences)} sequences)",
        bool(sequences) and not refused,
        "; ".join(refused) or "no unlogged table found",
    )
    check_i13(fleet, label)
    check_i5(fleet, label)
    check_i6(fleet, label)


def drill_kill(fleet: Fleet) -> None:
    label = "kill -9"
    print("\n── Drill 3: kill -9 of the replica with a page in flight ──")
    path = "/send/ines"
    before = len(fleet.receiver.at(path))
    fleet.receiver.script(path, Answer(hold=True))
    fleet.sent.append(ingest(fleet, fleet.services["database"], "trigger", "k-1"))
    wait_until(
        lambda: len(fleet.receiver.at(path)) > before,
        SETTLE_WAIT_S,
        desc=f"{label}: the page's send reaches the provider",
    )
    held = fleet.receiver.at(path)[before]
    key = read(parse_json_object(held.body.decode()), "idempotency_key", str)
    pid = int(held.headers["x-relay-pid"])
    victim = next((n for n, r in fleet.replicas.items() if r.pid == pid), "")
    if not check(f"{label}: a replica has the send in flight", victim != "", str(pid)):
        return
    fleet.replicas[victim].send_signal(signal.SIGKILL)
    code = fleet.replicas.pop(victim).wait_exit(30.0)
    check(
        f"{label}: replica {victim} killed mid-send", code == -signal.SIGKILL, str(code)
    )
    sql = (
        "SELECT d.state, (SELECT count(*) FROM hyper_message_attempts a "
        "WHERE a.delivery_id = d.id AND a.outcome = 'sent') AS n "
        "FROM hyper_message_deliveries d WHERE d.idempotency_key = $1"
    )
    wait_until(
        lambda: text(fleet.rows(sql, key)[0], "state") in ("sent", "delivered"),
        RECLAIM_WAIT_S,
        desc=f"{label}: the lost send reclaimed",
    )
    fleet.receiver.release_held()
    check(
        f"{label}: the surviving replica's monitor reclaimed the send, and the "
        "message was sent with exactly one sent attempt",
        num(fleet.rows(sql, key)[0], "n") == 1,
        str(fleet.rows(sql, key)),
    )
    handed = [k for k in relay_keys(fleet.receiver) if k == key]
    check(
        f"{label}: the provider was handed the key twice and keeps one message",
        len(handed) == 2,
        str(handed),
    )
    check_i5(fleet, label)
    check_i6(fleet, label)
    fleet.start_replica(victim)
    await_ready(fleet, f"{label}: {victim} back")


def drill_partition(fleet: Fleet) -> None:
    label = "partition"
    print("\n── Drill 4: an outbound target stops answering ──")
    path = "/hook"
    fleet.receiver.serve(path, Answer(hold=True))
    lead = sign_in(fleet.base(fleet.live()[0]), "maya")
    database = fleet.services["database"]
    made = lead.post(
        "/api/webhooks",
        {"url": fleet.receiver.url(path), "service_ids": [database]},
        headers=IN_ACME,
    )
    endpoint = read(made.expect(201), "id", int)
    fleet.sent.append(ingest(fleet, database, "trigger", "p-1"))
    sql = (
        "SELECT d.id, d.state, d.attempts, "
        "(SELECT count(*) FROM hyper_webhook_attempts a WHERE a.delivery_id = d.id "
        " AND a.outcome = 'timeout') AS timeouts "
        "FROM hyper_webhook_deliveries d WHERE d.endpoint_id = $1 ORDER BY d.id"
    )

    def dead() -> list[Row]:
        rows = fleet.rows(sql, endpoint)
        return (
            rows
            if rows and all(text(r, "state") == "dead_lettered" for r in rows)
            else []
        )

    wait_until(lambda: dead() != [], SETTLE_WAIT_S, desc=f"{label}: dead letters")
    letters = dead()
    check(
        f"{label}: every delivery to the silent target was tried "
        f"{WEBHOOK_ATTEMPTS} times, each ending at the {WEBHOOK_TIMEOUT_S} s "
        f"timeout, then dead-lettered ({len(letters)} deliveries)",
        all(
            num(r, "attempts") == WEBHOOK_ATTEMPTS
            and num(r, "timeouts") == WEBHOOK_ATTEMPTS
            for r in letters
        ),
        str(letters),
    )
    check(
        f"{label}: every attempt reached the target, and no more",
        len(fleet.receiver.at(path)) == len(letters) * WEBHOOK_ATTEMPTS,
        f"{len(fleet.receiver.at(path))} requests",
    )
    check_i5(fleet, f"{label}, target silent")
    check_i6(fleet, f"{label}, target silent")

    fleet.receiver.serve(path, Answer())
    fleet.receiver.release_held()
    last = max(num(r, "id") for r in letters)
    fleet.sent.append(ingest(fleet, database, "trigger", "p-2"))

    def recovered() -> bool:
        rows = [r for r in fleet.rows(sql, endpoint) if num(r, "id") > last]
        return rows != [] and all(text(r, "state") == "delivered" for r in rows)

    wait_until(recovered, SETTLE_WAIT_S, desc=f"{label}: delivered after recovery")
    check(f"{label}: once the target answers, new deliveries are delivered", True)
    first = num(letters[0], "id")
    lead.post(f"/api/webhooks/deliveries/{first}/redeliver", headers=IN_ACME).expect(
        200
    )
    state_sql = "SELECT state FROM hyper_webhook_deliveries WHERE id = $1"
    wait_until(
        lambda: text(fleet.rows(state_sql, first)[0], "state") == "delivered",
        SETTLE_WAIT_S,
        desc=f"{label}: the dead letter redelivered",
    )
    check(f"{label}: an operator's redelivery of a dead letter is delivered", True)


def drill_clock(fleet: Fleet) -> None:
    label = "clock"
    print("\n── Drill 5: the clock steps forward and back ──")
    # Nothing is left for the deployment's real-time sweepers to fire soon:
    # from here the ledger moves only by the stepped replica.
    horizon = utc_now() + timedelta(minutes=5)
    wait_until(
        lambda: all(d.state != "queued" or d.due_at > horizon for d in ledger(fleet)),
        SETTLE_WAIT_S,
        desc=f"{label}: the real-time steps fired",
    )
    assign(fleet, "database", "slow-two")
    keys = ["c-1", "c-2", "c-3"]
    for key in keys:
        fleet.sent.append(ingest(fleet, fleet.services["database"], "trigger", key))
    runs = runs_of(fleet, keys)
    register_channel(RelayChannel())

    def sweep() -> int:
        return fleet.run(run_due(db=fleet.db)).handled

    with shifted_wall_clock() as clock:
        start = ledger(fleet)
        clock.advance(SLOW + timedelta(minutes=1))
        stepped = utc_now()
        fired = sweep()
        after = {d.id: d for d in ledger(fleet)}
        due = {d.id for d in start if d.state == "queued" and d.due_at <= stepped}
        moved = {
            d.id
            for d in start
            if (d.state, d.attempts) != (after[d.id].state, after[d.id].attempts)
        }
        check(
            f"{label}: stepped {SLOW + timedelta(minutes=1)} forward past "
            f"{len(due)} deadlines: each fires once, nothing not yet due moves",
            due != set()
            and moved == due
            and all(after[i].state == "fired" for i in due)
            and fired == len(due),
            f"{fired} fired; due {sorted(due)}, moved {sorted(moved)}",
        )
        order = fleet.rows(
            "SELECT run_id FROM hp_pages WHERE run_id = ANY($1) AND step = 2 "
            "ORDER BY id",
            runs,
        )
        check(
            f"{label}: in due order (the clock's three runs paged their second "
            "level in the order they came due)",
            [num(r, "run_id") for r in order] == runs,
            str(order),
        )
        settled = ledger(fleet)
        back = SLOW + timedelta(minutes=15)
        clock.step_back(back)
        none = sweep()
        check(
            f"{label}: stepped {back} back, nothing fires and the ledger is unchanged",
            none == 0 and ledger(fleet) == settled,
            f"{none} fired",
        )
        clock.advance(back)
        again = sweep()
        check(
            f"{label}: forward again to the same instant, nothing fires twice",
            again == 0 and ledger(fleet) == settled,
            f"{again} fired",
        )
        clock.advance(SLOW)
        last = sweep()
        exhausted = count(
            fleet,
            "SELECT count(*) AS n FROM hp_escalation_runs WHERE id = ANY($1) "
            "AND state = 'exhausted'",
            runs,
        )
        check(
            f"{label}: on past the next level, each fallback fires once and the "
            f"clock's runs are exhausted ({last} fired)",
            exhausted == len(runs),
            str(exhausted),
        )
        check_i5(fleet, f"{label}, at the end", ended=True)
        check_i13(fleet, f"{label}, at the end")
        check_i6(fleet, f"{label}, at the end")


def main() -> bool:
    bindir = pg_bindir()
    if not check("initdb / pg_ctl / pg_basebackup are installed", bindir is not None):
        return finish()
    assert bindir is not None
    stop_leftovers(bindir, WORK)
    make_socket_dir(SOCKET_DIR)
    secret = secrets.token_hex(32)
    loop = asyncio.new_event_loop()
    with (
        ExitStack() as stack,
        override_setting("DATABASE_URL", DATABASE_URL),
        override_setting("SECRET_KEY", secret),
    ):
        stack.callback(loop.close)
        primary, standby = start_clusters(bindir, stack)
        receiver = Receiver(RECEIVER_PORT)
        receiver.start()
        stack.callback(receiver.stop)
        stack.callback(receiver.release_held)
        site = write_plugin_site(scratch_dir("hyperpager_drills") / "site")
        env = replica_env(secret, site, receiver)
        try:
            hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
        except HyperSetupError as exc:
            check("database set up and seeded", False, str(exc)[:500])
            return finish()
        fleet = Fleet(primary, standby, receiver, env, stack, loop, pager_app.db)
        fleet.run(fleet.db.connect())
        for name in REPLICAS:
            fleet.start_replica(name)
        if set_up(fleet):
            batch = drill_restart(fleet)
            drill_failover(fleet, batch)
            drill_kill(fleet)
            drill_partition(fleet)
            drill_clock(fleet)
    remove_work(WORK)
    return finish()


if __name__ == "__main__":
    run_main(main)
