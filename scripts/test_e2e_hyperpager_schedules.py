#!/usr/bin/env python3
# hyper-test: e2e
"""HyperPager's schedule API end to end, on the native server (plan row A19).

What this proves over the wire:

* the seeded, published schedule answers who is on call now and at an instant
  inside its override, has no gap in the coming week, and lays the week out as
  one unbroken run of intervals;
* a write that would leave that published schedule with nobody on call is the
  unified 409 naming the gap in ``errors.coverage_gap`` — and nothing was
  written (the version did not move);
* a draft is created, given a layer, published, overridden; an override that
  shares an instant with another is 409; a draft may be left with a gap;
* every refusal is the unified body with the right status: an unknown zone, a
  stranger in a rotation, a handoff outside the day, a naive or reversed or
  over-long horizon, an id past the column, a position past the layers, a
  coverage window past a year — 400; a schedule that does not exist — 404;
* a plain member reads and is refused writes (403); a stranger's request for
  Acme's schedule is the 404 a missing one is, from their own organization and
  in a write;
* the schedule pages (row D3): the list and the editor; a preview of a layer
  the published schedule would refuse shows its gaps and would_refuse and
  writes nothing; on a draft, the preview is what the save makes — the same
  people handing off at the same instants;
* a roster is generated for a schedule (row E4): previewed, one person on
  call at every instant, back to back over the horizon, nothing written;
  applied, the schedule lays out exactly its shifts; a cap below the demand
  is infeasible naming coverage and the cap; a stranger is 400, a member 403;
* the schedule exports as an iCalendar (row A7): text/calendar framed as
  RFC 5545 requires (CRLF, lines of at most 75 octets), a VCALENDAR 2.0 whose
  every VEVENT has its required properties, parsed back by the ``icalendar``
  library into exactly the intervals /materialize lays out (at the whole
  seconds an iCalendar instant states), with UIDs that
  hold across fetches, and ``?user_id=`` one person's shifts;
* shifts are handed off (row A6): a member hands their own shift off (201,
  the taker on call there) and is refused somebody else's (403); a shift its
  user is not on call for is 400; a writer swaps two people's turns (201,
  each on call in the other's) and cancels an override a member may not
  (403 / 200, the turn its layer's again);
* an organization key reads with the read scope and is refused writes without
  the write scope, whatever its creator's role;
* the OpenAPI document names the routes.

Each phase states its own precondition and stops the tour when it fails.

Usage:
    uv run hyper-test e2e_hyperpager_schedules
"""

import os
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

from icalendar import Calendar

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
    arr,
    field,
    nullable,
    nullable_obj,
    obj,
    objs,
    strs,
)
from hyperdjango.types import JSONObject  # noqa: E402

PORT = TEST_PORTS["hyperpager_schedules"]
APP = service_app("hyperpager")
SEED = service_seed("hyperpager")

# env-boundary: suite-local database locator, the same one every service e2e
# file resolves, not a framework configuration read.
DB_URL = isolated_database_url()

ACME = "acme"
IN_ACME = {"x-org-id": ACME}
PRIMARY = "Operations primary"
STRANGER = "rhea"
STRANGER_PASSWORD = "hyperpager-e2e-schedules-stranger"
FAR_ID = 10**12
"""A schedule id the path grammar admits and no schedule column holds."""


@dataclass(frozen=True, slots=True)
class People:
    maya: int
    tom: int
    ines: int


@dataclass(frozen=True, slots=True)
class Tour:
    base: str
    lead: Session
    people: People
    primary: int


def setup_database() -> bool:
    env = dict(os.environ)
    env["HYPER_DATABASE_URL"] = DB_URL
    try:
        hyper_setup(APP, seed=SEED, drop=True, env=env)
    except HyperSetupError as exc:
        print(exc)
        return False
    return True


def login(base: str, username: str, password: str) -> Session | None:
    client = Session(base)
    client.get("/login")
    resp = client.post("/login", {"username": username, "password": password})
    if not check(f"{username} signs in", resp.status == 200, resp.body[:200]):
        return None
    return client


def at_query(when: str) -> str:
    """``when`` as a query value — an offset's ``+`` would read as a space."""
    return quote(when, safe="")


def iso(moment: datetime) -> str:
    return moment.isoformat()


def phase_people(base: str) -> tuple[Session, People] | None:
    ids: dict[str, int] = {}
    lead: Session | None = None
    for username in ("maya", "tom", "ines"):
        client = login(base, username, SEED_PASSWORD)
        if client is None:
            return None
        ids[username] = field(client.get("/api/me", IN_ACME).expect(200), "id", int)
        if username == "maya":
            lead = client
    if lead is None:
        return None
    return lead, People(ids["maya"], ids["tom"], ids["ines"])


