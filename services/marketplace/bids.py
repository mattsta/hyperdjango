"""Bids: how much a customer will pay, from every source that may say so.

A customer states the most it will pay — per request, per unit of a metric
("no more than $4 per million output tokens"), or both — through any of:

    source          form                                        who sets it
    organization    RoutingPolicy(ORG).body.max_price            routing.policy.set
    spend ceiling   SpendCeiling per role, key or app (RBAC)     billing.ceilings.set
    app / key       RoutingPolicy(APP / KEY).body.max_price      routing.policy.set
    request         body ``provider.max_price``, or headers      the caller
                    ``X-Max-Price-Request: 0.05``
                    ``X-Max-Price: tokens_out=0.000004,tokens_in=1/M_tokens``
                    ``X-Max-Price-Enforcement: route | cap``

ONE authority folds them: a bid is a price cap from one more source, and
:func:`~services.marketplace.routing.combine` folds every cap the same way —
the minimum, narrowing only (:mod:`services.marketplace.routing`). A spend
ceiling is folded after the stored policies and before the request: it
lowers what the organization's, the app's and the key's policies state and
never refuses them; a request stating more than the cap in force — the
organization's default or a ceiling of its principal — is refused 403
``bid_above_ceiling``, naming the cap and its source. There is no second
mechanism: the stages that decide with the bid (candidates stage 7), explain
and the snapshot read the one effective policy.

**Headers** are read strictly (:func:`header_bid`): an amount is a plain
non-negative decimal (digits, at most one point — no sign, exponent, space
or separator); ``X-Max-Price`` lists ``metric=amount`` pairs, comma-separated,
each amount per the metric adapter's reporting unit or per the unit named
after a slash (``tokens_out=4/M_tokens``), converted exactly into the
metric's canonical unit (U1, ``hyperdjango.units``). A malformed header, an
unknown metric or unit, a metric named twice, a header past
:data:`MAX_BID_HEADER` characters — each a 400 naming it, never ignored.
Headers and the body's ``provider.max_price`` are one source (the request):
stated together, each cap is the lower (:meth:`MaxPrice.lowered`).

**Spend ceilings** (:func:`set_ceiling`, :func:`clear_ceiling`) are frozen
interval ledgers per ``(org, role | key | app)``: a change is a new interval,
and every write raises the organization's routing generation in its
transaction, so every process re-reads the organization's table at its next
request (the ceilings live in the same per-organization table as its
policies, :func:`~services.marketplace.routing.policy_table`). A principal's
roles are bound together by the most they grant (a cap only where every one
of its ceilinged roles states one, at the highest amount) — only the roles
that have a ceiling count.

Bids are in the buyer's currency — the currency the request is billed in
(an amount in one currency is never compared with a price in another). A
spend ceiling names its currency (part of its key): only the ceilings of the
request's currency fold, and a principal some ceiling binds in any currency
is refused a request in a currency none of its binding ceilings names (403
``bid_above_ceiling: currency:<source>`` — fail closed, never unbounded).

Usage:
    bid = header_bid(request.headers)
    order_policy = with_header_bid(parse_policy(body.provider), bid)
    await set_ceiling(org, CeilingScope.ROLE, "buyer", 0, parse_max_price(raw), by=u, db=db)
"""

import re
from collections.abc import Mapping
from dataclasses import dataclass, replace
from decimal import Decimal, InvalidOperation

from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.immortal_compat import immortal
from hyperdjango.locks import locked_key
from hyperdjango.metrics_catalog import METRICS
from hyperdjango.orgs.keys import OrgAPIKey
from hyperdjango.orgs.roles import org_role
from hyperdjango.types import JSONValue
from services.marketplace.market import billing_currency
from services.marketplace.models import (
    BidEnforcement,
    CeilingScope,
    ClientApp,
    ClientAppState,
    SpendCeiling,
)
from services.marketplace.routing import (
    MAX_PRICED_METRICS,
    ROUTING_WATCH,
    MaxPrice,
    PolicyBodyRefused,
    PolicyCodeUnknown,
    PolicyScopeNotFound,
    ProviderPolicyBody,
    per_unit_price,
)

BID_REQUEST_HEADER = "x-max-price-request"
"""The request header of a per-request bid: one amount."""

BID_UNIT_HEADER = "x-max-price"
"""The request header of per-unit bids: ``metric=amount[/unit]`` pairs."""

BID_ENFORCEMENT_HEADER = "x-max-price-enforcement"
"""The request header of how a per-request bid is enforced: ``route`` or
``cap``."""

MAX_BID_HEADER = 1024
"""The longest bid header read — sixteen pairs of the longest metric code,
amount and unit fit well within it."""

MAX_AMOUNT_DIGITS = 30
"""Digits an amount may carry, before and after its point together."""

