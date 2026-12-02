#!/usr/bin/env python3
# hyper-test: db_isolated
"""Round trip of HyperPager's schedule API objects (plan claim I12, row A19).

Every field a caller writes through the schedule API and reads back is a
codec: the value goes out as JSON through the application's own dispatch
(``TestClient`` — body validation, guards, the writer, PostgreSQL, the
reader, the native JSON writer) and comes back through the route that reads
it. Each value of the shared corpus must come back unchanged or be refused by
name (a 4xx); a 5xx, or a value that comes back different, fails.

* ``schedule.name`` / ``schedule.description`` — POST /api/schedules, then
  GET /api/schedules/{id}. A name is stored exactly as sent (the trailing
  space included); every non-empty text carries (the name is sent behind a
  one-letter prefix so the empty string, which a name refuses by design,
  still tests the empty text's own round trip through the description).
* ``layer.name`` and ``layer.start_date`` — PUT .../layers/0 on a fresh
  draft, then GET /api/schedules/{id}. A date carries; a datetime where a
  date belongs is refused.
* ``override.valid_from`` — POST .../overrides, then GET .../overrides over
  a window around it. An aware or zoned instant carries as the same INSTANT
  read back at UTC (the column is ``timestamptz``, the value space the
  platform's DB family judges it in); a naive one is refused. Each time
  sample is sent 400 years ahead (the calendar's cycle, so its weekday, zone
  rule and fold recur): an override is written only from now on.
* a layer's PUT answer equals what GET reads back — handoffs and restriction
  spans named out of order come back in the stored (time) order from both.

Bodies are sent as JSON text written with ``ensure_ascii`` so a lone
surrogate reaches the server as a ``\\ud800`` escape instead of being refused
by the client's writer before the server sees it.

Peak RSS: 391 MB measured (the service app imported, set up and seeded in process).
"""

import datetime as dt
import itertools
import json
from urllib.parse import quote

from hyperdjango.auth.user import User
from hyperdjango.native._coro import get_thread_event_loop, run_coro_on_loop
from hyperdjango.orgs import Organization
from hyperdjango.services_registry import app_path, seed_path
from hyperdjango.testing import TestClient, TestResponse
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.roundtrip import Codec, Kind, Sample, Value, run_audit
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core.coercion import format_datetime, parse_datetime
from services.hyperpager.app import app, orgs

APP = app_path("hyperpager")
SEED = seed_path("hyperpager")
DB_URL = isolated_database_url()

ZONE = "UTC"
OPEN_END = "9999-12-31T23:59:59+00:00"
"""Every override under test ends here, so its start alone is the variable."""
GREGORIAN_CYCLE_YEARS = 400
"""The calendar repeats every 400 years: weekdays and leap days fall alike, so
a zone's rule-based DST (a fold included) recurs at the same wall time."""

SCALARS = frozenset(
    {
        Kind.NONE,
        Kind.BOOL,
        Kind.INT,
        Kind.INT64,
        Kind.BIGINT,
        Kind.FLOAT,
        Kind.NONFINITE,
    }
)
TEXT = frozenset(
    {Kind.STR, Kind.STR_LARGE, Kind.STR_NUL, Kind.STR_CONTROL, Kind.SURROGATE}
)
TIMES = frozenset({Kind.DATE, Kind.DATETIME, Kind.DATETIME_AWARE, Kind.DATETIME_ZONED})

API = "services/hyperpager/schedule_api.py"
WRITER = "services/hyperpager/schedules.py"


_SERIAL = itertools.count(1)
"""A schedule's name is unique in its organization: every trip makes its own."""


class Refused(ValueError):
    """The API answered a 4xx: a refusal by name."""


def _wire(value: Value) -> JSONValue:
    """A sample as the JSON a client sends: text for the time types (the
    zoned form with its RFC 9557 suffix), the value itself otherwise."""
    if isinstance(value, dt.datetime):
        return format_datetime(value)
    if isinstance(value, dt.date):
        return value.isoformat()
    assert value is None or isinstance(value, (bool, int, float, str))
    return value


