"""HTTP surface of the rotation generator (plan row E4).

    POST /api/schedules/{id}/generate   → A roster for the schedule's horizon that keeps the rules — or the minimal set that cannot all hold; ``apply`` writes it as overrides; ``rules.fair_nights`` the fairest on nights (row E5)
    POST /api/schedules/{id}/advise     → The smallest team that keeps the rules; ``alternative`` compares a second rule set (row E6)

The body names the people (active members), the horizon (``start_date``,
``days``, the ``handoff_minutes`` cutting each local day into slots in the
schedule's zone) and the rules, each optional but coverage:

    {"user_ids": [2, 3, 4], "start_date": "2026-11-09", "days": 14,
     "handoff_minutes": [480, 1200],
     "rules": {"coverage": 1, "max_streak": 3, "rest_after_nights": {"r": 2, "d": 2},
               "weekend_cap": 4, "cap": 10,
               "unavailable": [{"user_id": 3, "start": "…", "end": "…"}]},
     "apply": false}

The answer: ``status`` ``roster`` (with ``shifts``, each person's runs, and
``applied`` — an applied roster is written from ``applied_from``, the later
of now and its start: the past keeps who was on call), ``infeasible``
(``conflict``: the rules that cannot all hold — drop any one and a roster
exists, when ``minimal`` — or ``presolve`` refusals) or ``undecided`` (the
request's conflict budget ran out: every solve a request makes draws on one
``REQUEST_CONFLICT_BUDGET``). A problem whose formula would be too large to
build (``generate.MAX_ENCODED_LITERALS``) is refused 400 before any of it is
built, naming its size and the ceiling. Writes need an owner or admin and,
for a key, the schedule write scope.
"""

from datetime import date, datetime

from hyperdjango.app import HyperApp
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.orgs import OrgService, require_org_id
from hyperdjango.response import Response
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from services.hyperpager.models.schedules import (
    MAX_HANDOFFS_PER_DAY,
    MAX_LAYER_MEMBERS,
    Schedule,
)
from services.hyperpager.rostering.advise import (
    Fair,
    Summary,
    Team,
    compare,
    generate_fair,
    smallest_team,
)
from services.hyperpager.rostering.catalog import (
    Cap,
    Constraint,
    Coverage,
    MaxStreak,
    Problem,
    RestAfterNights,
    Slot,
    Unavailable,
    WeekendCap,
)
from services.hyperpager.rostering.generate import (
    ConflictBudget,
    EncodingTooLarge,
    Infeasible,
    Outcome,
    Roster,
    generate,
)
from services.hyperpager.rostering.schedule import (
    MAX_DAYS,
    apply_shifts,
    shifts_of,
    slots_for,
)
from services.hyperpager.schedule_api import SCOPE_WRITE, WRITER_ROLES
from services.hyperpager.schedules import ScheduleNotFound, ScheduleRefused, instant

_USER_ID_MAX = row_id_ceiling(User)
_SCHEDULE_ID_MAX = row_id_ceiling(Schedule)
MAX_UNAVAILABLE = 500
REQUEST_CONFLICT_BUDGET = 2_000_000
"""The conflicts one request may spend across every solve it makes — the
search, each minimisation step, a fair-roster or smallest-team search, both
sides of a comparison — before it answers undecided."""


class RestIn(BaseModel):
    """After ``r`` night slots in a row, ``d`` slots off."""

    r: int = VField(ge=1, le=MAX_DAYS * MAX_HANDOFFS_PER_DAY)
    d: int = VField(ge=0, le=MAX_DAYS * MAX_HANDOFFS_PER_DAY)


class AwayIn(BaseModel):
    """``user_id`` is away for ``[start, end)``."""

    user_id: int = VField(ge=1, le=_USER_ID_MAX)
    start: datetime
    end: datetime


class RulesIn(BaseModel):
    """The rules a roster keeps; all optional but coverage."""

    coverage: int = VField(default=1, ge=1, le=MAX_LAYER_MEMBERS)
    max_streak: int | None = VField(
        default=None, ge=1, le=MAX_DAYS * MAX_HANDOFFS_PER_DAY
    )
    rest_after_nights: RestIn | None = None
    weekend_cap: int | None = VField(
        default=None, ge=0, le=MAX_DAYS * MAX_HANDOFFS_PER_DAY
    )
    cap: int | None = VField(default=None, ge=0, le=MAX_DAYS * MAX_HANDOFFS_PER_DAY)
    unavailable: list[AwayIn] = VField(default_factory=list, max_length=MAX_UNAVAILABLE)
    fair_nights: bool = False
    """Among the rosters keeping the rules, one whose largest share of night
    slots is the least any can have."""


