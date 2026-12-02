#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager's incident dashboard over the wire (plan row D1).

Against the running service, signed in as the seeded lead:

* ``/incidents`` is the page (filters, the rows table, the keyboard help,
  the live script) and an event that pages shows up in its rows; an htmx
  request for the same URL answers the rows alone, with ``Vary: HX-Request``;
* the filters narrow the rows: the incident is under its urgency and state,
  and absent under ``state=resolved``;
* the live stream (``/incidents/events``) carries a ``moved`` hint naming the
  incident when it is acknowledged — published after the move commits, on
  the organization's channel;
* bulk acknowledge moves the selected incidents through the verb and skips
  (never fails on) one that is not there; bulk resolve then resolves it, and
  the page shows it resolved;
* the page loads the live script (``static/live.js``) before its own and has
  the status line it writes to; the served script handles every ending the
  stream sends -- signed out (a sign-in link), no longer a member (the
  organization named), too many open (a Retry control and one retry after the
  refusal's ``retry_ms``), the channel closing (left to the browser's
  reconnect) -- read from the script, as no browser runs here (the channel
  ending itself cannot be caused over the wire: its in-process check is
  ``scripts/test_hyperpager_dashboard_live.py``);
* the stream admits two per person here (``dashboard_streams_per_person``):
  a third gets one ``refused`` event (with ``retry_ms``) and never
  subscribes; an open stream ends (``ended``, reason ``session``) once its
  session is signed out, at its next re-check -- an idle one, and a busy one
  whose hints arrive faster than the re-check interval (the re-check runs on
  the stream's schedule, never only in a gap between hints); and one whose
  member is suspended ends with reason ``membership`` naming the
  organization;
* the postmortem (row D12) is a draft from the record until saved, then the
  saved text; a blank one is 400; it exports as a Markdown attachment;
* the incident's page (row D2) lays out its moves, its page, a note written
  through the API (a blank one is 400) and its alerts and responders; one
  that does not exist is 404;
* ``/oncall`` (row D4) names each schedule's person on call now (the schedule
  API's own answer) and next and each service's first page; ``/oncall/me``
  lists a person's shifts — as many on the primary schedule as /materialize
  lays out for them — each with its calendar link;
* ``/services`` and a service's setup page (row D7) name every ingest URL on
  the server's address, its key by prefix with when it last received, and
  the event it received; a test event recorded by a writer opens its
  incident, and a plain member is refused;
* the admin (row D9) lists HyperPager's incidents and integration keys with
  their columns, never a key's hash, and refuses to add an incident — every
  table is read-only there;
* another organization's member sees none of Acme's incidents, and Acme's
  incident page is their 404.

Usage:
    uv run hyper-test e2e_hyperpager_dashboard
"""

import contextlib
import os
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import (  # noqa: E402
    ADMIN_PASSWORD,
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
from hyperdjango.testkit.e2e import SseReader  # noqa: E402
from hyperdjango.testkit.reads import (  # noqa: E402
    field,
    ints,
    obj,
    objs,
    parse_json_object,
)
from hyperdjango.threadstart import platform_thread  # noqa: E402

PORT = TEST_PORTS["hyperpager_dashboard"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

IN_ACME = {"x-org-id": "acme"}
TITLE = "dashboard e2e: checkout latency"
PRIMARY = "Operations primary"
# timing-window: the longest a committed move may take to reach the stream.
LIVE_WAIT_SECONDS = 15.0
#: The stream limits this file runs the service with (the service's
#: configuration, HYPERPAGER_*): two streams a person, a re-check a second.
STREAMS_PER_PERSON = 2
REAUTHORIZE_SECONDS = 1
#: Between one event of the busy stream's feed and the next: well inside
#: REAUTHORIZE_SECONDS, so the stream's wait for a hint never runs out.
FEED_PAUSE_SECONDS = 0.1
STRANGER = "rhea-dashboard"
STRANGER_PASSWORD = "hyperpager-e2e-dashboard-stranger"


def sign_in(base: str, username: str, password: str = SEED_PASSWORD) -> Session:
    client = Session(base)
    client.get("/login")
    client.post("/login", {"username": username, "password": password}).expect(200)
    return client


def mint_key(lead: Session) -> str:
    """A new integration key on Acme's first service."""
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    return field(
        obj(
            lead.post(
                f"/api/services/{service_id}/keys", {"name": "dash"}, headers=IN_ACME
            ).expect(201)
        ),
        "key",
        str,
    )


def trigger(base: str, lead: Session) -> int:
    """An event that pages, through a new integration key; its incident id."""
    key = mint_key(lead)
    Session(base).post(
        "/v2/enqueue",
        {
            "routing_key": key,
            "event_action": "trigger",
            "dedup_key": "dashboard-e2e",
            "payload": {"summary": TITLE, "source": "web-1", "severity": "critical"},
        },
    ).expect(202)
    found = objs(lead.get("/api/incidents", IN_ACME).expect(200), "results")
    mine = [i for i in found if field(i, "title", str) == TITLE]
    return field(mine[0], "id", int) if mine else 0


def tour(base: str) -> None:
    lead = sign_in(base, "maya")
    page = lead.get("/incidents", IN_ACME)
    check(
        "/incidents is the dashboard page: filters, the table, keyboard help, "
        "the live script",
        page.status == 200
        and 'id="filters"' in page.body
        and 'id="rows"' in page.body
        and "j / k move" in page.body
        and 'id="live-status"' in page.body
        and page.body.find("/static/live.js") < page.body.find("/static/dashboard.js"),
        page.body[:300],
    )
    script = lead.get("/static/dashboard.js")
    live = lead.get("/static/live.js")
    check(
        "the dashboard script follows the stream through the page's live "
        "script, refreshing the rows on a move and on a reconnect",
        script.status == 200
        and "window.pagerLive(" in script.body
        and "refresh, refresh" in script.body,
        script.body[-400:],
    )
    # The page's side of every ending the stream can send (dashboard.py's
    # module docstring): what it says, and whether it reconnects. No browser
    # runs here; the handlers and the reasons they branch on are read from the
    # served script.
    wired = {
        "opens the stream": 'new EventSource("/incidents/events")' in live.body,
        "refreshes on ready after a reconnect": "onResumed()" in live.body,
        "handles ended": 'addEventListener("ended"' in live.body,
        "handles refused": 'addEventListener("refused"' in live.body,
        "session: signed out, sign-in link": 'why.reason === "session"' in live.body
        and "signed out" in live.body
        and 'signIn.href = "/login"' in live.body,
        "membership: names the organization": 'why.reason === "membership"' in live.body
        and "no longer a member of" in live.body
        and "why.org" in live.body,
        "channel: left to reconnect": 'why.reason === "channel"' in live.body
        and "reconnecting" in live.body,
        "refused person: Retry control, one retry after retry_ms": 'why.reason !== "person"'
        in live.body
        and "Too many dashboards open" in live.body
        and '"Retry"' in live.body
        and "setTimeout(connect, why.retry_ms)" in live.body
        and "retriedOnce" in live.body,
        "closes where reconnecting cannot succeed": live.body.count("source.close()")
        == 2,
    }
    check(
        "the live script says why a stream ended or was refused and stops "
        "reconnecting where reconnecting cannot succeed",
        live.status == 200 and all(wired.values()),
        repr({k: v for k, v in wired.items() if not v}),
    )
    incident_id = trigger(base, lead)
    if not check("an event pages: an incident to show", incident_id > 0):
        return
    rows = lead.get("/incidents", {**IN_ACME, "hx-request": "true"})
    check(
        "an htmx request answers the rows alone, varying on HX-Request, and "
        "the new incident is in them",
        rows.status == 200
        and "<html" not in rows.body
        and TITLE in rows.body
        and "hx-request" in rows.headers.get("vary", "").lower(),
        f"{rows.headers} {rows.body[:300]}",
    )
    under = lead.get("/incidents/rows?urgency=high&state=triggered", IN_ACME)
    resolved_only = lead.get("/incidents/rows?state=resolved", IN_ACME)
    check(
        "the filters narrow the rows: under its urgency and state, not under "
        "state=resolved",
        TITLE in under.body and TITLE not in resolved_only.body,
        f"{under.body[:200]} | {resolved_only.body[:200]}",
    )

    # A browser's EventSource sends the cookie alone, so the stream acts in
    # the session's active organization: make it Acme, as a person would.
    switched = lead.post("/api/orgs/acme/switch")
    check(
        "the lead makes Acme the session's active organization",
        switched.status in (200, 204, 303),
        f"{switched.status} {switched.body[:200]}",
    )
    with lead.sse("/incidents/events") as stream:
        # The checks below say what arrived.
        with contextlib.suppress(TimeoutError):
            wait_until(
                lambda: stream.first("ready"),
                LIVE_WAIT_SECONDS,
                desc="the stream subscribed",
            )
        acked = lead.post(
            "/incidents/bulk",
            {"action": "acknowledge", "incident_ids": [incident_id, 10**9]},
            headers=IN_ACME,
        )

        def hinted() -> bool:
            return any(
                event.event == "moved"
                and field(parse_json_object(event.data), "incident_id", int)
                == incident_id
                for event in stream.events()
            )

        with contextlib.suppress(TimeoutError):
            wait_until(hinted, LIVE_WAIT_SECONDS, desc="the moved hint")
        events = stream.events()
    answer = acked.expect(200)
    check(
        "bulk acknowledge moves the incident and skips the one that is not there",
        ints(answer, "moved") == [incident_id] and ints(answer, "skipped") == [10**9],
        acked.body[:300],
    )
    check(
        "the live stream carried a moved hint naming the incident",
        stream.status == 200 and hinted(),
        repr([(e.event, e.data) for e in events][:6]),
    )
    resolved = lead.post(
        "/incidents/bulk",
        {"action": "resolve", "incident_ids": [incident_id]},
        headers=IN_ACME,
    )
    after = lead.get("/incidents/rows?state=resolved", IN_ACME)
    check(
        "bulk resolve resolves it; the rows show it resolved",
        ints(resolved.expect(200), "moved") == [incident_id] and TITLE in after.body,
        f"{resolved.body[:200]} | {after.body[:200]}",
    )

    # Row D2: the incident's own page.
    noted = lead.post(
        f"/api/incidents/{incident_id}/notes",
        {"body": "rolled back the deploy"},
        headers=IN_ACME,
    )
    blank = lead.post(
        f"/api/incidents/{incident_id}/notes", {"body": "   "}, headers=IN_ACME
    )
    page = lead.get(f"/incidents/{incident_id}", IN_ACME)
    detail = lead.get(f"/api/incidents/{incident_id}", IN_ACME).expect(200)
    check(
        "a note is written (201) and a blank one refused (400); the incident's "
        "JSON carries it",
        noted.status == 201
        and is_unified(blank, 400)
        and [field(n, "body", str) for n in objs(detail, "notes")]
        == ["rolled back the deploy"],
        f"{noted.status} {blank.status} {blank.body[:200]}",
    )
    check(
        "the incident page: its title, a timeline of the moves (triggered, "
        "acknowledged, resolved), the page, the note, the alerts and responders",
        page.status == 200
        and TITLE in page.body
        and "→ triggered" in page.body
        and "→ acknowledged" in page.body
        and "→ resolved" in page.body
        and "timeline-page" in page.body
        and "rolled back the deploy" in page.body
        and "<h2>Responders</h2>" in page.body
        and "<h2>Alerts</h2>" in page.body
        and 'id="live-status"' in page.body
        and page.body.find("/static/live.js") < page.body.find("/static/incident.js"),
        page.body[:400],
    )
    # Row D12: the postmortem, drafted from the record, saved, exported.
    drafted = lead.get(f"/api/incidents/{incident_id}/postmortem", IN_ACME).expect(200)
    body = field(drafted, "body", str)
    check(
        "an unsaved postmortem is a draft from the record: the incident's "
        "facts, its timeline (the note included), the sections to fill, links",
        field(drafted, "saved", bool) is False
        and body.startswith(f"# Postmortem: incident #{incident_id} — {TITLE}")
        and "## Timeline" in body
        and "rolled back the deploy" in body
        and "## Cause" in body
        and f"- Incident: /incidents/{incident_id}" in body,
        body[:400],
    )
    written = body.replace("_What happened, and why._", "A deploy broke checkout.")
    saved = lead.put(
        f"/api/incidents/{incident_id}/postmortem", {"body": written}, headers=IN_ACME
    )
    blank_pm = lead.put(
        f"/api/incidents/{incident_id}/postmortem", {"body": "  "}, headers=IN_ACME
    )
    again = lead.get(f"/api/incidents/{incident_id}/postmortem", IN_ACME).expect(200)
    exported = lead.get(f"/api/incidents/{incident_id}/postmortem.md", IN_ACME)
    editor_pm = lead.get(f"/incidents/{incident_id}/postmortem", IN_ACME)
    check(
        "a saved postmortem is the people's text from then on; a blank one is "
        "400; it exports as a Markdown attachment; the editor shows it",
        saved.status == 200
        and field(again, "saved", bool) is True
        and field(again, "body", str) == written
        and is_unified(blank_pm, 400)
        and exported.status == 200
        and exported.headers.get("content-type", "").startswith("text/markdown")
        and "attachment" in exported.headers.get("content-disposition", "")
        and exported.body == written
        and editor_pm.status == 200
        and "A deploy broke checkout." in editor_pm.body,
        f"{saved.status} {blank_pm.status} {exported.status} {editor_pm.status}",
    )
    missing = lead.get("/incidents/999999999", IN_ACME)
    check("an incident that does not exist is the 404", is_unified(missing, 404))

    # Row D4: who is on call, and a person's own shifts.
    schedules = objs(lead.get("/api/schedules", IN_ACME).expect(200), "results")
    primary = next(sc for sc in schedules if field(sc, "name", str) == PRIMARY)
    primary_id = field(primary, "id", int)
    now_on = field(
        obj(
            lead.get(f"/api/schedules/{primary_id}/oncall", IN_ACME).expect(200),
            "on_call",
        ),
        "user_id",
        int,
    )
    people = {
        field(u, "user_id", int): field(u, "username", str)
        for u in objs(
            lead.get("/api/orgs/acme/members", IN_ACME).expect(200), "results"
        )
    }
    overview = lead.get("/oncall", IN_ACME)
    check(
        "/oncall: every schedule with who is on call now (the schedule API's "
        "own answer) and next, and every service with who it pages first",
        overview.status == 200
        and PRIMARY in overview.body
        and people.get(now_on, "?") in overview.body
        and "Paged first now" in overview.body
        and "<h2>Services</h2>" in overview.body,
        overview.body[:400],
    )
    tom = sign_in(base, "tom")
    tom.post("/api/orgs/acme/switch")
    tom_id = field(tom.get("/api/me").expect(200), "id", int)
    mine = tom.get("/oncall/me")
    start = datetime.now(UTC)
    laid = lead.get(
        f"/api/schedules/{primary_id}/materialize?start="
        f"{quote(start.isoformat(), safe='')}&end="
        f"{quote((start + timedelta(days=14)).isoformat(), safe='')}",
        IN_ACME,
    ).expect(200)
    toms_turns = [c for c in objs(laid, "covers") if field(c, "user_id", int) == tom_id]
    check(
        "/oncall/me: the person's own shifts over two weeks — as many on the "
        "primary schedule as /materialize lays out for them — with a calendar "
        "link each",
        mine.status == 200
        and len(toms_turns) > 0
        and mine.body.count(f"{PRIMARY}</td>") == len(toms_turns)
        and f"calendar?user_id={tom_id}" in mine.body,
        f"{len(toms_turns)} {mine.body[:400]}",
    )

    # Row D7: a service's integration setup.
    services = objs(lead.get("/api/services", IN_ACME).expect(200), "results")
    service_id = field(services[0], "id", int)
    service_name = field(services[0], "name", str)
    keys = objs(
        lead.get(f"/api/services/{service_id}/keys", IN_ACME).expect(200), "results"
    )
    used = [k for k in keys if field(k, "name", str) == "dash"]
    setup = lead.get(f"/services/{service_id}", IN_ACME)
    listing = lead.get("/services", IN_ACME)
    check(
        "/services lists them; a service's setup page names every ingest URL on "
        "this address, its key by prefix with when it last received, and the "
        "event it received",
        listing.status == 200
        and f'href="/services/{service_id}"' in listing.body
        and setup.status == 200
        and f"{base}/v2/enqueue" in setup.body
        and f"{base}/v2/alertmanager" in setup.body
        and bool(used)
        and field(used[0], "key_prefix", str) in setup.body
        and "never — not verified yet" not in setup.body.split("dash</td>")[1][:400]
        and TITLE in setup.body,
        setup.body[:400],
    )
    by_member = tom.post(f"/services/{service_id}/test", {})
    tested = lead.post(f"/services/{service_id}/test", {}, headers=IN_ACME)
    opened = [
        i
        for i in objs(lead.get("/api/incidents", IN_ACME).expect(200), "results")
        if field(i, "title", str) == f"Test event for {service_name}"
    ]
    check(
        "a test event is recorded through the intake by a writer (201) and "
        "opens its incident; a plain member is refused (403)",
        tested.status == 201 and bool(opened) and is_unified(by_member, 403),
        f"{tested.status} {by_member.status} {tested.body[:200]}",
    )

    # Row D9: the admin reads every HyperPager table and writes none.
    operator = Session(base)
    operator.get("/admin/login/")
    signed = operator.post(
        "/admin/login/",
        body=f"username=admin&password={ADMIN_PASSWORD}",
        content_type="application/x-www-form-urlencoded",
    )
    rows = operator.get("/admin/pager-incidents/")
    keys_listed = operator.get("/admin/pager-integration-keys/")
    adding = operator.get("/admin/pager-incidents/add/")
    # The admin reads the operator's active organization; its columns, its
    # refusal to write and the credentials it never shows are what the
    # registration decides.
    shown = {
        "signed in": signed.status in (200, 302, 303),
        "incidents listed": rows.status == 200,
        "incident title column": "title" in rows.body.lower(),
        "keys listed": keys_listed.status == 200,
        "key prefix column": "key prefix" in keys_listed.body.lower(),
        "no key hash": "key hash" not in keys_listed.body.lower()
        and "key_hash" not in keys_listed.body.lower(),
        "add refused": adding.status in (403, 404, 405),
    }
    check(
        "the admin lists HyperPager's incidents and integration keys with "
        "their columns, never a key's hash, and refuses to add an incident "
        "(every table read-only)",
        all(shown.values()),
        repr({k: v for k, v in shown.items() if not v}),
    )

    stranger = Session(base)
    stranger.get("/register")
    created = stranger.post(
        "/register", {"username": STRANGER, "password": STRANGER_PASSWORD}
    )
    theirs = stranger.get("/incidents/rows")
    their_page = stranger.get(f"/incidents/{incident_id}")
    their_pm = stranger.get(f"/api/incidents/{incident_id}/postmortem")
    check(
        "another organization's member sees none of Acme's incidents, and "
        "Acme's incident page is the 404 a missing one is",
        created.status == 201
        and theirs.status == 200
        and TITLE not in theirs.body
        and is_unified(their_page, 404)
        and is_unified(their_pm, 404),
        f"{created.status} {theirs.status} {their_page.status} {theirs.body[:200]}",
    )


def stream_admission(base: str) -> None:
    """A person's streams past the per-person limit are refused with one
    ``refused`` event (the worker freed at once); an open stream whose
    session ends -- a sign-out -- ends at its next re-check."""
    # A person the tour opened no stream for: a stream the tour closed holds
    # its place until the server next writes to it (the SSE heartbeat).
    lead = sign_in(base, "ines")
    held = [lead.sse("/incidents/events") for _ in range(STREAMS_PER_PERSON)]
    try:
        with contextlib.suppress(TimeoutError):
            wait_until(
                lambda: all(stream.first("ready") for stream in held),
                LIVE_WAIT_SECONDS,
                desc="the person's streams subscribed",
            )
        with lead.sse("/incidents/events") as extra:
            with contextlib.suppress(TimeoutError):
                wait_until(
                    lambda: extra.first("refused"),
                    LIVE_WAIT_SECONDS,
                    desc="the extra stream refused",
                )
            refused = extra.first("refused")
        refusal = parse_json_object(refused.data) if refused is not None else {}
        check(
            f"a person's streams past {STREAMS_PER_PERSON} are refused (reason "
            "person, with the retry_ms a page waits before its one retry) and "
            "never subscribe",
            all(stream.first("ready") for stream in held)
            and refused is not None
            and field(refusal, "reason", str) == "person"
            and field(refusal, "retry_ms", int) > 0
            and extra.first("ready") is None,
            repr([(e.event, e.data) for e in extra.events()][:4]),
        )
    finally:
        for stream in held:
            stream.close()

    leaving = sign_in(base, "tom")
    # The stream subscribes to the session's active organization: Acme.
    leaving.post("/api/orgs/acme/switch")
    with leaving.sse("/incidents/events") as stream:
        with contextlib.suppress(TimeoutError):
            wait_until(
                lambda: stream.first("ready"),
                LIVE_WAIT_SECONDS,
                desc="the stream subscribed",
            )
        leaving.post("/logout", {}).expect(200)
        with contextlib.suppress(TimeoutError):
            wait_until(
                lambda: stream.first("ended"),
                LIVE_WAIT_SECONDS,
                desc="the stream ended after the sign-out",
            )
        check(
            "an open stream ends once its session is signed out (reason session)",
            stream.first("ready") is not None and ended_by(stream) == "session",
            f"{stream.status} {[(e.event, e.data) for e in stream.events()][:6]}",
        )

    # A busy stream: hints arrive every FEED_PAUSE_SECONDS, faster than the
    # re-check interval, from before the sign-out until the stream ends.
    key = mint_key(sign_in(base, "maya"))
    busy = sign_in(base, "tom")
    busy.post("/api/orgs/acme/switch")
    with busy.sse("/incidents/events") as stream:
        with contextlib.suppress(TimeoutError):
            wait_until(
                lambda: stream.first("ready"),
                LIVE_WAIT_SECONDS,
                desc="the busy stream subscribed",
            )
        stop = threading.Event()
        feed = platform_thread(lambda: feed_moves(base, key, stop), name="feed")
        feed.start()
        try:
            with contextlib.suppress(TimeoutError):
                wait_until(
                    lambda: stream.first("moved"),
                    LIVE_WAIT_SECONDS,
                    desc="the feed's first hint",
                )
            busy.post("/logout", {}).expect(200)
            signed_out = len(stream.events())
            with contextlib.suppress(TimeoutError):
                wait_until(
                    lambda: stream.first("ended"),
                    LIVE_WAIT_SECONDS,
                    desc="the busy stream ended after the sign-out",
                )
        finally:
            stop.set()
            feed.join(LIVE_WAIT_SECONDS)
        after = [e.event for e in stream.events()[signed_out:]]
        check(
            "a busy stream -- hints faster than the re-check interval -- still "
            "ends once its session is signed out (reason session)",
            ended_by(stream) == "session" and "moved" in after,
            f"{stream.status} {after[:12]} {[(e.event, e.data) for e in stream.events()][-3:]}",
        )

    # A member suspended while their stream is open: the session still names
    # them, the membership no longer grants anything.
    owner = sign_in(base, "maya")
    acme_name = field(obj(owner.get("/api/orgs/acme").expect(200)), "name", str)
    member = sign_in(base, "tom")
    member.post("/api/orgs/acme/switch")
    member_id = field(member.get("/api/me").expect(200), "id", int)
    with member.sse("/incidents/events") as stream:
        with contextlib.suppress(TimeoutError):
            wait_until(
                lambda: stream.first("ready"),
                LIVE_WAIT_SECONDS,
                desc="the member's stream subscribed",
            )
        owner.post(
            f"/api/orgs/acme/members/{member_id}/suspend",
            {"reason": "dashboard e2e"},
            headers=IN_ACME,
        ).expect(200)
        try:
            with contextlib.suppress(TimeoutError):
                wait_until(
                    lambda: stream.first("ended"),
                    LIVE_WAIT_SECONDS,
                    desc="the stream ended after the suspension",
                )
        finally:
            owner.post(
                f"/api/orgs/acme/members/{member_id}/unsuspend",
                {"reason": "dashboard e2e"},
                headers=IN_ACME,
            ).expect(200)
        ended = stream.first("ended")
        data = parse_json_object(ended.data) if ended is not None else {}
        check(
            "an open stream of a member suspended under it ends (reason "
            "membership) naming the organization the page says they left",
            ended is not None
            and field(data, "reason", str) == "membership"
            and field(data, "org", str) == acme_name,
            f"{stream.status} {[(e.event, e.data) for e in stream.events()][:6]}",
        )


def ended_by(stream: SseReader) -> str:
    """The reason the stream's ``ended`` event names; "" when none came."""
    ended = stream.first("ended")
    if ended is None:
        return ""
    return field(parse_json_object(ended.data), "reason", str)


def feed_moves(base: str, key: str, stop: threading.Event) -> None:
    """Acme moves every FEED_PAUSE_SECONDS until ``stop`` is set: one alert,
    triggered and resolved in turn, each event a move on the organization's
    live channel."""
    turn = 0
    while not stop.wait(FEED_PAUSE_SECONDS):
        Session(base).post(
            "/v2/enqueue",
            {
                "routing_key": key,
                "event_action": "trigger" if turn % 2 == 0 else "resolve",
                "dedup_key": "dashboard-e2e-busy",
                "payload": {"summary": "busy", "source": "web-1", "severity": "info"},
            },
        ).expect(202)
        turn += 1


def main() -> bool:
    print("=" * 64)
    print("hyperpager — the incident dashboard")
    print("=" * 64)
    env = {"HYPER_DATABASE_URL": DB_URL}
    try:
        hyper_setup(APP, seed=SEED, drop=True, env={**os.environ, **env})
    except HyperSetupError as exc:
        print(exc)
        check("database set up and seeded", False, str(exc)[:500])
        return finish()
    limits = {
        "HYPERPAGER_DASHBOARD_STREAMS_PER_PERSON": str(STREAMS_PER_PERSON),
        "HYPERPAGER_DASHBOARD_REAUTHORIZE_SECONDS": str(REAUTHORIZE_SECONDS),
    }
    with AppRunner(
        APP, port=PORT, readiness_path="/health", env={**env, **limits}
    ) as runner:
        tour(runner.url())
        stream_admission(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
