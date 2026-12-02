"""HTTP surface of the catalog: an organization's services, teams and team
members (``services.hyperpager.catalog`` writes them).

    POST   /api/services                       → A new service (201)
    GET    /api/services/{id}                  → One service
    PUT    /api/services/{id}                  → Its name, description and team, as stated
    DELETE /api/services/{id}                  → Gone, with its keys and history (409 while an incident is open)
    GET    /api/teams                          → The organization's teams, by name
    POST   /api/teams                          → A new team (201)
    PUT    /api/teams/{id}                     → Its name and description
    DELETE /api/teams/{id}                     → Gone, with its members; its services stay, on no team
    GET    /api/teams/{id}/members             → Who is on it
    POST   /api/teams/{id}/members             → An active member of the organization on it (201)
    DELETE /api/teams/{id}/members/{user_id}   → Off it

(``GET /api/services`` is ``integration_api``'s.) With these a newly
registered organization builds its own catalog -- a service, then an
integration key for it (``POST /api/services/{id}/keys``) -- and ingests with
no seed. Every write is an owner's or an admin's (an organization API key
needs ``pager.services.write`` / ``pager.teams.write``); a name the
organization already uses is the 409, a service or team of another
organization the 404 a missing one is.
"""

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.guard import GuardRequirement, Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager.catalog import (
    CatalogNotFound,
    add_team_member,
    create_service,
    create_team,
    delete_service,
    delete_team,
    remove_team_member,
    update_service,
    update_team,
)
from services.hyperpager.integration_api import SCOPE_SERVICES_READ, WRITER_ROLES
from services.hyperpager.models.catalog import (
    SERVICE_DESCRIPTION_MAX,
    SERVICE_NAME_MAX,
    PagerService,
)
from services.hyperpager.models.teams import (
    TEAM_DESCRIPTION_MAX,
    TEAM_NAME_MAX,
    Team,
    TeamMember,
    TeamRole,
)

SCOPE_SERVICES_WRITE = "pager.services.write"
SCOPE_TEAMS_READ = "pager.teams.read"
SCOPE_TEAMS_WRITE = "pager.teams.write"
USERNAME_MAX = 150
"""The longest username a member is named by."""
TEAMS_MAX = 500
"""The most teams one listing answers."""
MEMBERS_MAX = 1000
"""The most members one team's listing answers."""

_SERVICE_ID_MAX = row_id_ceiling(PagerService)
_TEAM_ID_MAX = row_id_ceiling(Team)
_USER_ID_MAX = row_id_ceiling(User)


class ServiceIn(BaseModel):
    """A service, as created or replaced (``team_id`` null: on no team)."""

    name: str = VField(min_length=1, max_length=SERVICE_NAME_MAX)
    description: str = VField(default="", max_length=SERVICE_DESCRIPTION_MAX)
    team_id: int | None = VField(default=None, ge=1, le=_TEAM_ID_MAX)


class TeamIn(BaseModel):
    """A team, as created or replaced."""

    name: str = VField(min_length=1, max_length=TEAM_NAME_MAX)
    description: str = VField(default="", max_length=TEAM_DESCRIPTION_MAX)


class MemberIn(BaseModel):
    """An account onto a team, by username; ``role`` member or manager."""

    username: str = VField(min_length=1, max_length=USERNAME_MAX)
    role: TeamRole = TeamRole.MEMBER


def service_json(service: PagerService) -> JSONObject:
    return {
        "id": service.id,
        "name": service.name,
        "description": service.description,
        "team_id": service.team_id,
        "escalation_policy_id": service.escalation_policy_id,
    }


def team_json(team: Team) -> JSONObject:
    return {"id": team.id, "name": team.name, "description": team.description}


async def _service(service_id: int) -> PagerService:
    found = (
        await PagerService.objects.using(get_db()).filter(id=service_id).first()
        if 1 <= service_id <= _SERVICE_ID_MAX
        else None
    )
    if found is None:
        raise CatalogNotFound(f"no service {service_id} in this organization")
    return found


async def _team(team_id: int) -> Team:
    found = (
        await Team.objects.using(get_db()).filter(id=team_id).first()
        if 1 <= team_id <= _TEAM_ID_MAX
        else None
    )
    if found is None:
        raise CatalogNotFound(f"no team {team_id} in this organization")
    return found