class GenerateIn(BaseModel):
    """Who, over which horizon, keeping which rules; ``apply`` to write it."""

    user_ids: list[int] = VField(min_length=1, max_length=MAX_LAYER_MEMBERS)
    start_date: date
    days: int = VField(ge=1, le=MAX_DAYS)
    handoff_minutes: list[int] = VField(min_length=1, max_length=MAX_HANDOFFS_PER_DAY)
    rules: RulesIn = VField(default_factory=RulesIn)
    apply: bool = False


class AdviseIn(BaseModel):
    """The people and horizon, the rules as they are, and optionally another
    set to compare them with."""

    user_ids: list[int] = VField(min_length=1, max_length=MAX_LAYER_MEMBERS)
    start_date: date
    days: int = VField(ge=1, le=MAX_DAYS)
    handoff_minutes: list[int] = VField(min_length=1, max_length=MAX_HANDOFFS_PER_DAY)
    rules: RulesIn = VField(default_factory=RulesIn)
    alternative: RulesIn | None = None


def _rule_json(rule: Constraint) -> JSONObject:
    return {"rule": rule.id, "detail": repr(rule)}


def _rules(
    given: RulesIn, people: tuple[int, ...], slots: tuple[Slot, ...]
) -> list[Constraint]:
    """The catalog's constraints for a body's rules."""
    rules: list[Constraint] = [Coverage(given.coverage)]
    if given.max_streak is not None:
        rules.append(MaxStreak(given.max_streak))
    if given.rest_after_nights is not None:
        rules.append(
            RestAfterNights(given.rest_after_nights.r, given.rest_after_nights.d)
        )
    if given.weekend_cap is not None:
        rules.append(WeekendCap(given.weekend_cap))
    if given.cap is not None:
        rules.append(Cap(given.cap))
    for away in given.unavailable:
        start, end = instant(away.start, "start"), instant(away.end, "end")
        if away.user_id not in people:
            raise ScheduleRefused(
                f"user {away.user_id} is away but not one of the people"
            )
        rules.append(
            Unavailable(
                away.user_id,
                tuple(
                    i for i, s in enumerate(slots) if s.start < end and start < s.end
                ),
            )
        )
    return rules


async def _horizon(
    schedule_id: int,
    user_ids: list[int],
    start_date: date,
    days: int,
    handoff_minutes: list[int],
    orgs: OrgService,
) -> tuple[Schedule, tuple[int, ...], tuple[Slot, ...]]:
    """The schedule, the people (active members, ids within their column) and
    the horizon's slots in the schedule's zone."""
    if not 1 <= schedule_id <= _SCHEDULE_ID_MAX:
        raise ScheduleNotFound(f"no schedule {schedule_id}")
    schedule = await Schedule.objects.using(get_db()).filter(id=schedule_id).first()
    if schedule is None:
        raise ScheduleNotFound(f"no schedule {schedule_id}")
    people = tuple(dict.fromkeys(user_ids))
    # The list's length is bounded by its field; each id by its column.
    past = [u for u in people if not 1 <= u <= _USER_ID_MAX]
    if past:
        raise ScheduleRefused(
            f"user ids {past[:5]} are past the accounts' key column (1..{_USER_ID_MAX})"
        )
    missing = sorted(
        set(people) - await orgs.active_members(require_org_id(), list(people))
    )
    if missing:
        raise ScheduleRefused(
            f"accounts {missing} are not active members of this organization"
        )
    try:
        slots = slots_for(schedule.zone, handoff_minutes, start_date, days=days)
    except ValueError as exc:
        raise ScheduleRefused(str(exc)) from None
    return schedule, people, slots


def _shifts_json(roster: Roster, slots: tuple[Slot, ...]) -> list[JSONValue]:
    return [
        {
            "user_id": s.user_id,
            "start": format_datetime(s.start),
            "end": format_datetime(s.end),
        }
        for s in shifts_of(roster, slots)
    ]


