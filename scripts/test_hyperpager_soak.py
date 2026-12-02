#!/usr/bin/env python3
"""HyperPager at scale, soaked (plan row H6) -- a measurement, run by name.

The deployment is the drills' (``scripts/test_hyperpager_drills.py``): two
HyperPager replicas -- native servers, every background loop of each running
-- against a throwaway PostgreSQL cluster this file initdb's itself
(``testkit.pgcluster``; the host's shared server is never touched), pages
leaving through the relay channel plugin to a receiver this file runs.

On it, before the load:

* the service's own seed (``hyper setup --seed``: Acme, its people, schedule
  and policy), then :data:`ORGS` organizations made through the service's own
  writers in this process (``OrgService.create_org``, ``catalog``,
  ``escalation``, ``IntegrationKey.mint``) -- :data:`SERVICES_PER_ORG`
  services each, a five-minute policy paging the owner, and one open
  incident per service through ``events.record_event``, the intake itself.
  One organization at a time: nothing accumulates but the key strings.

Then, for :data:`SOAK_SECONDS` (600 s unless ``HYPERPAGER_SOAK_SECONDS``
says otherwise), all at once:

* an ingest storm per replica -- wrk, :data:`INGEST_CONNECTIONS` connections
  each, events across :data:`INGEST_KEYS` of the organizations' services and
  :data:`DEDUP_PER_KEY` alerts per service, nine triggers to one resolve, so
  alerts fold, compact past their history bound, resolve and reopen;
* a one-key storm on Acme's database service (the compaction path);
* a pacer on Acme's payments service: a new alert every :data:`PACE_S`
  seconds and the one from ten before resolved, each retried under its
  Idempotency-Key until answered 202, alternating replicas;
* :data:`SSE_PER_REPLICA` dashboard subscribers per replica on Acme's live
  stream (``/incidents/events``), each move's arrival stamped -- each one a
  different Acme member's dashboard (a person holds at most
  ``dashboard_streams_per_person`` streams on a replica, and a stream past it
  is refused), signed in on the replica it watches;
* wrk on Acme's public status page;
* a sampler every :data:`SAMPLE_S` seconds: each replica's resident memory,
  this process's, the cluster's connections, events recorded, open
  incidents, the host's load.

These are measurements, recorded, not asserted: ingest throughput and
latency, SSE delivery latency (a move's arrival on a subscriber minus the
move's own instant, ``hp_incident_transitions.at`` -- one host, one clock)
and how many of the moves each subscriber received, status-page throughput,
memory and connections over time, every error count. They are written to
logs/hyperpager_soak.json and printed; services/hyperpager/OPERATIONS.md
"Scale" carries the last run's, with the host load beside it.

What is checked, once the load stops and the sweepers have fired everything
due (PagerPlan section 6, the drills' claims read at scale):

* I13 -- every pacer event answered 202 is in ``hp_events``; across the wrk
  storms the events recorded (rows plus the alerts' coalesced counts) are at
  least the events answered 2xx;
* I5 -- no incident silently stuck (the drills' reading of every incident);
* I6 -- every run's pages are steps 1..n once each, none sooner than the
  shortest level timeout after the one before; no pager deadline failed;
  every page to a person with a verified contact is one message sent
  exactly once, and the provider was handed exactly the keys sent;
* every dashboard subscribed, and every one stayed subscribed through the
  soak (a stream the server ends names its ``ended`` / ``refused`` event);
* both replicas are alive and ready at the end.

Peak RSS: 1372 MB measured (run JSON ``peak_rss_mb``, the runner's sample of
this file's process tree: this process with the service imported, the two
replicas, the wrk processes; the cluster's backends are pg_ctl's, not in it).
Runtime about 670 s at the default 600 s soak (seeding 2000 organizations 45 s).

Run: uv run hyper-test hyperpager_soak
"""

# hyper-test: unit
# hyper-test-opt-in: soak
# hyper-test-concurrency: exclusive
# hyper-test-timeout: 3000

import asyncio
import http.client
import json
import os
import re
import secrets
import socket
import subprocess
import sys
import threading
import time
from array import array
from contextlib import ExitStack, suppress
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _wrk_bench import parse_wrk  # noqa: E402
from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)
from test_hyperpager_drills import (  # noqa: E402
    _INCIDENTS_SQL,
    PEOPLE,
    Cell,
    IncidentReading,
    Row,
    flag,
    instant,
    num,
    relay_bodies,
    relay_keys,
    sign_in,
    text,
)

from hyperdjango.audit import Actor, ActorVia  # noqa: E402
from hyperdjango.auth import seed_password  # noqa: E402
from hyperdjango.auth.permissions import PermissionChecker  # noqa: E402
from hyperdjango.database import Database  # noqa: E402
from hyperdjango.db.pgzig_connection import OperationalError  # noqa: E402
from hyperdjango.orgs import Organization, org_context  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    override_setting,
    run_main,
    scratch_dir,
    wait_until,
)
from hyperdjango.testkit.e2e import http_get, http_post  # noqa: E402
from hyperdjango.testkit.http_channel import (  # noqa: E402
    RELAY_CHANNEL,
    URL_SETTING,
    write_plugin_site,
)
from hyperdjango.testkit.pgactivity import activity_rows  # noqa: E402
from hyperdjango.testkit.pgcluster import (  # noqa: E402
    Cluster,
    common_conf,
    initdb,
    make_socket_dir,
    pg_bindir,
    remove_work,
    socket_dir,
    stop_leftovers,
)
from hyperdjango.testkit.reads import field as read  # noqa: E402
from hyperdjango.testkit.reads import objs, parse_json_object  # noqa: E402
from hyperdjango.testkit.webhook_receiver import Receiver  # noqa: E402
from hyperdjango.threadstart import platform_thread  # noqa: E402
from hyperdjango.types import JSONObject  # noqa: E402

