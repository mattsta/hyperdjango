"""
HyperTicket — model and data foundation tests.

Tests table creation, seed data, organization isolation, configurable workflow,
soft delete, versioned mixin, IDMixin, ticket numbers, membership-backed staff
and portal customers, and the code-declared plans.
Runs against a live PostgreSQL database.

Usage:
    uv run hyper-test hyperticket_models
"""

# hyper-test: db_isolated

import asyncio
import sys

from hyperdjango.database import Database, set_db
from hyperdjango.orgs import (
    Membership,
    MembershipState,
    Organization,
    SubscriptionPeriod,
)
from hyperdjango.tenancy import tenant_context
from hyperdjango.testkit import hyper_setup, isolated_database_url
from services.hyperticket.members import agent_count, customers_of, staff_roster
from services.hyperticket.models import (
    AgentRole,
    AgentSkill,
    Comment,
    EscalationRule,
    MemberProfile,
    OrgSettings,
    PriorityConfig,
    SLAPolicy,
    StateTransition,
    Tag,
    Team,
    TeamMembership,
    TenantTheme,
    Ticket,
    TicketStateConfig,
    TicketTag,
    TicketTypeConfig,
)
from services.hyperticket.plans import ENTERPRISE, PLANS, PROFESSIONAL, plan_price

PASS = 0
FAIL = 0
ERRORS: list[str] = []
DB_URL = isolated_database_url()


def test(name: str, got: object, expected: object) -> bool:
    global PASS, FAIL
    if got == expected:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name} — got {got!r}, expected {expected!r}"
    print(msg)
    ERRORS.append(msg)
    return False


def test_true(name: str, condition: bool, detail: str = "") -> bool:
    global PASS, FAIL
    if condition:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name}"
    if detail:
        msg += f" — {detail}"
    print(msg)
    ERRORS.append(msg)
    return False


def test_gte(name: str, got: int | float, minimum: int | float) -> bool:
    global PASS, FAIL
    if got >= minimum:
        PASS += 1
        return True
    FAIL += 1
    msg = f"  FAIL: {name} — got {got}, expected >= {minimum}"
    print(msg)
    ERRORS.append(msg)
    return False


