#!/usr/bin/env python3
# hyper-test: e2e
"""Synthetic probes end to end (PA1-10): a deployment no customer uses gets
numbers of its own, apart from organic traffic.

One fresh database (``hyper setup --drop --seed``) whose deployments point at
the fake provider (``scripts/_fake_provider.py``), the marketplace on the
native server (its minute jobs running) allowed to dial loopback. The
operator's own organization ``platform`` (``MARKETPLACE_PROBE_ORG``'s
default) is made here, owned by the operator. Then:

  - **the plan** — ``PUT /api/operator/probes/{deployment}`` (the operator's
    ``probes.manage``) probes acme's us-east Llama deployment every minute
    with the 1k prompt and 16 tokens back; a cadence under a minute, an
    unknown profile, or a customer calling it are refused (400, 400, 403);
  - **the probe** — the served process's probe job sends it through the
    gateway: a request of the ``platform`` organization, attributed to its
    ``platform-probe`` application (registered on first use), pinned to the
    deployment's offer, answered 200 and recorded
    (``GET /api/operator/probes`` shows it) — and billed to ``platform``
    like any customer's request (its receivable lines);
  - **cells apart** — folded by the rollup job, the probe is in a market cell
    of its own (``probe``) and in no organic one — with how full its prompt
    left the deployment's context (``context_util``); the public providers page
    (built in this process for the next day, so its window is complete)
    shows the deployment's probe numbers (published: they are the
    platform's own, k-anonymity does not apply) while its organic numbers
    stay withheld;
  - **the doctor** — ``synthetic_probes`` PASSes (a plan, a probe
    organization, nothing failing).

Run: uv run hyper-test e2e_marketplace_probes

Measured peak RSS: about 1 GB in the run JSON (this process, the setup
subprocess, the marketplace server and the fake provider).
"""

import asyncio
import os
import sys
import time as time_mod
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _marketplace_e2e import (  # noqa: E402
    bearer,
    caught_up,
    is_unified,
    mint,
    sign_in,
    with_db,
)
from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.auth.user import User  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import field, objs  # noqa: E402
from services.marketplace.analytics_checks import read_probes  # noqa: E402
from services.marketplace.analytics_disclosure import KAnonymity  # noqa: E402
from services.marketplace.analytics_public import model_providers  # noqa: E402
from services.marketplace.app import orgs  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    AttemptTiming,
    CatalogModel,
    ClientApp,
    Deployment,
    Grain,
    InferenceRequest,
    LedgerAccount,
    LedgerEntry,
    Listing,
    PerfRollup,
    ProbeState,
    Provider,
    RequestSnapshot,
)
from services.marketplace.probe_identity import PROBE_APP  # noqa: E402
from services.marketplace.rollups import RollupConfig, run_rollup  # noqa: E402

PORT = TEST_PORTS["marketplace_probes"]
UPSTREAM_PORT = TEST_PORTS["marketplace_probes_upstream"]
APP = service_app("marketplace")
SEED = service_seed("marketplace")
FAKE_APP = "scripts._fake_provider:app"
DB_URL = isolated_database_url()
LLAMA = "meta-llama/llama-3.1-70b"
PROBE_WAIT_SECONDS = 150.0
"""The probe job runs on the minute; two ticks and a margin."""
CATCH_UP_SECONDS = 60.0
CONFIG = RollupConfig(grace=timedelta(seconds=10))


async def _platform(db: Database) -> int:
    """The operator's own organization, owned by the operator."""
    set_db(db)
    admin = await User.objects.using(db).filter(username="admin").first()
    org = await orgs.create_org(admin, "platform", "Marketplace platform")
    return org.id


async def _deployment(db: Database) -> int:
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    listing = (
        await Listing.objects.using(db)
        .filter(provider_id=acme.id, model_id=llama.id)
        .first()
    )
    deployment = (
        await Deployment.objects.using(db).filter(listing_id=listing.id).first()
    )
    return deployment.id


async def _probed(db: Database, deployment_id: int) -> ProbeState | None:
    state = (
        await ProbeState.objects.using(db).filter(deployment_id=deployment_id).first()
    )
    return state if state is not None and state.request_uid else None