def _send(
    client: TestClient, method: str, path: str, body: JSONObject | None = None
) -> TestResponse:
    data = (
        None
        if body is None
        else json.dumps(body, ensure_ascii=True, allow_nan=True).encode("ascii")
    )
    headers = None if body is None else {"content-type": "application/json"}
    return client.request(method, path, data=data, headers=headers)


def _answer(resp: TestResponse, *ok: int) -> JSONObject:
    """The body of an accepted answer; a 4xx is the named refusal, anything
    else (a 5xx) is raised as what it is — the audit records it CRASHED."""
    if resp.status in ok:
        body = resp.json()
        assert isinstance(body, dict)
        return body
    if 400 <= resp.status < 500:
        raise Refused(f"{resp.status}: {resp.body[:200].decode(errors='replace')}")
    raise RuntimeError(f"{resp.status}: {resp.body[:300].decode(errors='replace')}")


def _new_schedule(client: TestClient, **fields: JSONValue) -> int:
    body: JSONObject = {"name": f"rt-{next(_SERIAL)}", "zone": ZONE, **fields}
    created = _answer(_send(client, "POST", "/api/schedules", body), 201)
    schedule_id = created["id"]
    assert isinstance(schedule_id, int)
    return schedule_id


def _read(client: TestClient, schedule_id: int) -> JSONObject:
    return _answer(_send(client, "GET", f"/api/schedules/{schedule_id}?days=1"), 200)


def schedule_text(client: TestClient, field: str, prefix: str) -> Codec:
    def trip(sample: Sample) -> Value:
        value = _wire(sample.value)
        sent = prefix + value if isinstance(value, str) else value
        schedule_id = _new_schedule(client, **{field: sent})
        back = _read(client, schedule_id)[field]
        if isinstance(back, str) and back.startswith(prefix):
            return back[len(prefix) :]
        return back

    return Codec(
        name=f"schedule.{field}",
        trip=trip,
        carries=frozenset({Kind.STR}),
        covers=(f"{API}:install_schedule_routes", f"{WRITER}:create_schedule"),
        refusals=(Refused,),
        kinds=SCALARS | TEXT,
    )


def _layer(member: int, **fields: JSONValue) -> JSONObject:
    return {
        "zone": ZONE,
        "start_date": "2026-01-05",
        "handoff_minutes": [0],
        "member_user_ids": [member],
        **fields,
    }


def layer_field(client: TestClient, member: int, field: str, carries: Kind) -> Codec:
    def trip(sample: Sample) -> Value:
        schedule_id = _new_schedule(client)
        body = _layer(member, **{field: _wire(sample.value)})
        _answer(
            _send(client, "PUT", f"/api/schedules/{schedule_id}/layers/0", body), 200
        )
        layers = _read(client, schedule_id)["layers"]
        assert isinstance(layers, list) and len(layers) == 1
        layer = layers[0]
        assert isinstance(layer, dict)
        back = layer[field]
        if carries is Kind.DATE and isinstance(back, str):
            return dt.date.fromisoformat(back)
        return back

    return Codec(
        name=f"layer.{field}",
        trip=trip,
        carries=frozenset({carries}),
        covers=(f"{API}:install_schedule_routes", f"{WRITER}:put_layer"),
        refusals=(Refused,),
        # A text field stores the text of a time as text, which is its value;
        # the time kinds are the date field's.
        kinds=SCALARS | TEXT | (TIMES if carries is Kind.DATE else frozenset()),
    )


def _ahead(value: Value) -> Value:
    """A time sample moved whole Gregorian cycles into the future — the same
    wall time, weekday, offset or zone and fold — so an override starts
    where the writer still writes (it never rewrites the past: a start
    before now is written from now). A naive datetime (refused, whatever its
    year) and every other sample go unchanged."""
    if isinstance(value, dt.datetime) and value.tzinfo is not None:
        return value.replace(year=value.year + GREGORIAN_CYCLE_YEARS)
    return value