async def run_tests() -> None:
    """Run the model and data-foundation tests against a live database."""
    # Connect to DB
    db = Database(DB_URL)
    await db.connect()
    set_db(db)

    # Indexes are now in Meta.indexes and created by `hyper setup`

    # -----------------------------------------------------------------------
    # 1. Table existence (all 27+ tables exist)
    # -----------------------------------------------------------------------
    print("\n--- Table Existence ---")
    expected_tables = [
        # The organization root, its memberships and its subscription belong to
        # the framework; the helpdesk declares none of them.
        "hyper_organizations",
        "hyper_memberships",
        "hyper_subscription_periods",
        "hyper_users",
        "ht_org_settings",
        "hyper_org_api_keys",
        "ht_tenant_themes",
        "ht_member_profiles",
        "ht_teams",
        "ht_team_memberships",
        "ht_agent_skills",
        "ht_ticket_state_configs",
        "ht_state_transitions",
        "ht_priority_configs",
        "ht_ticket_type_configs",
        "ht_tickets",
        "ht_tags",
        "ht_ticket_tags",
        "ht_ticket_relations",
        "ht_comments",
        "ht_attachments",
        "ht_canned_responses",
        "ht_satisfaction_ratings",
        "ht_sla_policies",
        "ht_sla_instances",
        "ht_escalation_rules",
        "ht_workflow_rules",
        "ht_approvals",
        "ht_ticket_templates",
        "ht_saved_views",
        # Ticket activity is the platform trail, keyed by target.
        "hyper_activity_events",
        # Notifications and their preferences are the platform's.
        "hyper_notifications",
        "hyper_notification_preferences",
    ]
    for tbl in expected_tables:
        exists = await db.query_val(
            "SELECT to_regclass($1) IS NOT NULL",
            tbl,
        )
        test_true(f"table {tbl} exists", exists)

    # -----------------------------------------------------------------------
    # 2. Seed data row counts
    # -----------------------------------------------------------------------
    print("\n--- Seed Data ---")
    test("plans are declared in code, not stored", len(PLANS), 3)

    org_count = await Organization.objects.count()
    test("organizations", org_count, 2)

    # Every plan feature the product publishes is still declared.
    expected_features = {
        "tickets_per_month",
        "storage_bytes",
        "ai_tokens_per_month",
        "custom_fields_count",
        "api_requests_per_month",
        "webhook_count",
        "audit_retention_days",
    }
    for plan in PLANS:
        features = {limit.feature for limit in plan.limits}
        test(f"{plan.name} declares every feature", features, expected_features)
    test_true(
        "sso_enabled is an entitlement, not a number",
        "sso_enabled" in PLANS.get(PROFESSIONAL).entitlements
        and PLANS.get(PROFESSIONAL).limit_for("sso_enabled") is None,
    )

    # -----------------------------------------------------------------------
    # 3. Organization isolation — one helpdesk's rows invisible from the other
    # -----------------------------------------------------------------------
    print("\n--- Organization Isolation ---")
    acme = await Organization.objects.filter(slug="acme").first()
    globex = await Organization.objects.filter(slug="globex").first()
    test_true("acme exists", acme is not None)
    test_true("globex exists", globex is not None)

    if acme and globex:
        acme_staff = await staff_roster(acme.id)
        test_gte("acme has staff", len(acme_staff), 3)

        with tenant_context(tenant_id=acme.id):
            acme_tickets = await Ticket.objects.count()
            test_gte("acme has tickets", acme_tickets, 5)

        globex_staff = await staff_roster(globex.id)
        test_gte("globex has staff", len(globex_staff), 2)

        with tenant_context(tenant_id=globex.id):
            globex_tickets = await Ticket.objects.count()
            test_gte("globex has tickets", globex_tickets, 5)

        test_true(
            "staff rosters do not overlap under the single shape",
            {m.id for m in acme_staff}.isdisjoint({m.id for m in globex_staff}),
        )

        # Cross-tenant isolation: acme's tickets not visible in globex
        with tenant_context(tenant_id=globex.id):
            acme_ticket = await Ticket.objects.filter(ticket_number="ACME-0001").first()
            test_true("acme ticket NOT visible in globex", acme_ticket is None)

        with tenant_context(tenant_id=acme.id):
            globex_ticket = await Ticket.objects.filter(
                ticket_number="GLOBEX-0001"
            ).first()
            test_true("globex ticket NOT visible in acme", globex_ticket is None)

        # Unscoped query sees all
        all_tickets = await Ticket.objects.unscoped().count()
        test_gte(
            "unscoped sees all tickets", all_tickets, acme_tickets + globex_tickets
        )

    # -----------------------------------------------------------------------
    # 4. Configurable workflow — states, priorities, types per org
    # -----------------------------------------------------------------------
    print("\n--- Configurable Workflow ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            state_count = await TicketStateConfig.objects.count()
            test("acme states", state_count, 7)

            priority_count = await PriorityConfig.objects.count()
            test("acme priorities", priority_count, 4)

            type_count = await TicketTypeConfig.objects.count()
            test("acme types", type_count, 5)

            # State transitions exist
            transition_count = await StateTransition.objects.count()
            test_gte("acme has transitions", transition_count, 10)

            # Default state
            default_state = await TicketStateConfig.objects.filter(
                is_default=True
            ).first()
            test_true("has default state", default_state is not None)
            if default_state:
                test("default state is open", default_state.slug, "open")

            # Terminal state
            terminal = await TicketStateConfig.objects.filter(is_terminal=True).first()
            test_true("has terminal state", terminal is not None)
            if terminal:
                test("terminal state is closed", terminal.slug, "closed")

            # SLA-pausing state
            pausing = await TicketStateConfig.objects.filter(pauses_sla=True).first()
            test_true("has SLA-pausing state", pausing is not None)

            # Ticket references configurable state FK
            ticket = await Ticket.objects.filter(ticket_number="ACME-0001").first()
            test_true(
                "ticket has state_id FK", ticket is not None and ticket.state_id > 0
            )
            test_true(
                "ticket has priority_id FK",
                ticket is not None and ticket.priority_id > 0,
            )
            test_true(
                "ticket has ticket_type_id FK",
                ticket is not None and ticket.ticket_type_id > 0,
            )

    # -----------------------------------------------------------------------
    # 5. Plan features — declared in code, bound by a subscription period
    # -----------------------------------------------------------------------
    print("\n--- Plan Features ---")
    pro = PLANS.get(PROFESSIONAL)
    test("professional has 25 agent seats", pro.seats, 25)
    test_true(
        "only the agent role takes a seat",
        pro.seat_roles == frozenset({"agent"}),
    )
    storage = pro.limit_for("storage_bytes")
    test_true("professional declares storage", storage is not None)
    test_true("storage is enforced by metering", storage.is_metered)
    test_true(
        "tickets_per_month is enforced by metering, not by counting rows",
        pro.limit_for("tickets_per_month").is_metered,
    )

    enterprise = PLANS.get(ENTERPRISE)
    test("enterprise agent seats are unlimited", enterprise.seats, 0)

    # Money never becomes a cents column: the price is a Decimal on a rate card.
    price = plan_price(PROFESSIONAL)
    test_true("professional has a price", price is not None)
    test("professional price", str(price.amount), "49.00")

    if acme:
        sub = await SubscriptionPeriod.objects.filter(org_id=acme.id).current().first()
        test_true("acme has a subscription period holding", sub is not None)
        test("acme is on the professional plan", sub.plan, PROFESSIONAL)
    if globex:
        sub = (
            await SubscriptionPeriod.objects.filter(org_id=globex.id).current().first()
        )
        test("globex is on the enterprise plan", sub.plan, ENTERPRISE)

    # -----------------------------------------------------------------------
    # 6. TenantTheme — all fields persist
    # -----------------------------------------------------------------------
    print("\n--- Tenant Theme ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            theme = await TenantTheme.objects.first()
            test_true("acme has theme", theme is not None)
            if theme:
                test("theme company name", theme.company_name_display, "Acme Corp")
                test("theme primary color", theme.primary_color, "#2563eb")
                test_true("theme has font_family", len(theme.font_family) > 0)

    # -----------------------------------------------------------------------
    # 7. OrgSettings — per-tenant config
    # -----------------------------------------------------------------------
    print("\n--- Org Settings ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            settings = await OrgSettings.objects.first()
            test_true("acme has settings", settings is not None)
            if settings:
                test("acme timezone", settings.timezone, "America/New_York")

    # -----------------------------------------------------------------------
    # 8. Teams and memberships
    # -----------------------------------------------------------------------
    print("\n--- Teams ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            team_count = await Team.objects.count()
            test("acme teams", team_count, 2)

            memberships = await TeamMembership.objects.count()
            test_gte("acme team memberships", memberships, 2)

    # -----------------------------------------------------------------------
    # 9. Agent skills
    # -----------------------------------------------------------------------
    print("\n--- Agent Skills ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            skill_count = await AgentSkill.objects.count()
            test_gte("acme agent skills", skill_count, 6)

    # -----------------------------------------------------------------------
    # 10. Tickets — tags, comments
    # -----------------------------------------------------------------------
    print("\n--- Tickets with Relations ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            # Tags exist
            tag_count = await Tag.objects.count()
            test_gte("acme tags", tag_count, 5)

            # Tickets have tags
            ticket_tag_count = await TicketTag.objects.count()
            test_gte("acme ticket-tag junctions", ticket_tag_count, 5)

            # Tickets have comments
            comment_count = await Comment.objects.count()
            test_gte("acme comments", comment_count, 5)

    # -----------------------------------------------------------------------
    # 11. SLA Policy + Escalation Rules
    # -----------------------------------------------------------------------
    print("\n--- SLA ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            sla_count = await SLAPolicy.objects.count()
            test_gte("acme SLA policies", sla_count, 1)

            default_sla = await SLAPolicy.objects.filter(is_default=True).first()
            test_true("has default SLA", default_sla is not None)
            if default_sla:
                test(
                    "SLA first_response_critical",
                    default_sla.first_response_critical,
                    15,
                )
                test("SLA resolution_normal", default_sla.resolution_normal, 1440)

            esc_count = await EscalationRule.objects.count()
            test_gte("acme escalation rules", esc_count, 1)

    # -----------------------------------------------------------------------
    # 12. Ticket numbers — org-prefixed sequential
    # -----------------------------------------------------------------------
    print("\n--- Ticket Numbers ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            t1 = await Ticket.objects.filter(ticket_number="ACME-0001").first()
            test_true("ACME-0001 exists", t1 is not None)
            t2 = await Ticket.objects.filter(ticket_number="ACME-0002").first()
            test_true("ACME-0002 exists", t2 is not None)

    if globex:
        with tenant_context(tenant_id=globex.id):
            g1 = await Ticket.objects.filter(ticket_number="GLOBEX-0001").first()
            test_true("GLOBEX-0001 exists", g1 is not None)

    # -----------------------------------------------------------------------
    # 13. SoftDeleteMixin — excluded from default query
    # -----------------------------------------------------------------------
    print("\n--- Soft Delete ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            before_count = await Ticket.objects.count()

            # Soft-delete one ticket
            ticket_to_delete = await Ticket.objects.filter(
                ticket_number="ACME-0001"
            ).first()
            if ticket_to_delete:
                await ticket_to_delete.delete()
                after_count = await Ticket.objects.count()
                test(
                    "soft delete excludes from default query",
                    after_count,
                    before_count - 1,
                )

                # with_deleted() includes it
                with_deleted = await Ticket.objects.with_deleted().count()
                test_gte(
                    "with_deleted includes soft-deleted", with_deleted, before_count
                )

                # Restore
                await ticket_to_delete.restore()
                restored_count = await Ticket.objects.count()
                test(
                    "restore brings back to default query", restored_count, before_count
                )

    # -----------------------------------------------------------------------
    # 14. IDMixin — HMAC round-trip
    # -----------------------------------------------------------------------
    print("\n--- IDMixin ---")
    if acme:
        with tenant_context(tenant_id=acme.id):
            profile = await MemberProfile.objects.first()
            if profile:
                public_id = profile.get_external_id()
                test_true(
                    "public ID is a non-empty string",
                    isinstance(public_id, str) and len(public_id) > 0,
                )
                decoded = MemberProfile.decode_external_id(public_id)
                test("IDMixin round-trip", decoded, profile.id)

            ticket = await Ticket.objects.first()
            if ticket:
                ticket_pid = ticket.get_external_id()
                test_true(
                    "ticket public ID",
                    isinstance(ticket_pid, str) and len(ticket_pid) > 0,
                )
                test(
                    "ticket IDMixin round-trip",
                    Ticket.decode_external_id(ticket_pid),
                    ticket.id,
                )

    # -----------------------------------------------------------------------
    # 15. Custom indexes exist
    # -----------------------------------------------------------------------
    print("\n--- Custom Indexes ---")
    expected_indexes = [
        "idx_ht_tickets_tenant_id_state_id",
        "idx_ht_tickets_tenant_id_assignee_id",
        "idx_ht_tickets_tenant_id_created_at",
        "idx_ht_comments_ticket_id_created_at",
        "idx_activity_target",
        "uq_ht_tickets_tenant_id_ticket_number",
        "uq_ht_tags_tenant_id_name",
        "uq_ht_member_profiles_tenant_id_user_id",
        "uq_ht_team_memberships_tenant_id_team_id_user_id",
        # The membership authority's own indexes, created by the installer.
        "idx_membership_default",
        "idx_membership_org_state",
    ]
    for idx_name in expected_indexes:
        exists = await db.query_val(
            "SELECT EXISTS (SELECT 1 FROM pg_indexes WHERE schemaname = current_schema() AND indexname = $1)",
            idx_name,
        )
        test_true(f"index {idx_name}", exists)

    # The organization-owned API key's partial uniqueness comes from the mixin,
    # so its name is derived from the platform key table. Assert the shape the
    # mixin guarantees rather than the name the generator happens to produce.
    key_index_defs = await db.query(
        "SELECT indexdef FROM pg_indexes WHERE schemaname = current_schema() AND tablename = $1",
        "hyper_org_api_keys",
    )
    defs = [r["indexdef"] for r in key_index_defs]
    test_true(
        "the per-creator partial UNIQUE on the key table",
        any(
            "UNIQUE" in d
            and "(org_id, created_by_user_id, name)" in d
            and "created_by_user_id IS NOT NULL" in d
            for d in defs
        ),
    )
    test_true(
        "the org-owned partial UNIQUE on the key table",
        any(
            "UNIQUE" in d
            and "(org_id, name)" in d
            and "created_by_user_id IS NULL" in d
            for d in defs
        ),
    )

    # -----------------------------------------------------------------------
    # 16. Members: staff, customers, and the roles that separate them
    # -----------------------------------------------------------------------
    print("\n--- Members ---")
    if acme:
        staff = await staff_roster(acme.id)
        customers = await customers_of(acme.id)
        test("acme staff", len(staff), 4)
        test("acme portal customers", len(customers), 3)
        test(
            "the seat count is agents only, never customers",
            await agent_count(acme.id),
            len(staff),
        )

        admin = next((m for m in staff if m.email == "admin@acme.com"), None)
        test_true("acme admin is on the roster", admin is not None)
        if admin:
            test("admin's helpdesk role", admin.role, AgentRole.ADMIN)
            test_true(
                "seniority is granted, not inferred: an admin holds agent too",
                admin.has_role("agent") and admin.has_role("team_lead"),
            )
            test_true("an admin is not a portal customer", not admin.is_customer)

        bob = next((m for m in staff if m.email == "bob@acme.com"), None)
        if bob:
            test("a plain agent's role", bob.role, AgentRole.AGENT)
            test_true("a plain agent is not an admin", not bob.has_role("admin"))

        if customers:
            test_true("a customer is not staff", not customers[0].is_agent)
            test_true("a customer reaches the portal", customers[0].is_customer)

        rows = await Membership.objects.filter(
            org_id=acme.id, state=MembershipState.ACTIVE
        ).count()
        test("acme memberships cover staff and customers", rows, 7)

    # -----------------------------------------------------------------------
    # Done
    # -----------------------------------------------------------------------
    await db.disconnect()


def main() -> None:
    global PASS, FAIL

    print("=" * 60)
    print("HyperTicket — model and data foundation tests")
    print("=" * 60)

    # Setup: create tables and seed
    print("\nSetting up database...")
    hyper_setup("services.hyperticket.app:app", seed="services.hyperticket.seed:run")
    print("Setup complete.")

    # Run async tests
    asyncio.run(run_tests())

    # Summary
    print(f"\n{'=' * 60}")
    total = PASS + FAIL
    print(f"HyperTicket Models: {PASS}/{total} passed, {FAIL} failed")
    if ERRORS:
        print("\nFailures:")
        for e in ERRORS:
            print(e)
    print(f"{'=' * 60}")
    sys.exit(1 if FAIL else 0)


if __name__ == "__main__":
    main()
