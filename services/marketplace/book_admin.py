"""The order book, credit and spot models in HyperAdmin (the design's §9).

Every ledger and journal is READ-ONLY here: its rows change only through
the verbs that own them. What an operator may do from the admin is an
**action calling a verb** — never a form edit that bypasses the write
authority:

* :class:`~services.marketplace.models.Instrument` — halt, resume, replay and
  verify (:mod:`services.marketplace.book_operator`, ``book.halt`` /
  ``book.replay``);
* :class:`~services.marketplace.models.RestingBid` — cancel
  (``book.cancel_any``); and, over the selected bids' organizations, cancel
  every bid of theirs (``book.cancel_any``), suspend them from bidding
  (``book.suspend_org``) and fold their bids again (``book.replay``);
* :class:`~services.marketplace.models.MarketWatch` — suspend the selected
  watches' organizations from watching (``book.suspend_org``);
* :class:`~services.marketplace.models.BookSuspension` — lift
  (``book.suspend_org``);
* :class:`~services.marketplace.models.Payment` — reverse
  (:func:`~services.marketplace.credit.reverse_payment`, ``credit.manage``).

The admin checks the model permission an action declares; each action then
checks the verb's own platform permission on the administrator's persisted
user row (never the admin session's frozen copy) and says so when it is
missing.
An action's reason is the admin's (``"from the admin: <action>"``); the
verb audits it with the operator as its actor, as its API twin does.
"""

from collections.abc import Sequence

from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import Action
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from services.marketplace.book_bids import BidConflict, BidNotFound
from services.marketplace.book_operator import (
    PERM_CANCEL_ANY,
    PERM_HALT,
    PERM_REPLAY,
    PERM_SUSPEND_ORG,
    OperatorConflict,
    cancel_any,
    cancel_org_bids,
    halt,
    lift_org_suspension,
    refold_org,
    resume,
    suspend_org,
    verify,
)
from services.marketplace.credit import (
    PERM_MANAGE_CREDIT,
    PaymentConflict,
    PaymentNotFound,
    reverse_payment,
)
from services.marketplace.models import (
    BidStanding,
    BookCheckpoint,
    BookEvent,
    BookFeed,
    BookHalt,
    BookSnapshot,
    BookSuspension,
    BookSuspensionScope,
    CreditEntry,
    CreditHold,
    CreditLine,
    Instrument,
    MarketWatch,
    Payment,
    RestingBid,
    SpotPolicy,
    SpotSubscription,
    SpotTick,
    WatchLedgerHead,
    WatchNotice,
    WatchState,
)

_READ_ONLY: tuple[tuple[type, list[str], list[str]], ...] = (
    (
        Instrument,
        ["id", "model_id", "mode_id", "tier_id", "currency", "kind", "term_hours"],
        ["kind", "currency"],
    ),
    (
        BookSnapshot,
        ["instrument_id", "seq", "at", "next_change_at", "bands_at"],
        [],
    ),
    (
        BookEvent,
        ["id", "instrument_id", "seq", "kind", "cause", "at", "offer_id", "bid_id"],
        ["kind", "cause"],
    ),
    (BookCheckpoint, ["id", "instrument_id", "seq", "day_start"], []),
    (BookFeed, ["name", "seen"], []),
    (
        BookHalt,
        ["id", "instrument_id", "valid_from", "valid_until", "set_by", "set_reason"],
        [],
    ),
    (
        BookSuspension,
        ["id", "org_id", "scope", "valid_from", "valid_until", "set_by", "set_reason"],
        ["scope"],
    ),
    (
        RestingBid,
        [
            "id",
            "uid",
            "org_id",
            "instrument_id",
            "kind",
            "seats",
            "seat_hour_limit",
            "valid_from",
            "valid_until",
        ],
        ["kind"],
    ),
    (
        BidStanding,
        ["bid_id", "org_id", "instrument_id", "state", "crossing", "filled", "reason"],
        ["state"],
    ),
    (
        MarketWatch,
        ["id", "uid", "org_id", "instrument_id", "metric", "channel", "ended_at"],
        ["channel"],
    ),
    (WatchState, ["watch_id", "pending", "next_allowed_at"], []),
    (WatchNotice, ["id", "org_id", "position", "watch_id", "book_seq", "event"], []),
    (WatchLedgerHead, ["org_id", "position", "window_at", "flooded_at"], []),
    (
        CreditLine,
        ["id", "org_id", "currency", "limit", "valid_from", "valid_until", "set_by"],
        ["currency"],
    ),
    (
        CreditHold,
        ["id", "ref", "org_id", "currency", "amount", "valid_from", "valid_until"],
        ["currency"],
    ),
    (
        CreditEntry,
        ["id", "posting", "kind", "account", "side", "amount", "party_org_id"],
        ["kind", "account"],
    ),
    (
        Payment,
        ["id", "reference", "org_id", "currency", "amount", "reversed_at"],
        ["currency"],
    ),
    (
        SpotPolicy,
        [
            "id",
            "offer_id",
            "mode",
            "currency",
            "suspended",
            "valid_from",
            "valid_until",
        ],
        ["mode", "suspended"],
    ),
    (
        SpotTick,
        ["id", "offer_id", "policy_id", "seq", "effective_at", "expires_at", "source"],
        ["source"],
    ),
    (
        SpotSubscription,
        ["id", "org_id", "model_id", "metric", "threshold_kind", "value"],
        ["threshold_kind"],
    ),
)


