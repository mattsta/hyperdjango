#!/usr/bin/env python3
# hyper-test: db_isolated
"""Simulation, backtest and the rule commands (plan D23, row F8).

* ``simulate`` decides a stated input with a candidate in place of a scope's
  current rules: the given text (``origin`` text), else the draft, else the
  current version; the other scopes as in force — the explanation names the
  rule and shows the atoms; a candidate that does not check is refused with
  its findings positioned; a fact that is not one is refused by name.
* a person's own rules are theirs to read: simulating a colleague's page
  says which of their rules decided, not what their rules say; they see
  their own; a ``user_id`` who is not a member is not found.
* ``backtest`` over a fixture with KNOWN diffs: three stored events (two
  ``db`` summaries, one ``web``, all critical) decided with no organization
  rules (the service's by-severity default: high); the candidate lowers
  ``db*`` to low and suppresses ``web`` — exactly those three events change,
  field by field, and nothing else does.
* the commands (``hyper pager-rules-check / -simulate / -backtest``, run
  through the platform's command registry): a good file checks, a bad one
  fails with its positioned error, a simulation prints the decision, a
  backtest prints the same report as the call.

Peak RSS: 440 MB measured.
"""

import asyncio
import contextlib
import io
import json
from datetime import timedelta
from pathlib import Path

from hyperdjango.audit import Actor, ActorVia
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.commands import run_command
from hyperdjango.orgs import Organization, org_context
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager import commands  # noqa: F401 — registers the verbs
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.models import (
    EventAction,
    IntegrationKey,
    PagerService,
    RuleScope,
    Severity,
)
from services.hyperpager.rules.model import Stage
from services.hyperpager.rules.store import (
    RulesNotFound,
    RulesRefused,
    ScopeKey,
    current,
    publish,
    save_draft,
)
from services.hyperpager.simulate import SimulationRefused, backtest, simulate

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

ORG = ScopeKey(RuleScope.ORGANIZATION, 0)
CANDIDATE = """on event:
  db_low: when event.summary matches "db*" then set urgency low
  web_off: when event.summary == "web" then suppress
"""
FILES = (
    Path(__file__).resolve().parent.parent / "logs" / "test_hyperpager_rules_simulate"
)


def _obj(body: JSONValue, key: str) -> JSONObject:
    assert isinstance(body, dict)
    found = body[key]
    assert isinstance(found, dict), (key, found)
    return found


async def _raises[E: Exception](kind: type[E], call) -> E | None:
    try:
        await call
    except kind as exc:
        return exc
    return None


