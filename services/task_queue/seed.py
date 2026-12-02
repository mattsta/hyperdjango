"""Task Queue seed data.

Accounts are platform users created through ``PermissionChecker`` — the verb
``/auth/register`` uses, so the configured password policy judges every seeded
password too. Passwords come from ``seed_password()`` /
``HYPER_ADMIN_PASSWORD`` (generated and logged when unset); none is written
here.

    admin   a superuser (``ensure_admin_user``): staff, so it operates the
            queue — stats, dead letters, limits, breakers, schedule, log
    alice   an ordinary account: submits and inspects tasks

The task log starts empty; tasks write to it as they run.
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger


async def run(db=None) -> None:
    """Seed the task queue (idempotent: a seeded database is left alone)."""
    if db is None:
        db = get_db()
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.ensure_admin_user()

    if await User.objects.filter(username="alice").exists():
        logger.info("  task_queue: already seeded")
        return

    await checker.create_user("alice", seed_password("alice"))
    logger.success("  task_queue seeded: admin (staff) + alice")
