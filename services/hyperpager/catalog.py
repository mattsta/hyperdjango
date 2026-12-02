"""The catalog writer — the one module that writes services and teams.

``hp_services``, ``hp_teams`` and ``hp_team_members`` declare this module
their write authority (plan §5.1, audit row B23). The verbs:

* :func:`create_team`, :func:`update_team`, :func:`delete_team`,
  :func:`add_team_member`, :func:`remove_team_member` — a team names only
  accounts that are ACTIVE members of the organization;
* :func:`create_service`, :func:`update_service`, :func:`delete_service` —
  on a team of the organization, or on none; a service with an open
  incident is not deleted;
* :func:`set_grouping` — how its alerts become incidents (row C12);
* :func:`set_escalation_policy` — the policy a service's incidents page (the
  escalation module checks the policy and calls this);
* :func:`delete_services`, :func:`delete_teams` — the organization's purge.

Every verb runs inside the organization's context (the scoped managers make
another organization's rows unreachable), and raises the organization's
configuration generation in its transaction (``config_watch``): a decision
holds the services and teams it read until that moves.
"""

import sys
from collections.abc import Awaitable, Callable

from hyperdjango.database import Database
from hyperdjango.db import IntegrityError, is_unique_violation
from hyperdjango.exceptions import register_exception_status
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import require_org_id
from hyperdjango.orgs.roster import active_members
from hyperdjango.write_authority import authority_objects
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.grouping import GroupingConfig, checked_config
from services.hyperpager.models.catalog import Grouping, PagerService
from services.hyperpager.models.incidents import Incident, IncidentState
from services.hyperpager.models.teams import Team, TeamMember, TeamRole

_THIS = sys.modules[__name__]

_TEAM_ID_MAX = row_id_ceiling(Team)


class CatalogRefused(ValueError):
    """A service or team that cannot be as stated (400)."""


class CatalogConflict(ValueError):
    """A change that collides with what exists: a name the organization
    already uses, an account already on the team, a service with an open
    incident asked to go (409)."""


class CatalogNotFound(LookupError):
    """No such service, team or team member in the organization (404) --
    another organization's is the same answer."""


register_exception_status(CatalogRefused, 400, safe_detail=True)
register_exception_status(CatalogConflict, 409, safe_detail=True)
register_exception_status(CatalogNotFound, 404, safe_detail=True)

_SERVICE_ID_MAX = row_id_ceiling(PagerService)


async def _team_exists(team_id: int, db: Database) -> bool:
    return (
        1 <= team_id <= _TEAM_ID_MAX
        and await Team.objects.using(db).filter(id=team_id).exists()
    )


async def _saved[T](save: Callable[[], Awaitable[T]], what: str) -> T:
    """``save()``, with the organization's unique name answered as the 409."""
    try:
        return await save()
    except IntegrityError as exc:
        if is_unique_violation(exc):
            raise CatalogConflict(
                f"{what} already exists in this organization"
            ) from exc
        raise


async def create_team(name: str, *, description: str = "", db: Database) -> Team:
    """A new team of the acting organization (409: the name is taken)."""
    org_id = require_org_id()
    team = Team(name=name, description=description)

    async def save() -> Team:
        async with db.transaction():
            await team.save(db=db)
            await CONFIG_WATCH.raise_in(db, org_id)
        return team

    return await _saved(save, f"a team named {name!r}")


async def update_team(
    team_id: int, *, name: str, description: str, db: Database
) -> Team:
    """``team_id`` renamed and re-described (404: no such team; 409: the
    name is another team's)."""
    org_id = require_org_id()
    if not await _team_exists(team_id, db):
        raise CatalogNotFound(f"no team {team_id} in this organization")

    async def save() -> Team:
        async with db.transaction():
            await (
                authority_objects(Team, _THIS)
                .using(db)
                .filter(id=team_id)
                .update(name=name, description=description)
            )
            await CONFIG_WATCH.raise_in(db, org_id)
        team = await Team.objects.using(db).filter(id=team_id).first()
        assert team is not None  # updated just now
        return team

    return await _saved(save, f"a team named {name!r}")


async def delete_team(team_id: int, *, db: Database) -> None:
    """``team_id`` gone: its members go with it, its services keep running
    on no team (404: no such team)."""
    org_id = require_org_id()
    if not await _team_exists(team_id, db):
        raise CatalogNotFound(f"no team {team_id} in this organization")
    async with db.transaction():
        await authority_objects(Team, _THIS).using(db).filter(id=team_id).delete()
        await CONFIG_WATCH.raise_in(db, org_id)


async def add_team_member(
    team_id: int, user_id: int, *, role: TeamRole = TeamRole.MEMBER, db: Database
) -> TeamMember:
    """``user_id`` (an active member of the organization) on ``team_id``."""
    org_id = require_org_id()
    if not 1 <= team_id <= _TEAM_ID_MAX or not (
        await Team.objects.using(db).filter(id=team_id).exists()
    ):
        raise CatalogRefused(f"no team {team_id} in this organization")
    if not await active_members(db, org_id, [user_id]):
        raise CatalogRefused(f"account {user_id} is not an active member")
    member = TeamMember(team_id=team_id, user_id=user_id, role=role)

    async def save() -> TeamMember:
        await member.save(db=db)
        return member

    return await _saved(save, f"account {user_id} on team {team_id}")


async def remove_team_member(team_id: int, user_id: int, *, db: Database) -> None:
    """``user_id`` off ``team_id`` (404: not on it)."""
    require_org_id()
    removed = await (
        authority_objects(TeamMember, _THIS)
        .using(db)
        .filter(team_id=team_id, user_id=user_id)
        .delete()
    )
    if not removed:
        raise CatalogNotFound(f"account {user_id} is not on team {team_id}")