def override_start(client: TestClient, member: int) -> Codec:
    def trip(sample: Sample) -> Value:
        schedule_id = _new_schedule(client)
        sent = _ahead(sample.value)
        body: JSONObject = {
            "user_id": member,
            "valid_from": _wire(sent),
            "valid_until": OPEN_END,
        }
        path = f"/api/schedules/{schedule_id}/overrides"
        _answer(_send(client, "POST", path, body), 201)
        # Only an aware instant is accepted, so the window is the sample's own.
        assert isinstance(sent, dt.datetime)
        instant = sent.astimezone(dt.UTC)
        window = (
            f"?start={quote(format_datetime(instant), safe='')}"
            f"&end={quote(format_datetime(instant + dt.timedelta(days=1)), safe='')}"
        )
        listed = _answer(_send(client, "GET", path + window), 200)["results"]
        assert isinstance(listed, list) and len(listed) == 1
        row = listed[0]
        assert isinstance(row, dict) and isinstance(row["valid_from"], str)
        back = parse_datetime(row["valid_from"])
        # timestamptz holds the instant and is read at UTC: the same instant
        # at UTC is the whole value the column carries.
        if back == instant and back.utcoffset() == dt.timedelta(0):
            return sample.value
        return back

    return Codec(
        name="override.valid_from",
        trip=trip,
        carries=frozenset({Kind.DATETIME_AWARE, Kind.DATETIME_ZONED}),
        covers=(f"{API}:install_schedule_routes", f"{WRITER}:add_override"),
        refusals=(Refused,),
        kinds=SCALARS | TEXT | TIMES,
    )


def layer_answer_is_the_read(client: TestClient, member: int) -> None:
    """PUT .../layers/{position} answers the layer as stored — the same
    handoffs and restriction spans, in the same order, as GET gives back —
    for a definition that names them out of the day's and week's order."""
    schedule_id = _new_schedule(client)
    body = _layer(
        member,
        handoff_minutes=[1200, 480],
        start_index=1,
        restrictions=[
            {"start_minute": 6000, "end_minute": 6600},
            {"start_minute": 0, "end_minute": 600},
        ],
    )
    put = _answer(
        _send(client, "PUT", f"/api/schedules/{schedule_id}/layers/0", body), 200
    )
    layers = _read(client, schedule_id)["layers"]
    assert isinstance(layers, list) and len(layers) == 1
    read = layers[0]
    assert isinstance(read, dict)
    shown = {k: put[k] for k in read if k in put}
    check(
        "a layer's PUT answer is what a read gives back: handoffs and spans in "
        "stored order, start_index counting the day's handoffs in time order",
        shown == read
        and read["handoff_minutes"] == [480, 1200]
        and read["start_index"] == 1,
        f"put={shown} read={read}",
    )


async def _mint_key() -> tuple[str, int]:
    """An Acme key (all scopes) minted by its owner, and the owner's id."""
    acme = await Organization.objects.filter(slug="acme").first()
    maya = await User.objects.filter(username="maya").first()
    assert acme is not None and maya is not None
    _key, raw = await orgs.create_api_key(maya, acme, name="roundtrip", scopes="*")
    return raw, maya.id


def main() -> bool:
    hyper_setup(APP, seed=SEED)
    # TestClient dispatches on this thread's persistent loop, so the
    # application's startup (the database connected and made the default, the
    # organization layer's hooks) runs on that same loop, and its shutdown
    # after the audit.
    loop = get_thread_event_loop()
    run_coro_on_loop(loop, app.startup())
    try:
        client = TestClient(app)
        raw, maya = run_coro_on_loop(loop, _mint_key())
        client.set_auth(raw)
        run_audit(
            [
                schedule_text(client, "name", "n"),
                schedule_text(client, "description", ""),
                layer_field(client, maya, "name", Kind.STR),
                layer_field(client, maya, "start_date", Kind.DATE),
                override_start(client, maya),
            ]
        )
        layer_answer_is_the_read(client, maya)
    finally:
        run_coro_on_loop(loop, app.shutdown())
    return finish()


if __name__ == "__main__":
    run_main(main)
