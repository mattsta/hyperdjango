"""A resting bid's terms as the accept's own pipeline reads them, and whether
its principal may still stand behind it.

A bid is a standing request that is never sent (the design's §4.2): what a
live request of the same organization, principal and shape would carry. So
there is no second reader of its terms — :func:`bid_body` is the request's
own ``provider`` object (the policy body the bid accepts, with its
``max_price``), :func:`bid_order` the
:class:`~services.marketplace.accept.RequestOrder` stages 1–7 are run for,
and :func:`fold_bid` folds its caps with the organization's, its app's, its
key's and every binding spend ceiling through
:func:`~services.marketplace.routing.routing_policy_for` — the one call
accept makes, so a bid above a cap is refused (403 ``bid_above_ceiling``)
exactly as a request would be.

**Standing** (:func:`standing`). A bid outlives the authority that placed
it unless something says otherwise: every judgement of a bid first asks
whether its principal could still send the request — the organization in
service; a key still active, unexpired and scoped to buy, its creator still
an active member; a member still active and holding the buying permission
(:data:`~services.marketplace.traffic.PERM_ACCEPT`) in the organization.
A bid whose principal cannot is cancelled by the platform, naming why. The
organization lifecycle signals (a key revoked, a member's roles changed or
membership ended, the organization taken out of service) ask the same
question at once (:mod:`services.marketplace.book_bids`).

The principal's ROLES are read here too (:func:`member_authority`): the
spend ceilings of those roles bind the bid, as they bind the principal's
requests. A bid is placed by a member or a member's key — never by a key
the organization owns (a service account's role would bind it by a rule
the book does not read): the verb refuses one by name, and a bid whose
principal has no member behind it does not stand.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import datetime

from hyperdjango.auth.permissions import PermissionChecker, permission_forms
from hyperdjango.database import Database
from hyperdjango.identity import has_scope, parse_scopes
from hyperdjango.immortal import pin_class
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.lifecycle import out_of_service
from hyperdjango.orgs.models import Membership, MembershipState
from hyperdjango.orgs.roles import org_role_set
from hyperdjango.tenantref import TenantKey
from services.marketplace.accept import RequestOrder
from services.marketplace.book_rows import InstrumentInfo
from services.marketplace.models import (
    BookSuspension,
    BookSuspensionScope,
    InstrumentClass,
    RestingBid,
)
from services.marketplace.routing import (
    ProviderPolicyBody,
    ResolvedRouting,
    parse_max_price,
    parse_policy,
    routing_policy_for,
)
from services.marketplace.traffic import PERM_ACCEPT


class Standing:
    """Why a bid's principal may no longer stand behind it — the reason a
    platform cancellation names."""

    ORG_OUT_OF_SERVICE = "org_out_of_service"
    KEY_REVOKED = "key_revoked"
    KEY_EXPIRED = "key_expired"
    KEY_UNSCOPED = "key_not_scoped_to_buy"
    CREATOR_GONE = "key_creator_gone"
    MEMBER_INACTIVE = "member_inactive"
    PERMISSION_LOST = "buying_permission_lost"
    BOOK_SUSPENDED = "book_suspended"


def bid_body(bid: RestingBid) -> ProviderPolicyBody:
    """The request's own ``provider`` object a bid carries: its policy body
    with its ``max_price`` (read strictly, as they were stored)."""
    body = parse_policy(bid.policy_body) if bid.policy_body else ProviderPolicyBody()
    if not bid.max_price:
        return body
    return replace(body, max_price=parse_max_price(bid.max_price))


def bid_order(
    bid: RestingBid, info: InstrumentInfo, roles: frozenset[str]
) -> RequestOrder:
    """The request stages 1–7 are run for: the bid's shape (RATE), or a
    reservation's (CAPACITY: no tokens — what it buys is seats, judged on
    the seat-hour price after the stages), under the bid's policy body and
    its principal's roles, in the instrument's currency."""
    capacity = info.kind is InstrumentClass.CAPACITY
    return RequestOrder(
        model=info.model,
        mode=info.mode,
        tier=info.tier,
        tokens_in=0 if capacity else bid.tokens_in,
        max_tokens_out=0
        if capacity or bid.max_tokens_out is None
        else bid.max_tokens_out,
        attributes=dict(bid.attributes),
        currency=info.currency,
        provider=bid_body(bid),
        used_parameters=tuple(bid.used_parameters),
        max_tokens_stated=capacity or bid.max_tokens_out is not None,
        roles=roles,
    )


async def fold_bid(
    bid: RestingBid, currency: str, roles: frozenset[str], db: Database
) -> ResolvedRouting:
    """The bid's caps folded as the live request's would be (module
    docstring) — refused by name as a request is
    (:class:`~services.marketplace.routing.RoutingPolicyRefused`)."""
    return await routing_policy_for(
        bid.org_id,
        bid.app_id,
        bid.key_id,
        bid_body(bid),
        tuple(bid.used_parameters),
        db,
        currency=currency,
        roles=roles,
    )


@dataclass(frozen=True, slots=True)
class MemberAuthority:
    """What one member may do in one organization now: whether the
    membership is active, the roles it holds and whether they carry the
    buying permission."""

    active: bool
    roles: frozenset[str]
    buys: bool


async def member_authority(org_id: int, user_id: int, db: Database) -> MemberAuthority:
    """One member's authority in one organization, read now — the same read
    a key's creator is admitted by."""
    membership = (
        await Membership.objects.using(db)
        .filter(user_id=user_id, org_id=org_id)
        .first()
    )
    org = TenantKey.org(org_id)
    scoped = await PermissionChecker(db).roles_and_scoped_permissions(
        user_id, permissions_in=org
    )
    return MemberAuthority(
        membership is not None and membership.state is MembershipState.ACTIVE,
        org_role_set(
            scoped.roles_by_scope.get(org, ()), scoped.roles_by_scope.get(None, ())
        ),
        PERM_ACCEPT in permission_forms(set(scoped.permissions)),
    )