async def create_service(
    name: str,
    *,
    description: str = "",
    team_id: int | None = None,
    db: Database,
) -> PagerService:
    """A new service of the acting organization, on ``team_id`` when given."""
    require_org_id()
    if team_id is not None and (
        not 1 <= team_id <= _TEAM_ID_MAX
        or not await Team.objects.using(db).filter(id=team_id).exists()
    ):
        raise CatalogRefused(f"no team {team_id} in this organization")
    service = PagerService(name=name, description=description, team_id=team_id)

    async def save() -> PagerService:
        async with db.transaction():
            await service.save(db=db)
            await CONFIG_WATCH.raise_in(db, require_org_id())
        return service

    return await _saved(save, f"a service named {name!r}")


async def update_service(
    service_id: int,
    *,
    name: str,
    description: str,
    team_id: int | None,
    db: Database,
) -> PagerService:
    """``service_id``'s name, description and team, as stated (404: no such
    service; 400: no such team; 409: the name is another service's)."""
    org_id = require_org_id()
    if (
        not 1 <= service_id <= _SERVICE_ID_MAX
        or not await PagerService.objects.using(db).filter(id=service_id).exists()
    ):
        raise CatalogNotFound(f"no service {service_id} in this organization")
    if team_id is not None and not await _team_exists(team_id, db):
        raise CatalogRefused(f"no team {team_id} in this organization")

    async def save() -> PagerService:
        async with db.transaction():
            await (
                authority_objects(PagerService, _THIS)
                .using(db)
                .filter(id=service_id)
                .update(name=name, description=description, team_id=team_id)
            )
            await CONFIG_WATCH.raise_in(db, org_id)
        service = await PagerService.objects.using(db).filter(id=service_id).first()
        assert service is not None  # updated just now
        return service

    return await _saved(save, f"a service named {name!r}")


async def delete_service(service_id: int, *, db: Database) -> None:
    """``service_id`` gone, with its integration keys, events, alerts and
    resolved incidents (404: no such service; 409: it has an open incident --
    resolve it first, a page in flight must not lose its service)."""
    org_id = require_org_id()
    if (
        not 1 <= service_id <= _SERVICE_ID_MAX
        or not await PagerService.objects.using(db).filter(id=service_id).exists()
    ):
        raise CatalogNotFound(f"no service {service_id} in this organization")
    async with db.transaction():
        open_incidents = await (
            Incident.objects.using(db)
            .filter(service_id=service_id)
            .exclude(state=IncidentState.RESOLVED)
            .count()
        )
        if open_incidents:
            raise CatalogConflict(
                f"service {service_id} has {open_incidents} open incident(s): "
                "resolve them first"
            )
        await (
            authority_objects(PagerService, _THIS)
            .using(db)
            .filter(id=service_id)
            .delete()
        )
        await CONFIG_WATCH.raise_in(db, org_id)


async def set_escalation_policy(
    service_id: int, policy_id: int | None, *, db: Database
) -> int:
    """Make ``policy_id`` (None: none) the policy ``service_id`` pages; how
    many services moved (0: no such service here). The caller checks the
    policy (``escalation.assign_policy``)."""
    org_id = require_org_id()
    async with db.transaction():
        moved = await (
            authority_objects(PagerService, _THIS)
            .using(db)
            .filter(id=service_id)
            .update(escalation_policy_id=policy_id)
        )
        await CONFIG_WATCH.raise_in(db, org_id)
    return moved


async def set_grouping(
    service_id: int,
    *,
    mode: Grouping,
    window_seconds: int,
    fields: list[str],
    similarity_percent: int,
    db: Database,
) -> GroupingConfig | None:
    """How ``service_id``'s new alerts become incidents (row C12; refused
    by name, ``GroupingRefused``, when not a setting); the setting saved
    (None: no such service in the organization).
    A rule's ``set grouping`` / ``set grouping_window`` on an event still
    overrides it for that event's alert."""
    org_id = require_org_id()
    config = checked_config(mode, window_seconds, fields, similarity_percent)
    async with db.transaction():
        moved = await (
            authority_objects(PagerService, _THIS)
            .using(db)
            .filter(id=service_id)
            .update(
                grouping=config.mode,
                grouping_window_seconds=config.window_seconds,
                grouping_fields=list(config.fields),
                grouping_similarity_percent=config.similarity_percent,
            )
        )
        if not moved:
            return None
        await CONFIG_WATCH.raise_in(db, org_id)
    return config


async def delete_services(*, db: Database) -> int:
    """Every service of the acting organization (the purge; their keys,
    events, alerts and incidents cascade)."""
    org_id = require_org_id()
    deleted = await authority_objects(PagerService, _THIS).using(db).delete()
    await CONFIG_WATCH.raise_in(db, org_id)
    return deleted


async def delete_teams(*, db: Database) -> int:
    """Every team of the acting organization (the purge; members cascade)."""
    org_id = require_org_id()
    deleted = await authority_objects(Team, _THIS).using(db).delete()
    await CONFIG_WATCH.raise_in(db, org_id)
    return deleted


__all__ = [
    "CatalogConflict",
    "CatalogNotFound",
    "CatalogRefused",
    "add_team_member",
    "create_service",
    "create_team",
    "delete_service",
    "delete_services",
    "delete_team",
    "delete_teams",
    "remove_team_member",
    "update_service",
    "update_team",
    "set_escalation_policy",
    "set_grouping",
]