# This process seeds the organizations through the service's own writers, so
# it imports the service -- on first use, after main() has pointed its
# database and secret at the soak's cluster.
lazy from services.hyperpager import catalog, escalation  # noqa: E402
lazy from services.hyperpager.app import app as pager_app  # noqa: E402
lazy from services.hyperpager.app import orgs as pager_orgs  # noqa: E402
lazy from services.hyperpager.events import (  # noqa: E402
    INGEST_SCOPE,
    EventPayload,
    record_event,
)
lazy from services.hyperpager.models import (  # noqa: E402
    EventAction,
    IntegrationKey,
    Severity,
    TargetKind,
)
lazy from services.hyperpager.reachability import Target  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"
WORK = LOGS / "pg_hpsoak"
SOCKET_DIR = socket_dir(WORK)
SUPERUSER = "hpsoak"
#: The throwaway cluster's own superuser password; nothing else uses it.
PASSWORD = "hp-soak-cluster-pw"
DB = "hpsoak"
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")
PG_PORT = TEST_PORTS["pg_hpsoak_primary"]
RECEIVER_PORT = TEST_PORTS["hyperpager_soak_receiver"]
REPLICAS = ("a", "b")
REPLICA_PORTS = {
    "a": TEST_PORTS["hyperpager_soak_a"],
    "b": TEST_PORTS["hyperpager_soak_b"],
}
DATABASE_URL = (
    f"postgresql://{SUPERUSER}:{PASSWORD}@127.0.0.1:{PG_PORT}/{DB}?sslmode=disable"
)
CLUSTER_CONF = (
    # Two replicas' pools, job workers and listeners, the subscribers'
    # sessions, this process.
    "max_connections = 400\nshared_buffers = 256MB\n"
)

# env-boundary: the soak sizing itself, not a deployment setting.
SOAK_SECONDS = int(os.environ.get("HYPERPAGER_SOAK_SECONDS", "600"))
#: Organizations made before the load, each with its services and one open
#: incident per service. env-boundary: the soak sizing itself.
ORGS = int(os.environ.get("HYPERPAGER_SOAK_ORGS", "2000"))
SERVICES_PER_ORG = 2
#: The organizations' owners (each owns ORGS / OWNERS of them).
OWNERS = 20
#: The soak organizations' policy: the owner, then the owner as fallback,
#: this long apart -- inside the soak, so escalation steps fire under load.
LEVEL_TIMEOUT = timedelta(minutes=5)
#: The shortest level timeout of any policy in the deployment (Acme's are 15
#: minutes): no run's step may follow the one before sooner than this.
SHORTEST_LEVEL = LEVEL_TIMEOUT
#: Services the wrk storms send to, and alerts per service.
INGEST_KEYS = 400
DEDUP_PER_KEY = 20
INGEST_CONNECTIONS = 8
INGEST_THREADS = 2
STORM_CONNECTIONS = 2
STATUS_CONNECTIONS = 4
SSE_PER_REPLICA = 20
#: The Acme members whose dashboards those are: one dashboard each, the
#: shape of an operations floor (and inside the per-person stream limit).
DASHBOARD_VIEWERS = SSE_PER_REPLICA * len(REPLICAS)
#: Each replica's worker threads: its dashboards' streams hold SSE_PER_REPLICA
#: of them for the whole soak.
THREAD_POOL = 64
#: The pacer's period, and how many alerts back each resolve reaches.
PACE_S = 0.1
RESOLVE_LAG = 10
SAMPLE_S = 10.0
RETRY_PAUSE_S = 0.2
#: wrk's own per-request timeout: a slower answer is a timeout error.
WRK_TIMEOUT = "10s"

# timing-window: failure bounds only -- each wait ends the moment its
# condition holds.
READY_WAIT_S = 120.0
SETTLE_WAIT_S = 600.0
INGEST_GIVE_UP_S = 60.0
SSE_READY_WAIT_S = 60.0

type Param = Cell | list[str] | list[int] | timedelta

ACME_SLUG = "acme"
IN_ACME = {"x-org-id": ACME_SLUG}
STEP_KIND = "pager.escalation_step"
PAGE_PURPOSE = "pager.page"
_CODE = re.compile(r"verification code is (\d+)")


def percentile(values: list[float], q: float) -> float:
    """The ``q`` quantile (0..1) of ``values`` by nearest rank; 0.0 for none."""
    if not values:
        return 0.0
    ordered = sorted(values)
    rank = min(len(ordered) - 1, max(0, round(q * (len(ordered) - 1))))
    return ordered[rank]


# ── the deployment ───────────────────────────────────────────────────────────


@dataclass(slots=True)
class Deployment:
    """The replicas, the receiver, and this process's handle on the cluster."""

    cluster: Cluster
    receiver: Receiver
    env: dict[str, str]
    stack: ExitStack
    loop: asyncio.AbstractEventLoop
    db: Database
    replicas: dict[str, AppRunner] = field(default_factory=dict)

    def base(self, name: str) -> str:
        return self.replicas[name].url()

    def start_replica(self, name: str) -> None:
        runner = AppRunner(
            APP, port=REPLICA_PORTS[name], readiness_path="/health", env=self.env
        )
        self.stack.callback(runner.stop)
        runner.start()
        self.replicas[name] = runner

    def rows(self, sql: str, *params: Param) -> list[Row]:
        give_up = time.monotonic() + READY_WAIT_S
        while True:
            try:
                return self.loop.run_until_complete(self.db.query(sql, *params))
            except OperationalError:
                if time.monotonic() >= give_up:
                    raise
                time.sleep(RETRY_PAUSE_S)


def start_cluster(bindir: Path, stack: ExitStack) -> Cluster:
    cluster = Cluster("primary", PG_PORT, bindir, WORK, SOCKET_DIR, SUPERUSER)
    stack.callback(cluster.stop)
    initdb(bindir, cluster.data, superuser=SUPERUSER, password=PASSWORD)
    common_conf(cluster.data, CLUSTER_CONF)
    cluster.start()
    cluster.psql(f"CREATE DATABASE {DB}")
    return cluster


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
        # A production replica: no debug, warnings and errors only (the
        # runner keeps every line a replica prints).
        "HYPER_DEBUG": "0",
        "HYPER_LOG_LEVEL": "ERROR",
        "HYPER_SEED_PASSWORD": SEED_PASSWORD,
        # A live stream is a worker thread for its whole life (thread per
        # request): each replica's SSE_PER_REPLICA dashboards hold that many,
        # so the replicas are sized for them plus the ingest connections.
        "HYPER_THREAD_POOL_SIZE": str(THREAD_POOL),
        # The soak measures the path, not the ceilings: storm protection and
        # plan rate limits are each a test of their own (rows B14, C-plan).
        "HYPERPAGER_INGEST_CEILING_PER_MINUTE": "100000000",
        "HYPERPAGER_RATE_LIMIT_TEAM": "100000000",
        "HYPERPAGER_RATE_LIMIT_FREE": "100000000",
    }


