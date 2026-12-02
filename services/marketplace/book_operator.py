"""The operator's verbs over the order book (the design's §9).

Every verb is a platform permission's (held by the superuser, by no
organization role — :data:`PERM_HALT`, :data:`PERM_CANCEL_ANY`,
:data:`PERM_REPLAY`, :data:`PERM_SUSPEND_ORG`), takes the lock the writers
it governs take, and is audited (:func:`hyperdjango.audit.record_activity`,
verb ``book.<verb>``, actor the operator, the reason in its detail) — in
its own transaction for a halt, a resumption, a lift and a re-fold; once
its bids or watches are ended (each in its instrument's transaction, each a
``bid_cancelled`` event naming the operator) for a cancel or a
suspension:

* **halt / resume an instrument** (:func:`halt`, :func:`resume`) — a
  :class:`~services.marketplace.models.BookHalt` interval under the
  instrument's lock: while it holds no bid opens there (409
  ``book_halted``) and the book job neither judges nor fills its bids; its
  asks are still computed and its bids may still be cancelled. Resuming
  has every resting bid judged again at the next step (the job woken).
* **cancel any bid** (:func:`cancel_any`) and **every bid of an
  organization** (:func:`cancel_org_bids`) — ``bid_cancelled`` events with
  the actor ``operator:<id>`` and the operator's reason, FIRM holds
  released.
* **suspend an organization from the book** (:func:`suspend_org`), per
  scope — ``bids``: a :class:`~services.marketplace.models.BookSuspension`
  taken under the organization's bid lock (the one a bid's opening takes
  after its instrument's), then every resting bid of it cancelled; no bid of
  it opens until lifted (403 ``book_suspended``); ``watches``: the same over
  its market watches under its watch lock. :func:`lift_org_suspension` ends
  it.
* **replay and verify** (:func:`verify`) — the instrument's book rebuilt
  from its checkpoint and events and compared with its snapshot (fills
  included).
* **re-fold an organization's bids** (:func:`refold_org`) — its routing
  generation raised, so the book job folds every bid of it again through
  its policies and ceilings at its next pass.

Reads: :func:`instruments` (every book, its seq and instant, its halt) and
:func:`operator_bids` (bids of any organization, exact).
"""

from dataclasses import dataclass
from datetime import datetime

from hyperdjango.audit import Actor, ActorVia, EntityRef, record_activity
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.telemetry.metrics import CounterVec
from hyperdjango.types import JSONValue
from services.marketplace.book import BOOK_NS, ReplayCheck, rejudge_all, verify_replay
from services.marketplace.book_bids import (
    BidNotFound,
    bid_json,
    cancel_as_operator,
    cancel_by_platform,
    resting_bids,
)
from services.marketplace.book_controls import halt_in_force, suspension_in_force
from services.marketplace.book_watch import WATCH_ORG_NS, end_org_watches
from services.marketplace.models import (
    BidStanding,
    BidState,
    BookHalt,
    BookSnapshot,
    BookSuspension,
    BookSuspensionScope,
    Instrument,
    RestingBid,
)
from services.marketplace.routing import ROUTING_WATCH

PERM_HALT = "book.halt"
"""The platform permission halting and resuming a book requires."""
PERM_CANCEL_ANY = "book.cancel_any"
"""The platform permission cancelling any organization's bids requires."""
PERM_REPLAY = "book.replay"
"""The platform permission replay-and-verify and a forced re-fold require."""
PERM_SUSPEND_ORG = "book.suspend_org"
"""The platform permission suspending an organization from the book requires."""

REASON_MAX = 200
OPERATOR_BIDS_MAX = 500
"""The most bids one operator read returns (newest first)."""

BOOK_OPERATOR_ACTIONS = CounterVec(
    "hyperdjango_marketplace_book_operator_actions_total",
    "The operator's verbs over the order book, by verb",
    ["verb"],
)


class OperatorRefused(ValueError):
    """An operator verb that does not apply as asked (400)."""


class OperatorConflict(ValueError):
    """An operator verb over a state that is not the one it changes (409):
    resuming a book that is not halted, lifting a suspension not in force."""


register_exception_status(OperatorRefused, 400, safe_detail=True)
register_exception_status(OperatorConflict, 409, safe_detail=True)


