"""Deployment example seed data.

Accounts are platform users created through ``PermissionChecker`` — the same
verbs ``hyper createsuperuser`` uses, so the configured password policy judges
every seeded password too. Passwords come from ``HYPER_ADMIN_PASSWORD`` /
``seed_password()`` (generated and logged when unset); none is written here.

    admin     superuser + ``staff`` role (``ensure_admin_user``): may archive
    operator  a plain account: may create items, may not archive them
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.deployment.app import Item, ItemState


async def run(db=None) -> None:
    """Seed the deployment database (idempotent: a seeded database is left alone)."""
    if db is None:
        db = get_db()
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.ensure_admin_user()
    if not await User.objects.filter(username="operator").exists():
        await checker.create_user("operator", seed_password("operator"))

    if await Item.objects.exists():
        logger.info("  deployment: already seeded")
        return
    for i in range(1, 11):
        await Item(name=f"Sample Item {i}", state=ItemState.ACTIVE).save()
    logger.success("  deployment seeded: admin, operator, 10 items")
