#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager routing rule sets over HTTP (plan D23, row F4).

Against the running service, as Acme's lead:

* the organization's rules start with no version and no draft;
* a check of a text that does not parse answers 200 with one positioned
  ``syntax`` finding; of a text that parses, the document's JSON (positions
  included) and its digest;
* a draft that does not check is saved (with its findings); publishing it is
  400 with each error as ``errors.rules`` — ``line:column: error: message``;
* a draft that checks publishes as version 1 (201); the scope then shows it
  and no draft; a publish from base 0 again is 409; version 2 lists before
  version 1, whose ``valid_until`` is version 2's ``valid_from``; a version
  that does not exist is 404;
* a service's rules: a service of the organization works, a service id it
  does not have and an unknown scope are 404;
* simulate decides a stated input with a candidate text and names its rule;
  a candidate that does not check is 400 with positions; backtest answers;
* a person's own rules (``/api/me/rules``): a page-stage document publishes,
  an event-stage one is refused.

Usage:
    uv run hyper-test e2e_hyperpager_rules
"""

import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    SEED_PASSWORD,
    TEST_PORTS,
    AppRunner,
    HyperSetupError,
    Session,
    hyper_setup,
    is_unified,
    service_app,
    service_seed,
)

from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.reads import (  # noqa: E402
    field,
    nullable,
    nullable_obj,
    obj,
    objs,
    strs,
)

PORT = TEST_PORTS["hyperpager_rules"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
ORG = "/api/rules/organization/0"


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def tour(base: str) -> None:
    lead = Session(base)
    lead.get("/login")
    signed = lead.post("/login", {"username": "maya", "password": SEED_PASSWORD})
    if not check("maya signs in", signed.status == 200, signed.body[:200]):
        return

    print("\n── The organization's rules ──")
    empty = obj(lead.get(ORG, IN_ACME).expect(200))
    check(
        "no version and no draft yet",
        nullable_obj(empty, "current") is None and nullable_obj(empty, "draft") is None,
    )
    broken = obj(
        lead.post(
            f"{ORG}/check", {"text": "on event:\n  when then"}, headers=IN_ACME
        ).expect(200)
    )
    findings = objs(broken, "findings")
    check(
        "a check of a text that does not parse: one positioned syntax finding",
        field(broken, "ok", bool) is False
        and len(findings) == 1
        and field(findings[0], "code", str) == "syntax"
        and (field(findings[0], "line", int), field(findings[0], "column", int))
        == (2, 12)
        and nullable_obj(broken, "document") is None,
        str(broken),
    )
    good = (
        "on event:\n  when event.severity in [critical, error] then set urgency high\n"
    )
    parsed = obj(lead.post(f"{ORG}/check", {"text": good}, headers=IN_ACME).expect(200))
    document = obj(parsed, "document")
    check(
        "a check of a good text: ok, the document with positions, its digest",
        field(parsed, "ok", bool)
        and field(document, "type", str) == "Document"
        and len(nullable(parsed, "digest", str) or "") == 64
        and "span" in str(document),
        str(parsed)[:300],
    )

    wrong = "on event:\n  when event.severity == critcal then set urgency hgh\n"
    saved = obj(lead.put(f"{ORG}/draft", {"text": wrong}, headers=IN_ACME).expect(200))
    check(
        "a draft that does not check is saved, with its findings",
        field(obj(saved, "draft"), "text", str) == wrong
        and field(obj(saved, "check"), "ok", bool) is False,
    )
    refused = lead.post(
        f"{ORG}/publish",
        {"base_version": 0, "draft": field(obj(saved, "draft"), "digest", str)},
        headers=IN_ACME,
    )
    errors = (
        strs(obj(refused.expect(400)), "errors.rules") if refused.status == 400 else []
    )
    check(
        "publishing it: 400 with each error positioned",
        is_unified(refused, 400)
        and errors
        == [
            "2:26: error: event.severity is critical, error, info or warning, not critcal (did you mean critical?)",
            "2:51: error: urgency is high or low, not hgh (did you mean high?)",
        ],
        refused.body[:400],
    )

    mine = obj(lead.put(f"{ORG}/draft", {"text": good}, headers=IN_ACME).expect(200))
    seen = field(obj(mine, "draft"), "digest", str)
    # Someone saves over it before it is published: publishing the draft
    # that was read is refused, then publishing the one that is there works.
    other = obj(
        lead.put(f"{ORG}/draft", {"text": good + "# theirs\n"}, headers=IN_ACME).expect(
            200
        )
    )
    overwritten = lead.post(
        f"{ORG}/publish", {"base_version": 0, "draft": seen}, headers=IN_ACME
    )
    check(
        "a draft saved over since it was read: publishing what was read is 409",
        is_unified(overwritten, 409)
        and "changed since it was read" in overwritten.body,
        overwritten.body[:200],
    )
    lead.put(f"{ORG}/draft", {"text": good}, headers=IN_ACME).expect(200)
    v1 = obj(
        lead.post(
            f"{ORG}/publish",
            {"base_version": 0, "note": "first", "draft": seen},
            headers=IN_ACME,
        ).expect(201)
    )
    check(
        "the other draft's digest differs",
        field(obj(other, "draft"), "digest", str) != seen,
    )
    check(
        "version 1 published",
        field(v1, "version", int) == 1 and field(v1, "text", str) == good,
    )
    state = obj(lead.get(ORG, IN_ACME).expect(200))
    check(
        "the scope shows it, and no draft",
        field(obj(state, "current"), "version", int) == 1
        and nullable_obj(state, "draft") is None,
    )
    second = field(
        obj(
            obj(
                lead.put(
                    f"{ORG}/draft",
                    {"text": good + "  when always then set urgency low\n"},
                    headers=IN_ACME,
                ).expect(200)
            ),
            "draft",
        ),
        "digest",
        str,
    )
    stale = lead.post(
        f"{ORG}/publish", {"base_version": 0, "draft": second}, headers=IN_ACME
    )
    check(
        "a publish from base 0 over version 1: 409",
        is_unified(stale, 409),
        stale.body[:200],
    )
    lead.post(
        f"{ORG}/publish", {"base_version": 1, "draft": second}, headers=IN_ACME
    ).expect(201)
    listed = obj(lead.get(f"{ORG}/versions", IN_ACME).expect(200))
    versions = objs(listed, "results")
    check(
        "the version list carries no texts (each version's is its own route) and says there is no more",
        all("text" not in v for v in versions) and field(listed, "more", bool) is False,
    )
    check(
        "version 2 lists first; version 1 ends where it starts",
        [field(v, "version", int) for v in versions] == [2, 1]
        and nullable(versions[1], "valid_until", str)
        == field(versions[0], "valid_from", str),
        str(versions)[:300],
    )
    one = obj(lead.get(f"{ORG}/versions/1", IN_ACME).expect(200))
    check("version 1's text is kept", field(one, "text", str) == good)
    check(
        "a version that does not exist: 404",
        is_unified(lead.get(f"{ORG}/versions/9", IN_ACME), 404),
    )

    print("\n── A service's rules, and scopes that are not ──")
    service = field(
        objs(lead.get("/api/services", IN_ACME).expect(200), "results")[0], "id", int
    )
    mine = obj(lead.get(f"/api/rules/service/{service}", IN_ACME).expect(200))
    check(
        "a service of the organization has a rule scope",
        field(mine, "scope_id", int) == service,
    )
    check(
        "a service id the organization does not have: 404",
        is_unified(lead.get("/api/rules/service/999999", IN_ACME), 404),
    )
    check(
        "an unknown scope: 404",
        is_unified(lead.get("/api/rules/planet/1", IN_ACME), 404),
    )
    check(
        "the organization scope is id 0 only: 404",
        is_unified(lead.get("/api/rules/organization/5", IN_ACME), 404),
    )

    print("\n── Simulate and backtest over HTTP ──")
    sim = obj(
        lead.post(
            f"/api/rules/service/{service}/simulate",
            {
                "stage": "event",
                "facts": {"event.severity": "critical", "event.summary": "x"},
                "text": "on event:\n  quiet: when event.severity == critical then set urgency low\n",
                "service_id": service,
            },
            headers=IN_ACME,
        ).expect(200)
    )
    check(
        "simulate: the candidate's rule decides, and says which",
        field(obj(obj(sim, "decided"), "urgency"), "label", str) == "quiet",
        str(sim)[:300],
    )
    bad = lead.post(
        f"/api/rules/service/{service}/simulate",
        {
            "stage": "event",
            "facts": {},
            "text": "on event:\n  when nope exists then suppress",
        },
        headers=IN_ACME,
    )
    check(
        "a candidate that does not check: 400, positioned",
        is_unified(bad, 400)
        and "2:8: error: no field nope at the event stage" in bad.body,
        bad.body[:300],
    )
    replay = obj(
        lead.post(
            f"/api/rules/service/{service}/backtest",
            {"text": "on event:\n  when always then suppress\n", "limit": 10},
            headers=IN_ACME,
        ).expect(200)
    )
    check(
        "backtest answers with what it replayed",
        field(replay, "replayed", int) >= 0,
        str(replay)[:200],
    )

    print("\n── A person's own rules ──")
    page = "on page:\n  when incident.urgency == low then quiet hold\n"
    page_draft = obj(
        lead.put("/api/me/rules/draft", {"text": page}, headers=IN_ACME).expect(200)
    )
    own = obj(
        lead.post(
            "/api/me/rules/publish",
            {
                "base_version": 0,
                "draft": field(obj(page_draft, "draft"), "digest", str),
            },
            headers=IN_ACME,
        ).expect(201)
    )
    check(
        "a page-stage document publishes as the person's version 1",
        field(own, "version", int) == 1,
    )
    event_draft = obj(
        lead.put(
            "/api/me/rules/draft",
            {"text": "on event:\n  when always then suppress\n"},
            headers=IN_ACME,
        ).expect(200)
    )
    wrong_stage = lead.post(
        "/api/me/rules/publish",
        {"base_version": 1, "draft": field(obj(event_draft, "draft"), "digest", str)},
        headers=IN_ACME,
    )
    check(
        "an event-stage one is refused, positioned",
        is_unified(wrong_stage, 400)
        and "1:1: error: user rules are for the page stage, not event"
        in wrong_stage.body,
        wrong_stage.body[:300],
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — routing rule sets")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