def _ids(selected: Sequence[int]) -> list[int]:
    """The selected row ids (the admin bounds each before an action sees it)."""
    return sorted(set(selected))


def _refused(perm: str) -> str:
    return f"Not done: this action requires the {perm} permission."


async def _operator(request, perm: str) -> int | None:
    """The signed-in administrator's user id when it holds ``perm`` — checked
    on its persisted row, so an action never runs on privileges frozen into
    the admin session before they were revoked; ``None`` otherwise."""
    session = request._admin_user
    if not session or session.get("id") is None:
        return None
    db = get_db()
    # bounded: the user id off the admin SESSION this process minted at login,
    # not a value the request carried
    user = await User.objects.using(db).filter(id=int(session["id"])).first()
    if user is None or not await PermissionChecker(db).has_perm(user, perm):
        return None
    return user.id


async def _halt(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_HALT)
    if by is None:
        return _refused(PERM_HALT)
    for instrument_id in _ids(selected_ids):
        await halt(instrument_id, "from the admin: halt", by=by, db=get_db())
    return f"Halted {len(_ids(selected_ids))} book(s)."


async def _resume(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_HALT)
    if by is None:
        return _refused(PERM_HALT)
    resumed, idle = 0, 0
    for instrument_id in _ids(selected_ids):
        try:
            await resume(instrument_id, "from the admin: resume", by=by, db=get_db())
            resumed += 1
        except OperatorConflict:
            idle += 1
    return f"Resumed {resumed} book(s); {idle} were not halted."


async def _verify(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_REPLAY)
    if by is None:
        return _refused(PERM_REPLAY)
    found = [
        await verify(instrument_id, by=by, db=get_db())
        for instrument_id in _ids(selected_ids)
    ]
    wrong = [f.instrument_id for f in found if not f.consistent]
    if wrong:
        return f"Replay differs from the snapshot for book(s) {wrong}."
    return f"Replayed {len(found)} book(s): each equals its snapshot."


async def _cancel(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_CANCEL_ANY)
    if by is None:
        return _refused(PERM_CANCEL_ANY)
    db = get_db()
    ids = _ids(selected_ids)
    uids = (
        await RestingBid.objects.using(db)
        .filter(id__in=ids)
        .values_list("uid", flat=True)
        .all()
        if ids
        else []
    )
    cancelled, closed = 0, 0
    for uid in uids:
        try:
            await cancel_any(uid, "from the admin: cancel", by=by, db=db)
            cancelled += 1
        except BidConflict, BidNotFound:
            closed += 1
    return f"Cancelled {cancelled} bid(s); {closed} no longer rested."


async def _bid_orgs(selected_ids: Sequence[int]) -> list[int]:
    """The organizations of the selected bids, ascending."""
    ids = _ids(selected_ids)
    if not ids:
        return []
    orgs = (
        await RestingBid.objects.using(get_db())
        .filter(id__in=ids)
        .values_list("org_id", flat=True)
        .all()
    )
    return sorted(set(orgs))


async def _watch_orgs(selected_ids: Sequence[int]) -> list[int]:
    """The organizations of the selected watches, ascending."""
    ids = _ids(selected_ids)
    if not ids:
        return []
    orgs = (
        await MarketWatch.objects.using(get_db())
        .filter(id__in=ids)
        .values_list("org_id", flat=True)
        .all()
    )
    return sorted(set(orgs))


async def _cancel_orgs(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_CANCEL_ANY)
    if by is None:
        return _refused(PERM_CANCEL_ANY)
    orgs = await _bid_orgs(selected_ids)
    cancelled = 0
    for org_id in orgs:
        cancelled += await cancel_org_bids(
            org_id, "from the admin: cancel every bid", by=by, db=get_db()
        )
    return f"Cancelled {cancelled} bid(s) of {len(orgs)} organization(s)."


