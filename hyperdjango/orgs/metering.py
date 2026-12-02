"""Metering for organizations: account identity, provisioning and rollup.

This module is the single definition of what a metering account id means for
an organization. Three shapes exist and nothing else may build them, each a
length-prefixed join (:func:`hyperdjango.keybuilder.injective_join`) of its
components:

- ``("org", org_id)`` — the organization, the account quotas and reports hang
  from
- ``("user", user_id, "org", org_id)`` — one member's usage inside one
  organization, parented to that organization's account
- ``("user", user_id)`` — a user that belongs to no organization

The builders themselves live in :mod:`hyperdjango.metering` and are re-exported
here. Core metering resolves the account for every request and must not import
an opt-in package, so keeping the formats in the core module is what gives the
platform exactly one definition with the dependency running one way only
(``orgs`` → ``metering``, never back).

The parent link is the whole point: a member account's parent is its
organization's account, so ``MeterEngine.query_hierarchy`` sums every member's
usage into the organization total and ``MeterEngine.check_quota`` lets an
organization-level quota bind a member's request.

Usage:
    from hyperdjango.orgs.metering import (
        member_account,
        org_account,
        org_usage,
        provision_member_account,
        provision_org_account,
    )

    await provision_org_account(org.id, display_name=org.name)
    await provision_member_account(user.id, org.id, display_name=user.username)
    await engine.set_quota(org_account(org.id), "http_requests",
                           "requests", "monthly", 10_000, action="reject")

    total = await org_usage(engine, org.id, "http_requests", "requests",
                            "monthly", start, end)
"""

import sys
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.keybuilder import injective_split
from hyperdjango.limits import max_limit
from hyperdjango.metering import (
    AccountType,
    AggregateResult,
    DimensionSpec,
    MeterAccount,
    MeterEngine,
    bump_metering_generation,
    member_account,
    org_account,
    resolve_account,
    user_account,
)
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs.models import Organization
from hyperdjango.write_authority import authority_objects, extend_write_authority

# This module is one of the meter-account table's declared writers
# (MeterAccount.Meta.write_authority); its set-based writes carry that.
_ACCOUNT_WRITER = sys.modules[__name__]

# ── Meter definitions ─────────────────────────────────────────────────────

HTTP_REQUESTS_METER = "http_requests"
"""The meter the installed metering middleware records every request against."""

HTTP_REQUESTS_DIMENSIONS = (DimensionSpec("requests", "counter", "requests", "sum"),)
"""The dimensions of :data:`HTTP_REQUESTS_METER`."""

HTTP_REQUESTS_DESCRIPTION = "Requests served, per organization account"


async def ensure_org_meters(engine: MeterEngine) -> None:
    """Declare the meters the organization layer records and caps against.

    The installer declares them from its startup hook, which covers a running
    server and nothing else. A seed, a migration, a management command or a
    test binds a plan without ever starting one, and a metered
    :class:`~hyperdjango.orgs.plans.Limit` cannot be projected onto a meter that
    does not exist — so every such caller runs this first::

        await engine.ensure_tables()
        await ensure_org_meters(engine)
        await set_plan(org.id, "pro", plans, engine=engine)

    Idempotent, and safe to call on an engine whose meters an application
    already redefined with extra dimensions: ``define_meter`` upserts the meter
    and each dimension by name, so a redefinition is preserved rather than
    reverted (the dimensions declared here are re-asserted, nothing is dropped).
    """
    await engine.define_meter(
        HTTP_REQUESTS_METER,
        list(HTTP_REQUESTS_DIMENSIONS),
        description=HTTP_REQUESTS_DESCRIPTION,
    )


# ── Account identity ──────────────────────────────────────────────────────


@dataclass(slots=True, frozen=True)
class AccountRef:
    """A parsed account id: which identity a usage row belongs to.

    Attributes:
        kind: ``"org"``, ``"member"`` or ``"user"``.
        org_id: The organization, or None for a user with no organization.
        user_id: The user, or None for an organization's own account.
    """

    kind: str
    org_id: int | None
    user_id: int | None


def parse_account(account_id: str) -> AccountRef:
    """Turn an account id back into the identity that produced it.

    The inverse of :func:`org_account`, :func:`member_account` and
    :func:`user_account`, and the only parser of these strings: a per-member
    usage breakdown keyed by user id goes through here rather than slicing the
    string at its call site. The components come back through
    :func:`hyperdjango.keybuilder.injective_split`, the inverse of the join the
    builders use, so the decoding cannot drift from the encoding.

    Raises:
        ValueError: The string is not one of the three shapes this module
            builds. Unknown account ids are refused rather than guessed at, so
            a caller can never mistake a foreign account for a member of an
            organization.
    """
    try:
        parts = injective_split(account_id)
    except ValueError as exc:
        raise ValueError(f"Not an organization account id: {account_id!r}") from exc
    match parts:
        case ["org", org]:
            return AccountRef("org", _as_id(org, account_id), None)
        case ["user", user, "org", org]:
            return AccountRef(
                "member", _as_id(org, account_id), _as_id(user, account_id)
            )
        case ["user", user]:
            return AccountRef("user", None, _as_id(user, account_id))
    raise ValueError(f"Not an organization account id: {account_id!r}")


