"""The platform's organization API key model.

Every organization-aware service declared the same concrete model over
:class:`~hyperdjango.orgs.api_keys.OrgAPIKeyMixin` — a table name, a
``TokenConfig`` deriving its signing keys from the deployment's secrets, a
display prefix, an integer primary key — differing only in the table and the
prefix. :class:`OrgAPIKey` is that model, once: table ``hyper_org_api_keys``,
signing keys from :func:`~hyperdjango.signing.api_key_signing_keys` (the
``API_KEY_SECRETS`` list, else ``SECRET_KEY``, bound to the table), display
prefix ``ORG_API_KEY_PREFIX``, and a signed public id so a key is revoked by
an opaque identifier rather than its row number.

It is its own module, imported by the application that uses it and not by
``hyperdjango.orgs``: its signing keys are derived when the class is created,
and an application that never asked for organization keys must not have a
secret demanded of it for importing the organizations package. Hand it to the
installer, and mint, list and revoke through the write authority — the
installer's ``/orgs/{slug}/keys`` routes, or ``OrgService.create_api_key`` /
``list_api_keys`` / ``revoke_api_key`` from a page of the application's own.

Usage:
    from hyperdjango.orgs import install_organizations
    from hyperdjango.orgs.keys import OrgAPIKey

    orgs = install_organizations(app, policy=POLICY, api_key_model=OrgAPIKey)
    key, raw_key = await orgs.create_api_key(request.user, org_id, name="ci")
"""

from hyperdjango.conf import get_setting
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.orgs.api_keys import OrgAPIKeyMixin
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.signing import api_key_signing_keys

#: The table the platform's organization keys live in.
ORG_API_KEY_TABLE = "hyper_org_api_keys"


class OrgAPIKey(OrgAPIKeyMixin, IDMixin, TimestampMixin, Model):
    """An API key owned by an organization, minted by a member or for the
    organization itself (a service account).

    Presenting one scopes the request to its organization and acts as its
    creator's authority there (or its service role's), narrowed by its
    scopes. Its public id (:meth:`get_external_id`) is what a revocation
    names.
    """

    class Meta:
        table = ORG_API_KEY_TABLE

    class TokenConfig:
        keys = api_key_signing_keys(ORG_API_KEY_TABLE)
        key_display_prefix = str(get_setting("ORG_API_KEY_PREFIX"))

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "8Vm6QW94hqxRgjJHFv72GcrXPfpC3Mw5"
        offset = 7000

    id: int = Field(primary_key=True, auto=True)


__all__ = ["ORG_API_KEY_TABLE", "OrgAPIKey"]