def phase_seeded(base: str, lead: Session, people: People) -> int | None:
    listed = objs(lead.get("/api/schedules", IN_ACME).expect(200), "results")
    primary = next((s for s in listed if field(s, "name", str) == PRIMARY), None)
    if not check("the seeded schedule is listed", primary is not None, str(listed)):
        return None
    schedule_id = field(primary, "id", int)
    check(
        "…published for 28 days",
        field(primary, "published", bool) is True
        and field(primary, "coverage_days", int) == 28,
        str(primary),
    )
    detail = lead.get(f"/api/schedules/{schedule_id}", IN_ACME).expect(200)
    layers = objs(detail, "layers")
    check(
        "its weekly rotation and business-hours layer are in force",
        sorted(field(layer, "position", int) for layer in layers) == [0, 1],
        str(layers),
    )
    overrides = objs(detail, "overrides")
    check(
        "…and Ines's override lies ahead",
        [field(o, "user_id", int) for o in overrides] == [people.ines],
        str(overrides),
    )
    now = lead.get(f"/api/schedules/{schedule_id}/oncall", IN_ACME).expect(200)
    on_call = nullable_obj(now, "on_call")
    check(
        "somebody of the team is on call now",
        on_call is not None
        and field(on_call, "user_id", int) in (people.maya, people.tom, people.ines),
        str(now),
    )
    if overrides:
        inside = at_query(field(overrides[0], "valid_from", str))
        then = lead.get(
            f"/api/schedules/{schedule_id}/oncall?at={inside}", IN_ACME
        ).expect(200)
        covered_by = nullable_obj(then, "on_call")
        check(
            "inside the override, Ines is on call by the override",
            covered_by is not None
            and field(covered_by, "user_id", int) == people.ines
            and field(covered_by, "kind", str) == "override",
            str(then),
        )
    week = lead.get(f"/api/schedules/{schedule_id}/coverage?days=7", IN_ACME).expect(
        200
    )
    check(
        "the coming week has no gap",
        field(week, "covered", bool) is True and arr(week, "gaps") == [],
        str(week),
    )
    laid = lead.get(f"/api/schedules/{schedule_id}/materialize", IN_ACME).expect(200)
    covers = objs(laid, "covers")
    joined = all(
        field(a, "end", str) == field(b, "start", str)
        for a, b in zip(covers, covers[1:], strict=False)
    )
    check(
        "the week lays out as one unbroken run of intervals",
        bool(covers)
        and field(covers[0], "start", str) == field(laid, "start", str)
        and field(covers[-1], "end", str) == field(laid, "end", str)
        and joined,
        str(laid)[:400],
    )
    return schedule_id


def phase_published_refusal(tour: Tour) -> None:
    path = f"/api/schedules/{tour.primary}"
    before = field(tour.lead.get(path, IN_ACME).expect(200), "version", int)
    ended = tour.lead.delete(f"{path}/layers/0", IN_ACME)
    refused = is_unified(ended, 409)
    check(
        "ending the base rotation of a published schedule is the 409",
        refused,
        f"{ended.status} {ended.body[:300]}",
    )
    if refused:
        gap = strs(ended.object(), "errors.coverage_gap")
        check("…naming the gap as two instants", len(gap) == 2, str(gap))
    narrowed = tour.lead.put(
        f"{path}/layers/0",
        {
            "zone": "America/New_York",
            "start_date": "2026-01-05",
            "handoff_minutes": [540],
            "member_user_ids": [tour.people.tom],
            "restrictions": [{"start_minute": 540, "end_minute": 1020}],
        },
        headers=IN_ACME,
    )
    check(
        "narrowing it to one weekday's hours is the 409 too",
        is_unified(narrowed, 409),
        f"{narrowed.status} {narrowed.body[:300]}",
    )
    after = field(tour.lead.get(path, IN_ACME).expect(200), "version", int)
    check("…and neither wrote anything", after == before, f"{before} → {after}")


def phase_calendar_ends(tour: Tour) -> None:
    """Instants at the calendar's ends are caller input like any other: an
    answer, or the 400 naming why — never a 500."""
    path = f"/api/schedules/{tour.primary}"
    last = at_query("9999-12-31T23:59:59.999999+00:00")
    at_end = tour.lead.get(f"{path}/oncall?at={last}", IN_ACME)
    check(
        "the calendar's last instant has somebody on call (the rotation runs on)",
        at_end.status == 200 and nullable_obj(at_end.object(), "on_call") is not None,
        f"{at_end.status} {at_end.body[:200]}",
    )
    first = at_query("0001-01-01T00:00:00+00:00")
    at_start = tour.lead.get(f"{path}/oncall?at={first}", IN_ACME)
    check(
        "the calendar's first instant is before every layer: nobody is on call",
        at_start.status == 200 and nullable_obj(at_start.object(), "on_call") is None,
        f"{at_start.status} {at_start.body[:200]}",
    )
    tail = at_query("9999-12-25T00:00:00+00:00")
    laid = tour.lead.get(f"{path}/materialize?start={tail}", IN_ACME)
    body = laid.expect(200)
    covers = objs(body, "covers")
    check(
        "a week asked for from late in year 9999 stops at the calendar's end",
        field(body, "end", str) == "9999-12-31T23:59:59.999999+00:00"
        and bool(covers)
        and field(covers[-1], "end", str) == field(body, "end", str),
        str(body)[:300],
    )