def _as_id(text: str, account_id: str) -> int:
    """Parse one id segment, refusing anything but the form ``org_account``
    writes: ASCII digits, no leading zero, within the id range.

    ``str.isdigit`` alone admits ``'٣'`` (read by ``int()`` as 3), so the
    account ``org:٣`` parsed as organization 3's — two different strings, one
    account — and a zero-padded ``org:007`` did the same. Only the one
    spelling this module produces parses, so the parse is injective.
    """
    if (
        not text.isascii()
        or not text.isdigit()
        or (len(text) > 1 and text[0] == "0")
        or len(text) > _MAX_ID_DIGITS
    ):
        raise ValueError(f"Not an organization account id: {account_id!r}")
    value = int(text)
    if value > _ORG_ID_MAX:
        raise ValueError(f"Not an organization account id: {account_id!r}")
    return value


#: The largest id the organization table's key holds, and its digits.
_ORG_ID_MAX = row_id_ceiling(Organization)
_MAX_ID_DIGITS = len(str(_ORG_ID_MAX))


# ── Provisioning ──────────────────────────────────────────────────────────


async def provision_org_account(
    org_id: int, *, display_name: str = "", db=None
) -> MeterAccount:
    """Create (or refresh) the organization's metering account.

    Idempotent and safe to call concurrently: the account id is unique, so two
    callers racing on the same organization produce one row and both return it.
    Calling it again re-activates an account that was deactivated, which is what
    makes it usable as a "make sure this exists" step on every organization
    write rather than a one-shot creation.
    """
    return await _upsert_account(
        org_account(org_id),
        account_type=AccountType.ORG,
        parent_account_id=None,
        tenant_id=org_id,
        display_name=display_name,
        db=db,
    )


async def provision_member_account(
    user_id: int, org_id: int, *, display_name: str = "", db=None
) -> MeterAccount:
    """Create (or refresh) one member's account inside an organization.

    Parented to the organization's account, so everything the member records
    rolls up to the organization and organization quotas bind it. Idempotent
    and concurrency-safe on the same terms as
    :func:`provision_org_account`; it does not require the organization's
    account to exist first, because the rollup walk joins on the account id.
    """
    return await _upsert_account(
        member_account(user_id, org_id),
        account_type=AccountType.USER,
        parent_account_id=org_account(org_id),
        tenant_id=org_id,
        display_name=display_name,
        db=db,
    )


async def deactivate_member_account(user_id: int, org_id: int, *, db=None) -> None:
    """Mark a member's account inactive when they leave the organization.

    The row and every event recorded against it stay: an organization's usage
    history must not change because somebody left, so reports and quotas keep
    counting what was already spent. Re-adding the member re-activates the same
    account through :func:`provision_member_account`. A no-op when the account
    was never provisioned.

    From its COMMIT the account records nothing: the metering generation is
    raised in the same transaction, so every engine drops its cached state.
    """
    await _deactivate(_account_db(db), account_id=member_account(user_id, org_id))


async def deactivate_org_accounts(org_id: int, *, db=None) -> int:
    """Mark the organization's account and every member account inactive —
    the organization is being deleted.

    The rows and their recorded usage stay, for the same reason
    :func:`deactivate_member_account` keeps them: what was spent is a billing
    record, and deleting an organization must not rewrite what it was charged
    for. Returns how many accounts were deactivated. The metering generation
    is raised with them, as :func:`deactivate_member_account` does.
    """
    return await _deactivate(_account_db(db), tenant_id=org_id)


def _account_db(db):
    """The database an account write goes to: ``db``, or the account table's
    write connection. The flag and the metering generation must be written on
    the same one, in one transaction."""
    if db is not None:
        return db
    return MeterAccount.objects._get_db(for_write=True)


async def _deactivate(db, **match: str | int) -> int:
    """Deactivate the active accounts ``match`` selects and, when any moved,
    raise the metering generation — both in one transaction: the caller's
    when one is open (an organization write always is), else one of its own.
    Returns how many accounts were deactivated."""
    if not db.in_transaction():
        async with db.transaction():
            return await _deactivate(db, **match)
    changed = await (
        authority_objects(MeterAccount, _ACCOUNT_WRITER)
        .using(db)
        .filter(is_active=True, **match)
        .update(is_active=False)
    )
    if changed:
        await bump_metering_generation(db)
    return changed


