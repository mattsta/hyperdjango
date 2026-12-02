"""The application ``hyper orgs <verb> --app`` loads in the command tests.

Two things the command cannot derive come from whatever ``--app`` names, and
this module is the smallest thing that shape can be.

``hyper orgs set-plan`` validates the plan name against the registry the
application declares, so the plans a deployment actually ships are the plans
the command will accept.

``hyper orgs keys`` needs the application's concrete API-key model, because
only the application knows which table its keys live in. It reaches it through
the installation — ``installed_service(app).api_key_model`` — which is why this
module installs organizations rather than only declaring a model: the command
asks the application what it wired, not what classes happen to exist.

Nothing here touches a database: importing it must be free, because importing
it is all the command does. The application is given the suite's database URL
because ``install_organizations`` hands the write authority the application's
own pool, but a ``Database`` is built lazily and connects on first use, and
nothing here uses it — the command opens its own connection and the service
resolves the one that is set.

Used by scripts/test_orgs_cli.py; not a test itself.
"""

import os

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field
from hyperdjango.orgs import OrgAPIKeyMixin, install_organizations
from hyperdjango.orgs.plans import Plan, PlanRegistry, bind_plan_registry
from hyperdjango.signing import SigningKey

PLANS = PlanRegistry()
PLANS.register(
    Plan(name="free", seats=3, entitlements=frozenset()),
    default=True,
)
PLANS.register(Plan(name="pro", seats=50, entitlements=frozenset({"reports"})))
bind_plan_registry(PLANS)


class CliKey(OrgAPIKeyMixin, TimestampMixin):
    """The fixture application's concrete organization key model."""

    class Meta:
        table = "orgs_cli_test_keys"

    class TokenConfig:
        keys = [SigningKey(secret="orgs-cli-test-secret-0123456789", version=1)]
        key_display_prefix = "sk_cli_"

    id: int = Field(primary_key=True, auto=True)


# env-boundary: the suite-local database locator every scripts/ fixture
# resolves the same way, not a framework configuration read.
DB_URL = os.environ.get(
    "DATABASE_URL",
    f"postgresql://{os.environ.get('USER', 'postgres')}@localhost:5432/hyperdjango_test",
)

app = HyperApp(title="orgs-cli-fixture", database=DB_URL)
app.use(SessionAuth(secret="orgs-cli-fixture-session-secret-0123456789"))
install_organizations(app, plans=PLANS, api_key_model=CliKey, mount_routes=False)
