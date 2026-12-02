"""Synthetic probes: numbers for a deployment no customer has sent traffic to.

A deployment with no traffic has no latency numbers, and a leaderboard that
shows only busy providers is biased. The operator sets a **probe plan** per
deployment (:func:`set_probe_plan`, an interval ledger
:class:`~services.marketplace.models.ProbePlan`: every ``cadence_seconds`` a
fixed prompt of about 1k, 10k or 100k input tokens asking at most
``max_tokens`` back; :func:`end_probe_plan` stops it).

**The job** (:func:`run_probes`, every minute) sends each plan that is due
through the gateway — the same :meth:`~services.marketplace.gateway.Gateway.
chat` a customer's call takes, pinned to the deployment's live realtime offer
— as the probe organization (``MARKETPLACE_PROBE_ORG``, the operator's own),
attributed to its client application :data:`~.probe_identity.PROBE_APP`
(registered on first use). A probe is an ordinary request: accepted, billed
to the probe organization (in its statements like any customer's), rated and
rolled up — its market cells apart (``probe``: never mixed into organic
numbers, never demand to a spot formula), and shown apart on the public
leaderboard, where k-anonymity does not apply to them (they are ours).

Each deployment's last probe is kept (:class:`~services.marketplace.models.
ProbeState`: when, the request it became, the status the gateway answered and
how many failed in a row) — a probe is due ``cadence_seconds`` after the last
one, whatever it answered. A deployment with no live realtime offer is not
probed (recorded, status 0).
"""

import sys
import time
from dataclasses import dataclass
from datetime import datetime, timedelta

from hyperdjango.database import Database
from hyperdjango.db.pgzig_connection import InterfaceError, OperationalError
from hyperdjango.exceptions import register_exception_status
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.marketplace.client_apps import ClientAppSpec, register_app
from services.marketplace.gateway import REQUEST_HEADER, Gateway, parse_chat
from services.marketplace.models import (
    CatalogModel,
    ClientApp,
    Deployment,
    FulfillmentMode,
    OfferIndex,
    ProbePlan,
    ProbeProfile,
    ProbeState,
    ServiceTier,
)
from services.marketplace.probe_identity import PROBE_APP, probe_org

_THIS = sys.modules[__name__]

PROBE_NS = "mkt_probe_plan"
"""The lock namespace of one deployment's probe plan."""

REASON_MAX = 200
PROBE_MODE = "realtime"
"""The mode a probe measures (latency is a realtime number)."""

PROFILE_TOKENS: frozendict[ProbeProfile, int] = frozendict(
    {
        ProbeProfile.K1: 1_000,
        ProbeProfile.K10: 10_000,
        ProbeProfile.K100: 100_000,
    }
)
"""About how many input tokens each profile's prompt is."""

_PROBE_WORD = "probe"
"""The prompt's one word, repeated: one token in every common tokenizer, so
the prompt's length in tokens is about its length in words."""

IRX_PROBES = CounterVec(
    "hyperdjango_marketplace_probes_total",
    "Synthetic probes sent, by result (answered: 2xx, failed: the gateway "
    "answered otherwise, refused: the request was not accepted, no_offer: the "
    "deployment has no live realtime offer, no_org: no probe organization)",
    ["result"],
)


class ProbeRefused(ValueError):
    """A probe plan that cannot be set as stated (400)."""


register_exception_status(ProbeRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True)
class ProbeSpec:
    """What an operator sets for one deployment."""

    cadence_seconds: int
    profile: ProbeProfile
    max_tokens: int


def probe_prompt(profile: ProbeProfile) -> str:
    """The fixed prompt of ``profile``."""
    return " ".join([_PROBE_WORD] * PROFILE_TOKENS[profile])


def _reason(text: str) -> str:
    cleaned = text.strip()
    if not cleaned:
        raise ProbeRefused("a probe plan states its reason")
    return cleaned[:REASON_MAX]


async def set_probe_plan(
    deployment_id: int,
    spec: ProbeSpec,
    *,
    by: int | None,
    reason: str,
    db: Database,
) -> ProbePlan:
    """Probe ``deployment_id`` as ``spec`` says from now (a new interval of
    its plan). Refused (400) for a cadence outside a minute to a day, a
    ``max_tokens`` outside 1 to 4096, or a profile longer than the
    deployment's model can read."""
    why = _reason(reason)
    if not 60 <= spec.cadence_seconds <= 86_400:
        raise ProbeRefused("cadence_seconds is 60 to 86400")
    if not 1 <= spec.max_tokens <= 4096:
        raise ProbeRefused("max_tokens is 1 to 4096")
    deployment = await Deployment.objects.using(db).filter(id=deployment_id).first()
    if deployment is None:
        raise ProbeRefused(f"no deployment {deployment_id}")
    index = (
        await OfferIndex.objects.using(db).filter(deployment_id=deployment_id).first()
    )
    model = (
        None
        if index is None
        else await CatalogModel.objects.using(db).filter(id=index.model_id).first()
    )
    if (
        model is not None
        and model.context_window is not None
        and PROFILE_TOKENS[spec.profile] + spec.max_tokens > model.context_window
    ):
        raise ProbeRefused(
            f"a {spec.profile.value} prompt and {spec.max_tokens} tokens back do "
            f"not fit {model.slug}'s {model.context_window}-token context"
        )
    async with db.transaction():
        at = await locked_key(db, PROBE_NS, deployment_id)
        await ProbePlan.close(
            {"deployment_id": deployment_id}, at=at, by=by, reason=why, db=db
        )
        return await ProbePlan.open(
            {"deployment_id": deployment_id},
            valid_from=at,
            valid_until=None,
            db=db,
            cadence_seconds=spec.cadence_seconds,
            profile=spec.profile,
            max_tokens=spec.max_tokens,
            set_by=by,
            set_reason=why,
        )