async def _suspend(request, orgs: Sequence[int], scope: BookSuspensionScope) -> str:
    by = await _operator(request, PERM_SUSPEND_ORG)
    if by is None:
        return _refused(PERM_SUSPEND_ORG)
    ended = 0
    for org_id in orgs:
        done = await suspend_org(
            org_id, scope, f"from the admin: suspend {scope.value}", by=by, db=get_db()
        )
        ended += done.ended
    return (
        f"Suspended {len(orgs)} organization(s) from the book's {scope.value}; "
        f"{ended} ended."
    )


async def _suspend_bids(config, request, selected_ids: Sequence[int]) -> str:
    return await _suspend(
        request, await _bid_orgs(selected_ids), BookSuspensionScope.BIDS
    )


async def _suspend_watches(config, request, selected_ids: Sequence[int]) -> str:
    return await _suspend(
        request, await _watch_orgs(selected_ids), BookSuspensionScope.WATCHES
    )


async def _refold(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_REPLAY)
    if by is None:
        return _refused(PERM_REPLAY)
    orgs = await _bid_orgs(selected_ids)
    for org_id in orgs:
        await refold_org(org_id, by=by, db=get_db())
    return f"The book folds every bid of {len(orgs)} organization(s) again."


async def _lift(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_SUSPEND_ORG)
    if by is None:
        return _refused(PERM_SUSPEND_ORG)
    db = get_db()
    ids = _ids(selected_ids)
    rows = (
        await BookSuspension.objects.using(db).filter(id__in=ids).all() if ids else []
    )
    lifted, idle = 0, 0
    for row in rows:
        try:
            await lift_org_suspension(
                row.org_id, row.scope, "from the admin: lift", by=by, db=db
            )
            lifted += 1
        except OperatorConflict:
            idle += 1
    return f"Lifted {lifted} suspension(s); {idle} were not in force."


async def _reverse(config, request, selected_ids: Sequence[int]) -> str:
    by = await _operator(request, PERM_MANAGE_CREDIT)
    if by is None:
        return _refused(PERM_MANAGE_CREDIT)
    db = get_db()
    ids = _ids(selected_ids)
    refs = (
        await Payment.objects.using(db)
        .filter(id__in=ids)
        .values_list("reference", flat=True)
        .all()
        if ids
        else []
    )
    reversed_, done = 0, 0
    for reference in refs:
        try:
            await reverse_payment(
                reference, by=by, reason="from the admin: reverse", db=db
            )
            reversed_ += 1
        except PaymentConflict, PaymentNotFound:
            done += 1
    return f"Reversed {reversed_} payment(s); {done} were reversed already."


BOOK_ADMIN_ACTIONS: frozendict[type, list[Action]] = frozendict(
    {
        Instrument: [
            Action(name="halt", label="Halt the book", handler=_halt, confirm=True),
            Action(
                name="resume", label="Resume the book", handler=_resume, confirm=True
            ),
            Action(name="verify", label="Replay and verify", handler=_verify),
        ],
        RestingBid: [
            Action(
                name="cancel", label="Cancel the bid", handler=_cancel, confirm=True
            ),
            Action(
                name="cancel_org",
                label="Cancel every bid of their organizations",
                handler=_cancel_orgs,
                confirm=True,
            ),
            Action(
                name="suspend_bids",
                label="Suspend their organizations from bidding",
                handler=_suspend_bids,
                confirm=True,
            ),
            Action(
                name="refold",
                label="Fold their organizations' bids again",
                handler=_refold,
            ),
        ],
        MarketWatch: [
            Action(
                name="suspend_watches",
                label="Suspend their organizations from watching",
                handler=_suspend_watches,
                confirm=True,
            ),
        ],
        BookSuspension: [
            Action(
                name="lift", label="Lift the suspension", handler=_lift, confirm=True
            ),
        ],
        Payment: [
            Action(
                name="reverse",
                label="Reverse the payment",
                handler=_reverse,
                confirm=True,
            ),
        ],
    }
)


def register_book_admin(admin: HyperAdmin) -> None:
    """Register the book's, credit's and spot's models on ``admin`` —
    read-only, their actions calling the verbs (module docstring)."""
    for model, columns, filters in _READ_ONLY:
        admin.register(
            model,
            list_display=columns,
            list_filter=filters,
            read_only=True,
            actions=BOOK_ADMIN_ACTIONS.get(model),
        )
