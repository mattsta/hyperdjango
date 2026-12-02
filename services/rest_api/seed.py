"""Seed data for the REST API example.

Every account is a platform ``hyper_users`` row: the staff admin comes from
``ensure_admin_user`` (password from ``HYPER_ADMIN_PASSWORD``), the demo author
from ``create_user`` with ``seed_password()``. Nothing here writes a password
hash or an API key — keys are minted through the API by a signed-in staff
account. Idempotent.
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.rest_api.app import AUTHOR_ROLE, AuthorProfile, Post

DEMO_AUTHOR = "writer"


async def run(db=None) -> None:
    if db is None:
        db = get_db()

    await ensure_rbac_tables(db=db)
    checker = PermissionChecker(db)
    admin = await checker.ensure_admin_user()
    author_role = await checker.ensure_group(AUTHOR_ROLE)
    await AuthorProfile.objects.get_or_create(
        user_id=admin.id, defaults={"display_name": "Administrator"}
    )

    if await User.objects.filter(username=DEMO_AUTHOR).exists():
        logger.info("  rest_api: already seeded")
        return

    writer = await checker.create_user(
        DEMO_AUTHOR, seed_password(DEMO_AUTHOR), email="writer@example.com"
    )
    await checker.grant_role(writer.id, author_role)
    await AuthorProfile(user_id=writer.id, display_name="Demo Writer").save()
    await Post(
        title="Welcome to the Blog API",
        body="This post was written by the seeded demo author.",
        author_id=writer.id,
        published=True,
    ).save()
    logger.info(
        "  rest_api: admin (staff) and demo author '{name}' ensured — see the "
        "seed_password log for the author's password",
        name=DEMO_AUTHOR,
    )