def _not_a_roster(outcome: Outcome) -> JSONObject:
    if isinstance(outcome, Infeasible):
        conflict: list[JSONValue] = [_rule_json(r) for r in outcome.conflict]
        presolve: list[JSONValue] = list(outcome.presolve)
        return {
            "status": "infeasible",
            "conflict": conflict,
            "presolve": presolve,
            "minimal": outcome.minimal,
        }
    return {"status": "undecided", "conflict_limit": outcome.conflict_limit}


def _summary_json(summary: Summary) -> JSONObject:
    conflict: list[JSONValue] = list(summary.conflict)
    return {
        "feasible": summary.feasible,
        "conflict": conflict,
        "max_nights": summary.max_nights,
        "max_slots": summary.max_slots,
    }


def install_roster_routes(app: HyperApp, orgs: OrgService) -> None:
    """Register the generator and advisor routes; ``orgs`` checks the people
    are members."""
    writers = (
        Require.org_member(),
        Require.any_of(*(Require.org_role(role) for role in WRITER_ROLES)),
        Require.org_scope(SCOPE_WRITE),
    )

    @app.post("/api/schedules/{schedule_id:int}/generate")
    @guard(*writers)
    async def api_generate(request, schedule_id: int, body: GenerateIn):
        """A roster that keeps the rules, or the rules that cannot all hold."""
        schedule, people, slots = await _horizon(
            schedule_id,
            body.user_ids,
            body.start_date,
            body.days,
            body.handoff_minutes,
            orgs,
        )
        problem = Problem(people, slots)
        rules = _rules(body.rules, people, slots)
        answer: JSONObject = {
            "schedule_id": schedule.id,
            "slots": len(slots),
            "start": format_datetime(slots[0].start),
            "end": format_datetime(slots[-1].end),
        }
        budget = ConflictBudget(REQUEST_CONFLICT_BUDGET)
        try:
            found = (
                generate_fair(problem, rules, budget=budget)
                if body.rules.fair_nights
                else generate(problem, rules, budget=budget)
            )
        except EncodingTooLarge as exc:
            raise ScheduleRefused(str(exc)) from None
        roster = found.roster if isinstance(found, Fair) else found
        if not isinstance(roster, Roster):
            return Response.json(answer | _not_a_roster(roster))
        applied = False
        if body.apply:
            when = utc_now()
            await apply_shifts(
                schedule.id,
                shifts_of(roster, slots),
                orgs=orgs,
                by=request.user.id,
                at=when,
                db=get_db(),
            )
            applied = True
            answer["applied_from"] = format_datetime(max(when, slots[0].start))
        answer |= {
            "status": "roster",
            "shifts": _shifts_json(roster, slots),
            "applied": applied,
        }
        if isinstance(found, Fair):
            answer["max_nights"] = found.max_nights
        return Response.json(answer)

    @app.post("/api/schedules/{schedule_id:int}/advise")
    @guard(*writers)
    async def api_advise(request, schedule_id: int, body: AdviseIn):
        """The smallest team that keeps the rules; with ``alternative``, the
        two rule sets side by side."""
        schedule, people, slots = await _horizon(
            schedule_id,
            body.user_ids,
            body.start_date,
            body.days,
            body.handoff_minutes,
            orgs,
        )
        problem = Problem(people, slots)
        rules = _rules(body.rules, people, slots)
        alternative = (
            None
            if body.alternative is None
            else _rules(body.alternative, people, slots)
        )
        budget = ConflictBudget(REQUEST_CONFLICT_BUDGET)
        try:
            team = smallest_team(
                problem,
                rules,
                budget=budget if alternative is None else budget.share(2),
            )
            what_if = (
                None
                if alternative is None
                else compare(problem, rules, alternative, budget=budget)
            )
        except EncodingTooLarge as exc:
            raise ScheduleRefused(str(exc)) from None
        answer: JSONObject = {"schedule_id": schedule.id, "slots": len(slots)}
        if isinstance(team, Team):
            members: list[JSONValue] = list(team.people)
            answer |= {"status": "roster", "smallest_team": team.size, "team": members}
        else:
            answer |= _not_a_roster(team)
        if what_if is not None:
            first, second = what_if
            answer["what_if"] = {
                "rules": _summary_json(first),
                "alternative": _summary_json(second),
            }
        return Response.json(answer)


__all__ = ["install_roster_routes"]