def operator_actor(by: int) -> str:
    """How a bid or watch the operator ended names who ended it."""
    return f"operator:{by}"


def _reason(reason: str) -> str:
    text = reason.strip()
    if not text:
        raise OperatorRefused("an operator verb states its reason")
    return text[:REASON_MAX]


async def _audit(
    verb: str,
    kind: str,
    subject: int,
    by: int,
    detail: dict[str, JSONValue],
) -> None:
    """The operator's verb recorded — always in the transaction of the
    mutation it names, so neither commits without the other."""
    await record_activity(
        f"book.{verb}",
        EntityRef(kind, subject),
        actor=Actor(id=by, via=ActorVia.SESSION),
        detail=detail,
    )


async def _instrument(instrument_id: int, db: Database) -> Instrument:
    found = await Instrument.objects.using(db).filter(id=instrument_id).first()
    if found is None:
        raise BidNotFound(f"instrument {instrument_id} does not exist")
    return found


# ── Halt ─────────────────────────────────────────────────────────────────────


async def halt(instrument_id: int, reason: str, *, by: int, db: Database) -> BookHalt:
    """Halt ``instrument_id``'s book from now (module docstring). Halting a
    halted book answers the halt in force (nothing written)."""
    why = _reason(reason)
    await _instrument(instrument_id, db)
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, instrument_id)
        held = await halt_in_force(instrument_id, at, db)
        if held is not None:
            return held
        halted = await BookHalt.open(
            {"instrument_id": instrument_id},
            valid_from=at,
            valid_until=None,
            db=db,
            set_by=by,
            set_reason=why,
        )
        await _audit("halt", "instrument", instrument_id, by, {"reason": why})
    BOOK_OPERATOR_ACTIONS.inc_tuple(("halt",))
    return halted


async def resume(instrument_id: int, reason: str, *, by: int, db: Database) -> BookHalt:
    """End ``instrument_id``'s halt now; every resting bid is judged again at
    the book's next step. 409 when it is not halted."""
    why = _reason(reason)
    async with db.transaction():
        at = await locked_key(db, BOOK_NS, instrument_id)
        ended = await BookHalt.close(
            {"instrument_id": instrument_id}, at=at, by=by, reason=why, db=db
        )
        if ended is None:
            raise OperatorConflict(f"instrument {instrument_id}'s book is not halted")
        await rejudge_all(instrument_id, db)
        await _audit("resume", "instrument", instrument_id, by, {"reason": why})
    BOOK_OPERATOR_ACTIONS.inc_tuple(("resume",))
    return ended


# ── Cancels ──────────────────────────────────────────────────────────────────


async def cancel_any(uid: str, reason: str, *, by: int, db: Database) -> BidStanding:
    """Cancel the bid ``uid`` of any organization. 404 / 409 as the bid's
    own cancel."""
    why = _reason(reason)

    async def audit(bid: RestingBid) -> None:
        await _audit("cancel", "bid", bid.id, by, {"uid": uid, "reason": why})

    state = await cancel_as_operator(
        uid, db, actor=operator_actor(by), reason=why, audit=audit
    )
    BOOK_OPERATOR_ACTIONS.inc_tuple(("cancel",))
    return state


async def cancel_org_bids(org_id: int, reason: str, *, by: int, db: Database) -> int:
    """Cancel every resting bid of ``org_id``, each instrument's share
    audited in its transaction (one entry naming none when there were none
    to cancel). How many were cancelled."""
    why = _reason(reason)

    async def audit(instrument_id: int, cancelled: int) -> None:
        await _audit(
            "cancel_org",
            "org",
            org_id,
            by,
            {"reason": why, "instrument_id": instrument_id, "cancelled": cancelled},
        )

    bids = await resting_bids(org_id, db)
    cancelled = await cancel_by_platform(
        bids,
        {bid.id: why for bid in bids},
        db,
        actor=operator_actor(by),
        audit=audit,
    )
    if not cancelled:
        async with db.transaction():
            await _audit(
                "cancel_org", "org", org_id, by, {"reason": why, "cancelled": 0}
            )
    BOOK_OPERATOR_ACTIONS.inc_tuple(("cancel_org",))
    return cancelled


# ── Suspensions ──────────────────────────────────────────────────────────────


