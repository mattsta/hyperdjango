#!/usr/bin/env python3
# hyper-test: db_isolated
"""A past decision explains with the rules it was made with (plan D23, F7).

Acme publishes version 1 of its rules (a ``*db*`` event is low urgency and
labelled; a labelled incident has a 5-minute ack timeout); an event opens an
incident; then version 2 reverses the urgency rule. ``explain_incident``
afterwards:

* explains the EVENT with version 1: the organization's program is version
  1, its urgency rule's source line is version 1's, its condition's atom
  (``event.summary matches "*db*"``) held, the rule decided ``urgency`` and
  ``labels.team``; in its own scope the service's by-severity default
  decided urgency too and was overridden; and
  deciding again comes to what was recorded (``consistent``);
* explains the INCIDENT with version 1 too (ack timeout 5m from the
  organization, resolution from the service's settings) and the PAGE with
  the built-in quiet rule;
* a new event under version 2 is high urgency — and its explanation names
  version 2.

Peak RSS: 440 MB measured.
"""

import asyncio
from datetime import timedelta

from hyperdjango.audit import Actor, ActorVia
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
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager.app import app
from services.hyperpager.events import INGEST_SCOPE, EventPayload, record_event
from services.hyperpager.explain import explain_incident
from services.hyperpager.models import (
    Alert,
    EventAction,
    Incident,
    IntegrationKey,
    PagerService,
    RuleScope,
    Severity,
    Urgency,
)
from services.hyperpager.rules.store import ScopeKey, publish, save_draft

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

ORG = ScopeKey(RuleScope.ORGANIZATION, 0)

V1 = """on event:
  db_low: when event.summary matches "*db*" then set urgency low, label team = "data"
on incident:
  data_ack: when labels.team == "data" then set ack_timeout 5m
"""
V2 = V1.replace("set urgency low", "set urgency high")
PERSONAL = "on page:\n  my_quiet: when always then quiet deliver\n"


def _obj(body: JSONValue, key: str) -> JSONObject:
    assert isinstance(body, dict)
    found = body[key]
    assert isinstance(found, dict), (key, found)
    return found


def _list(body: JSONObject, key: str) -> list[JSONObject]:
    found = body[key]
    assert isinstance(found, list)
    return [x for x in found if isinstance(x, dict)]


def _program(found: JSONObject, scope: str) -> JSONObject:
    return next(p for p in _list(found, "programs") if p["scope"] == scope)


async def _open(key: int, dedup: str, at, db) -> Incident:
    await record_event(
        key,
        EventAction.TRIGGER,
        dedup_key=dedup,
        payload=EventPayload(
            summary="primary db down",
            source="probe",
            severity=Severity.CRITICAL,
            timestamp=at,
        ),
        timestamp=at,
        at=at,
        db=db,
    )
    alert = await Alert.objects.using(db).filter(dedup_key=dedup).first()
    assert alert is not None and alert.incident_id is not None
    found = await Incident.objects.using(db).filter(id=alert.incident_id).first()
    assert found is not None
    return found


