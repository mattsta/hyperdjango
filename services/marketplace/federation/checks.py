"""Federation's ``hyper doctor`` checks (category ``marketplace``).

``marketplace.irx_peer_identity`` WARN naming every live peer whose identity
    was last verified more than three max ages ago, and every active peer
    with no unrevoked key valid now.
``marketplace.irx_signing_key`` FAIL when this router (IRX_HOST set) has no
    signing key valid now; WARN when its key expires within a week with no
    successor published.
``marketplace.irx_import_lag`` WARN naming every imported peer whose feed
    has not been read for ten minutes (the import job is not running, or the
    peer is not answering).
``marketplace.irx_quarantined`` WARN when ads have waited quarantined for an
    hour (an unmapped model wants an alias).
``marketplace.irx_peer_credit`` WARN naming every peer credit line owed at
    80% or past (forwarding stops at the line).
``marketplace.irx_reconcile_findings`` WARN when the latest reconciled
    period disagrees with a peer's statement.
``marketplace.irx_receipts`` WARN when peer usage receipts of the last day
    did not verify.
``marketplace.irx_payable_drift`` FAIL naming every payable balance that
    differs from its lines (what the peer credit check reads).
"""

from datetime import datetime, timedelta
from decimal import Decimal

from hyperdjango.balances import balance_drift
from hyperdjango.clock import utc_now
from hyperdjango.conf import get_setting
from hyperdjango.database import Database
from hyperdjango.doctor import CheckResult, CheckStatus, DoctorContext
from hyperdjango.jws import JwsKey, current_of
from hyperdjango.timedeltas import DeltaStyle, delta_seconds, naturaldelta
from services.marketplace.checks import check_result, on_database
from services.marketplace.federation.identity import HOST, PURPOSE
from services.marketplace.federation.peer_credit import peer_exposure
from services.marketplace.federation.peers import IDENTITY_MAX_AGE_SECONDS
from services.marketplace.models import (
    ImportedAd,
    ImportState,
    IrxImportPosition,
    IrxReconFinding,
    PayableBalance,
    PeerCreditLine,
    PeerKey,
    PeerRouter,
    PeerState,
    ReceiptStatus,
    UsageReceipt,
)

STALE_AGES = 3
"""How many max ages a live peer's identity may grow before the doctor warns."""

_LIVE = (PeerState.PENDING, PeerState.ACTIVE, PeerState.SUSPENDED)


