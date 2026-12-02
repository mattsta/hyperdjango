"""HyperAdmin integration for the status timeline.

A module of its own because it needs the admin site and ``hyperdjango.timeline``
does not: the guard layer imports the timeline for ``has_active_status``, the
organizations layer imports the guard layer, and a timeline that imported
``hyperdjango.admin.fields`` put the whole admin site on the import path of
every model read. An application that registers the timeline in its admin
imports this module; nothing else loads it.
"""

from __future__ import annotations

from hyperdjango.admin import acting_admin_id
from hyperdjango.admin.fields import Action
from hyperdjango.timeline import StatusEvent, get_timeline

__all__ = ["make_timeline_actions", "register_timeline_admin"]


def register_timeline_admin(admin, *, per_page: int = 50) -> None:
    """Register StatusEvent in HyperAdmin with timeline-specific views.

    Adds:
    - A "Status Events" list page in the admin (browse/search/filter all events)
    - Admin actions for set_status and clear_status on registered timeline models

    Usage:
        from hyperdjango.admin import HyperAdmin
        from hyperdjango.timeline_admin import register_timeline_admin

        admin = HyperAdmin(app, prefix="/admin", title="My App")
        register_timeline_admin(admin)
    """

    async def _expire_overdue_action(config, request, selected_ids):
        """Mark the selected events that are past their expiry as ended."""
        count = await get_timeline().expire_overdue(ids=selected_ids)
        return f"Expired {count} overdue event(s)"

    async def _cleanup_action(config, request, selected_ids):
        """Delete the selected events that ended more than 90 days ago."""
        count = await get_timeline().cleanup(days=90, ids=selected_ids)
        return f"Cleaned up {count} old event(s)"

    admin.register(
        StatusEvent,
        slug="status-events",
        list_display=[
            "id",
            "entity_type",
            "entity_id",
            "category",
            "status",
            "started_at",
            "expires_at",
            "ended_at",
            "actor_id",
            "reason",
        ],
        search_fields=["entity_type", "status", "reason"],
        list_filter=["entity_type", "category", "status"],
        ordering="-started_at",
        per_page=per_page,
        readonly_fields=[
            "id",
            "entity_type",
            "entity_id",
            "category",
            "status",
            "started_at",
            "expires_at",
            "ended_at",
            "actor_id",
            "ended_by",
            "reason",
            "end_reason",
            "detail",
            "tenant_id",
            "created_at",
            "updated_at",
        ],
        actions=[
            Action(
                name="expire_overdue",
                label="Expire overdue events",
                handler=_expire_overdue_action,
            ),
            Action(
                name="cleanup_old",
                label="Clean up events older than 90 days",
                handler=_cleanup_action,
                confirm=True,
                permission="delete",
            ),
        ],
    )


def make_timeline_actions(
    model_class: type,
    category: str,
    statuses: list[str],
) -> list:
    """Generate HyperAdmin Action objects for set/clear timeline statuses.

    Creates one "Set {status}" action and one "Clear {category}" action
    per status in the list. Use in admin.register(actions=[...]).

    Usage:
        from hyperdjango.timeline_admin import make_timeline_actions

        admin.register(
            User,
            actions=make_timeline_actions(User, "moderation", ["banned", "muted"]),
        )
    """
    entity_type = model_class._timeline_entity_type
    actions: list = []

    for status in statuses:

        async def _set_handler(
            config,
            request,
            selected_ids,
            _status=status,
            _category=category,
            _etype=entity_type,
        ):
            tl = get_timeline()
            uid = acting_admin_id(request)
            count = 0
            for eid in selected_ids:
                await tl.add_event(
                    _etype,
                    int(eid),
                    _category,
                    _status,
                    reason=f"Admin action: set {_status}",
                    actor_id=uid,
                )
                count += 1
            return f"Set {_status} on {count} {_etype}(s)"

        actions.append(
            Action(
                name=f"set_{status}",
                label=f"Set {status}",
                handler=_set_handler,
                confirm=True,
            )
        )

    async def _clear_handler(
        config,
        request,
        selected_ids,
        _category=category,
        _etype=entity_type,
    ):
        tl = get_timeline()
        uid = acting_admin_id(request)
        count = 0
        for eid in selected_ids:
            ended = await tl.end_status(
                _etype,
                int(eid),
                _category,
                ended_by=uid,
                end_reason="Admin action: cleared",
            )
            if ended:
                count += 1
        return f"Cleared {category} on {count} {entity_type}(s)"

    actions.append(
        Action(
            name=f"clear_{category}",
            label=f"Clear {category}",
            handler=_clear_handler,
            confirm=True,
        )
    )

    return actions
