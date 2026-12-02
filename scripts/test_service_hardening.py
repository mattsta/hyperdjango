"""Service fragments escape, activity details are documents, numbers never collide.

What was wrong
--------------
hyperticket answered an htmx attachment upload with
``Response.html(f"<div>Uploaded: {original_name} …</div>")``. ``original_name``
is the multipart part's own ``filename=`` with only ``/`` and ``\\`` removed, so
a file named ``<img src=x onerror=…>.txt`` put live markup into the agent's
page: stored XSS for anyone who could attach a file. websocket_chat and
live_config built their fragments the same way, escaping each value by hand.

The same handlers wrote the ticket activity detail — a text column — as JSON
spelled with f-strings: ``f'{{"tag_id": {tag.id}, "tag_name": "{tag.name}"}}'``.
A quote in a tag name or filename ended the string early, so the stored text
was either not JSON or JSON whose keys the attacker chose; an unassigned
ticket's ``assignee_id`` of ``None`` wrote the bare word ``None``.

Ticket numbers were ``MAX(tickets.id) + 1`` within the organization: not
atomic (two concurrent creates read one maximum and the unique index on
``(tenant_id, ticket_number)`` refused the second), and taken from the GLOBAL
id, so one organization's numbers jumped whenever another's tickets were made.

What the fix is
---------------
Every fragment is a template partial rendered through ``app.render``, whose
engine escapes each ``{{ value }}``. The activity detail is a ``dict`` in a
JSONB column, written from dict literals. Ticket numbers come from the
platform's ``hyperdjango.sequences.next_value(scope, key)``: one
``INSERT … ON CONFLICT DO UPDATE … RETURNING`` on ``hyper_sequences`` per
number, which PostgreSQL applies to one key one statement at a time.

What this proves
----------------
  * against the running service: uploading ``<img src=x onerror=alert(1)>.txt``
    answers with the name escaped and no ``<img`` tag; the upload's activity
    row reads back as a dict holding the exact filename; adding a tag named
    with quotes and a JSON-shaped tail logs a dict whose ``tag_name`` is that
    exact text and which has no other keys;
  * websocket_chat's room row and error partials, and live_config's status
    page, escape a hostile value;
  * ``next_value``: sixteen threads, each on its own connection, drawing from
    two keys at once receive every value 1..N exactly once per key, with no
    error; a string key and the int of the same digits are separate series;
    the active-tenant form keys by tenant kind and id and is refused with no
    tenant active;
  * sixteen concurrent ticket creates in each of two organizations all save
    (no unique violation, nothing retried) and number each organization's
    tickets consecutively from where its seeded tickets end.

Peak RSS from the run JSON: 394 MB (the test process plus the hyperticket
server it starts; every input is a few bytes).

Run: uv run hyper-test service_hardening
"""

# hyper-test: e2e

import asyncio
import re
from pathlib import Path

from _lock_race import run_threads
from e2e_helper import SEED_PASSWORD, TEST_PORTS, AppRunner, Session

from hyperdjango.audit import activity
from hyperdjango.database import Database, get_db, set_db
from hyperdjango.orgs import Organization, org_context
from hyperdjango.sequences import NoTenantForSequenceError, next_value
from hyperdjango.templating import TemplateEngine
from hyperdjango.tenancy import tenant_context
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperticket.members import customers_of
from services.hyperticket.models import (
    ActivityAction,
    PriorityConfig,
    Tag,
    Ticket,
    TicketStateConfig,
    TicketTypeConfig,
)
from services.hyperticket.services.ticket_numbers import next_ticket_number

DB_URL = isolated_database_url()
PORT = TEST_PORTS["service_hardening"]
SERVICES = Path(__file__).resolve().parent.parent / "services"

XSS_NAME = "<img src=x onerror=alert(1)>.txt"
QUOTED_TAG = 'vip", "admin": true, "x": "y'
RACERS = 16


# ── Fragments rendered by the running service ────────────────────────────────


