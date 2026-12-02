"""Seed data for Full-Stack Task Manager."""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.full_stack.app import Project, Task, TaskState


async def run(db=None) -> None:
    if db is None:
        db = get_db()

    checker = PermissionChecker(db)
    await checker.ensure_tables()
    # The platform admin for HyperAdmin (HYPER_ADMIN_PASSWORD), every launch.
    await checker.ensure_admin_user()

    existing = await User.objects.filter(username="demo").first()
    if existing:
        logger.info("  hyper_users: already seeded")
        return

    # The demo user, staff in the task manager (create_user grants the group).
    demo = await checker.create_user(
        "demo",
        seed_password("demo"),
        email="demo@example.com",
        is_staff=True,
    )
    logger.info(
        "  hyper_users: demo user created + staff group — see seed_password log for actual value"
    )

    # Demo project
    proj = Project(
        name="Getting Started",
        description="Your first project with HyperDjango",
        owner_id=demo.id,
    )
    await proj.save()
    logger.info("  fs_projects: sample project created")

    # Demo tasks
    tasks = [
        ("Set up development environment", TaskState.DONE),
        ("Read the documentation", TaskState.IN_PROGRESS),
        ("Build your first feature", TaskState.TODO),
    ]
    for title, state in tasks:
        t = Task(title=title, state=state, project_id=proj.id)
        await t.save()
    logger.info("  fs_tasks: {n} sample tasks created", n=len(tasks))
