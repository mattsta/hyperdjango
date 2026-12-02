"""Synthetic probes against a real database (PA1-10): plans, cells, the doctor.

Against one database the runner provisions and ``hyper setup`` seeds:

* **plans** — :func:`set_probe_plan` records a plan for acme's Llama
  deployment (an interval ledger: a second plan ends the first); refused by
  name: a cadence under a minute or over a day, ``max_tokens`` outside 1 to
  4096, no reason, an unknown deployment, and a prompt that does not fit the
  model's context; :func:`end_probe_plan` ends it;
* **cells** — :func:`mark_probes` marks only the probe application's
  contributions, a probe's market cell is keyed apart (``|probe``) while an
  organic cell's key is unchanged, and the customer grain carries no probe
  flag;
* **the doctor** — ``synthetic_probes``: PASS with no plan; WARN with a
  plan and no probe organization; PASS once the organization exists; WARN
  once a deployment's probes failed three times in a row.

Run: uv run hyper-test marketplace_probes

Measured peak RSS: about 500 MB in the run JSON (one setup subprocess, then
a small pool in this process).
"""

# hyper-test: db_isolated

import asyncio
import os
import sys
from datetime import UTC, datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    HyperSetupError,
    hyper_setup,
    service_app,
    service_seed,
)

from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.doctor import CheckStatus  # noqa: E402
from hyperdjango.orgs import Organization  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.write_authority import authority_objects  # noqa: E402
from services.marketplace import probes  # noqa: E402
from services.marketplace.analytics_checks import read_probes  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    CatalogModel,
    Deployment,
    Grain,
    Listing,
    ProbePlan,
    ProbeProfile,
    ProbeState,
    Provider,
)
from services.marketplace.probe_identity import PROBE_ORG  # noqa: E402
from services.marketplace.probes import (  # noqa: E402
    ProbeRefused,
    ProbeSpec,
    end_probe_plan,
    set_probe_plan,
)
from services.marketplace.rollups import (  # noqa: E402
    Contribution,
    Dims,
    Measures,
    cell_of,
    mark_probes,
)

DB_URL = isolated_database_url()
APP = service_app("marketplace")
SEED = service_seed("marketplace")
LLAMA = "meta-llama/llama-3.1-70b"


def _seed() -> bool:
    try:
        hyper_setup(
            APP, seed=SEED, drop=True, env={**os.environ, "HYPER_DATABASE_URL": DB_URL}
        )
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


async def _refused(call) -> str:
    try:
        await call
    except ProbeRefused as exc:
        return str(exc)
    return ""


async def _deployment(db: Database) -> int:
    acme = await Provider.objects.using(db).filter(slug="acme").first()
    llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    listing = (
        await Listing.objects.using(db)
        .filter(provider_id=acme.id, model_id=llama.id)
        .first()
    )
    return (await Deployment.objects.using(db).filter(listing_id=listing.id).first()).id


async def plans(db: Database, deployment_id: int) -> None:
    print("\n== plans ==")
    good = ProbeSpec(60, ProbeProfile.K1, 16)
    first = await set_probe_plan(deployment_id, good, by=None, reason="cold", db=db)
    second = await set_probe_plan(
        deployment_id,
        ProbeSpec(300, ProbeProfile.K10, 32),
        by=None,
        reason="slower",
        db=db,
    )
    now = await db.query_val("SELECT clock_timestamp()")
    current = await ProbePlan.objects.using(db).current(now).all()
    refusals = [
        await _refused(
            set_probe_plan(deployment_id, spec, by=None, reason=reason, db=db)
        )
        for spec, reason in (
            (ProbeSpec(59, ProbeProfile.K1, 16), "fast"),
            (ProbeSpec(86_401, ProbeProfile.K1, 16), "slow"),
            (ProbeSpec(60, ProbeProfile.K1, 0), "none back"),
            (ProbeSpec(60, ProbeProfile.K1, 4097), "too many back"),
            (good, " "),
        )
    ]
    unknown = await _refused(
        set_probe_plan(999_999, good, by=None, reason="nowhere", db=db)
    )
    llama = await CatalogModel.objects.using(db).filter(slug=LLAMA).first()
    await db.execute(
        "UPDATE mkt_models SET context_window = 4096 WHERE id = $1", llama.id
    )
    too_long = await _refused(
        set_probe_plan(
            deployment_id,
            ProbeSpec(60, ProbeProfile.K10, 16),
            by=None,
            reason="long",
            db=db,
        )
    )
    await db.execute(
        "UPDATE mkt_models SET context_window = 131072 WHERE id = $1",
        llama.id,
    )
    check(
        "a plan is recorded, and a second ends the first (one in force); "
        "refused by name: cadence under a minute or over a day, max_tokens "
        "outside 1..4096, no reason, an unknown deployment, a prompt past "
        "the model's context",
        first.profile is ProbeProfile.K1
        and [p.id for p in current] == [second.id]
        and all(refusals)
        and "deployment" in unknown
        and "context" in too_long,
        f"{[p.id for p in current]} {refusals} {unknown!r} {too_long!r}",
    )


