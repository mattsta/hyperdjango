#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager watching itself, over the wire (plan row C15).

Against the running service with telemetry on and a scrape token:

* ``/metrics`` answers a scrape without the token, or with another, the
  unified 404;
* ``/ready`` names the cross-replica channel listener (``channel_layer``)
  beside the deadline sweeper — a dropped LISTEN reads as not ready;
* with the token: after an event pages, its intake counted against I10
  once (within or over — the host's speed, not the code's), the ingest →
  page histogram, and the open-incident gauge — the database's count — are
  in the exposition, with the platform's message attempts by channel;
* an event whose routing key does not verify is refused, and ``hyper doctor
  --app … --category pager --json`` names it (``ingest_rejections`` WARN),
  beside the SLO, undelivered-pages and stuck-escalation checks, each read
  from the database.
* ``hyper doctor --category observability`` presents the platform's
  ``TELEMETRY_SCRAPE_TOKEN`` and reads the gated ``/metrics``
  (``metrics_endpoint`` PASS); without it the verdict names the 404 and the
  token, not a missing route (row C36).

The checks' judgements at their edges are proven in-process
(scripts/test_hyperpager_observability.py).

Usage:
    uv run hyper-test e2e_hyperpager_observability
"""

import contextlib
import os
import subprocess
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
from hyperdjango.testkit.determinism import wait_until  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    E2EContractError,
    field,
    obj,
    objs,
    parse_json_object,
)

PORT = TEST_PORTS["hyperpager_observability"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")
REPO_ROOT = Path(__file__).resolve().parent.parent

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
TOKEN = "scrape-token-for-the-e2e-only"
# timing-window: the longest a series may take to reach the exposition (the
# drain runs every second); each wait ends at the first scrape showing it.
SCRAPE_WAIT_SECONDS = 30.0
SCRAPE_INTERVAL_SECONDS = 1.0
"""A scrape a second, as a scraper would (the drain runs every second)."""
DOCTOR_TIMEOUT_SECONDS = 180


def sign_in(base: str, username: str) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": SEED_PASSWORD}).expect(200)
    return client


def series(text: str, prefix: str) -> float:
    """The first exposition line starting with ``prefix`` (its value; 0)."""
    for line in text.splitlines():
        if line.startswith(prefix):
            return float(line.rpartition(" ")[2])
    return 0.0


def counted(text: str) -> float:
    """Paging intakes counted against I10, within or over (which one is the
    host's speed, not the code's)."""
    return series(
        text, 'hyperdjango_pager_i10_intakes_total{result="within"}'
    ) + series(text, 'hyperdjango_pager_i10_intakes_total{result="over"}')


def doctor(
    category: str, args: list[str], env: dict[str, str]
) -> dict[str, tuple[str, str]] | None:
    """``hyper doctor --category <category> --json``: each check's (status,
    message) by name; None (and a failed check) when no report came back."""
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.cli",
            "doctor",
            *args,
            "--category",
            category,
            "--json",
        ],
        cwd=REPO_ROOT,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=DOCTOR_TIMEOUT_SECONDS,
    )
    start = proc.stdout.find("{")
    try:
        report = parse_json_object(proc.stdout[max(start, 0) :])
    except E2EContractError as exc:
        check(
            f"hyper doctor --category {category} --json answers a JSON report",
            False,
            f"exit={proc.returncode} {exc}\n{proc.stderr[-1500:]}",
        )
        return None
    return {
        field(chk, "name", str): (field(chk, "status", str), field(chk, "message", str))
        for found in objs(report, "categories")
        if field(found, "name", str) == category
        for chk in objs(found, "checks")
    }


def status_of(found: dict[str, tuple[str, str]], name: str) -> str:
    return found.get(name, ("", ""))[0]


def doctor_scrapes(port: int) -> None:
    """The doctor's own probe reads the gated /metrics with the platform's
    scrape token (row C36), and without it says the answer was a 404 — not
    that no route serves /metrics."""
    probe = {"HYPER_TELEMETRY_ENABLED": "1", "HYPER_PORT": str(port)}
    with_token = doctor(
        "observability", [], {**probe, "HYPER_TELEMETRY_SCRAPE_TOKEN": TOKEN}
    )
    without = doctor("observability", [], {**probe, "HYPER_TELEMETRY_SCRAPE_TOKEN": ""})
    if with_token is None or without is None:
        return
    endpoint = with_token.get("metrics_endpoint", ("", ""))
    bare = without.get("metrics_endpoint", ("", ""))
    check(
        "hyper doctor presents TELEMETRY_SCRAPE_TOKEN and reads the gated "
        "/metrics; without it the verdict names the 404 and the token",
        endpoint[0] == "pass" and bare[0] == "warn" and "404" in bare[1],
        repr((endpoint, bare)),
    )


def tour(base: str) -> None:
    scraper = Session(base)
    auth = {"authorization": f"Scrape {TOKEN}"}
    bare = scraper.get("/metrics")
    wrong = scraper.get("/metrics", {"authorization": "Scrape nope"})
    check(
        "/metrics: no token, or another, is the unified 404",
        is_unified(bare, 404) and is_unified(wrong, 404),
        repr((bare.status, bare.body[:200], wrong.status, wrong.body[:200])),
    )
    readiness = obj(scraper.get("/ready").expect(200))
    check(
        "readiness names the cross-replica channel listener (§5 rule 4), "
        "listening, beside the deadline sweeper",
        field(readiness, "checks.channel_layer", str) == "ok"
        and field(readiness, "checks.deadline_sweeper", str) == "ok",
        repr(readiness),
    )
    lead = sign_in(base, "maya")
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    key = field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "obs"}, headers=IN_ACME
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
            "dedup_key": "obs-e2e",
            "payload": {"summary": "db down", "source": "db-1", "severity": "critical"},
        },
    ).expect(202)

    def scraped() -> str:
        answer = scraper.get("/metrics", auth)
        return answer.body if answer.status == 200 else ""

    def ready() -> bool:
        text = scraped()
        return (
            counted(text) >= 1
            and series(
                text,
                'hyperdjango_pager_open_incidents{state="triggered",urgency="high"}',
            )
            >= 1
        )

    # The check below says what the exposition held.
    with contextlib.suppress(TimeoutError):
        wait_until(
            ready,
            SCRAPE_WAIT_SECONDS,
            interval_s=SCRAPE_INTERVAL_SECONDS,
            desc="the paging intake and the open incident in the exposition",
        )
    answer = scraper.get("/metrics", auth)
    text = answer.body if answer.status == 200 else ""
    check(
        "with the token: the paging intake counted against I10 once, its "
        "latency, the open incident (the database's count), the platform's "
        "message attempts",
        counted(text) == 1
        and series(text, "hyperdjango_pager_ingest_to_page_seconds_count") == 1
        and series(
            text, 'hyperdjango_pager_open_incidents{state="triggered",urgency="high"}'
        )
        >= 1
        and "hyperdjango_pager_escalation_step_lag_seconds" in text
        and "hyperdjango_message_attempts_total" in text,
        f"{answer.status} "
        + " | ".join(
            line for line in answer.body.splitlines() if line.startswith("hyperpager_")
        )[:1500],
    )
    # A valid key sending what ingest refuses (row C33): counted, and noted
    # on the key with what the answer said.
    unmappable = Session(base).post(
        "/v2/enqueue",
        {"routing_key": key, "event_action": "explode", "dedup_key": "obs-x"},
    )
    refused_series = (
        'hyperdjango_pager_ingest_refused_total{route="enqueue",status="400"}'
    )

    def refusals_counted() -> bool:
        try:
            wait_until(
                lambda: series(scraped(), refused_series) >= 1,
                SCRAPE_WAIT_SECONDS,
                interval_s=SCRAPE_INTERVAL_SECONDS,
                desc="the refusal counted",
            )
        except TimeoutError:
            return False
        return True

    keys = objs(
        lead.get(f"/api/services/{service_id}/keys", IN_ACME).expect(200), "results"
    )
    noted = [k for k in keys if k["last_refused_at"] is not None]
    check(
        "a refused payload is noted on its key, with what the answer said, and counted",
        unmappable.status == 400
        and len(noted) == 1
        and noted[0]["last_refusal"] != ""
        and refusals_counted(),
        repr((unmappable.status, noted)),
    )
    bad = Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": "not-a-key",
            "event_action": "trigger",
            "dedup_key": "obs-bad",
            "payload": {"summary": "x", "source": "y", "severity": "error"},
        },
    )
    found = doctor("pager", ["--app", APP], {"HYPER_DATABASE_URL": DB_URL})
    if found is None:
        return
    check(
        "a key that does not verify is refused, and the doctor names it beside "
        "its SLO, undelivered-pages and stuck-escalation checks",
        bad.status in (401, 403, 404)
        and status_of(found, "ingest_rejections") == "warn"
        and status_of(found, "ingest_payload_refusals") == "warn"
        and status_of(found, "undelivered_pages") == "pass"
        and status_of(found, "stuck_escalations") == "pass"
        and status_of(found, "ingest_to_page_slo") in ("pass", "warn", "fail"),
        repr((bad.status, found)),
    )


def main() -> bool:
    print("=" * 64)
    print("hyperpager — observability")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    with AppRunner(
        APP,
        port=PORT,
        readiness_path="/health",
        env={
            **env,
            "HYPER_TELEMETRY_ENABLED": "1",
            "HYPER_TELEMETRY_SCRAPE_TOKEN": TOKEN,
        },
    ) as runner:
        tour(runner.url())
        doctor_scrapes(PORT)
    return finish()


if __name__ == "__main__":
    run_main(main)