def plan(base: str, admin: Session, customer_key: str, deployment_id: int) -> None:
    print("\n── the plan ──")
    path = f"/api/operator/probes/{deployment_id}"
    body = {"cadence_seconds": 60, "profile": "1k", "max_tokens": 16, "reason": "cold"}
    too_fast = admin.put(path, {**body, "cadence_seconds": 10})
    unknown = admin.put(path, {**body, "profile": "2k"})
    customer = Session(base).put(path, body, headers=bearer(customer_key))
    set_ = admin.put(path, body)
    check(
        "the operator probes a deployment every minute; a cadence under a "
        "minute and an unknown profile are 400, a customer 403",
        set_.status == 200
        and field(set_.expect(200), "profile", str) == "1k"
        and is_unified(too_fast, 400)
        and is_unified(unknown, 400)
        and customer.status in (401, 403),
        f"{set_.status} {set_.body[:300]} {too_fast.status} {unknown.status} "
        f"{customer.status}",
    )


async def probe(db: Database, deployment_id: int, platform_id: int) -> str:
    print("\n── the probe ──")
    deadline = time_mod.monotonic() + PROBE_WAIT_SECONDS
    state = await _probed(db, deployment_id)
    while state is None and time_mod.monotonic() < deadline:
        # timing-window: the served process's probe job runs on the minute;
        # the bound only names a probe that never comes.
        await asyncio.sleep(1.0)
        state = await _probed(db, deployment_id)
    request = (
        None
        if state is None
        else await InferenceRequest.objects.using(db)
        .filter(uid=state.request_uid)
        .first()
    )
    snapshot = (
        None
        if request is None
        else await RequestSnapshot.objects.using(db)
        .filter(request_id=request.id)
        .first()
    )
    app = (
        await ClientApp.objects.using(db)
        .filter(org_id=platform_id, slug=PROBE_APP)
        .first()
    )
    check(
        "the probe job sent the probe through the gateway as the platform "
        "organization, attributed to its platform-probe app, on the "
        "deployment, answered 200",
        state is not None
        and state.status == 200
        and snapshot is not None
        and snapshot.org_id == platform_id
        and app is not None
        and snapshot.client_app_id == app.id
        and snapshot.deployment_id == deployment_id,
        f"{state and (state.status, state.detail)} "
        f"{snapshot and (snapshot.org_id, snapshot.client_app_id)}",
    )
    return "" if state is None else state.request_uid


async def billed(db: Database, uid: str) -> None:
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    deadline = time_mod.monotonic() + CATCH_UP_SECONDS
    lines = 0
    while time_mod.monotonic() < deadline:
        lines = (
            await LedgerEntry.objects.using(db)
            .filter(request_id=request.id, account=LedgerAccount.CUSTOMER_RECEIVABLE)
            .count()
        )
        if lines:
            break
        # timing-window: the served process rates within seconds; the bound
        # only names a rating that never comes.
        await asyncio.sleep(0.5)
    check(
        "the probe is billed to the platform organization like any request "
        "(its receivable lines)",
        lines > 0,
        f"{lines}",
    )


async def timed(db: Database, uid: str) -> None:
    """The probe's attempt timing row is written before anything is folded.

    The rollup's catch-up says every row written SO FAR is folded, and the
    timing row comes from a buffered writer that flushes in the background: a
    fold run seconds after the probe folded its ledger lines (cells with the
    listing and no requests) and, finding no timing row yet, called itself
    caught up — the probe then read as zero requests and the public page as
    "no probes". Waiting for the row is what makes "caught up" cover it.
    """
    request = await InferenceRequest.objects.using(db).filter(uid=uid).first()
    deadline = time_mod.monotonic() + CATCH_UP_SECONDS
    rows = 0
    while time_mod.monotonic() < deadline:
        rows = (
            await AttemptTiming.objects.using(db).filter(request_id=request.id).count()
        )
        if rows:
            break
        # timing-window: the attempt writer flushes within seconds; the bound
        # only names a timing row that never comes.
        await asyncio.sleep(0.5)
    check(
        "the probe's attempt timing is written (the background writer flushed it)",
        rows > 0,
        f"{rows}",
    )