# ── seeding through the service's writers ────────────────────────────────────


def viewer_name(n: int) -> str:
    return f"soak-viewer-{n}"


@dataclass(slots=True)
class Seeded:
    """What the seeding made: every soak service's integration key, and how
    long it took."""

    keys: list[str] = field(default_factory=list)
    incidents: int = 0
    seconds: float = 0.0


async def seed_organizations() -> Seeded:
    """:data:`ORGS` organizations through the service's own writers, inside
    the service's lifespan (the startup a server runs), one at a time."""
    out = Seeded()
    started = time.monotonic()
    async with pager_app.lifespan():
        db = pager_app.db
        checker = PermissionChecker(db)
        owners = [
            await checker.create_user(
                f"soak-owner-{n}",
                seed_password(f"soak-owner-{n}"),
                email=f"soak-owner-{n}@example.test",
            )
            for n in range(OWNERS)
        ]
        # Acme's dashboard viewers: members of Acme added by the operator
        # (the seed's own route for ines), one dashboard each in the soak.
        operator = await checker.ensure_admin_user()
        acme = await Organization.objects.using(db).filter(slug=ACME_SLUG).first()
        assert acme is not None  # the service's seed made it
        for n in range(DASHBOARD_VIEWERS):
            viewer = await checker.create_user(
                viewer_name(n),
                seed_password(viewer_name(n)),
                email=f"{viewer_name(n)}@example.test",
            )
            await pager_orgs.add_member(operator, acme, viewer, roles=("member",))
        payload = EventPayload(
            summary="soak: open at the start", source="soak", severity=Severity.ERROR
        )
        for n in range(ORGS):
            owner = owners[n % OWNERS]
            org = await pager_orgs.create_org(owner, f"soak-{n}", f"Soak {n}")
            with org_context(org.id):
                policy = await escalation.create_policy(
                    escalation.PolicySpec(
                        name="Soak",
                        levels=(
                            escalation.LevelSpec(
                                int(LEVEL_TIMEOUT.total_seconds() // 60),
                                (Target(TargetKind.USER, owner.id),),
                            ),
                        ),
                        fallback=(Target(TargetKind.USER, owner.id),),
                    ),
                    orgs=pager_orgs,
                    by=Actor(owner.id, ActorVia.SYSTEM),
                    db=db,
                )
                for s in range(SERVICES_PER_ORG):
                    service = await catalog.create_service(f"Soak {n}.{s}", db=db)
                    await escalation.assign_policy(
                        service.id,
                        policy.id,
                        by=Actor(owner.id, ActorVia.SYSTEM),
                        db=db,
                    )
                    minted = await IntegrationKey.mint(
                        by=owner.id,
                        scopes=INGEST_SCOPE,
                        service_id=service.id,
                        db=db,
                    )
                    out.keys.append(minted.raw_key)
                    await record_event(
                        minted.instance.id,
                        EventAction.TRIGGER,
                        dedup_key=f"seed-{service.id}",
                        payload=payload,
                        db=db,
                    )
                    out.incidents += 1
            if (n + 1) % 250 == 0:
                print(
                    f"  seeded {n + 1}/{ORGS} organizations "
                    f"({time.monotonic() - started:.0f} s)",
                    flush=True,
                )
    out.seconds = time.monotonic() - started
    return out


# ── Acme, set up as its people would ─────────────────────────────────────────


@dataclass(slots=True)
class Acme:
    payments_key: str = ""
    database_key: str = ""
    org_id: int = 0
    #: Per replica, its dashboards' session cookies: SSE_PER_REPLICA viewers
    #: each signed in on that replica.
    dashboards: dict[str, list[str]] = field(default_factory=dict)


def verify_contact(base: str, receiver: Receiver, person: str) -> None:
    """``person`` adds a relay contact and types back the code it carried."""
    me = sign_in(base, person)
    made = me.post(
        "/api/me/contacts",
        {"channel": RELAY_CHANNEL, "address": person},
        headers=IN_ACME,
    )
    contact = read(made.expect(201), "id", int)
    me.post(f"/api/me/contacts/{contact}/verify", {}, headers=IN_ACME).expect(202)

    def code() -> str:
        for body in relay_bodies(receiver, person):
            found = _CODE.search(read(body, "body", str))
            if found:
                return found.group(1)
        return ""

    wait_until(lambda: code() != "", READY_WAIT_S, desc=f"{person}'s code")
    me.post(
        f"/api/me/contacts/{contact}/confirm", {"code": code()}, headers=IN_ACME
    ).expect(200)


def set_up_acme(dep: Deployment) -> Acme:
    base = dep.base("a")
    for person in PEOPLE:
        verify_contact(base, dep.receiver, person)
    lead = sign_in(base, "maya")
    listed = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    by_name = {read(s, "name", str): read(s, "id", int) for s in listed}
    keys: dict[str, str] = {}
    for name in ("Payments API", "Primary database"):
        minted = lead.post(
            f"/api/services/{by_name[name]}/keys", {"name": "soak"}, headers=IN_ACME
        )
        keys[name] = read(minted.expect(201), "key", str)
    lead.post(
        "/api/status-pages",
        {
            "slug": "acme",
            "title": "Acme status",
            "components": [
                {"service_id": by_name["Payments API"], "name": "Checkout"},
                {"service_id": by_name["Primary database"], "name": "Database"},
            ],
        },
        headers=IN_ACME,
    ).expect(201)
    me = read(lead.get("/api/me", IN_ACME).expect(200), "org_id", int)
    dashboards: dict[str, list[str]] = {}
    for r, name in enumerate(REPLICAS):
        cookies: list[str] = []
        for n in range(SSE_PER_REPLICA):
            viewer = sign_in(dep.base(name), viewer_name(r * SSE_PER_REPLICA + n))
            cookies.append("; ".join(f"{k}={v}" for k, v in viewer.cookie_jar.items()))
        dashboards[name] = cookies
    return Acme(
        payments_key=keys["Payments API"],
        database_key=keys["Primary database"],
        org_id=me,
        dashboards=dashboards,
    )


# ── the load ─────────────────────────────────────────────────────────────────


def ingest_lua(keys: list[str]) -> Path:
    """A wrk script sending events across ``keys``: a random service, one of
    its :data:`DEDUP_PER_KEY` alerts, nine triggers to one resolve."""
    listed = ",\n".join(f'  "{k}"' for k in keys)
    script = f"""-- Generated by scripts/test_hyperpager_soak.py.
local keys = {{
{listed}
}}
wrk.method = "POST"
wrk.headers["content-type"] = "application/json"
init = function(args)
  math.randomseed(os.time() + tonumber(tostring({{}}):match("0x(%x+)"), 16) % 1000003)
end
request = function()
  local key = keys[math.random(#keys)]
  local action = "trigger"
  if math.random(10) == 1 then action = "resolve" end
  local body = '{{"routing_key":"' .. key .. '","event_action":"' .. action ..
    '","dedup_key":"soak-' .. math.random({DEDUP_PER_KEY}) ..
    '","payload":{{"summary":"soak","source":"soak","severity":"error"}}}}'
  return wrk.format(nil, nil, nil, body)
end
"""
    path = LOGS / "hpsoak_ingest.lua"
    path.write_text(script)
    return path


def storm_lua(key: str) -> Path:
    body = json.dumps(
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": "soak-storm",
            "payload": {"summary": "storm", "source": "soak", "severity": "error"},
        }
    )
    path = LOGS / "hpsoak_storm.lua"
    path.write_text(
        "-- Generated by scripts/test_hyperpager_soak.py.\n"
        'wrk.method = "POST"\n'
        'wrk.headers["content-type"] = "application/json"\n'
        f"wrk.body = [==[{body}]==]\n"
    )
    return path


