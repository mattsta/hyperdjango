"""Rule sets stored, checked, drafted and published (plan D23, row F4).

The writer of :mod:`services.hyperpager.models.rules`. A rule set is named by
a :class:`ScopeKey` — the organization (``scope_id`` 0), a team, a service or
a person — of the acting organization; every verb runs inside its context.

* :func:`check_text` — what a text would be if published at a key: the
  syntax error (positioned) or ``check``'s findings, against the
  organization's names (services, policies, installed channels) and the
  ``locked`` rules of the wider scopes' current versions;
* :func:`save_draft` — the key's one draft (it may not parse yet), with the
  version it was edited from;
* :func:`publish` — the draft becomes the key's next version, under the key's
  lock: refused (400) with every error finding when it does not check, when
  there is no draft or it changes nothing; refused (409) when the key's
  current version is no longer the draft's ``base_version``. The version is a
  new interval of the frozen ledger from the lock's clock; the activity event
  records the version, digest and a bounded unified diff;
* :func:`current`, :func:`history`, :func:`version_of` — reads;
* :func:`delete_all` — the organization's purge.
"""

import sys
from dataclasses import dataclass
from datetime import datetime
from difflib import unified_diff

from hyperdjango.audit import Actor, EntityRef, record_activity
from hyperdjango.auth.user import User
from hyperdjango.database import Database
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.locks import locked_key
from hyperdjango.messaging import channel_names
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import sha256_hex
from hyperdjango.orgs import require_org_id
from hyperdjango.orgs.roster import active_members
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import authority_objects
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.escalation import EscalationPolicy
from services.hyperpager.models.rules import (
    NOTE_MAX,
    VERSION_MAX,
    RuleDraft,
    RuleScope,
    RuleVersion,
)
from services.hyperpager.models.teams import Team
from services.hyperpager.rules.catalog import Scope, decision_of
from services.hyperpager.rules.check import (
    Code,
    Context,
    Finding,
    Level,
    Lock,
    Names,
    check,
    rule_name,
)
from services.hyperpager.rules.codec import digest
from services.hyperpager.rules.model import DOCUMENT_MAX_BYTES, Document, Stage
from services.hyperpager.rules.parse import RuleBoundsError, RuleError, parse

_THIS = sys.modules[__name__]

DIFF_LINES_MAX = 400
"""The most lines of unified diff a publish's activity event keeps."""

_SCOPE_OF: frozendict[RuleScope, Scope] = frozendict(
    {
        RuleScope.ORGANIZATION: Scope.ORGANIZATION,
        RuleScope.TEAM: Scope.TEAM,
        RuleScope.SERVICE: Scope.SERVICE,
        RuleScope.USER: Scope.USER,
    }
)

_ID_MAX: frozendict[RuleScope, int] = frozendict(
    {
        RuleScope.ORGANIZATION: 0,
        RuleScope.TEAM: row_id_ceiling(Team),
        RuleScope.SERVICE: row_id_ceiling(PagerService),
        RuleScope.USER: row_id_ceiling(User),
    }
)


class RulesRefused(ValueError):
    """A rule set that cannot be stored or published as stated (400); the
    findings that refused it, positioned, as ``errors.rules``."""

    def __init__(self, message: str, findings: tuple[Finding, ...] = ()) -> None:
        self.findings = findings
        ValueError.__init__(self, message)


class RulesNotFound(LookupError):
    """No such scope (or version) in the acting organization (404)."""


class RulesConflict(ValueError):
    """The draft was edited from a version that is no longer current (409)."""


def _refused_errors(exc: RulesRefused) -> dict[str, list[str]]:
    return {"rules": [str(f) for f in exc.findings]} if exc.findings else {}


register_exception_status(RulesRefused, 400, safe_detail=True, errors=_refused_errors)
register_exception_status(RulesNotFound, 404, safe_detail=True)
register_exception_status(RulesConflict, 409, safe_detail=True)


