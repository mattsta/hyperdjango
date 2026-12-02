"""Who the platform's synthetic probes are: the organization they are sent as
and the client application they carry.

A probe (:mod:`services.marketplace.probes`) is an ordinary request of the
organization named by ``MARKETPLACE_PROBE_ORG`` (its slug; the operator's own
organization — the seed makes ``platform``), attributed to that
organization's client application :data:`PROBE_APP`. The analytics rollup
(:mod:`services.marketplace.rollups`) reads :func:`probe_app_ids` once per
run and puts the probes' attempts and money in market cells of their own
(``probe``): never mixed into organic numbers, never demand to a spot
formula, and shown apart on the public leaderboard.
"""

from hyperdjango.conf import SettingDefinition, get_setting, register_setting
from hyperdjango.database import Database
from hyperdjango.orgs import Organization
from services.marketplace.models import ClientApp

PROBE_ORG = "MARKETPLACE_PROBE_ORG"
PROBE_APP = "platform-probe"
"""The client application every probe is attributed to."""

register_setting(
    SettingDefinition(
        name=PROBE_ORG,
        type=str,
        default="platform",
        description="the slug of the organization the platform's synthetic "
        "probes are sent (and billed) as",
    )
)


async def probe_org(db: Database) -> Organization | None:
    """The probe organization, or ``None`` when it does not exist here."""
    slug = str(get_setting(PROBE_ORG))
    if not slug:
        return None
    return await Organization.objects.using(db).filter(slug=slug).first()


async def probe_app_ids(db: Database) -> frozenset[int]:
    """The ids of the probe organization's :data:`PROBE_APP` (none when the
    organization or the application does not exist)."""
    org = await probe_org(db)
    if org is None:
        return frozenset()
    return frozenset(
        await ClientApp.objects.using(db)
        .filter(org_id=org.id, slug=PROBE_APP)
        .values_list("id", flat=True)
        .all()
    )