@dataclass(slots=True)
class Wrk:
    """One wrk process for the soak's whole duration."""

    label: str
    url: str
    connections: int
    threads: int
    script: Path | None
    proc: subprocess.Popen[str] | None = None
    output: str = ""

    def start(self) -> None:
        command = [
            "wrk",
            f"-t{self.threads}",
            f"-c{self.connections}",
            f"-d{SOAK_SECONDS}s",
            f"--timeout={WRK_TIMEOUT}",
            "--latency",
        ]
        if self.script is not None:
            command += ["-s", str(self.script)]
        command.append(self.url)
        self.proc = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True
        )

    def wait(self) -> WrkReading:
        assert self.proc is not None
        self.output, _ = self.proc.communicate(timeout=SOAK_SECONDS + 120)
        sample = parse_wrk(self.output)
        found = re.search(
            r"Socket errors: connect (\d+), read (\d+), write (\d+), timeout (\d+)",
            self.output,
        )
        socket_errors = sum(int(g) for g in found.groups()) if found else 0
        return WrkReading(
            label=self.label,
            connections=self.connections,
            requests=sample.total_requests,
            rps=round(sample.rps, 1),
            p50_ms=round(sample.p50_ms, 2),
            p99_ms=round(sample.p99_ms, 2),
            non_2xx=sample.errors,
            socket_errors=socket_errors,
        )


@dataclass(frozen=True, slots=True)
class WrkReading:
    label: str
    connections: int
    requests: int
    rps: float
    p50_ms: float
    p99_ms: float
    non_2xx: int
    socket_errors: int


@dataclass(slots=True)
class Subscriber:
    """One dashboard on Acme's live stream: every ``moved`` hint's incident,
    sequence and arrival (wall clock, the database's clock too).

    A stream the server ends names its ending: the last ``ended`` or
    ``refused`` event it sent (``none`` when it sent neither), that event's
    data (a refusal's ``reason``), how long after the subscribe it came and
    on which replica -- so a failed subscription says which of the dashboard's
    endings it met rather than only that the stream closed."""

    name: str
    replica: str
    host: str
    port: int
    cookie: str
    incidents: array[int] = field(default_factory=lambda: array("q"))
    seqs: array[int] = field(default_factory=lambda: array("q"))
    kinds: dict[str, int] = field(default_factory=dict)
    arrivals: array[float] = field(default_factory=lambda: array("d"))
    ready: threading.Event = field(default_factory=threading.Event)
    errors: list[str] = field(default_factory=list)
    stopping: bool = False
    #: The server's ending (``ended`` / ``refused``; ``none``), its data, and
    #: seconds since the subscribe it arrived.
    ending: str = "none"
    ending_data: str = ""
    ending_after_s: float = 0.0
    _began: float = 0.0
    _sock: socket.socket | None = None
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = platform_thread(self._run, name=f"soak-sse-{self.name}")
        self._thread.start()

    def stop(self) -> None:
        self.stopping = True
        if self._sock is not None:
            with suppress(OSError):
                self._sock.shutdown(socket.SHUT_RDWR)
        if self._thread is not None:
            self._thread.join(10.0)

    def _run(self) -> None:
        try:
            self._read()
        except OSError as exc:
            if not self.stopping:
                self.errors.append(f"{type(exc).__name__}: {exc}")

    def ended_by_server(self) -> str:
        """The stream's ending as the server sent it, for the record."""
        if self.ending == "none":
            return (
                f"replica {self.replica}: the server closed the stream, no ending event"
            )
        return (
            f"replica {self.replica}: the server sent {self.ending} "
            f"{self.ending_data} {self.ending_after_s:.1f} s after the subscribe"
        )

    def _read(self) -> None:
        self._began = time.monotonic()
        sock = socket.create_connection((self.host, self.port), timeout=10.0)
        self._sock = sock
        sock.sendall(
            (
                f"GET /incidents/events HTTP/1.1\r\nHost: {self.host}:{self.port}\r\n"
                f"Accept: text/event-stream\r\nCookie: {self.cookie}\r\n"
                "x-org-id: acme\r\n\r\n"
            ).encode()
        )
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = sock.recv(4096)
            if not chunk:
                self.errors.append("closed before the response head")
                return
            head += chunk
        raw_head, _, rest = head.partition(b"\r\n\r\n")
        status_line = raw_head.split(b"\r\n", 1)[0].decode("latin-1")
        if " 200 " not in f"{status_line} ":
            self.errors.append(f"answered {raw_head[:600]!r}")
            return
        chunked = b"transfer-encoding: chunked" in raw_head.lower()
        sock.settimeout(0.5)
        wire = bytearray(rest)
        stream = bytearray()
        while not self.stopping:
            if wire:
                self._take(wire, stream, chunked, time.time())
            try:
                chunk = sock.recv(65536)
            except TimeoutError:
                continue
            if not chunk:
                if not self.stopping:
                    self.errors.append(self.ended_by_server())
                return
            wire.extend(chunk)

    def _take(
        self, wire: bytearray, stream: bytearray, chunked: bool, at: float
    ) -> None:
        if chunked:
            while True:
                end = wire.find(b"\r\n")
                if end < 0:
                    break
                size = int(bytes(wire[:end]).split(b";", 1)[0] or b"0", 16)
                if len(wire) < end + 2 + size + 2:
                    break
                stream.extend(wire[end + 2 : end + 2 + size])
                del wire[: end + 2 + size + 2]
        else:
            stream.extend(wire)
            wire.clear()
        while True:
            cut = stream.find(b"\n\n")
            if cut < 0:
                return
            block = bytes(stream[:cut]).decode("utf-8", errors="replace")
            del stream[: cut + 2]
            event, data = "message", ""
            for line in block.replace("\r", "").split("\n"):
                key, _, value = line.partition(":")
                if key == "event":
                    event = value.strip()
                elif key == "data":
                    data = value.removeprefix(" ")
            if event == "ready":
                self.ready.set()
            elif event in ("ended", "refused"):
                self.ending = event
                self.ending_data = data
                self.ending_after_s = time.monotonic() - self._began
            elif event == "moved":
                hint = parse_json_object(data)
                self.incidents.append(read(hint, "incident_id", int))
                self.seqs.append(read(hint, "seq", int))
                kind = read(hint, "kind", str)
                self.kinds[kind] = self.kinds.get(kind, 0) + 1
                self.arrivals.append(at)