async def read_peer_identity(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    oldest = now - STALE_AGES * timedelta(
        seconds=int(get_setting(IDENTITY_MAX_AGE_SECONDS))
    )
    peers = await PeerRouter.objects.using(db).filter(state__in=list(_LIVE)).all()
    stale = [
        p.router_id
        for p in peers
        if p.identity_fetched_at is None or p.identity_fetched_at < oldest
    ]
    keyless: list[str] = []
    for peer in peers:
        if peer.state is not PeerState.ACTIVE:
            continue
        valid = await (
            PeerKey.objects.using(db)
            .filter(
                peer_id=peer.id,
                revoked_at__isnull=True,
                not_before__lte=now,
                expires_at__gt=now,
            )
            .exists()
        )
        if not valid:
            keyless.append(peer.router_id)
    if stale or keyless:
        parts = []
        if stale:
            parts.append(f"identity stale: {', '.join(stale[:10])}")
        if keyless:
            parts.append(f"no valid key: {', '.join(keyless[:10])}")
        return check_result(
            "irx_peer_identity",
            CheckStatus.WARN,
            f"{len(stale) + len(keyless)} peer(s) whose identity cannot be trusted now",
            detail="; ".join(parts),
            hint="Refresh the peer (POST /api/operator/irx/peers/{id}/refresh); "
            "if its document will not verify, suspend it.",
            metric_value=str(len(stale) + len(keyless)),
        )
    return check_result(
        "irx_peer_identity",
        CheckStatus.PASS,
        f"{len(peers)} live peer(s), every identity fresh and keyed",
        metric_value="0",
    )


def irx_peer_identity(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_peer_identity", read_peer_identity)


# ── This router's key, its imports, its money ────────────────────────────────

KEY_WARN_DAYS = 7
"""How close to its expiry this router's signing key may come without a
successor before the doctor warns."""
LAG_WARN = timedelta(minutes=10)
"""How long an imported peer's feed may go unread before the doctor warns."""
QUARANTINE_WARN = timedelta(hours=1)
"""How long an ad may wait quarantined before the doctor warns."""
CREDIT_WARN_SHARE = Decimal("0.8")
"""The share of a peer credit line owed past which the doctor warns."""
RECEIPTS_WINDOW = timedelta(days=1)


async def read_signing_key(db: Database) -> CheckResult:
    if not str(get_setting(HOST)):
        return check_result(
            "irx_signing_key", CheckStatus.PASS, "not a router (IRX_HOST unset)"
        )
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    rows = await JwsKey.objects.using(db).filter(purpose=PURPOSE).all()
    current = current_of(rows, now)
    if current is None:
        return check_result(
            "irx_signing_key",
            CheckStatus.FAIL,
            "this router has no signing key valid now: nothing it exports or "
            "sends a peer can be verified",
            hint=f'generate_key("{PURPOSE}", kid, not_before=, expires=, db=)',
        )
    successor = [
        r
        for r in rows
        if r.revoked_at is None
        and r.not_before > current.not_before
        and r.expires > now
    ]
    if current.expires - now < timedelta(days=KEY_WARN_DAYS) and not successor:
        return check_result(
            "irx_signing_key",
            CheckStatus.WARN,
            f"the signing key {current.kid} expires {current.expires.isoformat()} "
            "with no successor published",
            hint="Publish a successor now, with a not_before past the peers' "
            "identity refresh, so no ad signed with it is refused.",
        )
    return check_result(
        "irx_signing_key", CheckStatus.PASS, f"signing with {current.kid}"
    )


def irx_signing_key(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_signing_key", read_signing_key)


async def read_import_lag(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    peers = (
        await PeerRouter.objects.using(db)
        .filter(state=PeerState.ACTIVE, provider_id__isnull=False)
        .all()
    )
    read = {
        c.peer_id: c.read_at
        for c in await IrxImportPosition.objects.using(db)
        .filter(peer_id__in=[p.id for p in peers])
        .all()
    }
    behind = [
        p.router_id
        for p in peers
        if (read.get(p.id) is None and now - p.updated_at > LAG_WARN)
        or (read.get(p.id) is not None and now - read[p.id] > LAG_WARN)
    ]
    if behind:
        return check_result(
            "irx_import_lag",
            CheckStatus.WARN,
            f"{len(behind)} imported peer feed(s) unread for over "
            f"{naturaldelta(delta_seconds(LAG_WARN), style=DeltaStyle.EXACT)}",
            detail=", ".join(behind[:10]),
            hint="The import job (marketplace.irx_imports) is not running, or the "
            "peer's feed is not answering: its imported offers expire when "
            "their ads do.",
            metric_value=str(len(behind)),
        )
    return check_result(
        "irx_import_lag",
        CheckStatus.PASS,
        f"{len(peers)} imported peer feed(s) read recently",
        metric_value="0",
    )


def irx_import_lag(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_import_lag", read_import_lag)


async def read_quarantined(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    waiting = (
        await ImportedAd.objects.using(db)
        .filter(state=ImportState.QUARANTINED, updated_at__lt=now - QUARANTINE_WARN)
        .all()
    )
    if waiting:
        models = sorted({w.peer_model for w in waiting})
        return check_result(
            "irx_quarantined",
            CheckStatus.WARN,
            f"{len(waiting)} imported ad(s) quarantined for over an hour",
            detail="; ".join(f"{w.peer_model}: {w.refusal[:80]}" for w in waiting[:10]),
            hint="Map a peer's model with PUT /api/operator/irx/aliases "
            f"(unmapped: {', '.join(models[:10])}); a local refusal names the verb "
            "that refused it.",
            metric_value=str(len(waiting)),
        )
    return check_result(
        "irx_quarantined",
        CheckStatus.PASS,
        "no ad waiting in quarantine",
        metric_value="0",
    )


def irx_quarantined(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_quarantined", read_quarantined)


async def read_peer_credit(db: Database) -> CheckResult:
    # The platform's clock: the one a peer credit line is written and judged
    # on (set_peer_credit, every accept's blocked_providers).
    now = utc_now()
    near: list[str] = []
    for line in await PeerCreditLine.objects.using(db).current(now).all():
        peer = await PeerRouter.objects.using(db).filter(id=line.peer_id).first()
        found = await peer_exposure(peer, line.currency, now, db)
        if found.limit is not None and found.owed >= found.limit * CREDIT_WARN_SHARE:
            near.append(
                f"{peer.router_id} {line.currency}: owes {found.owed} of {found.limit}"
            )
    if near:
        return check_result(
            "irx_peer_credit",
            CheckStatus.WARN,
            f"{len(near)} peer credit line(s) at or past 80% (forwarding to a "
            "peer stops at its line)",
            detail="; ".join(near[:10]),
            hint="Top up at the peer and raise the line: PUT "
            "/api/operator/irx/peers/{id}/credit.",
            metric_value=str(len(near)),
        )
    return check_result(
        "irx_peer_credit",
        CheckStatus.PASS,
        "every peer credit line has headroom",
        metric_value="0",
    )


def irx_peer_credit(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_peer_credit", read_peer_credit)


async def read_reconcile_findings(db: Database) -> CheckResult:
    findings = await IrxReconFinding.objects.using(db).order_by("-period_start").all()
    if findings:
        latest = findings[0].period_start
        current = [f for f in findings if f.period_start == latest]
        return check_result(
            "irx_reconcile_findings",
            CheckStatus.WARN,
            f"{len(current)} disagreement(s) with peers' statements for "
            f"{latest.isoformat()[:7]}",
            detail="; ".join(
                f"{f.request_uid} {f.kind.value}: ours {f.ours}, theirs {f.theirs}"
                for f in current[:10]
            ),
            hint="The dispute reserve holds the money; settle each with the peer "
            "and reconcile the period again.",
            metric_value=str(len(current)),
        )
    return check_result(
        "irx_reconcile_findings",
        CheckStatus.PASS,
        "every reconciled period agrees with the peers",
        metric_value="0",
    )


def irx_reconcile_findings(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_reconcile_findings", read_reconcile_findings)


async def read_receipts(db: Database) -> CheckResult:
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    recent = UsageReceipt.objects.using(db).filter(
        status=ReceiptStatus.INVALID, created_at__gte=now - RECEIPTS_WINDOW
    )
    count = await recent.count()
    if count:
        sample = await recent.order_by("-id").limit(10).all()
        return check_result(
            "irx_receipts",
            CheckStatus.WARN,
            f"{count} receipt(s) relayed with a peer's answer in the last day did "
            "not verify (those requests rate on the trailer alone)",
            detail="; ".join(f"{b.request_uid}: {b.refusal[:80]}" for b in sample),
            hint="A peer signing with keys it has not published, or tampering: "
            "refresh its identity, and suspend it if receipts keep failing.",
            metric_value=str(count),
        )
    return check_result(
        "irx_receipts",
        CheckStatus.PASS,
        "every recent peer receipt verified",
        metric_value="0",
    )


def irx_receipts(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_receipts", read_receipts)


async def read_payable_drift(db: Database) -> CheckResult:
    drift = await balance_drift(PayableBalance, db)
    if drift:
        return check_result(
            "irx_payable_drift",
            CheckStatus.FAIL,
            f"{len(drift)} payable balance(s) differ from their lines",
            detail="; ".join(
                f"org {d.key[0]} {d.key[1]}: kept {d.kept}, lines {d.summed}"
                for d in drift[:10]
            ),
            hint="The journals' triggers keep the balance equal to the lines, so "
            "it was written around them (a restored dump, triggers off): "
            "reconcile with hyperdjango.balances.reconcile_balances.",
            metric_value=str(len(drift)),
        )
    return check_result(
        "irx_payable_drift",
        CheckStatus.PASS,
        "every payable balance equals its lines",
        metric_value="0",
    )


def irx_payable_drift(ctx: DoctorContext) -> list[CheckResult]:
    return on_database(ctx, "irx_payable_drift", read_payable_drift)


IRX_CHECKS = (
    ("irx_peer_identity", irx_peer_identity),
    ("irx_signing_key", irx_signing_key),
    ("irx_import_lag", irx_import_lag),
    ("irx_quarantined", irx_quarantined),
    ("irx_peer_credit", irx_peer_credit),
    ("irx_reconcile_findings", irx_reconcile_findings),
    ("irx_receipts", irx_receipts),
    ("irx_payable_drift", irx_payable_drift),
)
"""Every federation check, by name — registered by the service's app."""