async def _upsert_account(
    account_id: str,
    *,
    account_type: AccountType,
    parent_account_id: str | None,
    tenant_id: int,
    display_name: str,
    db=None,
) -> MeterAccount:
    """Insert the account, or bring an existing row back to this shape.

    One statement: ``INSERT ... ON CONFLICT (account_id) DO UPDATE``, the
    unique account id being the conflict target. It was a locking read, then
    an insert, each inside its own savepoint — six round trips per account,
    twelve for the two every organization creation provisions — to reach the
    same row the upsert reaches atomically in one.

    Re-activating an account raises no metering generation, and needs none: an
    engine never caches an account as deactivated (only as active), so its
    next record for the account reads the row and finds it active again. The
    generation is what deactivation raises, to drop the cached "active".

    ``display_name`` is only written when the caller supplied one, so a later
    provisioning call that has no name to offer does not erase the name an
    earlier one set.
    """
    refreshed = ["account_type", "parent_account_id", "tenant_id", "is_active"]
    if display_name:
        refreshed.append("display_name")
    account = MeterAccount(
        account_id=account_id,
        display_name=display_name,
        account_type=account_type,
        parent_account_id=parent_account_id,
        tenant_id=tenant_id,
        is_active=True,
    )
    (row,) = await (
        authority_objects(MeterAccount, _ACCOUNT_WRITER)
        .using(db)
        .bulk_create(
            [account],
            update_conflicts=True,
            unique_fields=["account_id"],
            update_fields=refreshed,
        )
    )
    return row


# ── Reporting ─────────────────────────────────────────────────────────────


async def org_usage(
    engine: MeterEngine,
    org_id: int,
    meter: str,
    dimension: str,
    period: str,
    start: datetime,
    end: datetime,
) -> AggregateResult:
    """Total usage for an organization: its own plus every member's.

    One query, over the account subtree rooted at the organization.
    """
    return await engine.query_hierarchy(
        meter, org_account(org_id), dimension, period, start, end
    )


async def member_usage_breakdown(
    engine: MeterEngine,
    org_id: int,
    meter: str,
    dimension: str,
    period: str,
    start: datetime,
    end: datetime,
    *,
    include_inactive: bool = False,
) -> dict[int, AggregateResult]:
    """Per-member usage inside one organization, keyed by user id.

    Every ACTIVE member account provisioned under the organization appears,
    including members with no usage in the window (a zero result). A member who
    has left — :func:`deactivate_member_account` keeps their account and their
    history — is left out by default, so a dashboard lists the people who are
    in the organization now; pass ``include_inactive=True`` to get the
    departed members' rows back for a historical report. Either way the
    organization TOTAL from :func:`org_usage` is unchanged: what was spent was
    spent, whoever spent it.

    Child accounts that are not member accounts — a team subtree, say — are not
    keyed by a user and are left out; :func:`org_usage` still counts them in
    the total.
    """
    by_account = await engine.query_children(
        meter, org_account(org_id), dimension, period, start, end
    )
    excluded: set[str] = set()
    if not include_inactive and by_account:
        # Bounded like the child list it filters: departed members are
        # children of the same parent, so there are never more of them than
        # query_children just read.
        rows = await (
            MeterAccount.objects.using(engine.db)
            .filter(parent_account_id=org_account(org_id), is_active=False)
            .values("account_id")
            .all_within(
                max_limit(),
                what=f"the departed members of organization {org_id}",
            )
        )
        excluded = {row["account_id"] for row in rows}
    breakdown: dict[int, AggregateResult] = {}
    for account_id, result in by_account.items():
        if account_id in excluded:
            continue
        ref = _member_ref(account_id)
        if ref is not None:
            breakdown[ref] = result
    return breakdown


def _member_ref(account_id: str) -> int | None:
    """The user id of a member account, or None for any other account id."""
    try:
        ref = parse_account(account_id)
    except ValueError:
        return None
    return ref.user_id if ref.kind == "member" else None


# The organization and member accounts this module opens and closes are rows
# of the metering engine's account table; this module is their writer beside
# the engine.
extend_write_authority(MeterAccount, _ACCOUNT_WRITER)

__all__ = [
    "HTTP_REQUESTS_DESCRIPTION",
    "HTTP_REQUESTS_DIMENSIONS",
    "HTTP_REQUESTS_METER",
    "AccountRef",
    "deactivate_member_account",
    "deactivate_org_accounts",
    "ensure_org_meters",
    "member_account",
    "member_usage_breakdown",
    "org_account",
    "org_usage",
    "parse_account",
    "provision_member_account",
    "provision_org_account",
    "resolve_account",
    "user_account",
]