def phase_draft(tour: Tour) -> None:
    lead, people = tour.lead, tour.people
    no_team = lead.post(
        "/api/schedules",
        {"name": "Orphan", "zone": "Europe/Berlin", "team_id": 999_999},
        headers=IN_ACME,
    )
    check(
        "a team the organization does not have is the 400",
        is_unified(no_team, 400),
        no_team.body[:200],
    )
    made = lead.post(
        "/api/schedules",
        {"name": "Database secondary", "zone": "Europe/Berlin"},
        headers=IN_ACME,
    )
    created = made.expect(201)
    schedule_id = field(created, "id", int)
    check(
        "a new schedule is a draft at version 1",
        field(created, "published", bool) is False
        and field(created, "version", int) == 1,
        str(created),
    )
    again = lead.post(
        "/api/schedules",
        {"name": "Database secondary", "zone": "UTC"},
        headers=IN_ACME,
    )
    check(
        "a second schedule of the same name is the 409",
        is_unified(again, 409),
        f"{again.status} {again.body[:200]}",
    )
    path = f"/api/schedules/{schedule_id}"
    start = (datetime.now(UTC) - timedelta(days=7)).date().isoformat()
    layer: JSONObject = {
        "name": "Secondary",
        "zone": "Europe/Berlin",
        "start_date": start,
        "handoff_minutes": [540],
        "member_user_ids": [people.tom, people.ines],
    }
    put = lead.put(f"{path}/layers/0", layer, headers=IN_ACME).expect(200)
    check(
        "a layer is put at position 0 from now on",
        field(put, "position", int) == 0 and nullable(put, "valid_until", str) is None,
        str(put),
    )
    check(
        "…and the write raised the version",
        field(lead.get(path, IN_ACME).expect(200), "version", int) == 2,
    )
    published = lead.post(f"{path}/publish", {"coverage_days": 14}, headers=IN_ACME)
    report = obj(published.expect(200), "coverage")
    check(
        "publishing for 14 days reports the window covered",
        field(report, "covered", bool) is True,
        str(report),
    )
    soon = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    window = {
        "user_id": people.maya,
        "valid_from": iso(soon),
        "valid_until": iso(soon + timedelta(hours=3)),
    }
    lead.post(f"{path}/overrides", window, headers=IN_ACME).expect(201)
    clash = lead.post(
        f"{path}/overrides",
        {**window, "valid_from": iso(soon + timedelta(hours=1))},
        headers=IN_ACME,
    )
    check(
        "an override sharing an instant with another is the 409",
        is_unified(clash, 409),
        clash.body[:200],
    )
    middle = at_query(iso(soon + timedelta(hours=1)))
    then = lead.get(f"{path}/oncall?at={middle}", IN_ACME).expect(200)
    by = nullable_obj(then, "on_call")
    check(
        "inside it Maya is on call by the override",
        by is not None
        and field(by, "user_id", int) == people.maya
        and field(by, "kind", str) == "override",
        str(then),
    )
    lead.post(f"{path}/publish", {"coverage_days": 0}, headers=IN_ACME).expect(200)
    ended = lead.delete(f"{path}/layers/0", IN_ACME)
    check(
        "a draft may be left with a gap: its layer ends",
        ended.status == 200,
        ended.body[:200],
    )
    none_left = lead.delete(f"{path}/layers/0", IN_ACME)
    check(
        "ending a position with nothing in force is the 404",
        is_unified(none_left, 404),
        none_left.body[:200],
    )
    phase_refusals(tour, path, layer)