@dataclass(frozen=True, slots=True)
class ScopeKey:
    scope: RuleScope
    scope_id: int

    @property
    def catalog_scope(self) -> Scope:
        return _SCOPE_OF[self.scope]

    def describe(self) -> str:
        if self.scope is RuleScope.ORGANIZATION:
            return "the organization's rules"
        return f"{self.scope.value} {self.scope_id}'s rules"


@dataclass(frozen=True, slots=True)
class CheckResult:
    """What a text is at a key: its document (None when it does not parse)
    and every finding, errors first in document order."""

    document: Document | None
    findings: tuple[Finding, ...]

    @property
    def ok(self) -> bool:
        return self.document is not None and not any(
            f.level is Level.ERROR for f in self.findings
        )


async def _known(key: ScopeKey, db: Database) -> None:
    """Refused (404) unless ``key`` names a scope of the acting organization."""
    org_id = require_org_id()
    if not 0 <= key.scope_id <= _ID_MAX[key.scope]:
        raise RulesNotFound(f"no {key.scope.value} {key.scope_id}")
    match key.scope:
        case RuleScope.ORGANIZATION:
            found = key.scope_id == 0
        case RuleScope.TEAM:
            found = (
                key.scope_id > 0
                and await Team.objects.using(db).filter(id=key.scope_id).exists()
            )
        case RuleScope.SERVICE:
            found = (
                key.scope_id > 0
                and await PagerService.objects.using(db)
                .filter(id=key.scope_id)
                .exists()
            )
        case RuleScope.USER:
            found = key.scope_id > 0 and bool(
                await active_members(db, org_id, [key.scope_id])
            )
    if not found:
        raise RulesNotFound(f"no {key.scope.value} {key.scope_id}")


def _key_filter(key: ScopeKey) -> dict[str, RuleScope | int]:
    return {"scope": key.scope, "scope_id": key.scope_id}


async def current(
    key: ScopeKey, db: Database, at: datetime | None = None
) -> RuleVersion | None:
    """The key's version in force at ``at`` (now), or None."""
    return (
        await RuleVersion.objects.using(db)
        .filter(**_key_filter(key))
        .current(at)
        .first()
    )


HISTORY_MAX = 100
"""The most versions one history read answers with (the newest)."""


async def history(
    key: ScopeKey, db: Database, *, limit: int = HISTORY_MAX
) -> list[RuleVersion]:
    """The key's published versions, newest first, at most ``limit``."""
    await _known(key, db)
    return (
        await RuleVersion.objects.using(db)
        .filter(**_key_filter(key))
        .history()
        .limit(limit)
        .all()
    )


async def version_of(key: ScopeKey, version: int, db: Database) -> RuleVersion:
    await _known(key, db)
    found = (
        await RuleVersion.objects.using(db)
        .filter(**_key_filter(key), version=version)
        .first()
        if 1 <= version <= VERSION_MAX
        else None
    )
    if found is None:
        raise RulesNotFound(f"{key.describe()} have no version {version}")
    return found


async def draft_of(key: ScopeKey, db: Database) -> RuleDraft | None:
    await _known(key, db)
    return await RuleDraft.objects.using(db).filter(**_key_filter(key)).first()


# ── Checking ─────────────────────────────────────────────────────────────────


async def names(db: Database) -> Names:
    """What the acting organization's rules may name."""
    services = await PagerService.objects.using(db).values_list("name", flat=True).all()
    policies = (
        await EscalationPolicy.objects.using(db).values_list("name", flat=True).all()
    )
    return Names(frozenset(services), frozenset(policies), frozenset(channel_names()))


async def _wider(key: ScopeKey, db: Database) -> list[ScopeKey]:
    """The scopes whose locks bind ``key``: the organization's above every
    narrower scope, and a service's team's above the service."""
    if key.scope is RuleScope.ORGANIZATION:
        return []
    out = [ScopeKey(RuleScope.ORGANIZATION, 0)]
    if key.scope is RuleScope.SERVICE:
        team_id = (
            await PagerService.objects.using(db)
            .filter(id=key.scope_id)
            .values_list("team_id", flat=True)
            .first()
        )
        if team_id is not None:
            out.append(ScopeKey(RuleScope.TEAM, team_id))
    return out


