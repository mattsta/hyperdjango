"""Notes API seed data.

Accounts are platform users created through ``PermissionChecker`` — the same
verb registration uses, so the configured password policy judges every seeded
password too. Passwords come from ``seed_password()`` / ``HYPER_ADMIN_PASSWORD``
(generated and logged when unset); none is written here.

    admin   HyperAdmin superuser (``ensure_admin_user``); author of half the notes
    alice   a writer; author of the other half
    morgan  a moderator: member of the "moderator" group, which holds
            ``note.delete_any_note``
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.notes_api.app import Category, Note

CATEGORIES = ["Work", "Personal", "Ideas", "Learning", "Projects"]

NOTES = [
    ("Set up CI pipeline", "Configure GitHub Actions for automated testing.", "Work"),
    ("Grocery list", "Milk, eggs, bread, avocados, coffee beans.", "Personal"),
    (
        "App idea: habit tracker",
        "Track daily habits with streaks and reminders.",
        "Ideas",
    ),
    (
        "Learn Zig basics",
        "Comptime, allocators, error unions, SIMD vectors.",
        "Learning",
    ),
    (
        "HyperDjango notes app",
        "Build intermediate example showcasing ORM + auth + admin.",
        "Projects",
    ),
    ("Code review feedback", "Improve error handling in the payment service.", "Work"),
    (
        "Weekend hike plan",
        "Trail: Mt. Wilson via Chantry Flat. Bring water + sunscreen.",
        "Personal",
    ),
    (
        "Blog post draft",
        "Why PostgreSQL full-text search is enough for 90% of apps.",
        "Ideas",
    ),
    (
        "Read DDIA chapter 5",
        "Replication: leaders, followers, multi-leader, leaderless.",
        "Learning",
    ),
    (
        "Migrate raw SQL to ORM",
        "Replace db.execute with QuerySet operations for type safety.",
        "Projects",
    ),
]


async def run(db=None) -> None:
    """Seed the notes database (idempotent: a seeded database is left alone)."""
    if db is None:
        db = get_db()
    checker = PermissionChecker(db)
    await checker.ensure_tables()
    admin = await checker.ensure_admin_user()

    if await Note.objects.exists():
        logger.info("  notes_api: already seeded")
        return

    # A moderator may delete any note: a permission granted to a group, never
    # a flag on the account.
    await checker.create_permission(
        "delete_any_note", "note", name="Can delete any note"
    )
    moderators = await checker.ensure_group("moderator")
    await checker.grant_group_perm(moderators.id, "delete_any_note", "note")

    alice = await checker.create_user("alice", seed_password("alice"))
    morgan = await checker.create_user("morgan", seed_password("morgan"))
    await checker.add_user_to_group(morgan.id, moderators.id)
    logger.info("    users: admin, alice, morgan (moderator)")

    categories: dict[str, int] = {}
    for name in CATEGORIES:
        category = await Category.objects.create(name=name)
        categories[name] = category.id

    authors = [admin, alice]
    for i, (title, body, category_name) in enumerate(NOTES):
        category_id = categories[category_name]
        await Note.objects.create(
            title=title,
            body=body,
            author_id=authors[i % 2].id,
            category_id=category_id,
        )

    logger.success(
        "  notes_api seeded: 3 users, {c} categories, {n} notes",
        c=len(CATEGORIES),
        n=len(NOTES),
    )
