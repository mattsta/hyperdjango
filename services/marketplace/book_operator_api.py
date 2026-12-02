"""HTTP surface of the operator's verbs over the order book (the design's §9).

    GET  /api/operator/book/instruments               → Every book, its seq and instant, its halt
    POST /api/operator/book/{id}/halt                 → Halt a book (``book.halt``)
    POST /api/operator/book/{id}/resume               → Resume it (``book.halt``)
    POST /api/operator/book/{id}/verify               → Replay and verify it (``book.replay``)
    GET  /api/operator/book/bids?org=&instrument=&state=
                                                      → Bids of any organization (``book.cancel_any``)
    POST /api/operator/book/bids/{uid}/cancel         → Cancel any bid (``book.cancel_any``)
    POST /api/operator/book/orgs/{id}/cancel          → Cancel every bid of an organization
    POST /api/operator/book/orgs/{id}/suspend         → Suspend it from the book's bids or watches (``book.suspend_org``)
    POST /api/operator/book/orgs/{id}/lift            → Lift that suspension
    POST /api/operator/book/orgs/{id}/refold          → Fold its bids again (``book.replay``)

Every mutation states a ``reason`` (``{"reason": "..."}``; a suspension also
its ``scope``: ``bids`` or ``watches``). The verbs, their locks and their
audit are :mod:`services.marketplace.book_operator`'s.
"""

from hyperdjango.database import get_db
from hyperdjango.exceptions import HTTPException
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.models import Organization
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.marketplace.book_bids import bid_json
from services.marketplace.book_operator import (
    OPERATOR_BIDS_MAX,
    PERM_CANCEL_ANY,
    PERM_HALT,
    PERM_REPLAY,
    PERM_SUSPEND_ORG,
    REASON_MAX,
    OperatorRefused,
    cancel_any,
    cancel_org_bids,
    halt,
    halt_json,
    instruments,
    lift_org_suspension,
    operator_bids,
    refold_org,
    replay_json,
    resume,
    suspend_org,
    suspension_json,
    verify,
)
from services.marketplace.models import (
    BidStanding,
    BidState,
    BookSuspensionScope,
    Instrument,
    RestingBid,
)

_UID_MAX = 64


class ReasonBody(BaseModel):
    reason: str = VField(min_length=1, max_length=REASON_MAX)


class SuspendBody(BaseModel):
    scope: str = VField(min_length=1, max_length=16)
    reason: str = VField(min_length=1, max_length=REASON_MAX)


def _id(value: int, model: type, what: str) -> int:
    """A row id of ``model`` from the path, or the 404 of one that cannot exist."""
    if not 0 < value <= row_id_ceiling(model):
        raise HTTPException(404, f"{what} {value} does not exist")
    return value


def _query_id(raw: str, model: type, what: str) -> int | None:
    if not raw:
        return None
    if not raw.isascii() or not raw.isdigit():
        raise OperatorRefused(f"{what} is a row id")
    return _id(int(raw), model, what)


def _scope(raw: str) -> BookSuspensionScope:
    try:
        return BookSuspensionScope(raw)
    except ValueError:
        valid = ", ".join(s.value for s in BookSuspensionScope)
        raise OperatorRefused(f"scope is one of {valid}") from None


def _state(raw: str) -> BidState | None:
    if not raw:
        return None
    try:
        return BidState(raw)
    except ValueError:
        valid = ", ".join(s.value for s in BidState)
        raise OperatorRefused(f"state is one of {valid}") from None