_AMOUNT = immortal(re.compile(r"(?:0|[1-9][0-9]*)(?:\.[0-9]+)?\Z"))
_METRIC = immortal(re.compile(r"[a-z][a-z0-9_]{0,63}\Z"))
_UNIT = immortal(re.compile(r"[A-Za-z][A-Za-z0-9_]{0,31}\Z"))


def _refuse(header: str, message: str) -> PolicyBodyRefused:
    return PolicyBodyRefused(f"{header}: {message}", {"policy": [header]})


def strict_amount(header: str, raw: str) -> Decimal:
    """``raw`` as an exact non-negative amount: digits with at most one
    point, nothing else — refused by ``header`` otherwise."""
    if not _AMOUNT.match(raw) or len(raw.replace(".", "")) > MAX_AMOUNT_DIGITS:
        raise _refuse(
            header,
            f"{raw[:40]!r} is not a plain decimal amount (digits and one point, "
            f"at most {MAX_AMOUNT_DIGITS} digits)",
        )
    try:
        return Decimal(raw)
    except InvalidOperation:
        raise _refuse(header, f"{raw[:40]!r} is not a decimal amount") from None


def _header(headers: Mapping[str, str], name: str) -> str | None:
    raw = headers.get(name)
    if raw is None:
        return None
    if len(raw) > MAX_BID_HEADER:
        raise _refuse(name, f"at most {MAX_BID_HEADER} characters")
    return raw


def unit_bids(raw: str) -> tuple[tuple[str, Decimal], ...]:
    """An ``X-Max-Price`` value: per metric, the amount per canonical unit.
    Each pair ``metric=amount`` is per the metric adapter's reporting unit;
    ``metric=amount/unit`` per ``unit`` (a registered unit of the metric's
    dimension) — both converted exactly."""
    found: dict[str, Decimal] = {}
    pairs = raw.split(",")
    if len(pairs) > MAX_PRICED_METRICS:
        raise _refuse(BID_UNIT_HEADER, f"at most {MAX_PRICED_METRICS} metrics")
    for pair in pairs:
        item = pair.strip(" \t")
        code, sep, value = item.partition("=")
        if not sep or not _METRIC.match(code):
            raise _refuse(BID_UNIT_HEADER, f"{item[:40]!r} is not metric=amount[/unit]")
        amount_text, slash, unit = value.partition("/")
        if slash and not _UNIT.match(unit):
            raise _refuse(BID_UNIT_HEADER, f"{unit[:40]!r} is not a unit code")
        adapter = METRICS.get(code)
        if adapter is None:
            raise PolicyCodeUnknown(
                f"{BID_UNIT_HEADER}: {code!r} is not a metric of the catalog",
                {"unknown_codes": [code]},
            )
        if code in found:
            raise _refuse(BID_UNIT_HEADER, f"{code} is stated twice")
        amount = strict_amount(BID_UNIT_HEADER, amount_text)
        found[code] = per_unit_price(
            f"{BID_UNIT_HEADER}.{code}", code, amount, unit if slash else adapter.unit
        )
    return tuple(sorted(found.items()))


def header_bid(headers: Mapping[str, str]) -> MaxPrice | None:
    """The bid a request's headers state (``None``: none), read strictly —
    see the module docstring."""
    request_raw = _header(headers, BID_REQUEST_HEADER)
    unit_raw = _header(headers, BID_UNIT_HEADER)
    enforcement_raw = _header(headers, BID_ENFORCEMENT_HEADER)
    if request_raw is None and unit_raw is None and enforcement_raw is None:
        return None
    request = (
        None
        if request_raw is None
        else strict_amount(BID_REQUEST_HEADER, request_raw.strip(" \t"))
    )
    per_unit = () if unit_raw is None else unit_bids(unit_raw)
    enforcement: BidEnforcement | None = None
    if enforcement_raw is not None:
        try:
            enforcement = BidEnforcement(enforcement_raw.strip(" \t"))
        except ValueError:
            raise _refuse(BID_ENFORCEMENT_HEADER, "route or cap") from None
    return MaxPrice(per_unit, request, enforcement)


def with_header_bid(
    body: ProviderPolicyBody | None, bid: MaxPrice | None
) -> ProviderPolicyBody | None:
    """The request's own policy with its headers' bid folded in — one source
    (the request), each cap the lower of the two statements."""
    if bid is None:
        return body
    if body is None:
        return ProviderPolicyBody(max_price=bid)
    held = body.max_price
    return replace(body, max_price=bid if held is None else held.lowered(bid))


# ── Spend ceilings ───────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class CeilingScopeRef:
    """Whom a ceiling binds: a role by name, or a key's or app's id."""

    scope: CeilingScope
    role: str = ""
    ref: int = 0


