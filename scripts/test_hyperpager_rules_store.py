#!/usr/bin/env python3
# hyper-test: db_isolated
"""Rule sets stored, drafted, published and held (plan D23, row F4).

Over the seeded service's database:

* a text that does not parse is a SYNTAX finding at its line and column; a
  draft is stored whatever it is; a publish of a draft that does not check is
  refused with every error finding, and nothing is published;
* a draft that checks (it routes to a seeded service by name) publishes as
  version 1 from the lock's clock; the activity event records the version,
  digest and diff; the draft is gone;
* refused: a publish with no draft; one over a newer version (409); one
  that decides exactly what the current version does;
* version 2 starts where version 1 ends, and the version in force at an
  instant before it is still version 1 (the past keeps its rules);
* a team and a service the organization does not have are not found; a
  service of ANOTHER organization is not found either;
* a team's check warns of the organization's locked decision;
* ``held.chain`` gives the built-in, organization and service programs, and
  a second call compiles nothing; a stored version that no longer checks is
  skipped, counted and reported, and the wider scopes still decide;
* a version row cannot be edited (the ledger is frozen); the purge deletes
  every rule set of the organization.

Peak RSS: 440 MB measured.
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import ActivityEvent, Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperpager.app import app
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.models import PagerService, Team
from services.hyperpager.models.rules import RuleDraft, RuleScope, RuleVersion
from services.hyperpager.rules import held
from services.hyperpager.rules.check import Code
from services.hyperpager.rules.evaluate import evaluate
from services.hyperpager.rules.model import Stage
from services.hyperpager.rules.store import (
    RulesConflict,
    RulesNotFound,
    RulesRefused,
    ScopeKey,
    check_text,
    current,
    delete_all,
    draft_of,
    history,
    publish,
    save_draft,
)

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

ORG = ScopeKey(RuleScope.ORGANIZATION, 0)


async def _raises[E: Exception](kind: type[E], call) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        by = Actor(maya.id, ActorVia.SESSION)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            team = await Team.objects.using(db).order_by("id").first()
            assert service is not None and team is not None
            await _publishing(db, by, service)
            await _scopes(db, by, service, team)
            await _held(db, service)
            await _frozen_and_purged(db)


async def _publishing(db, by: Actor, service: PagerService) -> None:
    broken = await check_text(
        ORG, "on event:\n  when event.severity == then suppress", db
    )
    check(
        "a text that does not parse: one SYNTAX finding, positioned",
        not broken.ok
        and broken.document is None
        and [(f.code, f.line, f.column) for f in broken.findings]
        == [(Code.SYNTAX, 2, 31)],
        str([str(f) for f in broken.findings]),
    )
    wrong = "on event:\n  when event.severity == critcal then set urgency hgh\n"
    draft, result = await save_draft(ORG, wrong, by=by, db=db)
    check(
        "a draft is stored whatever it is",
        draft.text == wrong and not result.ok and draft.base_version == 0,
    )
    refused = await _raises(RulesRefused, publish(ORG, by=by, base_version=0, db=db))
    check(
        "a draft that does not check is refused with every error, positioned",
        refused is not None
        and [str(f) for f in refused.findings]
        == [
            "2:26: error: event.severity is critical, error, info or warning, not critcal (did you mean critical?)",
            "2:51: error: urgency is high or low, not hgh (did you mean high?)",
        ],
        str(refused and [str(f) for f in refused.findings]),
    )
    check("…and nothing was published", await current(ORG, db) is None)

    good = (
        "on event:\n"
        f'  when event.summary matches "*db*" then route service "{service.name}"\n'
        "  when event.severity in [critical, error] then set urgency high locked\n"
    )
    await save_draft(ORG, good, by=by, db=db)
    v1 = await publish(ORG, by=by, base_version=0, note="first", db=db)
    check(
        "published as version 1",
        v1.version == 1
        and v1.text == good
        and v1.valid_until is None
        and len(v1.digest) == 64,
    )
    check("the draft is gone", await draft_of(ORG, db) is None)
    event = (
        await ActivityEvent.objects.filter(verb="rules.published")
        .order_by("-id")
        .first()
    )
    check(
        "the activity event records the version, digest and diff",
        event is not None
        and event.detail["version"] == 1
        and event.detail["digest"] == v1.digest
        and any(
            isinstance(line, str) and line.startswith("+  when event.summary")
            for line in event.detail["diff"]
        ),
        str(event and event.detail),
    )

    nothing = await _raises(RulesRefused, publish(ORG, by=by, base_version=1, db=db))
    check(
        "no draft: refused",
        nothing is not None and "no draft" in str(nothing),
        str(nothing),
    )
    await save_draft(ORG, good.replace("  ", "    "), by=by, db=db)
    same = await _raises(RulesRefused, publish(ORG, by=by, base_version=1, db=db))
    check(
        "a draft deciding what the current version does: refused",
        same is not None and "exactly" in str(same),
        str(same),
    )
    stale = await _raises(RulesConflict, publish(ORG, by=by, base_version=0, db=db))
    check(
        "a draft from an older version: 409",
        stale is not None and "version 1 is current" in str(stale),
        str(stale),
    )

    await save_draft(ORG, good + "  when always then set urgency low\n", by=by, db=db)
    v2 = await publish(ORG, by=by, base_version=1, db=db)
    rows = await history(ORG, db)
    first = next(r for r in rows if r.version == 1)
    check(
        "version 2 starts where version 1 ends",
        [r.version for r in rows] == [2, 1] and first.valid_until == v2.valid_from,
    )
    before = v2.valid_from - timedelta(microseconds=1)
    past = await current(ORG, db, before)
    check(
        "the past keeps its rules: version 1 was in force before",
        past is not None and past.version == 1,
    )


async def _scopes(db, by: Actor, service: PagerService, team: Team) -> None:
    missing = await _raises(
        RulesNotFound, check_text(ScopeKey(RuleScope.TEAM, 99999), "", db)
    )
    check("a team the organization does not have: not found", missing is not None)
    other_org = await Organization.objects.exclude(slug="acme").order_by("id").first()
    assert other_org is not None
    with org_context(other_org.id):
        foreign = await _raises(
            RulesNotFound, check_text(ScopeKey(RuleScope.SERVICE, service.id), "", db)
        )
    check("another organization's service: not found", foreign is not None)
    team_check = await check_text(
        ScopeKey(RuleScope.TEAM, team.id),
        "on event:\n  when always then set urgency low\n",
        db,
    )
    check(
        "a team's rule deciding the organization's locked urgency is warned of",
        team_check.ok and [f.code for f in team_check.findings] == [Code.LOCKED_ABOVE],
        str([str(f) for f in team_check.findings]),
    )
    user_refused = await check_text(
        ScopeKey(RuleScope.USER, by.id or 0),
        "on event:\n  when always then suppress\n",
        db,
    )
    check(
        "a person's rules hold only the page stage",
        not user_refused.ok and user_refused.findings[0].code is Code.SCOPE_STAGE,
    )
    await save_draft(
        ScopeKey(RuleScope.SERVICE, service.id),
        'on event:\n  when event.source == "db-1" then set priority 1\n',
        by=by,
        db=db,
    )
    await publish(ScopeKey(RuleScope.SERVICE, service.id), by=by, base_version=0, db=db)


async def _held(db, service: PagerService) -> None:
    found = await held.chain(
        Stage.EVENT, team_id=service.team_id, service_id=service.id, db=db
    )
    check(
        "the chain: built-in, organization, service",
        [p.scope.value for p in found.programs]
        == ["builtin", "organization", "service"]
        and found.skipped == (),
        str([p.scope.value for p in found.programs]),
    )
    compiled, read = held.compiles(), held.reads()
    again = await held.chain(
        Stage.EVENT, team_id=service.team_id, service_id=service.id, db=db
    )
    check(
        "a second chain reads no versions: the organization's generation did not move",
        held.reads() == read,
    )
    # Any configuration write moves the generation: the next chain reads the
    # versions' names again, and compiles nothing it already holds.
    async with db.transaction():
        await CONFIG_WATCH.raise_in(db, service.tenant_id)
    moved = await held.chain(
        Stage.EVENT, team_id=service.team_id, service_id=service.id, db=db
    )
    check(
        "a moved generation: one narrow read of the version names, no recompile",
        held.reads() == read + 1
        and held.compiles() == compiled
        and len(moved.programs) == 3,
        f"reads {held.reads() - read} compiles {held.compiles() - compiled}",
    )
    check(
        "a second chain compiles nothing",
        held.compiles() == compiled and len(again.programs) == 3,
    )
    decided = evaluate(
        found.programs,
        {"event.source": "db-1", "event.severity": "error", "event.summary": "x"},
        utc_now(),
    )
    check(
        "the chain decides: the organization's urgency, the service's priority",
        decided.value("urgency") == "high" and decided.value("priority") == 1,
        str(decided.decided),
    )
    # A version the running code's catalog no longer accepts (here: written
    # past the store, as a removed field would leave one).
    await db.execute(
        "UPDATE hp_rule_versions SET valid_until = now() WHERE scope = 'service' AND valid_until IS NULL"
    )
    stale = await RuleVersion.objects.using(db).filter(scope=RuleScope.SERVICE).first()
    assert stale is not None
    await db.execute(
        "INSERT INTO hp_rule_versions (tenant_id, scope, scope_id, version, text, digest, note, "
        "valid_from, created_at, updated_at, reason) VALUES ($1, 'service', $2, 2, $3, $4, '', now(), now(), now(), '')",
        stale.tenant_id,
        service.id,
        "on event:\n  when event.gone == 1 then set priority 1\n",
        "0" * 64,
    )
    # Written past the store, so the generation the store would raise is
    # raised here, as the store's own writes do.
    async with db.transaction():
        await CONFIG_WATCH.raise_in(db, stale.tenant_id)
    degraded = await held.chain(
        Stage.EVENT, team_id=service.team_id, service_id=service.id, db=db
    )
    check(
        "a version that no longer checks is skipped and reported; the wider scopes decide",
        [p.scope.value for p in degraded.programs] == ["builtin", "organization"]
        and len(degraded.skipped) == 1,
        str(degraded),
    )


async def _frozen_and_purged(db) -> None:
    row = await current(ORG, db)
    assert row is not None
    edited: Exception | None = None
    try:
        await db.execute("UPDATE hp_rule_versions SET text = 'x' WHERE id = $1", row.id)
    except (
        Exception
    ) as exc:  # blind-except: whatever the frozen ledger's trigger raises is the proof
        edited = exc
    check(
        "a version's text cannot be edited (the ledger is frozen)",
        edited is not None,
        str(edited),
    )
    await delete_all(db=db)
    left = (
        await RuleVersion.objects.using(db).count()
        + await RuleDraft.objects.using(db).count()
    )
    check("the purge deletes every rule set of the organization", left == 0)


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