@dataclass(frozen=True, slots=True)
class Sent:
    key: str
    action: str
    tries: int


@dataclass(slots=True)
class Pacer:
    """Acme's payments service: a new alert every :data:`PACE_S`, the one
    :data:`RESOLVE_LAG` before it resolved; each event retried under its
    Idempotency-Key until answered 202, alternating replicas."""

    bases: tuple[str, ...]
    key: str
    sent: list[Sent] = field(default_factory=list)
    latencies: array[float] = field(default_factory=lambda: array("d"))
    errors: list[str] = field(default_factory=list)
    stopping: bool = False
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = platform_thread(self._run, name="soak-pacer")
        self._thread.start()

    def stop(self) -> None:
        self.stopping = True
        if self._thread is not None:
            self._thread.join(INGEST_GIVE_UP_S * 3)

    def _send(self, action: str, dedup: str, turn: int) -> None:
        body: JSONObject = {
            "routing_key": self.key,
            "event_action": action,
            "dedup_key": dedup,
            "payload": {
                "summary": f"pacer {dedup}",
                "source": "soak",
                "severity": "critical",
            },
        }
        headers = {"idempotency-key": f'"{action}-{dedup}"'}
        give_up = time.monotonic() + INGEST_GIVE_UP_S
        tries = 0
        last = ""
        while True:
            base = self.bases[(turn + tries) % len(self.bases)]
            tries += 1
            began = time.monotonic()
            try:
                resp = http_post(base + "/v2/enqueue", body, headers)
            except (OSError, http.client.HTTPException) as exc:
                last = f"{type(exc).__name__}: {exc}"
            else:
                if resp.status == 202:
                    self.latencies.append(time.monotonic() - began)
                    self.sent.append(Sent(dedup, action, tries))
                    return
                last = f"{resp.status} {resp.body[:120]}"
            if time.monotonic() >= give_up:
                self.errors.append(f"{action} {dedup}: no 202 after {tries} ({last})")
                return
            time.sleep(RETRY_PAUSE_S)

    def _run(self) -> None:
        n = 0
        next_at = time.monotonic()
        while not self.stopping:
            self._send("trigger", f"pace-{n}", n)
            if n >= RESOLVE_LAG:
                self._send("resolve", f"pace-{n - RESOLVE_LAG}", n)
            n += 1
            next_at += PACE_S
            pause = next_at - time.monotonic()
            if pause > 0:
                time.sleep(pause)


@dataclass(frozen=True, slots=True)
class Sample:
    t_s: float
    load_1m: float
    rss_mb: dict[str, float]
    connections: int
    active: int
    idle_in_transaction: int
    events: int
    open_incidents: int


