"""Confirm the schema ``hyper setup`` just built, and provision who may use it.

PyJobby's tables, functions, triggers and views come from its models
(``hyperdjango/jobs/models.py``), which ``services/pyjobby/app.py`` imports, so ``hyper
setup --app services.pyjobby.app:app`` builds them before this runs. A queue
without a ``jorb_queue`` row runs on defaults, and jobs are what its users
enqueue, so there is no job data to seed; the seed says, by name, if the
schema it was handed is not the declared one.

What it does seed is access to the front (:mod:`hyperdjango.jobs.access`): the two
permissions and two roles, and three platform accounts -- passwords from
``HYPER_ADMIN_PASSWORD`` / ``seed_password()``, generated and printed when
unset, never written here:

    admin     superuser (``ensure_admin_user``): every page and every action
    operator  ``jobs_operator``: reads and acts
    viewer    ``jobs_viewer``: reads only

Idempotent: a seeded database is left as it is.
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import Database, get_db
from hyperdjango.jobs import schema
from hyperdjango.jobs.access import OPERATOR_ROLE, VIEWER_ROLE, ensure_roles


async def run(db: Database | None = None) -> None:
    database = db if db is not None else get_db()
    state = await schema.status(database)
    if not state.complete:
        raise RuntimeError(
            "pyjobby schema differs from its models after hyper setup:\n  "
            + "\n  ".join(state.problems())
        )
    print(f"pyjobby schema: {len(schema.TABLES)} tables as the models declare them")

    checker = PermissionChecker(database)
    await checker.ensure_tables()
    roles = await ensure_roles(checker)
    await checker.ensure_admin_user()
    for username, role, group_id in (
        ("operator", OPERATOR_ROLE, roles.operator),
        ("viewer", VIEWER_ROLE, roles.viewer),
    ):
        account = await User.objects.using(database).filter(username=username).first()
        if account is None:
            account = await checker.create_user(username, seed_password(username))
        # Asked first: a grant ends the account's live sessions (its roles
        # changed), so re-granting on every launch would sign it out each time.
        if not await checker.is_in_group(account.id, role):
            await checker.grant_role(account.id, group_id)
    print("pyjobby access: roles jobs_viewer, jobs_operator; admin, operator, viewer")