async def locks_above(key: ScopeKey, db: Database) -> tuple[Lock, ...]:
    """Every decision a wider scope's current version locks. A person's own
    rules answer to the organization's locks only: a person has no team or
    service of their own (which team's rules apply depends on the incident),
    so a team's or service's locks are not theirs to be warned of."""
    locks: list[Lock] = []
    for wider in await _wider(key, db):
        row = await current(wider, db)
        if row is None:
            continue
        try:
            document = parse(row.text)
        except RuleError:
            continue
        for stage in Stage:
            for rule in document.rules_of(stage):
                if rule.locked:
                    locks.extend(
                        Lock(wider.catalog_scope, stage, decision, rule_name(rule))
                        for decision in sorted({decision_of(a) for a in rule.actions})
                    )
    return tuple(locks)


def offline_check(text: str, scope: Scope) -> CheckResult:
    """``text`` checked for ``scope`` with no organization to resolve names
    against (references are not checked)."""
    return _checked(text, Context(scope))


def _checked(text: str, context: Context) -> CheckResult:
    try:
        document = parse(text)
    except RuleError as exc:
        code = Code.BOUNDS if isinstance(exc, RuleBoundsError) else Code.SYNTAX
        return CheckResult(
            None, (Finding(Level.ERROR, code, exc.message, exc.line, exc.column),)
        )
    return CheckResult(document, check(document, context).findings)


async def check_text(key: ScopeKey, text: str, db: Database) -> CheckResult:
    """``text`` as it would be published at ``key``."""
    await _known(key, db)
    context = Context(key.catalog_scope, await names(db), await locks_above(key, db))
    return _checked(text, context)


# ── Writing ──────────────────────────────────────────────────────────────────


def _bounded_text(text: str) -> str:
    if len(text.encode("utf-8", "surrogatepass")) > DOCUMENT_MAX_BYTES:
        raise RulesRefused(f"a rule set is at most {DOCUMENT_MAX_BYTES} bytes")
    return text


async def _lock(key: ScopeKey, db: Database) -> datetime:
    """Take the key's version-ledger lock; then the ledger's held instant
    (:meth:`~hyperdjango.intervals.IntervalLedgerMixin.held_now`): the
    platform's clock -- the one the ledger is judged by (:func:`current` reads
    ``utc_now()`` when no instant is given) -- never before the key's latest
    recorded write."""
    tenant_id = require_org_id()
    await locked_key(
        db, RuleVersion._meta.table, tenant_id, key.scope.value, key.scope_id
    )
    return await RuleVersion.held_now(
        {"tenant_id": tenant_id, "scope": key.scope, "scope_id": key.scope_id},
        db=db,
    )


async def save_draft(
    key: ScopeKey, text: str, *, by: Actor, db: Database
) -> tuple[RuleDraft, CheckResult]:
    """Make ``text`` the key's draft (it need not check), edited from the
    key's current version; with what it would be if published."""
    _bounded_text(text)
    result = await check_text(key, text, db)
    async with db.transaction():
        await _lock(key, db)
        held = await current(key, db)
        base = 0 if held is None else held.version
        draft = (
            await authority_objects(RuleDraft, _THIS)
            .using(db)
            .filter(**_key_filter(key))
            .first()
        )
        if draft is None:
            draft = RuleDraft(
                scope=key.scope,
                scope_id=key.scope_id,
                text=text,
                base_version=base,
                updated_by=by.id,
            )
            await draft.save(db=db)
        else:
            draft.text, draft.base_version, draft.updated_by = text, base, by.id
            await draft.save(db=db)
    return draft, result