def phase_refusals(tour: Tour, path: str, layer: JSONObject) -> None:
    lead = tour.lead
    bad_bodies = {
        "an unknown zone": {**layer, "zone": "Mars/Olympus"},
        "an account outside the organization": {
            **layer,
            "member_user_ids": [tour.people.tom, 999_999],
        },
        "a handoff outside the day": {**layer, "handoff_minutes": [1440]},
        "a handoff named twice": {**layer, "handoff_minutes": [540, 540]},
        "a start date that is a datetime": {**layer, "start_date": "2026-01-05T09:00"},
    }
    for what, body in bad_bodies.items():
        resp = lead.put(f"{path}/layers/0", body, headers=IN_ACME)
        check(
            f"a layer with {what} is the 400",
            is_unified(resp, 400),
            f"{resp.status} {resp.body[:200]}",
        )
    past = lead.put(f"{path}/layers/16", layer, headers=IN_ACME)
    check(
        "a position past the layers is the 400", is_unified(past, 400), past.body[:200]
    )
    reads = {
        "a naive instant": f"{path}/oncall?at=2026-11-01T09:00:00",
        "a reversed horizon": (
            f"{path}/materialize?start=2026-11-08T00:00:00Z&end=2026-11-01T00:00:00Z"
        ),
        "a horizon past a year": (
            f"{path}/materialize?start=2026-01-01T00:00:00Z&end=2027-06-01T00:00:00Z"
        ),
        "a coverage window past a year": f"{path}/coverage?days=367",
        "an id past the column": f"/api/schedules/{FAR_ID}",
    }
    for what, url in reads.items():
        resp = lead.get(url, IN_ACME)
        check(
            f"{what} is the 400",
            is_unified(resp, 400),
            f"{resp.status} {resp.body[:200]}",
        )
    too_long = lead.post(f"{path}/publish", {"coverage_days": 367}, headers=IN_ACME)
    check(
        "publishing past a year is the 400",
        is_unified(too_long, 400),
        too_long.body[:200],
    )
    missing = lead.get("/api/schedules/999999", IN_ACME)
    check(
        "a schedule that does not exist is the 404",
        is_unified(missing, 404),
        missing.body[:200],
    )


def phase_member(tour: Tour) -> None:
    tom = login(tour.base, "tom", SEED_PASSWORD)
    if tom is None:
        return
    read = tom.get(f"/api/schedules/{tour.primary}/oncall", IN_ACME)
    check("a member reads who is on call", read.status == 200, read.body[:200])
    made = tom.post("/api/schedules", {"name": "Mine", "zone": "UTC"}, headers=IN_ACME)
    check("…and is refused creating a schedule", is_unified(made, 403), made.body[:200])
    ended = tom.delete(f"/api/schedules/{tour.primary}/layers/1", IN_ACME)
    check("…and ending a layer", is_unified(ended, 403), ended.body[:200])


def phase_stranger(tour: Tour) -> None:
    stranger = Session(tour.base)
    stranger.get("/register")
    created = stranger.post(
        "/register", {"username": STRANGER, "password": STRANGER_PASSWORD}
    )
    if not check("a stranger registers", created.status == 201, created.body[:200]):
        return
    own_id = field(stranger.get("/api/me").expect(200), "id", int)
    seen = stranger.get(f"/api/schedules/{tour.primary}")
    check(
        "from their own organization, Acme's schedule is the 404",
        is_unified(seen, 404),
        f"{seen.status} {seen.body[:200]}",
    )
    listed = objs(stranger.get("/api/schedules").expect(200), "results")
    check("…and their list does not name it", listed == [], str(listed))
    written = stranger.put(
        f"/api/schedules/{tour.primary}/layers/0",
        {
            "zone": "UTC",
            "start_date": "2026-01-05",
            "handoff_minutes": [0],
            "member_user_ids": [own_id],
        },
    )
    check(
        "…and writing to it is the 404 too",
        is_unified(written, 404),
        f"{written.status} {written.body[:200]}",
    )


def phase_keys(tour: Tour) -> None:
    minted = tour.lead.post(
        f"/api/orgs/{ACME}/keys",
        {"name": "status-page", "scopes": "pager.schedules.read"},
    )
    raw = field(minted.expect(201), "key", str)
    machine = Session(tour.base)
    bearer = {"authorization": f"Bearer {raw}"}
    read = machine.get(f"/api/schedules/{tour.primary}/oncall", bearer)
    check("a read-scoped key reads who is on call", read.status == 200, read.body[:200])
    made = machine.post(
        "/api/schedules", {"name": "By key", "zone": "UTC"}, headers=bearer
    )
    check(
        "…and is refused a write, though its creator owns the organization",
        is_unified(made, 403),
        f"{made.status} {made.body[:200]}",
    )
    both = tour.lead.post(
        f"/api/orgs/{ACME}/keys",
        {"name": "terraform", "scopes": "pager.schedules.read,pager.schedules.write"},
    )
    writer = {"authorization": f"Bearer {field(both.expect(201), 'key', str)}"}
    by_key = machine.post(
        "/api/schedules", {"name": "By key", "zone": "UTC"}, headers=writer
    )
    check(
        "a key with the write scope creates one",
        by_key.status == 201,
        by_key.body[:200],
    )


