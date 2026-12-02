"""HTTP surface of alert grouping (plan row C12).

    GET   /api/services/{id}/grouping           → How its alerts become incidents
    PUT   /api/services/{id}/grouping           → Change it (owners and admins)
    POST  /api/services/{id}/grouping/preview   → A candidate replayed over its
                                                   recent alerts (owners and admins)
    GET   /api/services/{id}/grouping/corpus    → Its recent alerts as a labelled
                                                   corpus, JSON lines (owners and admins)

A key needs ``pager.grouping.read`` to read, ``pager.grouping.write`` to
change or preview. Only the acting organization's services (another's is
the 404 a missing one is). A rule's ``set grouping`` / ``set
grouping_window`` on an event overrides the setting for that event's alert.
"""

from hyperdjango.app import HyperApp
from hyperdjango.body import QueryParams
from hyperdjango.database import get_db
from hyperdjango.guard import Require, guard
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import fast_json_dumps
from hyperdjango.response import Response
from hyperdjango.types import JSONObject
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from services.hyperpager import catalog, grouping_eval
from services.hyperpager.grouping import (
    GroupingConfig,
    checked_config,
    service_config,
)
from services.hyperpager.integration_api import ServiceNotFound
from services.hyperpager.models.catalog import (
    GROUPING_FIELDS_MAX,
    GROUPING_WINDOW_MAX_SECONDS,
    Grouping,
    PagerService,
)

SCOPE_GROUPING_READ = "pager.grouping.read"
SCOPE_GROUPING_WRITE = "pager.grouping.write"
ADMIN_ROLES = ("owner", "admin")

_SERVICE_ID_MAX = row_id_ceiling(PagerService)


class GroupingIn(BaseModel):
    """A grouping setting (``content`` needs ``fields``; every mode but
    ``per_alert`` a window)."""

    mode: Grouping
    window_seconds: int = VField(default=0, ge=0, le=GROUPING_WINDOW_MAX_SECONDS)
    fields: list[str] = VField(default_factory=list, max_length=GROUPING_FIELDS_MAX)
    similarity_percent: int = VField(default=60, ge=1, le=100)


class PreviewIn(GroupingIn):
    days: int = VField(default=7, ge=1, le=grouping_eval.PREVIEW_DAYS_MAX)


class CorpusQuery(QueryParams):
    days: int = VField(default=7, ge=1, le=grouping_eval.PREVIEW_DAYS_MAX)


CORPUS_CONTENT_TYPE = "application/x-ndjson"


def grouping_json(config: GroupingConfig) -> JSONObject:
    return {
        "mode": config.mode.value,
        "window_seconds": config.window_seconds,
        "fields": list(config.fields),
        "similarity_percent": config.similarity_percent,
    }


def _bounded(service_id: int) -> int:
    if not 1 <= service_id <= _SERVICE_ID_MAX:
        raise ServiceNotFound(f"no service {service_id}")
    return service_id


async def _existing(service_id: int) -> None:
    """Another organization's service (or none) is a 404 before a body is
    judged."""
    if (
        not await PagerService.objects.using(get_db())
        .filter(id=_bounded(service_id))
        .exists()
    ):
        raise ServiceNotFound(f"no service {service_id}")


def _config(body: GroupingIn) -> GroupingConfig:
    return checked_config(
        body.mode, body.window_seconds, body.fields, body.similarity_percent
    )


def install_grouping_routes(app: HyperApp) -> None:
    """Register the grouping routes on ``app``."""
    admin = Require.any_of(*(Require.org_role(role) for role in ADMIN_ROLES))
    readers = (Require.org_member(), Require.org_scope(SCOPE_GROUPING_READ))
    writers = (Require.org_member(), admin, Require.org_scope(SCOPE_GROUPING_WRITE))

    @app.get("/api/services/{service_id:int}/grouping")
    @guard(*readers)
    async def api_grouping(request, service_id: int):
        service = (
            await PagerService.objects.using(get_db())
            .filter(id=_bounded(service_id))
            .first()
        )
        if service is None:
            raise ServiceNotFound(f"no service {service_id}")
        return Response.json(grouping_json(service_config(service)))

    @app.put("/api/services/{service_id:int}/grouping")
    @guard(*writers)
    async def api_grouping_set(request, service_id: int, body: GroupingIn):
        """Change how the service's new alerts become incidents; 400 for a
        setting that is not one (a grouping mode with no window, content
        with no field, a field that is not an event field or label)."""
        await _existing(service_id)
        saved = await catalog.set_grouping(
            service_id,
            mode=body.mode,
            window_seconds=body.window_seconds,
            fields=body.fields,
            similarity_percent=body.similarity_percent,
            db=get_db(),
        )
        if saved is None:
            raise ServiceNotFound(f"no service {service_id}")
        return Response.json(grouping_json(saved))

    @app.post("/api/services/{service_id:int}/grouping/preview")
    @guard(*writers)
    async def api_grouping_preview(request, service_id: int, body: PreviewIn):
        """What a candidate setting would have made of the service's alerts
        of the last ``days``: incidents, the reduction, and its B-cubed
        agreement with the incidents they got — beside the same for the
        setting in force (agreement, not accuracy: today's setting made
        those incidents)."""
        db = get_db()
        await _existing(service_id)
        candidate = _config(body)
        found = await grouping_eval.preview(
            service_id, candidate, days=body.days, db=db
        )
        if found is None:
            raise ServiceNotFound(f"no service {service_id}")
        return Response.json(
            {"setting": grouping_json(candidate), **grouping_eval.preview_json(found)}
        )

    _install_corpus(app, writers)


def _install_corpus(app: HyperApp, writers) -> None:
    @app.get("/api/services/{service_id:int}/grouping/corpus")
    @guard(*writers)
    async def api_grouping_corpus(request, service_id: int, query: CorpusQuery):
        """The service's alerts of the last ``days`` as a labelled corpus:
        one JSON object per line, oldest first, each the event that opened
        the alert, its truth the incident it is in now and ``corrected``
        whether a person moved it (``grouping_eval.load_corpus`` reads it)."""
        await _existing(service_id)
        found = await grouping_eval.history(service_id, days=query.days, db=get_db())
        if found is None:
            raise ServiceNotFound(f"no service {service_id}")
        body = b"".join(fast_json_dumps(line) + b"\n" for line in found.lines)
        return Response(body=body, content_type=CORPUS_CONTENT_TYPE)


__all__ = [
    "SCOPE_GROUPING_READ",
    "SCOPE_GROUPING_WRITE",
    "grouping_json",
    "install_grouping_routes",
]