def _scope_lock(scope: BookSuspensionScope) -> tuple[str, ...]:
    """The lock a scope's openings take after their instrument's: a bid's
    (``BOOK_NS``, ``org``, id), a watch's (``WATCH_ORG_NS``, id)."""
    return (BOOK_NS, "org") if scope is BookSuspensionScope.BIDS else (WATCH_ORG_NS,)


@dataclass(frozen=True, slots=True)
class Suspended:
    """A suspension as the verb left it: the row and how many bids or
    watches it ended."""

    suspension: BookSuspension
    ended: int


async def suspend_org(
    org_id: int,
    scope: BookSuspensionScope,
    reason: str,
    *,
    by: int,
    db: Database,
) -> Suspended:
    """Suspend ``org_id`` from the book's ``scope`` from now (module
    docstring): the suspension committed under the lock the scope's
    openings take — so no opening after it commits can miss it — then every
    resting bid (or live watch) of it ended. Suspending a suspended scope
    answers the one in force (nothing more ended). The suspension is audited
    in its transaction; each instrument's share of what it ended, in that
    instrument's."""
    why = _reason(reason)
    namespace, *prefix = _scope_lock(scope)
    async with db.transaction():
        at = await locked_key(db, namespace, *prefix, org_id)
        held = await suspension_in_force(org_id, scope, at, db)
        if held is not None:
            return Suspended(held, 0)
        suspension = await BookSuspension.open(
            {"org_id": org_id, "scope": scope},
            valid_from=at,
            valid_until=None,
            db=db,
            set_by=by,
            set_reason=why,
        )
        await _audit(
            "suspend", "org", org_id, by, {"scope": scope.value, "reason": why}
        )
    actor = operator_actor(by)

    async def audit(instrument_id: int, ended: int) -> None:
        await _audit(
            "suspend_end",
            "org",
            org_id,
            by,
            {"scope": scope.value, "instrument_id": instrument_id, "ended": ended},
        )

    if scope is BookSuspensionScope.BIDS:
        bids = await resting_bids(org_id, db)
        ended = await cancel_by_platform(
            bids,
            {bid.id: f"suspended: {why}"[:REASON_MAX] for bid in bids},
            db,
            actor=actor,
            audit=audit,
        )
    else:
        ended = await end_org_watches(org_id, db, actor=actor, audit=audit)
    BOOK_OPERATOR_ACTIONS.inc_tuple(("suspend",))
    return Suspended(suspension, ended)


async def lift_org_suspension(
    org_id: int,
    scope: BookSuspensionScope,
    reason: str,
    *,
    by: int,
    db: Database,
) -> BookSuspension:
    """End ``org_id``'s suspension from the book's ``scope`` now. 409 when
    none is in force."""
    why = _reason(reason)
    namespace, *prefix = _scope_lock(scope)
    async with db.transaction():
        at = await locked_key(db, namespace, *prefix, org_id)
        ended = await BookSuspension.close(
            {"org_id": org_id, "scope": scope}, at=at, by=by, reason=why, db=db
        )
        if ended is None:
            raise OperatorConflict(
                f"organization {org_id} is not suspended from the book's {scope.value}"
            )
        await _audit("lift", "org", org_id, by, {"scope": scope.value, "reason": why})
    BOOK_OPERATOR_ACTIONS.inc_tuple(("lift",))
    return ended


# ── Replay, re-fold ──────────────────────────────────────────────────────────


async def verify(instrument_id: int, *, by: int, db: Database) -> ReplayCheck:
    """Rebuild ``instrument_id``'s book from its log and compare it with its
    snapshot, its bids' states and its fills' reservations — from the oldest
    checkpoint whose events are all kept (every fill and cancel since)."""
    await _instrument(instrument_id, db)
    found = await verify_replay(instrument_id, db, whole=True)
    async with db.transaction():
        await _audit(
            "verify",
            "instrument",
            instrument_id,
            by,
            {"gapless": found.gapless, "equal": found.equal, "seq": found.snapshot_seq},
        )
    BOOK_OPERATOR_ACTIONS.inc_tuple(("verify",))
    return found


async def refold_org(org_id: int, *, by: int, db: Database) -> None:
    """Have the book job fold every bid of ``org_id`` again at its next pass
    (its routing generation raised, last in the transaction)."""
    async with db.transaction():
        await _audit("refold", "org", org_id, by, {})
        await ROUTING_WATCH.raise_in(db, org_id)
    BOOK_OPERATOR_ACTIONS.inc_tuple(("refold",))


