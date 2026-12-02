"""HTTP surface of routing rule sets (plan D23, row F4).

    GET  /api/rules/{scope}/{id}                    → Current version and draft
    PUT  /api/rules/{scope}/{id}/draft              → Save the draft (it need not check)
    POST /api/rules/{scope}/{id}/check              → What a text would be if published
    POST /api/rules/{scope}/{id}/publish            → The draft becomes the next version (201)
    POST /api/rules/{scope}/{id}/simulate           → A stated input decided with the candidate, every step shown
    POST /api/rules/{scope}/{id}/backtest           → Recent events whose decision the candidate would change
    GET  /api/rules/{scope}/{id}/versions           → Every version, newest first
    GET  /api/rules/{scope}/{id}/versions/{version} → One version's text

``scope`` is ``organization`` (``id`` 0), ``team`` or ``service`` of the
acting organization; a scope of another organization, or none, is the 404 a
missing one is. The same under ``/api/me/rules`` are the caller's own (page
stage only; no backtest — pages are not replayed). A simulation or backtest
tries a CANDIDATE: the body's ``text``, else the scope's draft, else its
current version (``services.hyperpager.simulate``). Writes need an owner or admin (a key also needs
``pager.rules.write``), and a person's own rules need only membership; reads
need membership (``pager.rules.read`` for a key).

A check answers 200 with ``ok`` and every finding (``level``, ``code``,
``message``, ``line``, ``column``) and, when the text parses, the document's
JSON (with positions) and digest. A publish that does not check is 400 with
the error findings as ``errors.rules`` (``"line:column: error: message"``);
one over a newer version is 409. The verbs are
:mod:`services.hyperpager.rules.store`.
"""

from datetime import datetime

from hyperdjango.app import HyperApp
from hyperdjango.audit import actor_of
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.models.catalog import PagerService
from services.hyperpager.models.rules import (
    NOTE_MAX,
    VERSION_MAX,
    RuleDraft,
    RuleScope,
    RuleVersion,
)
from services.hyperpager.rules.check import Finding
from services.hyperpager.rules.codec import digest, to_json
from services.hyperpager.rules.model import DOCUMENT_MAX_BYTES, Stage
from services.hyperpager.rules.store import (
    HISTORY_MAX,
    CheckResult,
    RulesNotFound,
    ScopeKey,
    check_text,
    current,
    draft_of,
    history,
    publish,
    save_draft,
    text_digest,
    version_of,
)
from services.hyperpager.schedules import instant
from services.hyperpager.simulate import BACKTEST_EVENTS_MAX, backtest, simulate

SIM_FACTS_MAX = 256
"""The most facts one simulation states."""

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_USER_ID_MAX = row_id_ceiling(User)

SCOPE_RULES_READ = "pager.rules.read"
SCOPE_RULES_WRITE = "pager.rules.write"
WRITER_ROLES = ("owner", "admin")

_SHARED_SCOPES: frozendict[str, RuleScope] = frozendict(
    {s.value: s for s in (RuleScope.ORGANIZATION, RuleScope.TEAM, RuleScope.SERVICE)}
)


class TextIn(BaseModel):
    text: str = VField(max_length=DOCUMENT_MAX_BYTES)


class SimulateIn(BaseModel):
    """Try the scope's ``text`` (else its draft, else its current version) on
    a stated input: ``facts`` by field name, at ``stage``, on ``service_id``
    (and for ``user_id`` at the page stage), at ``at`` (now)."""

    stage: Stage
    facts: dict[str, str | int | float | bool | None] = VField(max_length=SIM_FACTS_MAX)
    text: str | None = VField(default=None, max_length=DOCUMENT_MAX_BYTES)
    service_id: int | None = VField(default=None, ge=1, le=_SERVICE_ID_MAX)
    user_id: int | None = VField(default=None, ge=1, le=_USER_ID_MAX)
    at: datetime | None = None


class BacktestIn(BaseModel):
    """Replay the event stage of the most recent ``limit`` stored events with
    ``text`` (else the scope's draft, else its current version)."""

    text: str | None = VField(default=None, max_length=DOCUMENT_MAX_BYTES)
    limit: int = VField(default=200, ge=1, le=BACKTEST_EVENTS_MAX)