async def cells(db: Database, deployment_id: int) -> None:
    print("\n── cells apart ──")
    deadline = time_mod.monotonic() + CATCH_UP_SECONDS
    folded = False
    while not folded and time_mod.monotonic() < deadline:
        await run_rollup(db, CONFIG)
        folded = await caught_up(db)
        if not folded:
            # timing-window: the bound only names a rollup that never catches
            # up; the check below says so instead of reading a partial fold.
            await asyncio.sleep(0.5)
    check(
        "the rollup caught up with every source before the cells are read",
        folded,
        f"not caught up after {CATCH_UP_SECONDS:g}s",
    )
    market = (
        await PerfRollup.objects.using(db)
        .filter(grain=Grain.MARKET, deployment_id=deployment_id)
        .all()
    )
    probe_rows = [r for r in market if r.probe]
    organic = [r for r in market if not r.probe and r.requests]
    llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    now = await db.query_val("SELECT clock_timestamp()")
    page = await model_providers(
        llama.slug, now + timedelta(days=1), KAnonymity.from_settings(), db
    )
    rows = page["providers"] if isinstance(page["providers"], list) else []
    probed = [
        r
        for r in rows
        if isinstance(r, dict)
        and isinstance(r.get("probe"), dict)
        and r["probe"].get("published") is True
    ]
    check(
        "the probe is in market cells of its own and no organic one; the "
        "public providers page shows its probe numbers published while the "
        "organic ones stay withheld",
        probe_rows
        and sum(r.requests for r in probe_rows) >= 1
        # The deployment's context limit reached the fold: the probe's prompt
        # shaped how full it left the model's window.
        and any(
            r.h_context_util is not None and r.h_context_util.count for r in probe_rows
        )
        and not organic
        and len(probed) == 1
        and probed[0]["performance"].get("published") is False
        and int(probed[0]["probe"]["requests"]) >= 1,
        f"{len(probe_rows)} {len(organic)} {probed} cells="
        f"{[(r.bucket.value, r.bucket_start.isoformat(), r.listing_id, r.requests) for r in probe_rows]} "
        f"page@{(now + timedelta(days=1)).isoformat()}="
        f"{[(r.get('provider'), r.get('deployment'), r.get('probe')) for r in rows if isinstance(r, dict)]}",
    )


async def doctor(db: Database) -> None:
    result = await read_probes(db)
    check(
        "the doctor's synthetic_probes passes: a plan, a probe organization, "
        "nothing failing",
        result.status.value == "pass",
        f"{result.status} {result.message}",
    )


def main() -> bool:
    env = {
        "HYPER_DATABASE_URL": DB_URL,
        "HYPER_MARKETPLACE_SEED_BASE_URL": (
            f"http://127.0.0.1:{UPSTREAM_PORT}/{{provider}}/{{region}}"
        ),
    }
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    check("database set up and seeded", True)
    platform_id = asyncio.run(with_db(DB_URL, _platform))
    deployment_id = asyncio.run(with_db(DB_URL, _deployment))
    server_env = {
        **env,
        "HYPER_MARKETPLACE_GATEWAY_ALLOW_HTTP": "1",
        "HYPER_MARKETPLACE_GATEWAY_ALLOWED_PRIVATE_NETWORKS": "127.0.0.1/32",
    }
    with (
        AppRunner(FAKE_APP, port=UPSTREAM_PORT, readiness_path="/health"),
        AppRunner(APP, port=PORT, readiness_path="/health", env=server_env) as runner,
    ):
        base = runner.url()
        admin = sign_in(base, "admin", ADMIN_PASSWORD)
        customer_key = mint(sign_in(base, "cara"), "initech", "probes").raw
        plan(base, admin, customer_key, deployment_id)

        async def rest(db: Database) -> None:
            uid = await probe(db, deployment_id, platform_id)
            if uid:
                await billed(db, uid)
                await timed(db, uid)
            await cells(db, deployment_id)
            await doctor(db)

        asyncio.run(with_db(DB_URL, rest))
        listed = admin.get("/api/operator/probes")
        plans = objs(listed.expect(200), "plans")
        check(
            "the operator's list shows the plan and its last probe",
            len(plans) == 1
            and field(plans[0], "deployment_id", int) == deployment_id
            and field(plans[0], "last_probe.status", int) == 200,
            f"{plans}",
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