async def run_tests() -> None:
    async with app.lifespan():
        db = app.db
        acme = await Organization.objects.filter(slug="acme").first()
        maya = await User.objects.filter(username="maya").first()
        assert acme is not None and maya is not None
        by = Actor(maya.id, ActorVia.SESSION)
        t0 = utc_now() + timedelta(days=1)
        with org_context(acme.id):
            service = await PagerService.objects.using(db).order_by("id").first()
            assert service is not None
            key = (
                await IntegrationKey.mint(
                    by=maya.id, scopes=INGEST_SCOPE, service_id=service.id, db=db
                )
            ).instance.id
            await save_draft(ORG, V1, by=by, db=db)
            v1 = await publish(ORG, by=by, base_version=0, db=db)
            incident = await _open(key, "explain-1", t0, db)
            await save_draft(ORG, V2, by=by, db=db)
            await publish(ORG, by=by, base_version=1, db=db)
            check(
                "decided under version 1: low urgency", incident.urgency is Urgency.LOW
            )

            found = await explain_incident(incident, db)
            event = _obj(found, "event")
            org = _program(event, "organization")
            rule = _list(org, "rules")[0]
            atom = _list(rule, "atoms")[0]
            urgency = _obj(_obj(event, "decided"), "urgency")
            check(
                "the event is explained with version 1, its source line and its atom",
                org["version"] == v1.version
                and org["row_id"] == v1.id
                and rule["source"]
                == 'db_low: when event.summary matches "*db*" then set urgency low, label team = "data"'
                and atom["text"] == 'event.summary matches "*db*"'
                and atom["holds"] is True
                and rule["outcome"] == "decided"
                and sorted(rule["decided"]) == ["labels.team", "urgency"],
                repr(rule),
            )
            check(
                "urgency: the organization's v1 rule, over the service's default",
                urgency["value"] == "low"
                and urgency["scope"] == "organization"
                and urgency["version"] == 1
                and any(
                    o["scope"] == "service_settings" for o in _list(urgency, "others")
                ),
                repr(urgency),
            )
            check(
                "deciding again comes to what was recorded",
                event["consistent"] is True and event["builtin_changed"] is False,
            )
            settings = _program(event, "service_settings")
            check(
                "the service's settings are explained as the rules they were: in "
                "their scope the by-severity rule decided urgency (the "
                "organization overrode it), the low fallback had nothing left",
                [(r["label"], r["outcome"]) for r in _list(settings, "rules")]
                == [
                    ("service_urgency", "decided"),
                    ("service_urgency_low", "matched_nothing_left"),
                ],
                repr(settings),
            )

            explained = _obj(found, "incident")
            decided = _obj(explained, "decided")
            check(
                "the incident: ack timeout 5m from the organization's v1, resolution from the settings",
                _obj(decided, "ack_timeout")["value"] == 300
                and _obj(decided, "ack_timeout")["scope"] == "organization"
                and _obj(decided, "resolution")["scope"] == "service_settings"
                and explained["consistent"] is True,
                repr(decided),
            )
            pages = _list(found, "pages")
            check(
                "an explanation says whether it left pages out",
                found["pages_truncated"] is False,
            )
            check(
                "each page: its quiet mode from the built-in rules",
                pages != []
                and all(
                    _obj(_obj(p, "decided"), "quiet")["scope"] == "builtin"
                    for p in pages
                )
                and all(p["consistent"] is True for p in pages),
                repr(pages[:1]),
            )

            later = await _open(key, "explain-2", t0 + timedelta(hours=1), db)
            again = _obj(await explain_incident(later, db), "event")
            check(
                "a later event under version 2: high, and explained with version 2",
                later.urgency is Urgency.HIGH
                and _program(again, "organization")["version"] == 2,
            )

            # A paged person's own rules are theirs to read.
            paged = _list(await explain_incident(later, db), "pages")[0]
            person = paged["user_id"]
            assert isinstance(person, int)
            own = ScopeKey(RuleScope.USER, person)
            await save_draft(own, PERSONAL, by=Actor(person, ActorVia.SESSION), db=db)
            await publish(
                own, by=Actor(person, ActorVia.SESSION), base_version=0, db=db
            )
            third = await _open(key, "explain-3", t0 + timedelta(hours=2), db)
            other = next(u for u in (maya.id, person + 1) if u != person)
            for viewer, shown in ((other, False), (person, True)):
                page = _list(
                    await explain_incident(third, db, viewer_id=viewer), "pages"
                )[0]
                rule = _list(_program(page, "user"), "rules")[0]
                check(
                    "a page's person's own rules: "
                    + (
                        "shown to them"
                        if shown
                        else "decided, but their text hidden from a colleague"
                    ),
                    (rule["label"] == "my_quiet") is shown
                    and (rule["source"] != "") is shown
                    and _obj(_obj(page, "decided"), "quiet")["scope"] == "user",
                    repr(rule),
                )


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
