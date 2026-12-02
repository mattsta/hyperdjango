"""HyperTicket keeps its JSON documents in JSONB columns and reads them as documents.

# hyper-test: db_isolated

What was wrong. Eleven hyperticket columns held JSON as text: an organization's
business hours, holidays and custom-field schema, a ticket's and a template's
custom field values, a template's default tags, a comment's mentioned user
ids, a saved view's filter and columns, a member's metadata and an SLA
policy's conditions — each a
``str`` field defaulting to ``"[]"`` or ``"{}"``. Every reader had to parse it
and chose what to do when that failed: the SLA engine wrapped its parse in
``contextlib.suppress``, so an organization's hours that did not parse (or
that were stored as a document, the moment the column became one) silently
became the default Monday-to-Friday 09:00–17:00, and every deadline it
computed was wrong without a word. The custom-fields editor re-parsed on
every page view and showed an empty list on failure.

What the service does now. Each column is typed as what it holds
(``dict[str, list[str]]``, ``list[str]``, ``list[dict[str, JSONValue]]``,
``dict[str, JSONValue]``, ``list[int]``), so it is a JSONB column that reads
back as the document written. The SLA engine reads the organization's hours
and holidays as they are stored. The two forms that take JSON typed by a
person parse it once, at the edge, and answer 400 when it is not the document
the column holds.

What this proves, against a database ``hyper setup`` provisioned and seeded:
every one of those columns is ``jsonb``; each model writes and reads back the
exact document; the SLA engine computes a ticket's deadlines inside the only
opening window the organization's stored hours define (Saturday 10:00–11:00
UTC), which it could not do by falling back to the default week; and a
table built when these were text columns, holding JSON text, is brought to
the model by the schema repair with every row readable as its document, while
one holding text that is not JSON is refused by table, column and count.
"""

import asyncio
from datetime import UTC

from hyperdjango.database import Database, set_db
from hyperdjango.migrations import SchemaRepairer, SchemaRepairRefused
from hyperdjango.orgs import Organization
from hyperdjango.tenancy import tenant_context
from hyperdjango.testkit import (
    check,
    finish,
    hyper_setup,
    isolated_database_url,
    run_main,
)
from services.hyperticket.models import (
    Comment,
    MemberProfile,
    OrgSettings,
    SavedView,
    SLAPolicy,
    Ticket,
    TicketTemplate,
)
from services.hyperticket.services.sla_engine import sla_engine

DB_URL = isolated_database_url()

#: (table, column) for every column that used to be JSON text.
DOCUMENT_COLUMNS = (
    ("ht_org_settings", "business_hours"),
    ("ht_org_settings", "holidays"),
    ("ht_org_settings", "custom_fields_schema"),
    ("ht_tickets", "custom_fields"),
    ("ht_ticket_templates", "default_tags"),
    ("ht_ticket_templates", "custom_fields"),
    ("ht_comments", "mentioned_user_ids"),
    ("ht_saved_views", "filter_criteria"),
    ("ht_saved_views", "columns"),
    ("ht_member_profiles", "metadata"),
    ("ht_sla_policies", "conditions"),
)

SATURDAY_HOUR = {"sat": ["10:00", "11:00"]}


async def _column_types(db: Database) -> None:
    for table, column in DOCUMENT_COLUMNS:
        data_type = await db.query_val(
            "SELECT data_type FROM information_schema.columns WHERE table_schema ="
            " current_schema() AND table_name = $1 AND column_name = $2",
            table,
            column,
        )
        check(f"{table}.{column} is jsonb", data_type == "jsonb", repr(data_type))


