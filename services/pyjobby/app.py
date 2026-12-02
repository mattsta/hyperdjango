"""PyJobby, served through the platform.

The front a deployment's load balancer and ``hyper service run pyjobby`` talk
to. It serves every web surface PyJobby has, behind the platform's sign-in
(the scrape behind the platform's scrape token):

    /auth/login, /auth/logout, /auth/password   the platform's account routes
    /api/*                                      the admin JSON API, its htmx
                                                fragments and actions
    /api/keys                                   a signed-in account's API keys
                                                (mint, list, revoke)
    /jobs/web/<job_name>                 a job class's own web()
    /metrics                                    the Prometheus scrape
                                                (TELEMETRY_SCRAPE_TOKEN)
    /live, /ws, /api/live                        the live dashboard, its
                                                WebSocket feed (admitted
                                                before the upgrade) and its
                                                counters
    GET /health, /ready, /docs                  liveness, readiness, API docs

People are platform accounts (``hyper_users``); what one may do is the RBAC
of :mod:`hyperdjango.jobs.access` -- ``jobs_viewer`` reads, ``jobs_operator``
also acts -- seeded by ``services/pyjobby/seed.py``. A script presents a
platform API key its account minted (``Authorization: Bearer`` or
``X-API-Key``, :mod:`hyperdjango.jobs.keys`): the same guards decide it, by
the owner's roles, and a key-only request is not CSRF-checked. Nobody registers here:
an operator creates accounts (the seed, ``hyper createsuperuser``) and grants
the roles.

The work itself happens in the processes the service declares beside it (the
registry's ``processes``): the worker fleet (``hyper jobs worker``), the scheduler and the
monitor. This app runs none of them.

Importing :mod:`hyperdjango.jobs.schema` imports PyJobby's models, so ``hyper setup
--app services.pyjobby.app:app`` builds its tables, functions, triggers and
views from them -- the schema's one DDL authority -- beside the platform's
account and RBAC tables.

Readiness is "this front can serve": the database answers and PyJobby's
schema is installed (``schema.installed``: one catalog read). The jobs
database is the one every jobs surface resolves (the ``JOB_ENGINE_DATABASE_URL``
setting, else this app's own):
accounts and keys stay here, the job reads go there. Whether the
schema is exactly as declared is the doctor's to report, and whether workers
are alive is not a readiness question either -- the runner starts them once
the front is ready, and a fleet scaling to zero must not take the front out
of rotation.
"""

from pathlib import Path

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.jobs import schema
from hyperdjango.jobs.config import load_jobs_config
from hyperdjango.jobs.front import TEMPLATE_DIR, FrontSettings, install_front
from hyperdjango.jobs.keys import front_key_auth
from hyperdjango.openapi import mount_docs
from hyperdjango.services_runner import app_database_url
from hyperdjango.web_stack import WebProfile, use_web_stack

DEFAULTS["DATABASE_URL"] = app_database_url("pyjobby")

#: The deployment's configuration file, the one the declared processes take
#: (`-c services/pyjobby/jobs.toml`); JOBS_* variables override it.
CONFIG_PATH = Path(__file__).resolve().parent / "jobs.toml"

app = HyperApp(
    title="PyJobby",
    database=get_setting("DATABASE_URL"),
    templates=TEMPLATE_DIR,
    debug=get_setting("DEBUG"),
)
auth = SessionAuth.from_settings()
keys = front_key_auth()
use_web_stack(app, WebProfile.BROWSER, session=auth, identities=(keys,))
mount_account_routes(app, auth=auth, templates=True, allow_register=False)
front = install_front(
    app,
    FrontSettings.from_config(load_jobs_config(str(CONFIG_PATH), must_exist=False)),
    auth=auth,
    keys=keys,
)


async def schema_installed() -> bool:
    """Every PyJobby table and declared function exists in the jobs
    database."""
    return await schema.installed(front.jobs.database)


app.add_health_check("schema", schema_installed)
app.mount_health()
mount_docs(app)