async def _check_scope(org_id: int, where: CeilingScopeRef, db: Database) -> None:
    """Refuse a role the organization cannot grant (400), and a key or app
    it does not have (404)."""
    match where.scope:
        case CeilingScope.ROLE:
            if org_role(where.role) is None:
                raise PolicyBodyRefused(
                    f"{where.role!r} is not an organization role",
                    {"role": [where.role]},
                )
        case CeilingScope.KEY:
            key = (
                await OrgAPIKey.objects.using(db)
                .filter(id=where.ref, org_id=org_id)
                .first()
            )
            if key is None:
                raise PolicyScopeNotFound(f"key {where.ref} does not exist")
        case CeilingScope.APP:
            app = (
                await ClientApp.objects.using(db)
                .filter(id=where.ref, org_id=org_id, state=ClientAppState.ACTIVE)
                .first()
            )
            if app is None:
                raise PolicyScopeNotFound(f"client app {where.ref} does not exist")


def _key(org_id: int, where: CeilingScopeRef, currency: str) -> dict[str, str | int]:
    return {
        "org_id": org_id,
        "scope": where.scope.value,
        "role": where.role,
        "scope_ref": where.ref,
        "currency": currency,
    }


async def _lock_ceiling(
    org_id: int, where: CeilingScopeRef, currency: str, db: Database
) -> None:
    """Take the ceiling ledger's key for ``where`` in ``currency``, in
    ``db``'s transaction."""
    await locked_key(
        db,
        SpendCeiling._meta.table,
        org_id,
        where.scope.value,
        where.role,
        where.ref,
        currency,
    )


async def set_ceiling(
    org_id: int,
    where: CeilingScopeRef,
    price: MaxPrice,
    *,
    currency: str,
    by: int | None,
    db: Database,
) -> SpendCeiling:
    """Put ``price`` — amounts in ``currency`` — in force as ``org_id``'s
    spend ceiling for ``where`` in that currency from now on (the previous
    interval, if any, ends here), raising the organization's routing
    generation in the same transaction. Refused before anything is written:
    an unknown role (400), a key or app of another organization (404), a
    ceiling that states no cap (400), a currency the marketplace does not
    price in (400), a ``max_price`` naming another currency than
    ``currency`` (400 — the row's currency is the one authority; the
    stored price names none)."""
    currency = billing_currency(currency)
    if not price.per_unit and price.request is None:
        raise PolicyBodyRefused(
            "a spend ceiling states a per-request or a per-unit cap",
            {"max_price": ["max_price"]},
        )
    if price.currency is not None and price.currency != currency:
        raise PolicyBodyRefused(
            f"max_price.currency: the ceiling is in {currency}, its max_price "
            f"names {price.currency}",
            {"max_price": ["max_price.currency"]},
        )
    price = replace(price, currency=None)
    await _check_scope(org_id, where, db)
    async with db.transaction():
        await _lock_ceiling(org_id, where, currency, db)
        # The ledger's held instant once the key is held: the clock the
        # ledger is judged by (every reader's current() reads utc_now()),
        # never before the key's latest recorded write.
        now = await SpendCeiling.held_now(_key(org_id, where, currency), db=db)
        generation = await ROUTING_WATCH.raise_in(db, org_id)
        return await SpendCeiling.replace_held(
            _key(org_id, where, currency),
            now=now,
            valid_until=None,
            by=by,
            reason="set",
            db=db,
            max_price=price.to_json(),
            set_by=by,
            generation=generation,
        )


async def clear_ceiling(
    org_id: int,
    where: CeilingScopeRef,
    *,
    currency: str,
    by: int | None,
    db: Database,
) -> SpendCeiling | None:
    """End ``org_id``'s spend ceiling for ``where`` in ``currency`` now; the
    ended interval, or ``None`` when none was in force."""
    currency = billing_currency(currency)
    await _check_scope(org_id, where, db)
    async with db.transaction():
        await _lock_ceiling(org_id, where, currency, db)
        now = await SpendCeiling.held_now(_key(org_id, where, currency), db=db)
        current = (
            await SpendCeiling.objects.using(db)
            .filter(
                org_id=org_id,
                scope=where.scope,
                role=where.role,
                scope_ref=where.ref,
                currency=currency,
            )
            .current(now)
            .first()
        )
        if current is None:
            return None
        await ROUTING_WATCH.raise_in(db, org_id)
        return await SpendCeiling.close(
            _key(org_id, where, currency), at=now, by=by, reason="cleared", db=db
        )


def ceiling_json(row: SpendCeiling) -> dict[str, JSONValue]:
    """A ceiling as its organization reads it."""
    return {
        "id": row.id,
        "scope": row.scope.value,
        "role": row.role or None,
        "scope_ref": row.scope_ref or None,
        "currency": row.currency,
        "max_price": dict(row.max_price),
        "valid_from": row.valid_from.isoformat(),
        "generation": row.generation,
    }


pin_class(CeilingScopeRef)