def layer_turns(tour: Tour, start: datetime, days: int) -> list[JSONObject]:
    """The layer turns of the seeded schedule over ``days`` from ``start``."""
    end = start + timedelta(days=days)
    laid = tour.lead.get(
        f"/api/schedules/{tour.primary}/materialize?start={at_query(iso(start))}"
        f"&end={at_query(iso(end))}",
        IN_ACME,
    ).expect(200)
    return [c for c in objs(laid, "covers") if field(c, "kind", str) == "layer"]


def on_call_at(tour: Tour, when: str) -> int:
    answer = tour.lead.get(
        f"/api/schedules/{tour.primary}/oncall?at={at_query(when)}", IN_ACME
    ).expect(200)
    return field(obj(answer, "on_call"), "user_id", int)


def phase_handoffs(tour: Tour) -> None:
    """Row A6 over the wire: a member hands off their own shift, not anybody
    else's; a writer swaps two people's turns and cancels an override."""
    tom = login(tour.base, "tom", SEED_PASSWORD)
    if tom is None:
        return
    path = f"/api/schedules/{tour.primary}"
    turns = layer_turns(tour, datetime.now(UTC) + timedelta(days=15), 7)
    toms = [c for c in turns if field(c, "user_id", int) == tour.people.tom]
    others = [c for c in turns if field(c, "user_id", int) != tour.people.tom]
    if not check(
        "the seeded rotation gives tom and others turns",
        bool(toms and others),
        str(turns),
    ):
        return
    mine, theirs = toms[0], others[0]
    start = field(mine, "start", str)
    end = iso(datetime.fromisoformat(start) + timedelta(hours=1))
    taken = tom.post(
        f"{path}/shifts/take",
        {
            "from_user_id": tour.people.tom,
            "to_user_id": tour.people.ines,
            "start": start,
            "end": end,
        },
        headers=IN_ACME,
    )
    middle = iso(datetime.fromisoformat(start) + timedelta(minutes=30))
    check(
        "a member hands their own shift off (201); the taker is on call there",
        taken.status == 201 and on_call_at(tour, middle) == tour.people.ines,
        taken.body[:300],
    )
    theirs_start = field(theirs, "start", str)
    refused = tom.post(
        f"{path}/shifts/take",
        {
            "from_user_id": field(theirs, "user_id", int),
            "to_user_id": tour.people.tom,
            "start": theirs_start,
            "end": iso(datetime.fromisoformat(theirs_start) + timedelta(hours=1)),
        },
        headers=IN_ACME,
    )
    check(
        "…and is refused taking somebody else's (403)",
        is_unified(refused, 403),
        refused.body[:300],
    )
    giver = field(theirs, "user_id", int)
    people = (tour.people.maya, tour.people.tom, tour.people.ines)
    idle = next(person for person in people if person != giver)
    not_on_call = tour.lead.post(
        f"{path}/shifts/take",
        {
            "from_user_id": idle,
            "to_user_id": next(person for person in people if person != idle),
            "start": theirs_start,
            "end": iso(datetime.fromisoformat(theirs_start) + timedelta(hours=1)),
        },
        headers=IN_ACME,
    )
    check(
        "a shift its user is not on call for is refused (400)",
        is_unified(not_on_call, 400),
        not_on_call.body[:300],
    )
    # Another person's later turn of three hours or more; its third hour is
    # clear of the hour already handed off above.
    later = [
        c
        for c in turns
        if field(c, "user_id", int) != giver
        and datetime.fromisoformat(field(c, "start", str))
        >= datetime.fromisoformat(theirs_start) + timedelta(hours=2)
        and datetime.fromisoformat(field(c, "end", str))
        - datetime.fromisoformat(field(c, "start", str))
        >= timedelta(hours=3)
    ]
    if not check("another person's later turn to swap with", bool(later), str(turns)):
        return
    other = later[0]
    other_start = iso(
        datetime.fromisoformat(field(other, "start", str)) + timedelta(hours=2)
    )
    swap = tour.lead.post(
        f"{path}/shifts/swap",
        {
            "first": {
                "user_id": giver,
                "start": theirs_start,
                "end": iso(datetime.fromisoformat(theirs_start) + timedelta(hours=1)),
            },
            "second": {
                "user_id": field(other, "user_id", int),
                "start": other_start,
                "end": iso(datetime.fromisoformat(other_start) + timedelta(hours=1)),
            },
        },
        headers=IN_ACME,
    )
    check(
        "a writer swaps two people's turns (201): each is on call in the other's",
        swap.status == 201
        and on_call_at(
            tour, iso(datetime.fromisoformat(theirs_start) + timedelta(minutes=30))
        )
        == field(other, "user_id", int)
        and on_call_at(
            tour, iso(datetime.fromisoformat(other_start) + timedelta(minutes=30))
        )
        == giver,
        swap.body[:300],
    )
    override_id = field(obj(swap.object(), "first"), "id", int)
    by_member = tom.delete(f"{path}/overrides/{override_id}", IN_ACME)
    cancelled = tour.lead.delete(f"{path}/overrides/{override_id}", IN_ACME)
    check(
        "a member may not cancel an override (403); a writer cancels it (200) and "
        "the shift is its layer's again",
        is_unified(by_member, 403)
        and cancelled.status == 200
        and on_call_at(
            tour, iso(datetime.fromisoformat(theirs_start) + timedelta(minutes=30))
        )
        == giver,
        cancelled.body[:300],
    )