def test_upload_and_tag_activity() -> None:
    with AppRunner(
        "services.hyperticket.app:app",
        host="127.0.0.1",
        port=PORT,
        readiness_path="/health",
        # The attachment goes to the configured storage; keep it in memory.
        env={"HYPER_DEFAULT_FILE_STORAGE": "memory"},
    ) as runner:
        agent = Session(runner.url())
        agent.get("/auth/agent/login")
        r = agent.post(
            "/auth/agent/login",
            body=(
                "email=admin%40acme.com&org_slug=acme&password="
                + SEED_PASSWORD
                + "&_csrf_token="
                + agent.cookie_jar.get("csrftoken", "")
            ),
            content_type="application/x-www-form-urlencoded",
        )
        check("the seeded admin signs in", r.status == 302, r.status)

        r = agent.get("/tickets/")
        match = re.search(r"/tickets/(\d+)", r.body)
        check("a ticket is listed", match is not None)
        if match is None:
            return
        ticket_id = int(match.group(1))

        r = agent.post_multipart(
            f"/tickets/{ticket_id}/attachments/",
            {"file": (XSS_NAME, b"hello", "text/plain")},
            headers={"HX-Request": "true"},
        )
        check("the upload is accepted", r.status == 200, (r.status, r.body[:200]))
        check(
            "the fragment carries the name escaped",
            "&lt;img src=x onerror=alert(1)&gt;.txt" in r.body,
            r.body,
        )
        check("the fragment carries no live <img> tag", "<img" not in r.body, r.body)

        asyncio.run(_add_quoted_tag(agent, ticket_id))


async def _add_quoted_tag(agent: Session, ticket_id: int) -> None:
    acme = await Organization.objects.filter(slug="acme").first()
    with org_context(acme.id):
        updates = (
            await activity()
            .filter(
                target_type="ticket",
                target_id=str(ticket_id),
                verb=ActivityAction.UPDATED.value,
            )
            .all()
        )
        tag = Tag(tenant_id=acme.id, name=QUOTED_TAG)
        await tag.save()
    uploads = [row.detail for row in updates if "attachment_added" in row.detail]
    check(
        "the upload's activity detail reads back as the dict written",
        uploads == [{"attachment_added": XSS_NAME}],
        [row.detail for row in updates],
    )

    r = await asyncio.to_thread(
        agent.post,
        f"/tickets/{ticket_id}/tags/add",
        f"tag_id={tag.id}&_csrf_token={agent.cookie_jar.get('csrftoken', '')}",
        "application/x-www-form-urlencoded",
    )
    check("the tag is added", r.status == 302, (r.status, r.body[:200]))

    with org_context(acme.id):
        tagged = (
            await activity()
            .filter(
                target_type="ticket",
                target_id=str(ticket_id),
                verb=ActivityAction.TAG_ADDED.value,
            )
            .all()
        )
    ours = [row.detail for row in tagged if row.detail.get("tag_id") == tag.id]
    check(
        "the tag's activity detail is exactly {tag_id, tag_name}",
        ours == [{"tag_id": tag.id, "tag_name": QUOTED_TAG}],
        [row.detail for row in tagged],
    )


# ── Partials rendered in process ─────────────────────────────────────────────


def test_partials_escape() -> None:
    hostile = '<script>alert("x")</script>'
    chat = TemplateEngine(str(SERVICES / "websocket_chat" / "templates"))
    row = chat.render(
        "_partials/room_row.html",
        {
            "room": {
                "id": 7,
                "name": hostile,
                "description": hostile,
                "created_at": "2026-09-25",
            }
        },
    )
    check("the chat room row has no live script tag", "<script>" not in row, row)
    check(
        "the chat room row carries the name escaped",
        "&lt;script&gt;" in row and 'href="/rooms/7"' in row,
        row,
    )
    error = chat.render("_partials/form_error.html", {"message": hostile})
    check("the chat error fragment escapes", "<script>" not in error, error)

    storefront = TemplateEngine(str(SERVICES / "live_config" / "templates"))
    page = storefront.render(
        "status.html",
        {
            "name": hostile,
            "tagline": "t",
            "namespace": "ns",
            "feed": "connected",
            "last_feed_at": "never",
            "rows": [
                {
                    "name": hostile,
                    "classification": "public",
                    "version": 3,
                    "shown": hostile,
                    "error": hostile,
                    "refreshed_at": "now",
                }
            ],
        },
    )
    check("the status page has no live script tag", "<script>" not in page, page)
    check("the status page shows the row", "v3" in page, page)


# ── Sequences ────────────────────────────────────────────────────────────────


