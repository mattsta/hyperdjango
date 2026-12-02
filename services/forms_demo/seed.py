"""Forms Demo seed data.

Accounts are platform users (``hyper_users``) created through
``PermissionChecker`` — the verb the registration form's ``register`` runs, so
the configured password policy judges every seeded password too. Passwords come
from ``seed_password()`` / ``HYPER_ADMIN_PASSWORD`` (generated and logged when
unset); none is written here.

    admin   a superuser (``ensure_admin_user``): staff, so it reads the ticket
            queue and may delete attachments
    demo    an ordinary account; author of the seeded tickets
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.forms_demo.app import Category, Priority, Ticket

TICKETS = [
    (
        "Login page broken",
        "Cannot log in on mobile",
        Category.BUG,
        Priority.HIGH,
        "user@example.com",
        True,
    ),
    (
        "Add dark mode",
        "Please add dark mode support",
        Category.FEATURE,
        Priority.NORMAL,
        "fan@example.com",
        False,
    ),
    (
        "How to deploy?",
        "What are the deployment steps?",
        Category.QUESTION,
        Priority.LOW,
        "new@example.com",
        False,
    ),
]


async def run(db=None) -> None:
    """Seed the forms demo (idempotent: a seeded database is left alone)."""
    if db is None:
        db = get_db()
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    await checker.ensure_admin_user()

    if await User.objects.filter(username="demo").exists():
        logger.info("  forms_demo: already seeded")
        return

    demo = await checker.create_user(
        "demo", seed_password("demo"), email="demo@example.com"
    )
    for title, description, category, priority, email, urgent in TICKETS:
        await Ticket.objects.create(
            title=title,
            description=description,
            category=category,
            priority=priority,
            email=email,
            is_urgent=urgent,
            author_id=demo.id,
        )
    logger.success("  forms_demo seeded: admin + demo, {n} tickets", n=len(TICKETS))
