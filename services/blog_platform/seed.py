"""Seed data for blog_platform service (idempotent: a seeded database is left alone)."""

from datetime import UTC, datetime

from hyperdjango.auth.permissions import GroupPermGrant, PermissionChecker
from hyperdjango.auth.seed_utils import seed_password
from hyperdjango.auth.user import User
from hyperdjango.database import get_db
from hyperdjango.logging import logger

from .app import Author, Category, Post, PostCategory


async def run(db=None) -> None:
    if db is None:
        db = get_db()
    # Admin user for HyperAdmin
    checker = PermissionChecker(db)
    await checker.ensure_admin_user()

    # Writing posts is an editor's: the default permissions on Post, the
    # write ones granted to the `editor` group (idempotent, so a database
    # seeded before the group existed gains it).
    await checker.create_model_permissions(Post)
    editors = await checker.ensure_group("editor")
    await checker.ensure_group_perms(
        [
            GroupPermGrant(editors.id, codename, "post")
            for codename in ("add_post", "change_post", "delete_post")
        ]
    )
    if await User.objects.using(db).filter(username="editor").first() is None:
        editor = await checker.create_user("editor", seed_password("editor"))
        await checker.add_user_to_group(editor.id, editors.id)

    # Every later launch of the service seeds again (`hyper service run`):
    # the authors, categories (unique slugs) and posts are written once.
    if await Post.objects.exists():
        logger.info("  blog_platform: already seeded")
        return

    # Authors
    authors = []
    for name, bio, lang in [
        ("Alice Martin", "Tech writer and Python enthusiast", "en"),
        ("Pierre Dupont", "Journaliste et blogueur francophone", "fr"),
        ("Bob Chen", "Full-stack developer and open source contributor", "en"),
    ]:
        a = Author(name=name, bio=bio, language=lang)
        await a.save(db=db)
        authors.append(a)

    # Categories
    categories = []
    for name, slug in [
        ("Technology", "technology"),
        ("Python", "python"),
        ("Web Development", "web-development"),
        ("DevOps", "devops"),
    ]:
        c = Category(name=name, slug=slug)
        await c.save(db=db)
        categories.append(c)

    # Posts
    posts_data = [
        {
            "title": "Getting Started with HyperDjango",
            "slug": "getting-started-hyperdjango",
            "excerpt": "Learn how to build fast web apps with HyperDjango's native Zig performance.",
            "body": "HyperDjango combines Django's ergonomics with native Zig speed...",
            "author_id": authors[0].id,
            "published": True,
            "published_at": datetime(2026, 4, 1, 10, 0, tzinfo=UTC),
            "language": "en",
        },
        {
            "title": "Premiers pas avec HyperDjango",
            "slug": "premiers-pas-hyperdjango",
            "excerpt": "Apprenez a construire des applications web rapides avec HyperDjango.",
            "body": "HyperDjango combine l'ergonomie de Django avec la vitesse native de Zig...",
            "author_id": authors[1].id,
            "published": True,
            "published_at": datetime(2026, 4, 2, 14, 0, tzinfo=UTC),
            "language": "fr",
        },
        {
            "title": "Building REST APIs with ViewSets",
            "slug": "building-rest-apis-viewsets",
            "excerpt": "A deep dive into HyperDjango's REST framework with ViewSets and serializers.",
            "body": "The REST framework provides ModelSerializer, ModelViewSet, and APIRouter...",
            "author_id": authors[2].id,
            "published": True,
            "published_at": datetime(2026, 4, 5, 9, 0, tzinfo=UTC),
            "language": "en",
        },
        {
            "title": "Native Zig Performance in Python",
            "slug": "native-zig-performance",
            "excerpt": "How HyperDjango achieves 2-5x database speedups with pg.zig.",
            "body": "The native pg.zig driver uses the PostgreSQL wire protocol directly...",
            "author_id": authors[0].id,
            "published": True,
            "published_at": datetime(2026, 4, 8, 11, 0, tzinfo=UTC),
            "language": "en",
        },
        {
            "title": "Deploying to Production with systemd",
            "slug": "deploying-production-systemd",
            "excerpt": "Step-by-step guide to deploying HyperDjango apps with systemd and nginx.",
            "body": "Use `uv run hyper systemd install` to generate a hardened service unit...",
            "author_id": authors[2].id,
            "published": True,
            "published_at": datetime(2026, 4, 10, 16, 0, tzinfo=UTC),
            "language": "en",
        },
        {
            "title": "Draft: Upcoming Features",
            "slug": "draft-upcoming-features",
            "excerpt": "Preview of upcoming HyperDjango features.",
            "body": "This post is still a draft...",
            "author_id": authors[0].id,
            "published": False,
            "published_at": None,
            "language": "en",
        },
    ]

    posts = []
    for data in posts_data:
        p = Post(**data)
        await p.save(db=db)
        posts.append(p)

    # Post-Category associations
    associations = [
        (0, 0),
        (0, 1),  # Getting Started → Technology, Python
        (1, 0),
        (1, 1),  # Premiers pas → Technology, Python
        (2, 1),
        (2, 2),  # REST APIs → Python, Web Development
        (3, 0),  # Zig Performance → Technology
        (4, 2),
        (4, 3),  # Deploying → Web Development, DevOps
    ]
    for pi, ci in associations:
        pc = PostCategory(post_id=posts[pi].id, category_id=categories[ci].id)
        await pc.save(db=db)

    logger.success(
        "  Blog Platform seeded: {p} posts, {a} authors, {c} categories",
        p=len(posts),
        a=len(authors),
        c=len(categories),
    )