class PublishIn(BaseModel):
    """Publish the draft whose text digest is ``draft`` (what GET or PUT
    answered as ``draft.digest``: a draft saved again since is a 409), edited
    from ``base_version`` (0: none)."""

    draft: str = VField(min_length=64, max_length=64)
    base_version: int = VField(ge=0, le=VERSION_MAX)
    note: str = VField(default="", max_length=NOTE_MAX)


async def _simulate(key: ScopeKey, body: SimulateIn, viewer: int | None) -> Response:
    found = await simulate(
        key,
        stage=body.stage,
        facts=dict(body.facts),
        text=body.text,
        service_id=body.service_id,
        user_id=body.user_id,
        viewer_id=viewer,
        at=None if body.at is None else instant(body.at, "at"),
        db=get_db(),
    )
    return Response.json(found)


async def _backtest(key: ScopeKey, body: BacktestIn) -> Response:
    return Response.json(
        await backtest(key, text=body.text, limit=body.limit, db=get_db())
    )


def finding_json(finding: Finding) -> JSONObject:
    return {
        "level": finding.level.value,
        "code": finding.code.value,
        "message": finding.message,
        "line": finding.line,
        "column": finding.column,
    }


def check_json(result: CheckResult) -> JSONObject:
    document = result.document
    return {
        "ok": result.ok,
        "findings": [finding_json(f) for f in result.findings],
        "document": None if document is None else to_json(document, spans=True),
        "digest": None if document is None else digest(document),
    }


def version_summary_json(row: RuleVersion) -> JSONObject:
    """A version without its text."""
    found = version_json(row)
    found.pop("text")
    return found


def version_json(row: RuleVersion) -> JSONObject:
    return {
        "version": row.version,
        "digest": row.digest,
        "text": row.text,
        "note": row.note,
        "published_by": row.published_by,
        "valid_from": format_datetime(row.valid_from),
        "valid_until": None
        if row.valid_until is None
        else format_datetime(row.valid_until),
    }


def draft_json(row: RuleDraft) -> JSONObject:
    return {
        "text": row.text,
        "digest": text_digest(row.text),
        "base_version": row.base_version,
        "updated_by": row.updated_by,
        "updated_at": format_datetime(row.updated_at),
    }


def _shared(scope: str, scope_id: int) -> ScopeKey:
    found = _SHARED_SCOPES.get(scope)
    if found is None:
        raise RulesNotFound(f"no rule scope {scope!r}")
    return ScopeKey(found, scope_id)


async def _state(key: ScopeKey) -> JSONObject:
    db = get_db()
    draft = await draft_of(key, db)
    held = await current(key, db)
    return {
        "scope": key.scope.value,
        "scope_id": key.scope_id,
        "current": None if held is None else version_json(held),
        "draft": None if draft is None else draft_json(draft),
    }


async def _save(request, key: ScopeKey, body: TextIn) -> Response:
    draft, result = await save_draft(key, body.text, by=actor_of(request), db=get_db())
    return Response.json({"draft": draft_json(draft), "check": check_json(result)})


async def _check(key: ScopeKey, body: TextIn) -> Response:
    return Response.json(check_json(await check_text(key, body.text, get_db())))


async def _publish(request, key: ScopeKey, body: PublishIn) -> Response:
    row = await publish(
        key,
        by=actor_of(request),
        base_version=body.base_version,
        draft_digest=body.draft,
        note=body.note,
        db=get_db(),
    )
    return Response.json(version_json(row), status=201)


async def _versions(key: ScopeKey) -> Response:
    rows = await history(key, get_db(), limit=HISTORY_MAX + 1)
    return Response.json(
        {
            # A version's text is its own route's (…/versions/{version}).
            "results": [version_summary_json(r) for r in rows[:HISTORY_MAX]],
            "more": len(rows) > HISTORY_MAX,
        }
    )