def rss_mb(pid: int) -> float:
    proc = subprocess.run(
        ["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True
    )
    raw = proc.stdout.strip()
    return round(int(raw) / 1024, 1) if raw.isdigit() else 0.0


_SAMPLE_SQL = f"""
SELECT (SELECT count(*) FROM pg_stat_activity WHERE datname = '{DB}') AS conns,
       (SELECT count(*) FROM pg_stat_activity WHERE datname = '{DB}'
        AND state = 'active') AS active,
       (SELECT count(*) FROM pg_stat_activity WHERE datname = '{DB}'
        AND state LIKE 'idle in transaction%') AS in_tx,
       (SELECT count(*) FROM hp_events) + (SELECT coalesce(sum(coalesced_count), 0)
        FROM hp_alerts) AS events,
       (SELECT count(*) FROM hp_incidents WHERE state <> 'resolved') AS open
"""


@dataclass(slots=True)
class Sampler:
    """Every :data:`SAMPLE_S`: memory, connections, events, load."""

    pids: dict[str, int]
    started: float
    samples: list[Sample] = field(default_factory=list)
    stopping: threading.Event = field(default_factory=threading.Event)
    _thread: threading.Thread | None = None

    def start(self) -> None:
        self._thread = platform_thread(self._run, name="soak-sampler")
        self._thread.start()

    def stop(self) -> None:
        self.stopping.set()
        if self._thread is not None:
            self._thread.join(30.0)

    def _run(self) -> None:
        loop = asyncio.new_event_loop()
        db = Database(DATABASE_URL, max_size=2)
        try:
            loop.run_until_complete(db.connect())
            while not self.stopping.is_set():
                # The connection counts are read live: the statistics copy
                # is dropped first (testkit.pgactivity).
                row = loop.run_until_complete(activity_rows(db, _SAMPLE_SQL))[0]
                self.samples.append(
                    Sample(
                        t_s=round(time.monotonic() - self.started, 1),
                        load_1m=round(os.getloadavg()[0], 2),
                        rss_mb={name: rss_mb(pid) for name, pid in self.pids.items()},
                        connections=num(row, "conns"),
                        active=num(row, "active"),
                        idle_in_transaction=num(row, "in_tx"),
                        events=num(row, "events"),
                        open_incidents=num(row, "open"),
                    )
                )
                self.stopping.wait(SAMPLE_S)
        finally:
            loop.run_until_complete(db.disconnect())
            loop.close()


# ── the claims, read once the load has stopped ───────────────────────────────


def await_settled(dep: Deployment) -> None:
    """Every escalation step due by now fired, every page's message sent."""
    at = datetime.now().astimezone()
    due_sql = (
        "SELECT count(*) AS n FROM hyper_deadlines WHERE kind = $1 "
        "AND state = 'queued' AND due_at <= $2"
    )
    wait_until(
        lambda: num(dep.rows(due_sql, STEP_KIND, at)[0], "n") == 0,
        SETTLE_WAIT_S,
        desc="every escalation step due fired",
    )
    unsent_sql = (
        "SELECT count(*) AS n FROM hyper_message_deliveries WHERE purpose = $1 "
        "AND state NOT IN ('sent', 'delivered')"
    )
    wait_until(
        lambda: num(dep.rows(unsent_sql, PAGE_PURPOSE)[0], "n") == 0,
        SETTLE_WAIT_S,
        desc="every page's message sent",
    )


def check_i13(dep: Deployment, pacer: Pacer, answered: int, recorded: int) -> None:
    keys = sorted({s.key for s in pacer.sent})
    found = {
        (text(e, "dedup_key"), text(e, "action"))
        for e in dep.rows(
            "SELECT dedup_key, action FROM hp_events WHERE dedup_key = ANY($1)", keys
        )
    }
    missing = [s for s in pacer.sent if (s.key, s.action) not in found]
    check(
        f"I13 -- every pacer event answered 202 is recorded ({len(pacer.sent)} "
        f"events, {sum(1 for s in pacer.sent if s.tries > 1)} after a retry)",
        missing == [] and pacer.sent != [],
        str(missing[:5]),
    )
    check(
        f"I13 -- across the storms at least every event answered 2xx is recorded "
        f"({recorded} recorded, {answered} answered; the surplus is requests "
        f"wrk cut off at its deadline after the server took them)",
        recorded >= answered > 0,
        f"{recorded} < {answered}",
    )


def check_i5(dep: Deployment) -> int:
    rows = dep.rows(_INCIDENTS_SQL)
    failed = num(rows[0], "dead_lettered_deadlines") if rows else 0
    stuck: list[tuple[int, str]] = []
    for r in rows:
        reading = IncidentReading(
            incident_id=num(r, "incident_id"),
            state=text(r, "state"),
            run_id=None if r["run_id"] is None else num(r, "run_id"),
            run_state=None if r["run_state"] is None else text(r, "run_state"),
            pending=flag(r, "pending"),
            fallback_paged=flag(r, "fallback_paged"),
        )
        if why := reading.stuck():
            stuck.append((reading.incident_id, why))
    check(
        f"I5 -- every incident is paging with its next step pending, or ended "
        f"(acknowledged, resolved, exhausted with its fallback paged); no pager "
        f"deadline failed ({len(rows)} incidents)",
        stuck == [] and failed == 0 and rows != [],
        f"{len(stuck)} stuck, e.g. {stuck[:5]}; failed deadlines {failed}",
    )
    return len(rows)


#: Per run: its steps (each step's first page), whether they are 1..n, and the
#: shortest time between one step and the next.
_STEP_GAPS_SQL = """
SELECT count(*) FILTER (WHERE steps <> top) AS gapped,
       count(*) FILTER (WHERE soonest < $1) AS early,
       count(*) AS runs, coalesce(sum(steps), 0)::bigint AS steps
FROM (
  SELECT run_id, count(*) AS steps, max(step) AS top, min(gap) AS soonest
  FROM (SELECT run_id, step,
               at - lag(at) OVER (PARTITION BY run_id ORDER BY step) AS gap
        FROM (SELECT run_id, step, min(at) AS at FROM hp_pages
              GROUP BY run_id, step) AS steps) AS stepped
  GROUP BY run_id
) AS runs
"""

_DELIVERY_SQL = """
SELECT d.idempotency_key AS key,
  (SELECT count(*) FROM hyper_message_attempts a
   WHERE a.delivery_id = d.id AND a.outcome = 'sent') AS sent_attempts
FROM hyper_message_deliveries d WHERE d.purpose = $1 ORDER BY d.id
"""


def check_i6(dep: Deployment, people: list[int]) -> None:
    gaps = dep.rows(_STEP_GAPS_SQL, SHORTEST_LEVEL)[0]
    check(
        f"I6 -- every run's pages are steps 1..n, each once, none sooner than "
        f"{SHORTEST_LEVEL} after the one before ({num(gaps, 'runs')} runs, "
        f"{num(gaps, 'steps')} steps)",
        num(gaps, "gapped") == 0 and num(gaps, "early") == 0,
        f"{num(gaps, 'gapped')} with a step missing, {num(gaps, 'early')} early",
    )
    found = dep.rows(_DELIVERY_SQL, PAGE_PURPOSE)
    keys = [text(r, "key") for r in found]
    twice = [r for r in found if num(r, "sent_attempts") != 1]
    reached = num(
        dep.rows("SELECT count(*) AS n FROM hp_pages WHERE user_id = ANY($1)", people)[
            0
        ],
        "n",
    )
    check(
        f"I6 -- every page to a person with a verified contact is one message, "
        f"sent exactly once ({reached} pages, {len(found)} messages)",
        len(found) == reached > 0 and twice == [] and len(set(keys)) == len(keys),
        f"not once: {twice[:5]}",
    )
    handed = relay_keys(dep.receiver)
    check(
        f"I6 -- the provider was handed exactly the keys sent ({len(handed)} "
        f"handings of {len(set(handed))} keys)",
        set(handed) == set(keys),
        f"never handed {sorted(set(keys) - set(handed))[:5]}, "
        f"handed but not sent {sorted(set(handed) - set(keys))[:5]}",
    )


@dataclass(frozen=True, slots=True)
class SseReading:
    subscribers: int
    moves: int
    moves_by_state: dict[str, int]
    hints_by_kind_first_subscriber: dict[str, int]
    hints_min: int
    hints_max: int
    received_min: int
    received_max: int
    p50_ms: float
    p99_ms: float
    worst_ms: float
    errors: int
    #: Each way a stream ended or failed, and how many did.
    endings: dict[str, int]


def tally_endings(subs: list[Subscriber]) -> dict[str, int]:
    """Each ending or failure the subscribers recorded, counted."""
    endings: dict[str, int] = {}
    for s in subs:
        for e in s.errors:
            endings[e] = endings.get(e, 0) + 1
    return endings


def sse_reading(
    dep: Deployment, subs: list[Subscriber], acme: int, since: datetime
) -> SseReading:
    rows = dep.rows(
        "SELECT incident_id, seq, at, to_state FROM hp_incident_transitions "
        "WHERE tenant_id = $1 AND at >= $2",
        acme,
        since,
    )
    moves = {
        (num(r, "incident_id"), num(r, "seq")): instant(r, "at").timestamp()
        for r in rows
    }
    by_state: dict[str, int] = {}
    for r in rows:
        by_state[text(r, "to_state")] = by_state.get(text(r, "to_state"), 0) + 1
    latencies = array("d")
    received: list[int] = []
    for sub in subs:
        got = 0
        for incident, seq, at in zip(
            sub.incidents, sub.seqs, sub.arrivals, strict=True
        ):
            moved = moves.get((incident, seq))
            if moved is not None:
                latencies.append(at - moved)
                got += 1
        received.append(got)
    ordered = sorted(latencies)
    return SseReading(
        subscribers=len(subs),
        moves=len(moves),
        moves_by_state=by_state,
        hints_by_kind_first_subscriber=dict(subs[0].kinds) if subs else {},
        hints_min=min((len(s.incidents) for s in subs), default=0),
        hints_max=max((len(s.incidents) for s in subs), default=0),
        received_min=min(received, default=0),
        received_max=max(received, default=0),
        p50_ms=round(percentile(ordered, 0.5) * 1000, 2),
        p99_ms=round(percentile(ordered, 0.99) * 1000, 2),
        worst_ms=round((ordered[-1] if ordered else 0.0) * 1000, 2),
        errors=sum(len(s.errors) for s in subs),
        endings=tally_endings(subs),
    )


@dataclass(frozen=True, slots=True)
class SoakReport:
    seconds: int
    orgs: int
    services: int
    seeded_incidents: int
    seed_seconds: float
    incidents_at_end: int
    host_cores: int
    load_before: tuple[float, float, float]
    load_after: tuple[float, float, float]
    wrk: list[WrkReading]
    pacer_events: int
    pacer_p50_ms: float
    pacer_p99_ms: float
    pacer_errors: int
    sse: SseReading
    events_answered_2xx: int
    events_recorded: int
    rss_mb_first: dict[str, float]
    rss_mb_last: dict[str, float]
    rss_mb_peak: dict[str, float]
    connections_peak: int
    samples: list[Sample]


def write_report(report: SoakReport) -> None:
    out = LOGS / "hyperpager_soak.json"
    out.write_text(json.dumps(asdict(report), indent=2, default=str) + "\n")
    print(f"\n── HyperPager soak, {report.seconds} s ──")
    print(
        f"  {report.orgs} organizations, {report.services} services, "
        f"{report.seeded_incidents} incidents open at the start (seeded in "
        f"{report.seed_seconds:.0f} s); {report.incidents_at_end} incidents at the end"
    )
    print(
        f"  host: {report.host_cores} cores, load {report.load_before[0]:.2f} before, "
        f"{report.load_after[0]:.2f} after"
    )
    for w in report.wrk:
        print(
            f"  {w.label}: {w.rps:,.1f} rps, p50 {w.p50_ms} ms, p99 {w.p99_ms} ms, "
            f"{w.requests} requests, {w.non_2xx} non-2xx, {w.socket_errors} socket errors"
        )
    print(
        f"  pacer: {report.pacer_events} events, p50 {report.pacer_p50_ms} ms, "
        f"p99 {report.pacer_p99_ms} ms, {report.pacer_errors} errors"
    )
    s = report.sse
    print(
        f"  SSE: moves by state {s.moves_by_state}; first subscriber's hints "
        f"by kind {s.hints_by_kind_first_subscriber}; hints per subscriber "
        f"{s.hints_min}..{s.hints_max}\n"
        f"  SSE: {s.subscribers} subscribers, {s.moves} moves; each received "
        f"{s.received_min}..{s.received_max}; delivery p50 {s.p50_ms} ms, p99 "
        f"{s.p99_ms} ms, worst {s.worst_ms} ms; {s.errors} errors"
        + (f" {s.endings}" if s.endings else "")
    )
    print(
        f"  events: {report.events_answered_2xx} answered 2xx, "
        f"{report.events_recorded} recorded"
    )
    print(
        f"  RSS MB first {report.rss_mb_first}, last {report.rss_mb_last}, "
        f"peak {report.rss_mb_peak}; connections peak {report.connections_peak}"
    )
    print(f"→ {out}")


# ── the soak ─────────────────────────────────────────────────────────────────


def soak(dep: Deployment, seeded: Seeded, acme: Acme) -> SoakReport:
    load_before = os.getloadavg()
    events_sql = (
        "SELECT (SELECT count(*) FROM hp_events) + (SELECT coalesce("
        "sum(coalesced_count), 0) FROM hp_alerts) AS n"
    )
    events_before = num(dep.rows(events_sql)[0], "n")
    since = instant(dep.rows("SELECT clock_timestamp() AS at")[0], "at")
    started = time.monotonic()
    subs: list[Subscriber] = []
    for name in REPLICAS:
        base = dep.base(name)
        host_port = base.removeprefix("http://").split(":")
        for n in range(SSE_PER_REPLICA):
            sub = Subscriber(
                f"{name}{n}",
                name,
                host_port[0],
                int(host_port[1]),
                acme.dashboards[name][n],
            )
            sub.start()
            subs.append(sub)
    wait_until(
        lambda: all(s.ready.is_set() or s.errors for s in subs),
        SSE_READY_WAIT_S,
        desc="every dashboard subscribed",
    )
    check(
        f"{len(subs)} dashboards subscribed to Acme's live stream",
        all(s.ready.is_set() for s in subs),
        str(tally_endings(subs)),
    )
    pids = {name: runner.pid for name, runner in dep.replicas.items()}
    pids["soak"] = os.getpid()
    sampler = Sampler(pids, started)
    sampler.start()
    lua = ingest_lua(seeded.keys[:: max(1, len(seeded.keys) // INGEST_KEYS)])
    wrks = [
        Wrk(
            f"ingest via {name}",
            dep.base(name) + "/v2/enqueue",
            INGEST_CONNECTIONS,
            INGEST_THREADS,
            lua,
        )
        for name in REPLICAS
    ]
    wrks.append(
        Wrk(
            "one-key storm",
            dep.base("a") + "/v2/enqueue",
            STORM_CONNECTIONS,
            1,
            storm_lua(acme.database_key),
        )
    )
    wrks.append(
        Wrk(
            "status page",
            dep.base("b") + "/status/acme",
            STATUS_CONNECTIONS,
            2,
            None,
        )
    )
    pacer = Pacer(tuple(dep.base(n) for n in REPLICAS), acme.payments_key)
    for w in wrks:
        w.start()
    pacer.start()
    readings = [w.wait() for w in wrks]
    pacer.stop()
    print(f"  load stopped after {time.monotonic() - started:.0f} s", flush=True)
    await_settled(dep)
    sampler.stop()
    for sub in subs:
        sub.stop()
    check(
        f"every one of the {len(subs)} dashboards stayed subscribed through the soak",
        all(s.ready.is_set() and not s.errors for s in subs),
        str(tally_endings(subs)),
    )
    load_after = os.getloadavg()
    for name in REPLICAS:
        try:
            ready = http_get(dep.base(name) + "/ready")
            answer = f"{ready.status} {ready.body[:200]}"
        except (OSError, http.client.HTTPException) as exc:
            answer = f"{type(exc).__name__}: {exc}"
        check(
            f"replica {name} alive and ready after the soak",
            answer.startswith("200 "),
            answer,
        )
    answered = sum(
        w.requests - w.non_2xx for w in readings if w.label != "status page"
    ) + len(pacer.sent)
    recorded = num(dep.rows(events_sql)[0], "n") - events_before
    check_i13(dep, pacer, answered, recorded)
    incidents = check_i5(dep)
    people = [
        num(r, "id")
        for r in dep.rows(
            "SELECT id FROM hyper_users WHERE username = ANY($1)", list(PEOPLE)
        )
    ]
    check_i6(dep, people)
    samples = sampler.samples
    names = list(pids)
    latencies = sorted(pacer.latencies)
    return SoakReport(
        seconds=SOAK_SECONDS,
        orgs=ORGS,
        services=ORGS * SERVICES_PER_ORG,
        seeded_incidents=seeded.incidents,
        seed_seconds=round(seeded.seconds, 1),
        incidents_at_end=incidents,
        host_cores=os.cpu_count() or 0,
        load_before=load_before,
        load_after=load_after,
        wrk=readings,
        pacer_events=len(pacer.sent),
        pacer_p50_ms=round(percentile(latencies, 0.5) * 1000, 2),
        pacer_p99_ms=round(percentile(latencies, 0.99) * 1000, 2),
        pacer_errors=len(pacer.errors),
        sse=sse_reading(dep, subs, acme.org_id, since),
        events_answered_2xx=answered,
        events_recorded=recorded,
        rss_mb_first=samples[0].rss_mb if samples else {},
        rss_mb_last=samples[-1].rss_mb if samples else {},
        rss_mb_peak={
            n: max((s.rss_mb.get(n, 0.0) for s in samples), default=0.0) for n in names
        },
        connections_peak=max((s.connections for s in samples), default=0),
        samples=samples,
    )


def main() -> bool:
    bindir = pg_bindir()
    if not check("initdb / pg_ctl are installed", bindir is not None):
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
        cluster = start_cluster(bindir, stack)
        receiver = Receiver(RECEIVER_PORT)
        receiver.start()
        stack.callback(receiver.stop)
        site = write_plugin_site(scratch_dir("hyperpager_soak") / "site")
        env = replica_env(secret, site, receiver)
        try:
            hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
        except HyperSetupError as exc:
            check("database set up and seeded", False, str(exc)[:500])
            return finish()
        # This process seeds through the service's writers with the replicas'
        # settings (the ceilings above are read at import).
        for key in (
            "HYPERPAGER_INGEST_CEILING_PER_MINUTE",
            "HYPERPAGER_RATE_LIMIT_TEAM",
            "HYPERPAGER_RATE_LIMIT_FREE",
            "HYPER_SEED_PASSWORD",
        ):
            # env-boundary: the in-process seeder reads the service's
            # configuration from the environment as a replica does.
            os.environ[key] = env[key]
        print(f"\n── seeding {ORGS} organizations ──", flush=True)
        seeded = loop.run_until_complete(seed_organizations())
        check(
            f"{ORGS} organizations, {len(seeded.keys)} services and "
            f"{seeded.incidents} open incidents made through the service's "
            f"writers ({seeded.seconds:.0f} s)",
            len(seeded.keys) == ORGS * SERVICES_PER_ORG
            and seeded.incidents == len(seeded.keys),
        )
        dep = Deployment(
            cluster, receiver, env, stack, loop, Database(DATABASE_URL, max_size=4)
        )
        loop.run_until_complete(dep.db.connect())
        stack.callback(lambda: loop.run_until_complete(dep.db.disconnect()))
        for name in REPLICAS:
            dep.start_replica(name)
        acme = set_up_acme(dep)
        print(f"\n── soak: {SOAK_SECONDS} s ──", flush=True)
        report = soak(dep, seeded, acme)
        write_report(report)
    remove_work(WORK)
    return finish()


if __name__ == "__main__":
    run_main(main)