# ── Reads ────────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class InstrumentView:
    """One book as the operator lists it."""

    instrument: Instrument
    snapshot: BookSnapshot | None
    halt: BookHalt | None

    def to_json(self) -> dict[str, JSONValue]:
        i, s, h = self.instrument, self.snapshot, self.halt
        return {
            "id": i.id,
            "model_id": i.model_id,
            "mode_id": i.mode_id,
            "tier_id": i.tier_id,
            "currency": i.currency,
            "class": i.kind.value,
            "term_hours": i.term_hours,
            "seq": None if s is None else s.seq,
            "at": None if s is None else s.at.isoformat(),
            "next_change_at": None
            if s is None or s.next_change_at is None
            else s.next_change_at.isoformat(),
            "halted": None
            if h is None
            else {
                "since": h.valid_from.isoformat(),
                "by": h.set_by,
                "reason": h.set_reason,
            },
        }


async def instruments(db: Database) -> list[InstrumentView]:
    """Every book, by id: its snapshot's seq and instant, its halt now."""
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    books = await Instrument.objects.using(db).order_by("id").all()
    snapshots = {s.instrument_id: s for s in await BookSnapshot.objects.using(db).all()}
    halts = {
        h.instrument_id: h for h in await BookHalt.objects.using(db).current(now).all()
    }
    return [InstrumentView(i, snapshots.get(i.id), halts.get(i.id)) for i in books]


async def operator_bids(
    db: Database,
    *,
    org_id: int | None = None,
    instrument_id: int | None = None,
    state: BidState | None = None,
    limit: int = OPERATOR_BIDS_MAX,
) -> list[dict[str, JSONValue]]:
    """Bids of any organization (exact), newest first, narrowed by
    organization, instrument and state; at most ``limit``."""
    states = BidStanding.objects.using(db)
    if org_id is not None:
        states = states.filter(org_id=org_id)
    if instrument_id is not None:
        states = states.filter(instrument_id=instrument_id)
    if state is not None:
        states = states.filter(state=state)
    found = await states.order_by("-bid_id").limit(min(limit, OPERATOR_BIDS_MAX)).all()
    if not found:
        return []
    bids = {
        b.id: b
        for b in await RestingBid.objects.using(db)
        .filter(id__in=sorted(s.bid_id for s in found))
        .all()
    }
    now: datetime = await db.query_val("SELECT clock_timestamp()")
    # ``row_id``: the bid's row in the admin (whose actions select rows).
    return [
        {
            **bid_json(bids[s.bid_id], s, None, now),
            "org_id": s.org_id,
            "row_id": s.bid_id,
        }
        for s in found
    ]


def suspension_json(suspension: BookSuspension) -> dict[str, JSONValue]:
    return {
        "org_id": suspension.org_id,
        "scope": suspension.scope.value,
        "since": suspension.valid_from.isoformat(),
        "until": None
        if suspension.valid_until is None
        else suspension.valid_until.isoformat(),
        "set_by": suspension.set_by,
        "reason": suspension.set_reason,
        "ended_by": suspension.ended_by,
        "end_reason": suspension.reason,
    }


def halt_json(halt: BookHalt) -> dict[str, JSONValue]:
    return {
        "instrument_id": halt.instrument_id,
        "since": halt.valid_from.isoformat(),
        "until": None if halt.valid_until is None else halt.valid_until.isoformat(),
        "set_by": halt.set_by,
        "reason": halt.set_reason,
        "ended_by": halt.ended_by,
        "end_reason": halt.reason,
    }


def replay_json(found: ReplayCheck) -> dict[str, JSONValue]:
    return {
        "instrument_id": found.instrument_id,
        "checkpoint_seq": found.checkpoint_seq,
        "folded": found.folded,
        "snapshot_seq": found.snapshot_seq,
        "gapless": found.gapless,
        "equal": found.equal,
        "bids_checked": found.bids_checked,
        "bids_equal": found.bids_equal,
        "fills_checked": found.fills_checked,
        "fills_equal": found.fills_equal,
        "consistent": found.consistent,
    }


for _cls in (Suspended, InstrumentView):
    pin_class(_cls)
