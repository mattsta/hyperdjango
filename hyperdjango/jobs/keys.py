"""Scriptable credentials for the job engine's web surfaces: a platform user API key.

The front's admin API, its live feed and the job classes' endpoints decide a
caller by the platform's RBAC (:mod:`hyperdjango.jobs.access`): may this
account read (``jobs.view``) or act (``jobs.operate``)? A
person answers it with a signed-in session. A deploy script, a cron job or a
dashboard on another host answers it with a key: a :class:`JobsUserAPIKey`,
owned by one platform account and acting as that account -- its roles, as
they stand at each request -- narrowed by the key's scopes. So a viewer's key
reads and an operator's key acts, by the same guards a session meets, and a
demoted or deactivated owner's keys follow the owner on the next request.

* minted by its owner, signed in, at ``POST /api/keys`` (the platform's key
  routes at their default prefix, over
  :func:`~hyperdjango.auth.key_routes.mint_user_api_key`: shown
  once, bounded lifetime, counted against ``USER_API_KEY_MAX_ACTIVE``,
  recorded in the security log), listed at ``GET /api/keys`` and revoked at
  ``DELETE /api/keys/{id}``. A key never mints a key;
* presented as ``Authorization: Bearer <key>`` or ``X-API-Key: <key>`` -- on
  any ``/api/*`` route, where a request whose one credential is the key is
  not CSRF-checked (no browser attaches it on its own), and on the live
  feed's upgrade, decided before the 101 (:func:`front_key_auth` is handed
  to the upgrade guard). Never a query string: a URL is logged everywhere it
  passes through;
* refused by name: a forged, unknown, revoked or expired key, or one whose
  owner is inactive, is the 401 (``Invalid or revoked API key``) and never
  reads as anonymous; a valid key whose owner lacks the permission, or whose
  scopes leave it out, is the 403.

The table is ``jorb_api_key``, beside the platform's account tables
(``hyper setup`` builds it from this model on the database the front signs
people in against), and its signing keys derive from the deployment's
secrets (``API_KEY_SECRETS``, else ``SECRET_KEY``) under this table's label,
so a jobs key never verifies as any other kind of key.

Its own module, imported by the front (``install_front``) and never by the
job runtime: the signing keys are derived when the class is created, and a
worker must not have a secret demanded of it to start.
"""

from typing import Final

from hyperdjango.auth.user_api_keys import UserAPIKeyAuth, UserAPIKeyMixin
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.signing import api_key_signing_keys

from .access import OPERATE, VIEW

#: The table the jobs user keys live in: an engine table, so ``jorb_``.
API_KEY_TABLE: Final = "jorb_api_key"
#: What a key's display fragment starts with.
API_KEY_PREFIX: Final = "sk_jobs_"
#: The scopes a key may be minted with: every permission its owner holds
#: (``*``, the default), or only reading, or only acting -- a scope narrows
#: the owner's permissions to exactly what it names, so a key that should both
#: read and act names both.
API_KEY_SCOPES: Final = ("*", VIEW, OPERATE)


class JobsUserAPIKey(UserAPIKeyMixin, IDMixin, TimestampMixin, Model):
    """A user API key of the jobs subsystem: owned by one platform account,
    acting as it on the job engine's web surfaces (see the module docstring).
    Named as the platform names its key models -- the owner kind before
    ``APIKey`` (the platform's ``OrgAPIKey``), qualified by the
    subsystem whose surfaces it opens. Its public id
    (:meth:`get_external_id`) is what a revocation names."""

    class Meta:
        table = API_KEY_TABLE

    class TokenConfig:
        keys = api_key_signing_keys(API_KEY_TABLE)
        key_display_prefix = API_KEY_PREFIX

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "Rp8GdN4YzX6sLh5kWb7KqT3xHc9FmJ2v"
        offset = 9000

    id: int = Field(primary_key=True, auto=True)


#: The models a front adds to the platform's account tables.
FRONT_MODELS: Final = (JobsUserAPIKey,)


def front_key_auth() -> UserAPIKeyAuth:
    """The identity establisher a front installs (``use_web_stack(...,
    identities=(keys,))``) and hands to its live feed's upgrade guard: a
    presented :class:`JobsUserAPIKey` becomes its owner's principal. One per
    application."""
    return UserAPIKeyAuth(model=JobsUserAPIKey)


__all__ = [
    "API_KEY_PREFIX",
    "API_KEY_SCOPES",
    "API_KEY_TABLE",
    "FRONT_MODELS",
    "JobsUserAPIKey",
    "front_key_auth",
]