def install_rule_routes(app: HyperApp) -> None:
    """Register the rule-set routes on ``app``."""
    readers = (Require.org_member(), Require.org_scope(SCOPE_RULES_READ))
    writers = (
        Require.org_member(),
        Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
        Require.org_scope(SCOPE_RULES_WRITE),
    )
    # A person's own rules: a signed-in person only (as their contacts and
    # quiet hours) -- a key's scopes never stand in for its creator here, and
    # an organization-held key has no person.
    member = (Require.org_member(), Require.session())

    @app.get("/api/rules/{scope}/{scope_id:int}")
    @guard(*readers)
    async def api_rules(request, scope: str, scope_id: int):
        """The scope's current version and its draft."""
        return Response.json(await _state(_shared(scope, scope_id)))

    @app.put("/api/rules/{scope}/{scope_id:int}/draft")
    @guard(*writers)
    async def api_save_draft(request, scope: str, scope_id: int, body: TextIn):
        """Save the scope's draft; with what it would be if published."""
        return await _save(request, _shared(scope, scope_id), body)

    @app.post("/api/rules/{scope}/{scope_id:int}/check")
    @guard(*readers)
    async def api_check(request, scope: str, scope_id: int, body: TextIn):
        """What ``text`` would be if published at the scope."""
        return await _check(_shared(scope, scope_id), body)

    @app.post("/api/rules/{scope}/{scope_id:int}/publish")
    @guard(*writers)
    async def api_publish(request, scope: str, scope_id: int, body: PublishIn):
        """Publish the scope's draft."""
        return await _publish(request, _shared(scope, scope_id), body)

    @app.post("/api/rules/{scope}/{scope_id:int}/simulate")
    @guard(*readers)
    async def api_simulate(request, scope: str, scope_id: int, body: SimulateIn):
        """What the scope's candidate rules would decide for a stated input,
        every step shown."""
        return await _simulate(_shared(scope, scope_id), body, actor_of(request).id)

    @app.post("/api/rules/{scope}/{scope_id:int}/backtest")
    @guard(*readers)
    async def api_backtest(request, scope: str, scope_id: int, body: BacktestIn):
        """Every recent stored event whose event-stage decision the scope's
        candidate rules would change, field by field."""
        return await _backtest(_shared(scope, scope_id), body)

    @app.get("/api/rules/{scope}/{scope_id:int}/versions")
    @guard(*readers)
    async def api_versions(request, scope: str, scope_id: int):
        return await _versions(_shared(scope, scope_id))

    @app.get("/api/rules/{scope}/{scope_id:int}/versions/{version:int}")
    @guard(*readers)
    async def api_version(request, scope: str, scope_id: int, version: int):
        row = await version_of(_shared(scope, scope_id), version, get_db())
        return Response.json(version_json(row))

    def _mine(request) -> ScopeKey:
        return ScopeKey(RuleScope.USER, request.user.id)

    @app.get("/api/me/rules")
    @guard(*member)
    async def my_rules(request):
        return Response.json(await _state(_mine(request)))

    @app.put("/api/me/rules/draft")
    @guard(*member)
    async def save_my_draft(request, body: TextIn):
        return await _save(request, _mine(request), body)

    @app.post("/api/me/rules/check")
    @guard(*member)
    async def check_mine(request, body: TextIn):
        return await _check(_mine(request), body)

    @app.post("/api/me/rules/publish")
    @guard(*member)
    async def publish_mine(request, body: PublishIn):
        return await _publish(request, _mine(request), body)

    @app.post("/api/me/rules/simulate")
    @guard(*member)
    async def simulate_mine(request, body: SimulateIn):
        return await _simulate(_mine(request), body, request.user.id)

    @app.get("/api/me/rules/versions")
    @guard(*member)
    async def my_versions(request):
        return await _versions(_mine(request))

    @app.get("/api/me/rules/versions/{version:int}")
    @guard(*member)
    async def my_version(request, version: int):
        row = await version_of(_mine(request), version, get_db())
        return Response.json(version_json(row))


__all__ = [
    "SCOPE_RULES_READ",
    "SCOPE_RULES_WRITE",
    "check_json",
    "finding_json",
    "install_rule_routes",
    "version_json",
]