def install_catalog_routes(app: HyperApp) -> None:
    """Register the service, team and team-member routes on ``app``."""

    def writers(scope: str) -> tuple[GuardRequirement, ...]:
        return (
            Require.org_member(),
            Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
            Require.org_scope(scope),
        )

    service_readers = (Require.org_member(), Require.org_scope(SCOPE_SERVICES_READ))
    team_readers = (Require.org_member(), Require.org_scope(SCOPE_TEAMS_READ))

    @app.post("/api/services")
    @guard(*writers(SCOPE_SERVICES_WRITE))
    async def create_service_route(request, body: ServiceIn):
        """A new service of the organization (409: the name is taken)."""
        service = await create_service(
            body.name, description=body.description, team_id=body.team_id, db=get_db()
        )
        return Response.json(service_json(service), status=201)

    @app.get("/api/services/{service_id:int}")
    @guard(*service_readers)
    async def get_service_route(request, service_id: int):
        """One service of the organization."""
        return Response.json(service_json(await _service(service_id)))

    @app.put("/api/services/{service_id:int}")
    @guard(*writers(SCOPE_SERVICES_WRITE))
    async def update_service_route(request, service_id: int, body: ServiceIn):
        """The service's name, description and team, as stated."""
        service = await update_service(
            service_id,
            name=body.name,
            description=body.description,
            team_id=body.team_id,
            db=get_db(),
        )
        return Response.json(service_json(service))

    @app.delete("/api/services/{service_id:int}")
    @guard(*writers(SCOPE_SERVICES_WRITE))
    async def delete_service_route(request, service_id: int):
        """The service gone, with its keys and history (409: an incident of
        it is open)."""
        await delete_service(service_id, db=get_db())
        return Response.json({"id": service_id, "deleted": True})

    @app.get("/api/teams")
    @guard(*team_readers)
    async def list_teams_route(request):
        """The organization's teams, by name."""
        teams = (
            await Team.objects.using(get_db()).order_by("name").limit(TEAMS_MAX).all()
        )
        return Response.json({"results": [team_json(t) for t in teams]})

    @app.post("/api/teams")
    @guard(*writers(SCOPE_TEAMS_WRITE))
    async def create_team_route(request, body: TeamIn):
        """A new team of the organization (409: the name is taken)."""
        team = await create_team(body.name, description=body.description, db=get_db())
        return Response.json(team_json(team), status=201)

    @app.put("/api/teams/{team_id:int}")
    @guard(*writers(SCOPE_TEAMS_WRITE))
    async def update_team_route(request, team_id: int, body: TeamIn):
        """The team's name and description, as stated."""
        team = await update_team(
            team_id, name=body.name, description=body.description, db=get_db()
        )
        return Response.json(team_json(team))

    @app.delete("/api/teams/{team_id:int}")
    @guard(*writers(SCOPE_TEAMS_WRITE))
    async def delete_team_route(request, team_id: int):
        """The team gone, with its members; its services stay, on no team."""
        await delete_team(team_id, db=get_db())
        return Response.json({"id": team_id, "deleted": True})

    @app.get("/api/teams/{team_id:int}/members")
    @guard(*team_readers)
    async def list_members_route(request, team_id: int):
        """Who is on the team, and as what."""
        team = await _team(team_id)
        members = (
            await TeamMember.objects.using(get_db())
            .filter(team_id=team.id)
            .order_by("id")
            .limit(MEMBERS_MAX)
            .all()
        )
        names = {
            u.id: u.username
            for u in await User.objects.using(get_db())
            .filter(id__in=[m.user_id for m in members])
            .only("id", "username")
            .all()
        }
        return Response.json(
            {
                "results": [
                    {
                        "user_id": m.user_id,
                        "username": names.get(m.user_id, ""),
                        "role": m.role.value,
                    }
                    for m in members
                ]
            }
        )

    @app.post("/api/teams/{team_id:int}/members")
    @guard(*writers(SCOPE_TEAMS_WRITE))
    async def add_member_route(request, team_id: int, body: MemberIn):
        """An active member of the organization onto the team (400: not an
        active member; 409: already on it)."""
        team = await _team(team_id)
        account = (
            await User.objects.using(get_db()).filter(username=body.username).first()
        )
        if account is None:
            raise CatalogNotFound(f"no account {body.username!r}")
        member = await add_team_member(team.id, account.id, role=body.role, db=get_db())
        return Response.json(
            {
                "team_id": team.id,
                "user_id": member.user_id,
                "username": account.username,
                "role": member.role.value,
            },
            status=201,
        )

    @app.delete("/api/teams/{team_id:int}/members/{user_id:int}")
    @guard(*writers(SCOPE_TEAMS_WRITE))
    async def remove_member_route(request, team_id: int, user_id: int):
        """The account off the team."""
        team = await _team(team_id)
        if not 1 <= user_id <= _USER_ID_MAX:
            raise CatalogNotFound(f"account {user_id} is not on team {team.id}")
        await remove_team_member(team.id, user_id, db=get_db())
        return Response.json({"team_id": team.id, "user_id": user_id, "removed": True})


__all__ = [
    "SCOPE_SERVICES_WRITE",
    "SCOPE_TEAMS_READ",
    "SCOPE_TEAMS_WRITE",
    "install_catalog_routes",
    "service_json",
    "team_json",
]
