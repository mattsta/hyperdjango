"""HyperPager's models in the admin (plan row D9) — every one, read-only.

Every HyperPager table has one writer (``Meta.write_authority``): the
schedule writer, the incident machine, the escalation engine, the sinks. A
whole-table authority registered without an ``AuthorityWriter`` is
read-only in the admin (``HyperAdmin.register``), so no generic form, inline,
``list_editable`` or "save as new" writes a row behind its writer — an
incident's state, a schedule's version and an alert's fold change only
through their verbs, with their locks, checks and audit. The admin is where
an operator READS the rows: search, filter, open one. Changes go through the
pages and the API. A credential column (a key's hash, a runbook's signing
secret, a chat webhook's URL, the helpdesk's API key) is excluded from every
view: read-only is not the same as safe to show.

``tests/test_hyperpager_admin_covers_every_table.py`` holds that every
``hp_`` table is registered here.
"""

from dataclasses import dataclass

from hyperdjango.admin import HyperAdmin
from hyperdjango.models import Model
from services.hyperpager.models import (
    Alert,
    ChatChannel,
    EscalationLevel,
    EscalationPolicy,
    EscalationRun,
    EscalationTarget,
    GroupingCorrection,
    Heartbeat,
    Incident,
    IncidentNote,
    IncidentPostmortem,
    IncidentTicket,
    IncidentTransition,
    IntegrationKey,
    LayerHandoff,
    LayerMember,
    LayerRestriction,
    MaintenanceWindow,
    Override,
    Page,
    PagerEvent,
    PagerService,
    PageRule,
    QuietHours,
    QuietSpan,
    RuleDraft,
    RuleVersion,
    RunbookAction,
    Schedule,
    ScheduleLayer,
    StatusChange,
    StatusComponent,
    StatusPage,
    Team,
    TeamMember,
    TicketIntegration,
)


@dataclass(frozen=True, slots=True)
class Registered:
    """One table in the admin: the columns its list shows and searches, and
    the credentials it never shows (excluded from every view)."""

    model: type[Model]
    columns: tuple[str, ...]
    search: tuple[str, ...] = ()
    hidden: tuple[str, ...] = ()


#: Every HyperPager table.
REGISTERED: tuple[Registered, ...] = (
    Registered(
        PagerService,
        ("id", "name", "escalation_policy_id", "grouping", "urgency_rule"),
        ("name",),
    ),
    Registered(Team, ("id", "name"), ("name",)),
    Registered(TeamMember, ("id", "team_id", "user_id", "role")),
    Registered(Schedule, ("id", "name", "zone", "version", "coverage_days"), ("name",)),
    Registered(
        ScheduleLayer,
        ("id", "schedule_id", "position", "name", "valid_from", "valid_until"),
        ("name",),
    ),
    Registered(LayerMember, ("id", "layer_id", "position", "user_id")),
    Registered(LayerHandoff, ("id", "layer_id", "minute_of_day")),
    Registered(LayerRestriction, ("id", "layer_id", "start_minute", "end_minute")),
    Registered(
        Override,
        ("id", "schedule_id", "user_id", "valid_from", "valid_until", "reason"),
    ),
    Registered(EscalationPolicy, ("id", "name", "repeat_count", "version"), ("name",)),
    Registered(EscalationLevel, ("id", "policy_id", "position", "timeout_minutes")),
    Registered(
        EscalationTarget,
        ("id", "level_id", "kind", "schedule_id", "user_id", "team_id"),
    ),
    Registered(
        EscalationRun, ("id", "incident_id", "state", "step", "level", "started_at")
    ),
    Registered(Page, ("id", "incident_id", "step", "level", "user_id", "at")),
    Registered(
        IntegrationKey,
        (
            "id",
            "service_id",
            "name",
            "key_prefix",
            "is_active",
            "last_used_at",
            "last_refused_at",
        ),
        ("name", "key_prefix"),
        ("key_hash", "previous_key_hash"),
    ),
    Registered(
        PagerEvent,
        ("id", "service_id", "action", "summary", "received_at", "alert_id"),
        ("summary", "dedup_key"),
    ),
    Registered(
        Alert,
        ("id", "service_id", "state", "summary", "event_count", "incident_id"),
        ("summary", "dedup_key"),
    ),
    Registered(
        Incident,
        ("id", "service_id", "title", "state", "urgency", "triggered_at"),
        ("title",),
    ),
    Registered(
        IncidentTransition,
        ("id", "incident_id", "seq", "from_state", "to_state", "cause", "at"),
    ),
    Registered(
        IncidentNote, ("id", "incident_id", "author_id", "body", "at"), ("body",)
    ),
    Registered(
        IncidentPostmortem, ("id", "incident_id", "updated_by", "updated_at"), ("body",)
    ),
    Registered(GroupingCorrection, ("id", "service_id", "alert_id", "kind", "at")),
    Registered(
        Heartbeat,
        ("id", "service_id", "name", "state", "last_ping_at", "expected_by"),
        ("name",),
    ),
    Registered(
        MaintenanceWindow,
        ("id", "service_id", "starts_at", "ends_at", "reason"),
        ("reason",),
    ),
    Registered(
        PageRule, ("id", "user_id", "urgency", "contact_method_id", "delay_minutes")
    ),
    Registered(QuietHours, ("id", "user_id", "zone")),
    Registered(QuietSpan, ("id", "quiet_hours_id", "start_minute", "end_minute")),
    Registered(RuleDraft, ("id", "scope", "scope_id", "base_version")),
    Registered(
        RuleVersion, ("id", "scope", "scope_id", "version", "valid_from", "valid_until")
    ),
    Registered(
        RunbookAction,
        ("id", "service_id", "name", "enabled", "may_resolve"),
        ("name",),
        ("secret",),
    ),
    Registered(
        ChatChannel,
        ("id", "service_id", "name", "kind", "host", "enabled"),
        ("name",),
        # A chat webhook's URL is its credential: whoever holds it posts.
        ("url",),
    ),
    Registered(
        TicketIntegration,
        ("id", "base_url", "ticket_type", "enabled"),
        (),
        ("api_key",),
    ),
    Registered(IncidentTicket, ("id", "incident_id", "ticket_id", "ticket_number")),
    Registered(StatusPage, ("id", "slug", "title", "enabled"), ("slug", "title")),
    Registered(
        StatusComponent, ("id", "page_id", "service_id", "name", "position"), ("name",)
    ),
    Registered(StatusChange, ("id", "component_id", "status", "at")),
)


def register_hyperpager_models(admin: HyperAdmin) -> None:
    """Register every HyperPager model read-only on ``admin``."""
    for entry in REGISTERED:
        model = entry.model
        admin.register(
            model,
            slug=f"pager-{model._meta.table.removeprefix('hp_').replace('_', '-')}",
            list_display=list(entry.columns),
            search_fields=list(entry.search) or None,
            exclude_fields=list(entry.hidden) or None,
            ordering="-id",
            # Read-only whatever the model declares: a table without a write
            # authority (the integration keys, minted and rotated by the
            # platform's resource-key verbs) is not the admin's to write
            # either.
            read_only=True,
        )


__all__ = ["REGISTERED", "Registered", "register_hyperpager_models"]