def _diff(before: str, after: str) -> list[JSONValue]:
    lines = list(
        unified_diff(
            before.splitlines(), after.splitlines(), "published", "draft", lineterm=""
        )
    )
    if len(lines) > DIFF_LINES_MAX:
        lines = [*lines[:DIFF_LINES_MAX], f"… {len(lines) - DIFF_LINES_MAX} more lines"]
    return list(lines)


def text_digest(text: str) -> str:
    """A draft's TEXT as a publisher names it (SHA-256 hex of its UTF-8):
    the draft they read, which a publish must still find."""
    return sha256_hex(text.encode("utf-8", "surrogatepass"))


async def publish(
    key: ScopeKey,
    *,
    by: Actor,
    base_version: int,
    draft_digest: str | None = None,
    note: str = "",
    db: Database,
) -> RuleVersion:
    """The key's draft becomes its next version (see the module docstring)."""
    if len(note) > NOTE_MAX:
        raise RulesRefused(f"a note is at most {NOTE_MAX} characters")
    await _known(key, db)
    context = Context(key.catalog_scope, await names(db), await locks_above(key, db))
    async with db.transaction():
        now = await _lock(key, db)
        draft = (
            await authority_objects(RuleDraft, _THIS)
            .using(db)
            .filter(**_key_filter(key))
            .first()
        )
        if draft is None:
            raise RulesRefused(f"{key.describe()} have no draft to publish")
        if draft_digest is not None and text_digest(draft.text) != draft_digest:
            raise RulesConflict(
                "the draft changed since it was read (saved again at "
                f"{draft.updated_at.isoformat()}): read it again before publishing it"
            )
        held = await current(key, db, now)
        current_version = 0 if held is None else held.version
        if base_version != current_version:
            raise RulesConflict(
                f"the draft was edited from version {base_version}; "
                f"version {current_version} is current — save the draft again over it"
            )
        result = _checked(draft.text, context)
        if not result.ok or result.document is None:
            errors = tuple(f for f in result.findings if f.level is Level.ERROR)
            raise RulesRefused(
                f"{key.describe()} do not check: {len(errors)} error(s), "
                f"first {errors[0]}",
                errors,
            )
        content = digest(result.document)
        if held is not None and held.digest == content:
            raise RulesRefused(
                "the draft decides exactly what the current version does"
            )
        version = await RuleVersion.replace_held(
            {
                "tenant_id": require_org_id(),
                "scope": key.scope,
                "scope_id": key.scope_id,
            },
            now=now,
            valid_until=None,
            by=by.id,
            reason=f"version {current_version + 1} published",
            db=db,
            version=current_version + 1,
            text=draft.text,
            digest=content,
            published_by=by.id,
            note=note,
        )
        await authority_objects(RuleDraft, _THIS).using(db).filter(id=draft.id).delete()
        await CONFIG_WATCH.raise_in(db, require_org_id())
        await record_activity(
            "rules.published",
            EntityRef("rule_set", version.id),
            actor=by,
            detail={
                "scope": key.scope.value,
                "scope_id": key.scope_id,
                "version": version.version,
                "digest": content,
                "note": note,
                "warnings": [str(f) for f in result.findings],
                "diff": _diff("" if held is None else held.text, draft.text),
            },
        )
    return version


async def delete_all(*, db: Database) -> None:
    """Every rule set of the acting organization (the purge)."""
    require_org_id()
    await authority_objects(RuleDraft, _THIS).using(db).delete()
    await authority_objects(RuleVersion, _THIS).using(db).delete()
    await CONFIG_WATCH.raise_in(db, require_org_id())


for _cls in (ScopeKey, CheckResult):
    pin_class(_cls)
del _cls

__all__ = [
    "DIFF_LINES_MAX",
    "HISTORY_MAX",
    "CheckResult",
    "RulesConflict",
    "RulesNotFound",
    "RulesRefused",
    "ScopeKey",
    "check_text",
    "current",
    "delete_all",
    "draft_of",
    "history",
    "locks_above",
    "names",
    "offline_check",
    "publish",
    "save_draft",
    "text_digest",
    "version_of",
]
