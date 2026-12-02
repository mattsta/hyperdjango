"""Seed data for the Content Hub example.

Accounts are platform users (``hyper_users``) made by the permission checker:
the administrator by ``ensure_admin_user`` (staff + superuser, password from
``HYPER_ADMIN_PASSWORD``), the editor and the reader by ``create_user`` with
``seed_password()``. The editor role is the RBAC ``editor`` group.
"""

import random

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger
from services.content_hub.app import (
    EDITOR_GROUP,
    Article,
    Content,
    ContentState,
    ContentType,
    Link,
    Tag,
    UserProfile,
    Video,
)


async def run(db=None) -> None:
    if db is None:
        db = get_db()

    checker = PermissionChecker(db)
    admin = await checker.ensure_admin_user()
    logger.info("  hyper_users: admin ensured (staff + superuser)")

    if await User.objects.filter(username="editor").exists():
        logger.info("  content_hub: already seeded")
        return

    editor = await checker.create_user("editor", seed_password("editor"))
    reader = await checker.create_user("reader", seed_password("reader"))
    editors = await checker.ensure_group(EDITOR_GROUP)
    # Seniority is granted: the administrator publishes as an editor too.
    await checker.add_user_to_group(editor.id, editors.id)
    await checker.add_user_to_group(admin.id, editors.id)
    logger.info("  hyper_users: editor + reader created, editor role granted")

    # Profiles (OneToOneField → hyper_users)
    for user, display, bio, website in [
        (admin, "Admin User", "Platform administrator", "https://example.com"),
        (editor, "Content Editor", "Writes articles and curates content", ""),
        (reader, "Regular Reader", "Enjoys reading tech content", ""),
    ]:
        profile = UserProfile(
            user_id=user.id, display_name=display, bio=bio, website=website
        )
        await profile.save()
    logger.info("  hub_profiles: 3 profiles created")

    # Articles (STI type=article), with deterministic view counts
    rng = random.Random(42)
    articles = [
        (
            "Getting Started with HyperDjango",
            "getting-started-hyperdjango",
            "A comprehensive guide to building web apps with HyperDjango and native Zig performance.",
            ContentState.PUBLISHED,
            True,
            8,
        ),
        (
            "PostgreSQL Query Optimization",
            "postgres-query-optimization",
            "Learn how to write efficient queries with proper indexing and EXPLAIN ANALYZE.",
            ContentState.PUBLISHED,
            False,
            12,
        ),
        (
            "Understanding Async Python",
            "understanding-async-python",
            "Deep dive into asyncio, event loops, and concurrent programming patterns.",
            ContentState.PUBLISHED,
            True,
            15,
        ),
        (
            "Draft Article on Security",
            "draft-security",
            "Work in progress security guide.",
            ContentState.DRAFT,
            False,
            0,
        ),
        (
            "Archived: Old Tutorial",
            "archived-old-tutorial",
            "This tutorial is outdated.",
            ContentState.ARCHIVED,
            False,
            5,
        ),
        (
            "Building REST APIs",
            "building-rest-apis",
            "How to build production REST APIs with ModelViewSet and CursorPagination.",
            ContentState.PUBLISHED,
            False,
            10,
        ),
        (
            "SIMD Validation Deep Dive",
            "simd-validation",
            "How HyperDjango validates 13M models/sec using SIMD batch processing.",
            ContentState.PUBLISHED,
            True,
            20,
        ),
    ]
    for title, slug, body, state, featured, reading_time in articles:
        a = Article(
            title=title,
            slug=slug,
            body=body,
            type=ContentType.ARTICLE,
            state=state,
            author_id=editor.id,
            featured=featured,
            reading_time_mins=reading_time,
            view_count=rng.randint(0, 500),
        )
        await a.save()
    logger.info("  hub_contents: {n} articles created", n=len(articles))

    # Videos (STI type=video)
    videos = [
        (
            "HyperDjango Tutorial Video",
            "hyperdjango-tutorial-video",
            "Video walkthrough of building your first app.",
            ContentState.PUBLISHED,
            "https://example.com/videos/tutorial.mp4",
            1200,
        ),
        (
            "Live Coding Session",
            "live-coding-session",
            "Building a real-time chat app with WebSockets.",
            ContentState.PUBLISHED,
            "https://example.com/videos/livecoding.mp4",
            3600,
        ),
        (
            "Draft: Performance Talk",
            "draft-perf-talk",
            "Upcoming conference talk on Zig performance.",
            ContentState.DRAFT,
            "https://example.com/videos/perf.mp4",
            2400,
        ),
    ]
    for title, slug, body, state, video_url, duration in videos:
        v = Video(
            title=title,
            slug=slug,
            body=body,
            type=ContentType.VIDEO,
            state=state,
            author_id=admin.id,
            video_url=video_url,
            duration_secs=duration,
            view_count=rng.randint(0, 200),
        )
        await v.save()
    logger.info("  hub_contents: {n} videos created", n=len(videos))

    # Links (STI type=link)
    links = [
        (
            "PostgreSQL Documentation",
            "pg-docs",
            "Official PostgreSQL docs.",
            ContentState.PUBLISHED,
            "https://www.postgresql.org/docs/",
        ),
        (
            "Zig Language",
            "zig-lang",
            "The Zig programming language homepage.",
            ContentState.PUBLISHED,
            "https://ziglang.org/",
        ),
        (
            "Python Asyncio Docs",
            "python-asyncio",
            "Python standard library asyncio reference.",
            ContentState.PUBLISHED,
            "https://docs.python.org/3/library/asyncio.html",
        ),
    ]
    for title, slug, body, state, url in links:
        lnk = Link(
            title=title,
            slug=slug,
            body=body,
            type=ContentType.LINK,
            state=state,
            author_id=admin.id,
            external_url=url,
            view_count=rng.randint(0, 100),
        )
        await lnk.save()
    logger.info("  hub_contents: {n} links created", n=len(links))

    # Tags
    tags = [
        "python",
        "zig",
        "postgresql",
        "web",
        "performance",
        "tutorial",
        "api",
        "async",
    ]
    for tag_name in tags:
        t = Tag(name=tag_name)
        await t.save()
    logger.info("  hub_tags: {n} tags created", n=len(tags))

    total = await Content.objects.count()
    logger.success("  Content Hub seeded: {total} content items", total=total)