async def _command(name: str, args: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = await run_command(name, args)
    return code, out.getvalue(), err.getvalue()


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        by = Actor(maya.id, ActorVia.SESSION)
        t0 = utc_now() + timedelta(days=1)
        with org_context(acme.id):
            service = PagerService(name="sim-a")
            await service.save(db=db)
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            await _simulation(db, by, service)
            await _privacy(db, by, service)
            for n, summary in enumerate(("db primary", "web", "db replica")):
                await record_event(
                    key,
                    EventAction.TRIGGER,
                    dedup_key=f"bt-{n}",
                    payload=EventPayload(
                        summary=summary, source="probe", severity=Severity.CRITICAL
                    ),
                    at=t0 + timedelta(minutes=n),
                    db=db,
                )
            await _backtest(db, service)
            await _backtest_routed(db, by, service, key)
            expected = await backtest(ORG, text=CANDIDATE, limit=200, db=db)
        await _commands(acme.slug, service, expected)


async def _simulation(db, by: Actor, service: PagerService) -> None:
    print("\n── Simulation ──")
    facts: dict[str, JSONValue] = {
        "event.summary": "db primary",
        "event.severity": "critical",
    }
    tried = await simulate(
        ORG,
        stage=Stage.EVENT,
        facts=facts,
        text=CANDIDATE,
        service_id=service.id,
        db=db,
    )
    urgency = _obj(_obj(tried, "decided"), "urgency")
    check(
        "the given text decides: low by db_low, over the service's default",
        _obj(tried, "candidate")["origin"] == "text"
        and urgency["value"] == "low"
        and urgency["label"] == "db_low"
        and urgency["scope"] == "organization",
        repr(urgency),
    )
    await save_draft(
        ORG, CANDIDATE.replace("set urgency low", "set priority 3"), by=by, db=db
    )
    drafted = await simulate(
        ORG, stage=Stage.EVENT, facts=facts, service_id=service.id, db=db
    )
    check(
        "no text: the draft is the candidate",
        _obj(drafted, "candidate")["origin"] == "draft"
        and _obj(_obj(drafted, "decided"), "priority")["value"] == 3
        and _obj(_obj(drafted, "decided"), "urgency")["scope"] == "service_settings",
        repr(drafted["decided"]),
    )
    bad = await _raises(
        RulesRefused,
        simulate(
            ORG,
            stage=Stage.EVENT,
            facts=facts,
            text="on event:\n  when nope exists then suppress",
            db=db,
        ),
    )
    check(
        "a candidate that does not check: refused, positioned",
        bad is not None
        and [str(f) for f in bad.findings]
        == ["2:8: error: no field nope at the event stage"],
        str(bad and [str(f) for f in bad.findings]),
    )
    wrong = await _raises(
        SimulationRefused,
        simulate(
            ORG, stage=Stage.EVENT, facts={"event.summary": [1]}, text=CANDIDATE, db=db
        ),
    )
    check(
        "a fact that is not one: refused by name",
        wrong is not None and "event.summary" in str(wrong),
        str(wrong),
    )
    long_name = await _raises(
        SimulationRefused,
        simulate(
            ORG, stage=Stage.EVENT, facts={"x" * 10_000: 1}, text=CANDIDATE, db=db
        ),
    )
    check(
        "a fact name past its bound: refused by name",
        long_name is not None and "name" in str(long_name),
        str(long_name),
    )


async def _privacy(db, by: Actor, service: PagerService) -> None:
    print("\n── A person's own rules are theirs to read ──")
    tom = await User.objects.filter(username="tom").first()
    assert tom is not None
    own = ScopeKey(RuleScope.USER, tom.id)
    secret = 'on page:\n  tom_night: when recipient.username == "tom" then quiet skip\n'
    await save_draft(own, secret, by=Actor(tom.id, ActorVia.SESSION), db=db)
    await publish(own, by=Actor(tom.id, ActorVia.SESSION), base_version=0, db=db)
    facts: dict[str, JSONValue] = {
        "incident.urgency": "high",
        "recipient.quiet": True,
        "recipient.username": "tom",
    }

    def person(found: JSONObject) -> JSONObject:
        programs = found["programs"]
        assert isinstance(programs, list)
        return next(p for p in programs if isinstance(p, dict) and p["scope"] == "user")

    seen = await simulate(
        ORG,
        stage=Stage.PAGE,
        facts=facts,
        text="on page:\n  when always then quiet hold\n",
        service_id=service.id,
        user_id=tom.id,
        viewer_id=by.id,
        db=db,
    )
    rules = person(seen)["rules"]
    assert isinstance(rules, list)
    quiet = _obj(_obj(seen, "decided"), "quiet")
    check(
        "a colleague simulating tom's page: his rules decide (quiet skip), their text is not shown",
        quiet["value"] == "skip"
        and quiet["scope"] == "user"
        and quiet["label"] is None
        and all(
            isinstance(r, dict) and r["source"] == "" and r["label"] is None
            for r in rules
        ),
        repr(rules),
    )
    himself = await simulate(
        ORG,
        stage=Stage.PAGE,
        facts=facts,
        text="on page:\n  when always then quiet hold\n",
        service_id=service.id,
        user_id=tom.id,
        viewer_id=tom.id,
        db=db,
    )
    mine = person(himself)["rules"]
    assert isinstance(mine, list)
    check(
        "tom himself sees his own rule",
        isinstance(mine[0], dict) and mine[0]["label"] == "tom_night",
        repr(mine),
    )
    nobody = await _raises(
        RulesNotFound,
        simulate(
            ORG,
            stage=Stage.PAGE,
            facts=facts,
            text="on page:\n  when always then quiet hold\n",
            service_id=service.id,
            user_id=999999,
            viewer_id=by.id,
            db=db,
        ),
    )
    check("a user_id who is not a member: not found", nobody is not None)


async def _backtest(db, service: PagerService) -> None:
    print("\n── Backtest over a fixture with known diffs ──")
    report = await backtest(ORG, text=CANDIDATE, limit=50, db=db)
    events = report["events"]
    assert isinstance(events, list)
    by_key = {e["dedup_key"]: e["changes"] for e in events if isinstance(e, dict)}
    check(
        "three events replayed, exactly three changed, field by field",
        report["replayed"] == 3
        and report["changed"] == 3
        and by_key
        == {
            "bt-0": {"urgency": {"before": "high", "after": "low"}},
            "bt-1": {"suppress": {"before": None, "after": True}},
            "bt-2": {"urgency": {"before": "high", "after": "low"}},
        },
        json.dumps(report, sort_keys=True),
    )
    same = await backtest(
        ORG,
        text='on event:\n  when event.summary == "none" then suppress\n',
        limit=50,
        db=db,
    )
    check(
        "a candidate deciding the same: nothing changes",
        same["replayed"] == 3 and same["changed"] == 0,
    )
    refused = await _raises(
        SimulationRefused, backtest(ORG, text=CANDIDATE, limit=0, db=db)
    )
    check("a limit out of range is refused", refused is not None)


async def _backtest_routed(db, by: Actor, service: PagerService, key: int) -> None:
    print("\n── A routed event is its key's service's to replay ──")
    other = PagerService(name="sim-b")
    await other.save(db=db)
    current_org = await current(ORG, db)
    draft = await save_draft(
        ORG,
        'on event:\n  when event.summary == "route me" then route service "sim-b"\n',
        by=by,
        db=db,
    )
    await publish(
        ORG,
        by=by,
        base_version=0 if current_org is None else current_org.version,
        db=db,
    )
    routed = await record_event(
        key,
        EventAction.TRIGGER,
        dedup_key="bt-routed",
        payload=EventPayload(
            summary="route me", source="probe", severity=Severity.CRITICAL
        ),
        at=utc_now() + timedelta(days=1, hours=1),
        db=db,
    )
    replay = await backtest(
        ScopeKey(RuleScope.SERVICE, service.id),
        text="on event:\n  when always then set priority 1\n",
        limit=50,
        db=db,
    )
    events = replay["events"]
    assert isinstance(events, list)
    mine = [e for e in events if isinstance(e, dict) and e["event_id"] == routed.id]
    check(
        "a routed event is replayed with its key's service (sim-a), not its destination",
        draft is not None
        and routed.service_id == other.id
        and routed.routed_from_service_id == service.id
        and len(mine) == 1
        and mine[0]["service_id"] == service.id,
        json.dumps(mine),
    )


async def _commands(org: str, service: PagerService, expected: JSONObject) -> None:
    print("\n── The commands ──")
    FILES.mkdir(parents=True, exist_ok=True)
    good, bad, facts = FILES / "good.rules", FILES / "bad.rules", FILES / "facts.json"
    good.write_text(CANDIDATE, encoding="utf-8")
    bad.write_text(
        "on event:\n  when event.severity == critcal then suppress\n", encoding="utf-8"
    )
    facts.write_text(
        json.dumps({"event.summary": "db primary", "event.severity": "critical"}),
        encoding="utf-8",
    )
    code, out, _ = await _command("pager-rules-check", ["--file", str(good)])
    check("check: a good file passes", code == 0 and "ok" in out, out)
    code, out, err = await _command("pager-rules-check", ["--file", str(bad)])
    check(
        "check: a bad file fails with its positioned error",
        code == 1
        and "2:26: error: event.severity is critical, error, info or warning, not critcal"
        in out,
        out + err,
    )
    code, out, err = await _command(
        "pager-rules-simulate",
        ["--file", str(good), "--facts", str(facts), "--stage", "event"],
    )
    decided = json.loads(out)["decided"] if code == 0 else {}
    check(
        "simulate: prints the decision (db_low: urgency low)",
        code == 0 and decided.get("urgency", {}).get("label") == "db_low",
        out[:300] + err,
    )
    code, out, err = await _command(
        "pager-rules-backtest",
        ["--org", org, "--scope", "organization", "--file", str(good)],
    )
    check(
        "backtest: prints the same report as the call",
        code == 0
        and json.loads(out)["changed"] == expected["changed"]
        and json.loads(out)["events"] == expected["events"],
        out[:300] + err,
    )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