def phase_calendar(tour: Tour) -> None:
    """Row A7: the schedule as an iCalendar — what the library parses back is
    exactly what /materialize laid out over the same horizon, framed as RFC
    5545 requires, with UIDs that hold across fetches."""
    path = f"/api/schedules/{tour.primary}"
    exported = tour.lead.get(f"{path}/calendar?days=7", IN_ACME)
    again = tour.lead.get(f"{path}/calendar?days=7", IN_ACME)
    if not check(
        "the calendar export answers text/calendar",
        exported.status == 200
        and exported.headers.get("content-type", "").startswith("text/calendar"),
        f"{exported.status} {exported.headers} {exported.body[:200]}",
    ):
        return
    lines = exported.body.split("\r\n")
    check(
        "RFC 5545 framing: CRLF line ends, no line over 75 octets",
        exported.body.endswith("\r\n")
        and "\n" not in exported.body.replace("\r\n", "")
        and all(len(line.encode("utf-8")) <= 75 for line in lines),
        str(max(lines, key=len)),
    )
    calendar = Calendar.from_ical(exported.body)
    events = list(calendar.walk("VEVENT"))
    required = ("UID", "DTSTAMP", "DTSTART", "DTEND", "SUMMARY")
    check(
        "a VCALENDAR 2.0 with a PRODID; every VEVENT carries UID, DTSTAMP, "
        "DTSTART, DTEND and SUMMARY",
        str(calendar.get("VERSION")) == "2.0"
        and str(calendar.get("PRODID")) == "-//HyperDjango//HyperPager//EN"
        and bool(events)
        and all(all(name in event for name in required) for event in events),
        exported.body[:400],
    )
    today = datetime.now(UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    laid = tour.lead.get(
        f"{path}/materialize?start={at_query(iso(today))}"
        f"&end={at_query(iso(today + timedelta(days=7)))}",
        IN_ACME,
    ).expect(200)
    # An iCalendar DATE-TIME is whole seconds: the export floors each bound.
    covers = [
        (
            datetime.fromisoformat(field(c, "start", str)).replace(microsecond=0),
            datetime.fromisoformat(field(c, "end", str)).replace(microsecond=0),
            field(c, "user_id", int),
        )
        for c in objs(laid, "covers")
    ]
    parsed = [
        (event.start, event.end, int(str(event["UID"]).split("-")[2]))
        for event in events
    ]
    check(
        "round trip: the events are exactly the materialized intervals — the "
        "same instants, the same people, in order",
        parsed == covers,
        repr((parsed[:3], covers[:3])),
    )
    uids = [str(e["UID"]) for e in Calendar.from_ical(again.body).walk("VEVENT")]
    check(
        "a second fetch names every event by the same UID",
        uids == [str(e["UID"]) for e in events],
        repr(uids[:3]),
    )
    filtered = tour.lead.get(
        f"{path}/calendar?days=7&user_id={tour.people.tom}", IN_ACME
    )
    tom_only = Calendar.from_ical(filtered.body).walk("VEVENT")
    check(
        "?user_id= exports that person's shifts only",
        filtered.status == 200
        and [(e.start, e.end) for e in tom_only]
        == [(a, b) for a, b, who in covers if who == tour.people.tom],
        str(len(tom_only)),
    )


def phase_editor(tour: Tour) -> None:
    """Row D3: the schedule pages, and a preview that is what a save makes."""
    lead, path = tour.lead, f"/api/schedules/{tour.primary}"
    listing = lead.get("/schedules", IN_ACME)
    editor = lead.get(f"/schedules/{tour.primary}", IN_ACME)
    check(
        "/schedules lists the schedules; /schedules/{id} is the editor (layers "
        "in force, the layer form, preview, publish)",
        listing.status == 200
        and PRIMARY in listing.body
        and editor.status == 200
        and "Layers in force" in editor.body
        and 'id="layer-form"' in editor.body
        and 'id="preview"' in editor.body
        and 'id="publish-form"' in editor.body
        and "/static/schedule.js" in editor.body,
        editor.body[:300],
    )
    before = field(lead.get(path, IN_ACME).expect(200), "version", int)
    narrowed = {
        "zone": "America/New_York",
        "start_date": "2026-01-05",
        "handoff_minutes": [540],
        "member_user_ids": [tour.people.tom],
        "restrictions": [{"start_minute": 540, "end_minute": 1020}],
    }
    refused = lead.post(f"{path}/layers/0/preview?days=7", narrowed, headers=IN_ACME)
    answer = refused.expect(200)
    after = field(lead.get(path, IN_ACME).expect(200), "version", int)
    check(
        "a preview of what the published schedule would refuse: its gaps, "
        "would_refuse, and nothing written",
        len(objs(answer, "gaps")) > 0
        and field(answer, "would_refuse", bool) is True
        and after == before,
        f"{before} → {after} {refused.body[:300]}",
    )
    made = lead.post(
        "/api/schedules",
        {"name": "Preview equals save", "zone": "Europe/Berlin"},
        headers=IN_ACME,
    ).expect(201)
    draft = f"/api/schedules/{field(made, 'id', int)}"
    layer = {
        "zone": "Europe/Berlin",
        "start_date": (datetime.now(UTC) - timedelta(days=3)).date().isoformat(),
        "handoff_minutes": [480, 1200],
        "member_user_ids": [tour.people.maya, tour.people.ines],
    }
    shown = lead.post(f"{draft}/layers/0/preview?days=7", layer, headers=IN_ACME)
    saved = lead.put(f"{draft}/layers/0", layer, headers=IN_ACME)
    covers = objs(shown.expect(200), "covers")
    start = field(covers[0], "start", str) if covers else ""
    end = field(covers[-1], "end", str) if covers else ""
    laid = lead.get(
        f"{draft}/materialize?start={at_query(start)}&end={at_query(end)}",
        IN_ACME,
    )

    def shape(cs: list[JSONObject]) -> list[tuple[int, str]]:
        return [(field(c, "user_id", int), field(c, "end", str)) for c in cs]

    check(
        "the preview is what the save makes: the same people, handing off at the "
        "same instants, as the schedule lays out once the layer is put",
        saved.status == 200
        and bool(covers)
        and shape(objs(laid.expect(200), "covers"))[1:] == shape(covers)[1:]
        and not field(shown.expect(200), "would_refuse", bool),
        f"{saved.status} {shown.body[:200]} | {laid.body[:200]}",
    )


def phase_generate(tour: Tour) -> None:
    """Row E4: a roster for a schedule, previewed then applied; a rule set
    that cannot hold, answered with its conflict."""
    lead, people = tour.lead, tour.people
    made = lead.post(
        "/api/schedules",
        {"name": "Generated rotation", "zone": "Europe/Berlin"},
        headers=IN_ACME,
    ).expect(201)
    path = f"/api/schedules/{field(made, 'id', int)}"
    first_day = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    request = {
        "user_ids": [people.maya, people.tom, people.ines],
        "start_date": first_day,
        "days": 7,
        "handoff_minutes": [480, 1200],
        "rules": {"coverage": 1, "max_streak": 2, "cap": 6},
    }
    preview = lead.post(f"{path}/generate", request, headers=IN_ACME).expect(200)
    shifts = objs(preview, "shifts")
    joined = all(
        field(a, "end", str) == field(b, "start", str)
        for a, b in zip(shifts, shifts[1:], strict=False)
    )
    written = objs(
        lead.get(
            f"{path}/overrides?start={at_query(field(preview, 'start', str))}&end={at_query(field(preview, 'end', str))}",
            IN_ACME,
        ).expect(200),
        "results",
    )
    check(
        "a roster for the horizon: one person on call at every instant, shifts "
        "back to back from its start to its end, nothing written by a preview",
        field(preview, "status", str) == "roster"
        and field(preview, "slots", int) == 14
        and bool(shifts)
        and joined
        and field(shifts[0], "start", str) == field(preview, "start", str)
        and field(shifts[-1], "end", str) == field(preview, "end", str)
        and field(preview, "applied", bool) is False
        and written == [],
        str(preview)[:400],
    )
    applied = lead.post(
        f"{path}/generate", {**request, "apply": True}, headers=IN_ACME
    ).expect(200)
    laid = lead.get(
        f"{path}/materialize?start={at_query(field(applied, 'start', str))}"
        f"&end={at_query(field(applied, 'end', str))}",
        IN_ACME,
    ).expect(200)
    on_call = [
        (field(c, "user_id", int), field(c, "start", str), field(c, "end", str))
        for c in objs(laid, "covers")
    ]
    roster = [
        (field(s, "user_id", int), field(s, "start", str), field(s, "end", str))
        for s in objs(applied, "shifts")
    ]
    check(
        "applied, the schedule lays out exactly the roster's shifts",
        field(applied, "applied", bool) is True and on_call == roster,
        f"{on_call[:3]} | {roster[:3]}",
    )
    starved = lead.post(
        f"{path}/generate",
        {**request, "rules": {"coverage": 1, "cap": 2}},
        headers=IN_ACME,
    ).expect(200)
    check(
        "three people capped at 2 slots cannot cover 14: infeasible, naming the "
        "coverage and the cap, said before any search",
        field(starved, "status", str) == "infeasible"
        and sorted(field(r, "rule", str) for r in objs(starved, "conflict"))
        == ["cap", "coverage"]
        and "person-slots" in strs(starved, "presolve")[0],
        str(starved)[:400],
    )
    night_request = {
        **request,
        "handoff_minutes": [0, 480, 960],
        "rules": {"coverage": 1, "max_streak": 2},
    }
    plain = lead.post(f"{path}/generate", night_request, headers=IN_ACME).expect(200)
    fair = lead.post(
        f"{path}/generate",
        {**night_request, "rules": {**night_request["rules"], "fair_nights": True}},
        headers=IN_ACME,
    ).expect(200)
    check(
        "fair_nights (row E5): a roster whose largest night share is the least "
        "possible — 7 nights over 3 people is 3 — never worse than a plain roster",
        field(plain, "status", str) == "roster"
        and field(fair, "status", str) == "roster"
        and field(fair, "max_nights", int) == 3,
        str(fair)[:300],
    )
    advised = lead.post(
        f"{path}/advise",
        {**night_request, "alternative": {"coverage": 1, "cap": 2}},
        headers=IN_ACME,
    ).expect(200)
    what_if = obj(advised, "what_if")
    check(
        "advise (row E6): the smallest team that keeps the rules — two can cover "
        "a streak of two — and a what-if: capped at 2 slots each, infeasible",
        field(advised, "status", str) == "roster"
        and field(advised, "smallest_team", int) == 2
        and field(obj(what_if, "rules"), "feasible", bool) is True
        and field(obj(what_if, "alternative"), "feasible", bool) is False,
        str(advised)[:400],
    )
    stranger = lead.post(
        f"{path}/generate", {**request, "user_ids": [FAR_ID]}, headers=IN_ACME
    )
    tom = login(tour.base, "tom", SEED_PASSWORD)
    member = (
        None if tom is None else tom.post(f"{path}/generate", request, headers=IN_ACME)
    )
    check(
        "a stranger in the people is the 400; a plain member may not generate (403)",
        is_unified(stranger, 400) and member is not None and is_unified(member, 403),
        f"{stranger.status} {None if member is None else member.status}",
    )


def phase_docs(base: str) -> None:
    paths = obj(Session(base).get("/openapi.json").expect(200), "paths")
    wanted = [
        "/api/schedules",
        "/api/schedules/{schedule_id}/layers/{position}",
        "/api/schedules/{schedule_id}/materialize",
        "/api/schedules/{schedule_id}/calendar",
        "/api/schedules/{schedule_id}/layers/{position}/preview",
        "/api/schedules/{schedule_id}/generate",
        "/api/schedules/{schedule_id}/advise",
        "/api/schedules/{schedule_id}/shifts/take",
        "/api/schedules/{schedule_id}/shifts/swap",
        "/api/schedules/{schedule_id}/overrides/{override_id}",
    ]
    check(
        "the OpenAPI document names the schedule routes",
        all(p in paths for p in wanted),
        str(sorted(p for p in paths if "schedules" in p)),
    )


def tour(base: str) -> None:
    found = phase_people(base)
    if found is None:
        return
    lead, people = found
    primary = phase_seeded(base, lead, people)
    if primary is None:
        return
    state = Tour(base=base, lead=lead, people=people, primary=primary)
    phase_published_refusal(state)
    phase_calendar_ends(state)
    phase_draft(state)
    phase_member(state)
    phase_calendar(state)
    phase_editor(state)
    phase_generate(state)
    phase_handoffs(state)
    phase_stranger(state)
    phase_keys(state)
    phase_docs(base)


def main() -> bool:
    print("=" * 64)
    print("hyperpager — the schedule API")
    print("=" * 64)
    if not check("database set up and seeded", setup_database()):
        return finish()
    with AppRunner(APP, port=PORT, readiness_path="/health") as runner:
        tour(runner.url())
    return finish()


if __name__ == "__main__":
    run_main(main)