def install_book_operator_routes(app) -> None:
    """Register the operator's book routes on ``app``."""
    halting = (Require.authenticated(), Require.permission(PERM_HALT))
    cancelling = (Require.authenticated(), Require.permission(PERM_CANCEL_ANY))
    replaying = (Require.authenticated(), Require.permission(PERM_REPLAY))
    suspending = (Require.authenticated(), Require.permission(PERM_SUSPEND_ORG))

    @app.get("/api/operator/book/instruments")
    @guard(*halting)
    async def api_operator_books(request):
        """Every book: its class, term, seq and instant, and its halt now."""
        return {"instruments": [v.to_json() for v in await instruments(get_db())]}

    @app.post("/api/operator/book/{instrument_id:int}/halt")
    @guard(*halting)
    async def api_book_halt(request, instrument_id: int, body: ReasonBody):
        """Halt a book (audited): no bid opens, none is judged or filled."""
        held = await halt(
            _id(instrument_id, Instrument, "instrument"),
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"halt": halt_json(held)}

    @app.post("/api/operator/book/{instrument_id:int}/resume")
    @guard(*halting)
    async def api_book_resume(request, instrument_id: int, body: ReasonBody):
        """Resume a halted book (audited); every resting bid is judged again.
        409 when it is not halted."""
        ended = await resume(
            _id(instrument_id, Instrument, "instrument"),
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"halt": halt_json(ended)}

    @app.post("/api/operator/book/{instrument_id:int}/verify")
    @guard(*replaying)
    async def api_book_verify(request, instrument_id: int):
        """Rebuild a book from its log and compare it with its snapshot."""
        found = await verify(
            _id(instrument_id, Instrument, "instrument"),
            by=request.user.id,
            db=get_db(),
        )
        return replay_json(found)

    @app.get("/api/operator/book/bids")
    @guard(*cancelling)
    async def api_operator_bids(request):
        """Bids of any organization, exact, newest first (at most 500),
        narrowed by ``org``, ``instrument`` and ``state``."""
        return {
            "bids": await operator_bids(
                get_db(),
                org_id=_query_id(request.query("org", ""), Organization, "org"),
                instrument_id=_query_id(
                    request.query("instrument", ""), Instrument, "instrument"
                ),
                state=_state(request.query("state", "")),
                limit=OPERATOR_BIDS_MAX,
            )
        }

    @app.post("/api/operator/book/bids/{uid}/cancel")
    @guard(*cancelling)
    async def api_operator_cancel(request, uid: str, body: ReasonBody):
        """Cancel any organization's bid (audited, actor ``operator:<id>``)."""
        if len(uid) > _UID_MAX:
            raise HTTPException(404, f"bid {uid[:_UID_MAX]} does not exist")
        db = get_db()
        state: BidStanding = await cancel_any(
            uid, body.reason, by=request.user.id, db=db
        )
        bid = await RestingBid.objects.using(db).filter(id=state.bid_id).first()
        now = await db.query_val("SELECT clock_timestamp()")
        return {**bid_json(bid, state, None, now), "org_id": state.org_id}

    @app.post("/api/operator/book/orgs/{org_id:int}/cancel")
    @guard(*cancelling)
    async def api_operator_cancel_org(request, org_id: int, body: ReasonBody):
        """Cancel every resting bid of an organization (audited)."""
        cancelled = await cancel_org_bids(
            _id(org_id, Organization, "organization"),
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"org_id": org_id, "cancelled": cancelled}

    @app.post("/api/operator/book/orgs/{org_id:int}/suspend")
    @guard(*suspending)
    async def api_operator_suspend(request, org_id: int, body: SuspendBody):
        """Suspend an organization from the book's bids (its resting bids
        cancelled) or watches (its live watches ended), audited."""
        done = await suspend_org(
            _id(org_id, Organization, "organization"),
            _scope(body.scope),
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"suspension": suspension_json(done.suspension), "ended": done.ended}

    @app.post("/api/operator/book/orgs/{org_id:int}/lift")
    @guard(*suspending)
    async def api_operator_lift(request, org_id: int, body: SuspendBody):
        """Lift an organization's suspension from the book's scope. 409 when
        none is in force."""
        ended = await lift_org_suspension(
            _id(org_id, Organization, "organization"),
            _scope(body.scope),
            body.reason,
            by=request.user.id,
            db=get_db(),
        )
        return {"suspension": suspension_json(ended)}

    @app.post("/api/operator/book/orgs/{org_id:int}/refold")
    @guard(*replaying)
    async def api_operator_refold(request, org_id: int):
        """Have the book job fold every bid of an organization again."""
        await refold_org(
            _id(org_id, Organization, "organization"), by=request.user.id, db=get_db()
        )
        return {"org_id": org_id, "refold": True}
