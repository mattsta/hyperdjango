#!/usr/bin/env python3
# hyper-test: e2e
"""Status pages over the wire (plan row C19).

Against the running service, as Acme's lead, a member, a monitoring source
and the public:

* a member who is not an admin cannot make a page (403); a slug that is not
  one is a 400; the lead makes one showing a service as "Checkout";
* the public page (no sign-in): operational, cacheable; after a critical
  event, a major outage — and the answer, the RSS and the Atom feed carry
  the component's change and nothing of the incident (its summary, its
  source);
* an unknown slug is the unified 404, as is a disabled page;
* a stranger's organization reaches none of Acme's pages through the API.

Usage:
    uv run hyper-test e2e_hyperpager_status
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
from hyperdjango.testkit.reads import field, obj, objs  # noqa: E402

PORT = TEST_PORTS["hyperpager_status"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
SECRET = "order 7781 failed for jane@example.com"


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def tour(base: str) -> None:
    lead = sign_in(base, "maya")
    member = sign_in(base, "tom")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    page = {
        "slug": "acme",
        "title": "Acme status",
        "components": [{"service_id": service_id, "name": "Checkout"}],
    }
    check(
        "a member cannot make a page; a slug that is not one is a 400",
        is_unified(member.post("/api/status-pages", page, headers=IN_ACME), 403)
        and is_unified(
            lead.post(
                "/api/status-pages", {**page, "slug": "Not A Slug"}, headers=IN_ACME
            ),
            400,
        ),
    )
    made = obj(lead.post("/api/status-pages", page, headers=IN_ACME).expect(201))
    public = Session(base)
    calm = public.get("/status/acme")
    check(
        "the public page, signed out: operational and cacheable",
        obj(calm.expect(200))["status"] == "operational"
        and "max-age"
        in {k.lower(): v for k, v in calm.headers.items()}.get("cache-control", ""),
        calm.body[:300],
    )
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "st"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": "st-e2e",
            "payload": {
                "summary": SECRET,
                "source": "pay-3.internal",
                "severity": "critical",
            },
        },
    ).expect(202)
    stormy = public.get("/status/acme")
    rss = public.get("/status/acme/rss")
    atom = public.get("/status/acme/atom")
    seen = stormy.body + rss.body + atom.body
    check(
        "after a critical event: a major outage, in the answer and both feeds — "
        "and nothing of the incident",
        obj(stormy.expect(200))["status"] == "major_outage"
        and objs(obj(stormy.expect(200)), "components")[0]["status"] == "major_outage"
        and rss.status == 200
        and "<title>Checkout: Major outage</title>" in rss.body
        and atom.status == 200
        and "Checkout: Major outage" in atom.body
        and SECRET not in seen
        and "pay-3" not in seen,
        rss.body[:400],
    )
    lead.put(
        f"/api/status-pages/{field(made, 'id', int)}",
        {"enabled": False},
        headers=IN_ACME,
    ).expect(200)
    stranger = Session(base)
    stranger.get("/register")
    stranger.post("/register", {"username": "zed", "password": "pages-of-strangers-7"})
    check(
        "an unknown slug and a disabled page are the unified 404; a stranger "
        "reaches no Acme page through the API",
        is_unified(public.get("/status/nonesuch"), 404)
        and is_unified(public.get("/status/acme"), 404)
        and is_unified(public.get("/status/acme/rss"), 404)
        and is_unified(stranger.get(f"/api/status-pages/{field(made, 'id', int)}"), 404)
        and objs(obj(stranger.get("/api/status-pages").expect(200)), "results") == [],
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — status pages")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health", env=env) as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