def cells() -> None:
    print("\n== cells ==")
    dims = Dims(
        1,
        2,
        3,
        4,
        5,
        6,
        org_id=7,
        client_app_id=8,
        key_id=None,
        streamed=False,
        currency="USD",
    )
    at = datetime(2026, 9, 29, tzinfo=UTC)
    organic = Contribution(dims, at, Measures())
    probe = Contribution(
        Dims(
            1,
            2,
            3,
            4,
            5,
            6,
            org_id=9,
            client_app_id=10,
            key_id=None,
            streamed=False,
            currency="USD",
        ),
        at,
        Measures(),
    )
    marked = mark_probes([organic, probe], frozenset({10}))
    market = [cell_of(Grain.MARKET, c.dims) for c in marked]
    customer = [cell_of(Grain.CUSTOMER, c.dims) for c in marked]
    check(
        "only the probe application's contribution is marked; its market cell "
        "is keyed apart (|probe) while the organic key is unchanged; the "
        "customer grain has no probe flag",
        [c.dims.probe for c in marked] == [False, True]
        and market[0].text == cell_of(Grain.MARKET, dims).text
        and "|probe" not in market[0].text
        and market[1].text.endswith("|probe")
        and not any(c.probe for c in customer),
        f"{[c.text for c in market]}",
    )


async def doctor(db: Database, deployment_id: int) -> None:
    print("\n== the doctor ==")
    await end_probe_plan(deployment_id, by=None, reason="reset", db=db)
    none = await read_probes(db)
    await set_probe_plan(
        deployment_id, ProbeSpec(60, ProbeProfile.K1, 16), by=None, reason="on", db=db
    )
    with override_setting(PROBE_ORG, "probe-org-missing"):
        orphan = await read_probes(db)
    umbrella = await Organization.objects.using(db).filter(slug="umbrella").first()
    with override_setting(PROBE_ORG, umbrella.slug):
        ready = await read_probes(db)
        now = await db.query_val("SELECT clock_timestamp()")
        await (
            authority_objects(ProbeState, probes)
            .using(db)
            .bulk_create(
                [
                    ProbeState(
                        deployment_id=deployment_id,
                        last_at=now,
                        status=502,
                        detail="upstream_5xx",
                        failures=3,
                    )
                ]
            )
        )
        failing = await read_probes(db)
    check(
        "synthetic_probes: PASS with no plan; WARN with a plan and no probe "
        "organization; PASS once it exists; WARN after three failures in a row",
        (none.status, orphan.status, ready.status, failing.status)
        == (CheckStatus.PASS, CheckStatus.WARN, CheckStatus.PASS, CheckStatus.WARN),
        f"{none.status} {orphan.status} {ready.status} {failing.status}",
    )


async def run(db: Database) -> None:
    deployment_id = await _deployment(db)
    await plans(db, deployment_id)
    cells()
    await doctor(db, deployment_id)


def main() -> bool:
    check("the database is set up and seeded", _seed())
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    db = Database(DB_URL, max_size=4)
    loop.run_until_complete(db.connect())
    set_db(db)
    try:
        loop.run_until_complete(run(db))
    finally:
        loop.run_until_complete(db.disconnect())
        loop.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