async def _round_trips(tenant_id: int) -> None:
    schema = [
        {"name": "department", "type": "text", "required": False},
        {"name": "seats", "type": "number", "max": 500},
    ]
    with tenant_context(tenant_id=tenant_id):
        settings = await OrgSettings.objects.first()
        settings.business_hours = SATURDAY_HOUR
        settings.holidays = ["2026-12-25"]
        settings.custom_fields_schema = schema
        settings.timezone = "UTC"
        await settings.save()
        stored = await OrgSettings.objects.filter(id=settings.id).first()
        check(
            "an organization's hours, holidays and schema read back as written",
            stored.business_hours == SATURDAY_HOUR
            and stored.holidays == ["2026-12-25"]
            and stored.custom_fields_schema == schema,
            repr((stored.business_hours, stored.holidays, stored.custom_fields_schema)),
        )

        ticket = await Ticket.objects.first()
        await Ticket.objects.filter(id=ticket.id).update(
            custom_fields={"department": "billing", "seats": 12, "vip": True}
        )
        ticket = await Ticket.objects.filter(id=ticket.id).first()
        check(
            "a ticket's custom field values read back as written",
            ticket.custom_fields == {"department": "billing", "seats": 12, "vip": True},
            repr(ticket.custom_fields),
        )

        template = TicketTemplate(
            tenant_id=tenant_id,
            name="Refund",
            default_tags=[3, 1, 2],
            custom_fields={"department": "billing"},
        )
        await template.save()
        template = await TicketTemplate.objects.filter(id=template.id).first()
        check(
            "a template's default tags keep their order and type",
            template.default_tags == [3, 1, 2]
            and template.custom_fields == {"department": "billing"},
            repr((template.default_tags, template.custom_fields)),
        )

        comment = await Comment.objects.first()
        await Comment.objects.filter(id=comment.id).update(mentioned_user_ids=[7, 9])
        comment = await Comment.objects.filter(id=comment.id).first()
        check(
            "a comment's mentioned user ids are integers",
            comment.mentioned_user_ids == [7, 9],
            repr(comment.mentioned_user_ids),
        )

        view = SavedView(
            tenant_id=tenant_id,
            name="Open billing",
            filter_criteria={"state": "open", "tags": ["billing"]},
            columns=["number", "title", "assignee"],
        )
        await view.save()
        view = await SavedView.objects.filter(id=view.id).first()
        check(
            "a saved view's filter and columns read back as written",
            view.filter_criteria == {"state": "open", "tags": ["billing"]}
            and view.columns == ["number", "title", "assignee"],
            repr((view.filter_criteria, view.columns)),
        )

        profile = await MemberProfile.objects.first()
        await MemberProfile.objects.filter(id=profile.id).update(
            metadata={"shift": "night", "languages": ["en", "fr"]}
        )
        profile = await MemberProfile.objects.filter(id=profile.id).first()
        check(
            "a member's metadata reads back as written",
            profile.metadata == {"shift": "night", "languages": ["en", "fr"]},
            repr(profile.metadata),
        )

        policy = await SLAPolicy.objects.first()
        conditions = {"source": ["email", "web"], "vip": True}
        await SLAPolicy.objects.filter(id=policy.id).update(conditions=conditions)
        policy = await SLAPolicy.objects.filter(id=policy.id).first()
        check(
            "an SLA policy's conditions read back as written",
            policy.conditions == conditions,
            repr(policy.conditions),
        )


async def _sla_reads_the_stored_hours(tenant_id: int) -> None:
    with tenant_context(tenant_id=tenant_id):
        ticket = await Ticket.objects.first()
        instance = await sla_engine.create_instance(ticket)
    check("an SLA instance is created", instance is not None)
    for label, due in (
        ("first response", instance.first_response_target),
        ("resolution", instance.resolution_target),
    ):
        due = due.astimezone(UTC)
        inside = due.weekday() == 5 and (
            due.hour == 10 or (due.hour == 11 and due.minute == 0)
        )
        check(
            f"the {label} deadline falls in the organization's only opening hour",
            inside,
            due.isoformat(),
        )


LEGACY_VIEWS_DDL = (
    "CREATE TABLE ht_saved_views ("
    " id SERIAL PRIMARY KEY, tenant_id INTEGER NOT NULL, name TEXT NOT NULL,"
    " owner_user_id INTEGER NOT NULL DEFAULT 0,"
    " filter_criteria TEXT NOT NULL DEFAULT '{}',"
    " sort_order TEXT NOT NULL DEFAULT '-created_at',"
    " is_default BOOLEAN NOT NULL DEFAULT FALSE,"
    " columns TEXT NOT NULL DEFAULT '[]',"
    " created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),"
    " updated_at TIMESTAMPTZ NOT NULL DEFAULT NOW())"
)


async def _legacy_text_columns(db: Database, tenant_id: int) -> None:
    await db.execute("DROP TABLE ht_saved_views CASCADE")
    await db.execute(LEGACY_VIEWS_DDL)
    await db.execute(
        "INSERT INTO ht_saved_views (tenant_id, name, filter_criteria, columns)"
        " VALUES ($1, 'legacy', $2, $3), ($1, 'defaults', '{}', '[]')",
        tenant_id,
        '{"state":"open"}',
        '["number","title"]',
    )
    await SchemaRepairer.repair_all(db, [SavedView])
    with tenant_context(tenant_id=tenant_id):
        views = {v.name: v for v in await SavedView.objects.all()}
    check(
        "a legacy view's JSON text reads back as its documents",
        views["legacy"].filter_criteria == {"state": "open"}
        and views["legacy"].columns == ["number", "title"]
        and views["defaults"].filter_criteria == {}
        and views["defaults"].columns == [],
        repr({name: (v.filter_criteria, v.columns) for name, v in views.items()}),
    )

    await db.execute("DROP TABLE ht_saved_views CASCADE")
    await db.execute(LEGACY_VIEWS_DDL)
    await db.execute(
        "INSERT INTO ht_saved_views (tenant_id, name, filter_criteria, columns)"
        " VALUES ($1, 'broken', 'state=open', '[]')",
        tenant_id,
    )
    refused = ""
    try:
        await SchemaRepairer.repair_all(db, [SavedView])
    except SchemaRepairRefused as err:
        refused = str(err)
    check(
        "a legacy row that is not JSON is refused by table, column and count",
        "ht_saved_views.filter_criteria" in refused and "(1 row(s))" in refused,
        refused,
    )


async def run() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        acme = await Organization.objects.filter(slug="acme").first()
        await _column_types(db)
        await _round_trips(acme.id)
        await _sla_reads_the_stored_hours(acme.id)
        await _legacy_text_columns(db, acme.id)
    finally:
        await db.disconnect()


def main() -> bool:
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
