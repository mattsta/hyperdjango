"""The escalation policy pages (plan row D6).

    GET /policies          → The organization's policies
    GET /policies/new      → The editor, empty
    GET /policies/{id}     → One policy's editor, each level with where it
                             reaches nobody over the next two weeks

Reachability is the engine's own (``escalation.report`` → the exact
``reachability.reach``), read from the present state of the policy's
schedules, teams and members. The editor writes through the policy API —
create, or replace — so a definition that reaches nobody at some instant is
refused by the writer with the level and the range (``static/policy.js``).
"""

from collections.abc import Callable

from hyperdjango.app import HyperApp
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_dumps
from hyperdjango.orgs import MembershipState, OrgService, require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.escalation import (
    REACH_DAYS,
    PolicyNotFound,
    policy_spec,
    report,
)
from services.hyperpager.escalation_api import policy_json
from services.hyperpager.models.escalation import (
    LEVEL_TIMEOUT_MAX_MINUTES,
    MAX_LEVELS,
    REPEAT_COUNT_MAX,
    EscalationPolicy,
    TargetKind,
)
from services.hyperpager.models.schedules import Schedule
from services.hyperpager.models.teams import Team

POLICIES_MAX = 200
CHOICES_MAX = 500
"""The most schedules, teams and members each offered as a target."""
_POLICY_ID_MAX = row_id_ceiling(EscalationPolicy)


async def _choices(orgs: OrgService) -> list[JSONObject]:
    """Every target a level may name: schedules, teams, active members."""
    db = get_db()
    roster = await orgs.roster(
        require_org_id(),
        state=MembershipState.ACTIVE,
        limit=CHOICES_MAX,
        with_email=False,
    )
    return (
        [
            {"value": f"schedule:{s.id}", "label": f"Schedule: {s.name}"}
            for s in await Schedule.objects.using(db)
            .order_by("name")
            .only("id", "name")
            .limit(CHOICES_MAX)
            .all()
        ]
        + [
            {"value": f"team:{t.id}", "label": f"Team: {t.name}"}
            for t in await Team.objects.using(db)
            .order_by("name")
            .only("id", "name")
            .limit(CHOICES_MAX)
            .all()
        ]
        + [
            {"value": f"user:{e.user_id}", "label": f"Person: {e.username}"}
            for e in roster.items
        ]
    )


def install_policy_pages(
    app: HyperApp, render: Callable[..., Response], orgs: OrgService
) -> None:
    """Register the policy pages; ``render(request, template, ctx)`` is the
    service's page renderer, ``orgs`` where the member choices come from."""
    members = (
        Require.authenticated(redirect_url="/login"),
        Require.session(),
        Require.org_member(),
    )

    def editor(request, choices: list[JSONObject], context: JSONObject) -> Response:
        context |= {
            "choices": choices,
            "kinds": [k.value for k in TargetKind],
            "max_levels": MAX_LEVELS,
            "timeout_max": LEVEL_TIMEOUT_MAX_MINUTES,
            "repeat_max": REPEAT_COUNT_MAX,
            "reach_days": REACH_DAYS,
        }
        return render(request, "policy_editor.html", context)

    @app.get("/policies")
    @guard(*members)
    async def policies_page(request):
        """The organization's policies."""
        listed = (
            await EscalationPolicy.objects.using(get_db())
            .order_by("name")
            .limit(POLICIES_MAX)
            .all()
        )
        return render(
            request,
            "policies.html",
            {
                "policies": [
                    {"id": p.id, "name": p.name, "version": p.version} for p in listed
                ]
            },
        )

    @app.get("/policies/new")
    @guard(*members)
    async def new_policy_page(request):
        """The editor, for a new policy."""
        return editor(
            request,
            await _choices(orgs),
            {"policy": None, "definition": "null", "reach": None},
        )

    @app.get("/policies/{policy_id:int}")
    @guard(*members)
    async def policy_page(request, policy_id: int):
        """One policy's editor, with each level's reach."""
        if not 1 <= policy_id <= _POLICY_ID_MAX:
            raise PolicyNotFound(f"no policy {policy_id}")
        policy, spec = await policy_spec(policy_id, get_db())
        found = await report(policy.id, days=REACH_DAYS, orgs=orgs, db=get_db())
        definition = policy_json(policy, spec)
        return editor(
            request,
            await _choices(orgs),
            {
                "policy": {
                    "id": policy.id,
                    "name": policy.name,
                    "version": policy.version,
                },
                "definition": fast_json_dumps(definition).decode(),
                "reach": {
                    "reachable": found.reachable,
                    "levels": [
                        {
                            "label": "Fallback"
                            if level.is_fallback
                            else f"Level {level.position}",
                            "unreachable": [
                                f"{format_datetime(span.start)} to "
                                f"{format_datetime(span.end)}"
                                for span in level.unreachable
                            ],
                        }
                        for level in found.levels
                    ],
                },
            },
        )


__all__ = ["install_policy_pages"]