async def end_probe_plan(
    deployment_id: int, *, by: int | None, reason: str, db: Database
) -> None:
    """Stop probing ``deployment_id`` from now."""
    why = _reason(reason)
    async with db.transaction():
        at = await locked_key(db, PROBE_NS, deployment_id)
        await ProbePlan.close(
            {"deployment_id": deployment_id}, at=at, by=by, reason=why, db=db
        )


async def _ensure_app(org_id: int, db: Database) -> None:
    if not (
        await ClientApp.objects.using(db).filter(org_id=org_id, slug=PROBE_APP).exists()
    ):
        await register_app(
            org_id,
            ClientAppSpec(PROBE_APP, "Platform synthetic probes", public=True),
            by=None,
            db=db,
        )


async def _record(
    deployment_id: int,
    at: datetime,
    request_uid: str,
    status: int,
    detail: str,
    db: Database,
) -> None:
    rows = authority_objects(ProbeState, _THIS).using(db)
    held = (
        await ProbeState.objects.using(db).filter(deployment_id=deployment_id).first()
    )
    failures = 0 if 200 <= status < 300 else (1 if held is None else held.failures + 1)
    values = {
        "last_at": at,
        "request_uid": request_uid[:40],
        "status": status,
        "detail": detail[:REASON_MAX],
        "failures": failures,
    }
    if held is None:
        await rows.bulk_create([ProbeState(deployment_id=deployment_id, **values)])
    else:
        await rows.filter(deployment_id=deployment_id).update(**values)


async def _live_offer(
    deployment_id: int, at: datetime, db: Database
) -> tuple[OfferIndex, str, str] | None:
    """The deployment's live realtime offer, its model's slug and its
    tier's code."""
    mode = await FulfillmentMode.objects.using(db).filter(code=PROBE_MODE).first()
    if mode is None:
        return None
    index = (
        await OfferIndex.objects.using(db)
        .filter(deployment_id=deployment_id, mode_id=mode.id, valid_from__lte=at)
        .exclude(valid_until__lte=at)
        .order_by("offer_id")
        .first()
    )
    if index is None:
        return None
    model = await CatalogModel.objects.using(db).filter(id=index.model_id).first()
    tier = await ServiceTier.objects.using(db).filter(id=index.tier_id).first()
    return index, model.slug, tier.code


_DATABASE_DOWN = (OperationalError, InterfaceError)


async def _probe(
    gateway: Gateway, plan: ProbePlan, org_id: int, at: datetime, db: Database
) -> bool:
    """Send one probe of ``plan``; whether the gateway answered 2xx."""
    live = await _live_offer(plan.deployment_id, at, db)
    if live is None:
        IRX_PROBES.inc_tuple(("no_offer",))
        await _record(
            plan.deployment_id, at, "", 0, "no live realtime offer to probe", db
        )
        return False
    index, model, tier = live
    body: dict[str, JSONValue] = {
        "model": model,
        "service_tier": tier,
        "messages": [{"role": "user", "content": probe_prompt(plan.profile)}],
        "max_tokens": plan.max_tokens,
    }
    raw = fast_json_dumps(body)
    try:
        answer = await gateway.chat(
            parse_chat(body, len(raw)),
            org_id=org_id,
            user_id=None,
            key_id=None,
            client_app=PROBE_APP,
            referer="",
            received=time.monotonic_ns(),
            db=db,
            pinned_offer=index.offer_id,
        )
    except _DATABASE_DOWN:
        raise
    except Exception as exc:  # noqa: BLE001  # blind-except: a refused probe is recorded, by name
        IRX_PROBES.inc_tuple(("refused",))
        await _record(plan.deployment_id, at, "", 0, f"{type(exc).__name__}: {exc}", db)
        return False
    uid = answer.headers.get(REQUEST_HEADER, "")
    ok = 200 <= answer.status < 300
    IRX_PROBES.inc_tuple(("answered" if ok else "failed",))
    await _record(plan.deployment_id, at, uid, answer.status, "", db)
    return ok


async def run_probes(gateway: Gateway, db: Database) -> int:
    """Send every probe that is due (module docstring); how many answered."""
    at: datetime = await db.query_val("SELECT clock_timestamp()")
    plans = await ProbePlan.objects.using(db).current(at).order_by("id").all()
    if not plans:
        return 0
    org = await probe_org(db)
    if org is None:
        IRX_PROBES.inc_tuple(("no_org",), len(plans))
        logger.warning(
            "probes: {n} plan(s) in force and no probe organization here",
            n=len(plans),
        )
        return 0
    await _ensure_app(org.id, db)
    last = {
        s.deployment_id: s.last_at
        for s in await ProbeState.objects.using(db)
        .filter(deployment_id__in=[p.deployment_id for p in plans])
        .all()
    }
    answered = 0
    for plan in plans:
        held = last.get(plan.deployment_id)
        if held is not None and at - held < timedelta(seconds=plan.cadence_seconds):
            continue
        if await _probe(gateway, plan, org.id, at, db):
            answered += 1
    return answered