@dataclass(frozen=True, slots=True)
class Standings:
    """What :func:`standing` found: why each bid whose principal may no
    longer stand behind it (by bid id; a bid absent stands), and the roles
    each member behind a bid holds now (by organization and user)."""

    reasons: Mapping[int, str]
    roles: Mapping[tuple[int, int], frozenset[str]]

    def roles_of(self, bid: RestingBid) -> frozenset[str]:
        if bid.user_id is None:
            return frozenset()
        return self.roles.get((bid.org_id, bid.user_id), frozenset())


@dataclass(frozen=True, slots=True)
class Principal:
    """Who placed a standing order or a watch: the organization, the member
    (``None`` for a key's, which names its creator), the key."""

    org_id: int
    user_id: int | None
    key_id: int | None


@dataclass(frozen=True, slots=True)
class PrincipalStandings:
    """What :func:`principal_standing` found: why each principal that may no
    longer stand behind what it placed may not (absent: it stands), and the
    roles each member behind one holds now (by organization and user)."""

    reasons: Mapping[Principal, str]
    roles: Mapping[tuple[int, int], frozenset[str]]


async def principal_standing(
    principals: Collection[Principal],
    at: datetime,
    db: Database,
    *,
    buying: bool,
) -> PrincipalStandings:
    """Whether each of ``principals`` may still stand behind what it placed
    (module docstring): the organization in service; a key active,
    unexpired and — when ``buying`` — scoped to buy, its creator an active
    member; a member active and — when ``buying`` — holding the buying
    permission; the organization not suspended from the book by the
    operator (its bids when ``buying``, its watches otherwise —
    :class:`~services.marketplace.models.BookSuspension`: the operator's
    sweep ends them at once, and this is its backstop). One rule for resting
    bids (``buying``) and market watches (a read: no buying permission
    asked). Each organization, key and member is read once."""
    if not principals:
        return PrincipalStandings({}, {})
    orgs = sorted({p.org_id for p in principals})
    out = await out_of_service(db, set(orgs))
    suspended = set(
        await BookSuspension.objects.using(db)
        .filter(
            org_id__in=orgs,
            scope=BookSuspensionScope.BIDS if buying else BookSuspensionScope.WATCHES,
        )
        .current(at)
        .values_list("org_id", flat=True)
        .all()
    )
    key_ids = sorted({p.key_id for p in principals if p.key_id is not None})
    keys = (
        {
            k.id: k
            for k in await OrgAPIKey.objects.using(db).filter(id__in=key_ids).all()
        }
        if key_ids
        else {}
    )
    members: dict[tuple[int, int], MemberAuthority] = {}

    async def member(org_id: int, user_id: int) -> MemberAuthority:
        found = members.get((org_id, user_id))
        if found is None:
            found = members[(org_id, user_id)] = await member_authority(
                org_id, user_id, db
            )
        return found

    reasons: dict[Principal, str] = {}
    for principal in principals:
        if principal.org_id in out:
            reasons[principal] = Standing.ORG_OUT_OF_SERVICE
            continue
        if principal.org_id in suspended:
            reasons[principal] = Standing.BOOK_SUSPENDED
            continue
        creator = principal.user_id
        if principal.key_id is not None:
            key = keys.get(principal.key_id)
            if key is None or not key.is_active:
                reasons[principal] = Standing.KEY_REVOKED
                continue
            if key.expires_at is not None and key.expires_at <= at:
                reasons[principal] = Standing.KEY_EXPIRED
                continue
            if buying and not has_scope(parse_scopes(key.scopes), PERM_ACCEPT):
                reasons[principal] = Standing.KEY_UNSCOPED
                continue
            if key.created_by_user_id is None:
                reasons[principal] = Standing.CREATOR_GONE
                continue
            creator = key.created_by_user_id
        if creator is None:
            reasons[principal] = Standing.CREATOR_GONE
            continue
        authority = await member(principal.org_id, creator)
        if not authority.active:
            reasons[principal] = Standing.MEMBER_INACTIVE
        elif buying and not authority.buys:
            reasons[principal] = Standing.PERMISSION_LOST
    return PrincipalStandings(
        reasons, {key: authority.roles for key, authority in members.items()}
    )


def principal_of(bid: RestingBid) -> Principal:
    return Principal(bid.org_id, bid.user_id, bid.key_id)


async def standing(bids: Sequence[RestingBid], at: datetime, db: Database) -> Standings:
    """Whether each of ``bids``' principals may still stand behind it — the
    one rule (:func:`principal_standing`), buying."""
    if not bids:
        return Standings({}, {})
    found = await principal_standing(
        {principal_of(bid) for bid in bids}, at, db, buying=True
    )
    return Standings(
        {
            bid.id: found.reasons[principal_of(bid)]
            for bid in bids
            if principal_of(bid) in found.reasons
        },
        found.roles,
    )


for _cls in (MemberAuthority, Standings, Principal, PrincipalStandings):
    pin_class(_cls)