async def test_sequence_semantics() -> None:
    check(
        "a new series starts at 1",
        [await next_value("svc_hardening.fresh", 1) for _ in range(3)] == [1, 2, 3],
    )
    check(
        "an int key and its digits as a str are separate series",
        await next_value("svc_hardening.fresh", "1") == 1,
    )
    refused = False
    try:
        await next_value("svc_hardening.tenant")
    except NoTenantForSequenceError:
        refused = True
    check("the active-tenant form is refused with no tenant active", refused)
    with tenant_context(tenant_id=5):
        first = await next_value("svc_hardening.tenant")
        second = await next_value("svc_hardening.tenant")
    with tenant_context(tenant_id=6):
        other = await next_value("svc_hardening.tenant")
    check(
        "the active-tenant form numbers each tenant on its own",
        (first, second, other) == (1, 2, 1),
        (first, second, other),
    )


def test_sequence_concurrency() -> None:
    async def draw(key: int) -> list[int]:
        return [await next_value("svc_hardening.race", key) for _ in range(4)]

    results = run_threads([lambda k=i % 2: draw(k) for i in range(RACERS)])
    errors = [r for r in results if isinstance(r, BaseException)]
    check("no racer raised", errors == [], errors)
    by_key: dict[int, list[int]] = {0: [], 1: []}
    for i, result in enumerate(results):
        if isinstance(result, list):
            by_key[i % 2].extend(result)
    expected = list(range(1, RACERS // 2 * 4 + 1))
    check(
        "every value in each series is handed out exactly once",
        sorted(by_key[0]) == expected and sorted(by_key[1]) == expected,
        by_key,
    )


async def _ticket_defaults(org_id: int) -> tuple[int, int, int, int, int]:
    with org_context(org_id):
        state = await TicketStateConfig.objects.filter(is_default=True).first()
        priority = await PriorityConfig.objects.filter(is_default=True).first()
        ticket_type = await TicketTypeConfig.objects.first()
        seeded = await Ticket.objects.count()
    customer = (await customers_of(org_id))[0]
    return state.id, priority.id, ticket_type.id, customer.id, seeded


def test_concurrent_ticket_numbers() -> None:
    orgs = asyncio.run(_org_ids())
    defaults = {
        org_id: asyncio.run(_ticket_defaults(org_id)) for org_id in orgs.values()
    }

    async def create(org_id: int) -> str:
        state_id, priority_id, type_id, customer_id, _ = defaults[org_id]
        with org_context(org_id):
            ticket = Ticket(
                tenant_id=org_id,
                ticket_number=await next_ticket_number(org_id),
                title="concurrent create",
                description="",
                state_id=state_id,
                priority_id=priority_id,
                ticket_type_id=type_id,
                customer_id=customer_id,
            )
            await ticket.save()
        return ticket.ticket_number

    org_list = list(orgs.values())
    results = run_threads(
        [lambda o=org_list[i % 2]: create(o) for i in range(RACERS * 2)]
    )
    errors = [r for r in results if isinstance(r, BaseException)]
    check("every concurrent create saved", errors == [], errors)
    for slug, org_id in orgs.items():
        seeded = defaults[org_id][4]
        numbers = sorted(
            r
            for i, r in enumerate(results)
            if isinstance(r, str) and org_list[i % 2] == org_id
        )
        expected = [f"{slug.upper()}-{n:04d}" for n in range(seeded + 1, seeded + 17)]
        check(
            f"{slug}: numbers continue its own series, consecutive and unique",
            numbers == expected,
            numbers,
        )


async def _org_ids() -> dict[str, int]:
    found = await Organization.objects.filter(slug__in=["acme", "globex"]).all()
    return {org.slug: org.id for org in found}


async def _install_db() -> None:
    # One pool for the file, installed before any racer thread starts: each
    # racer holds its own connection, so nothing but PostgreSQL orders them.
    # A thread keeps the connection it first used for the life of the process,
    # so the pool covers every thread the file ever starts: the sequence racers,
    # the ticket racers, the main thread and the to_thread workers.
    db = Database(DB_URL, max_size=RACERS * 3 + 32)
    await db.connect()
    set_db(db)


def main() -> bool:
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    asyncio.run(_install_db())
    try:
        test_upload_and_tag_activity()
        test_partials_escape()
        asyncio.run(test_sequence_semantics())
        test_sequence_concurrency()
        test_concurrent_ticket_numbers()
    finally:
        asyncio.run(get_db().disconnect())
    return finish()


if __name__ == "__main__":
    run_main(main)
