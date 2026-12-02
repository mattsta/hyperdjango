"""HyperNews seed — the one seed for this service.

Usage:
    uv run hyper setup --app services.hypernews.app:app --drop \\
        --seed services.hypernews.seed:run

Everything is written through the platform and the ORM:

- the administrator is the platform's (``PermissionChecker.ensure_admin_user``:
  ``staff`` + ``superuser`` roles, password from ``HYPER_ADMIN_PASSWORD``),
  so the site's staff and the admin panel's are one account;
- every other account is made by ``PermissionChecker.create_user`` with a
  ``seed_password()`` password, validated by the configured password policy;
- each account's community record is a :class:`Member` keyed by its id;
- the trust tiers the voting system reads are rows, seeded here rather than
  by a startup hook, so a served database and a seeded one agree.
"""

from hyperdjango.auth import seed_password
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.user import User, ensure_rbac_tables
from hyperdjango.database import get_db
from hyperdjango.logging import logger

from .models import Comment, Forum, ForumMember, ForumRole, Member, Post
from .voting import ensure_trust_tiers

# (username, email, display name, karma)
_ACCOUNTS: tuple[tuple[str, str, str, int], ...] = (
    ("alice", "alice@example.com", "Alice", 42),
    ("bob", "bob@example.com", "Bob", 17),
)

# (name, title, description, rules)
_FORUMS: tuple[tuple[str, str, str, str], ...] = (
    (
        "general",
        "General",
        "The default community for all topics.",
        "Be respectful. Stay on topic.",
    ),
    (
        "python",
        "Python Programming",
        "All things Python — libraries, frameworks, tips, and news.",
        "Tag questions with relevant library names.",
    ),
    (
        "rust",
        "Rust Language",
        "Systems programming with Rust — safety, performance, and community.",
        "Include playground links for code questions.",
    ),
    (
        "startups",
        "Startups & Founders",
        "Founder stories, fundraising, growth tactics, and startup culture.",
        "No recruiting posts. Use the jobs board instead.",
    ),
    (
        "webdev",
        "Web Development",
        "Frontend, backend, full-stack — HTML, CSS, JS, frameworks, and tools.",
        "Include browser/version for bug reports.",
    ),
    (
        "databases",
        "Databases",
        "PostgreSQL, MySQL, SQLite, NoSQL — schema design, optimization, migrations.",
        "Include EXPLAIN output for performance questions.",
    ),
    (
        "devops",
        "DevOps & Infrastructure",
        "CI/CD, containers, cloud, monitoring, and deployment.",
        "Specify cloud provider when relevant.",
    ),
    (
        "showhn",
        "Show HN",
        "Show off your projects, tools, and experiments to the community.",
        "Include a demo link or screenshots.",
    ),
)

# username -> (forum, role) memberships
_MEMBERSHIPS: frozendict[str, tuple[tuple[str, ForumRole], ...]] = frozendict(
    {
        "alice": (
            ("general", ForumRole.SUBSCRIBER),
            ("python", ForumRole.MODERATOR),
            ("webdev", ForumRole.SUBSCRIBER),
        ),
        "bob": (
            ("general", ForumRole.SUBSCRIBER),
            ("rust", ForumRole.SUBSCRIBER),
            ("databases", ForumRole.SUBSCRIBER),
        ),
    }
)

# (title, slug, url, text, is_ask, is_show, forum)
_POSTS: tuple[tuple[str, str, str, str, bool, bool, str], ...] = (
    (
        "HyperDjango: Django Extended with Native Zig Performance",
        "hyperdjango-native-zig",
        "https://github.com/hyperdjango/hyperdjango",
        "",
        False,
        False,
        "general",
    ),
    (
        "Ask HN: What's your favorite PostgreSQL extension?",
        "ask-favorite-postgres-extension",
        "",
        "I've been exploring pg_trgm and pgvector. What extensions do you use in production?",
        True,
        False,
        "databases",
    ),
    (
        "Show HN: Built a real-time dashboard with SSE streaming",
        "show-realtime-dashboard-sse",
        "",
        "Used HyperDjango's Response.sse() to stream live metrics. No WebSocket complexity needed.",
        False,
        True,
        "showhn",
    ),
    (
        "Why We Moved from Microservices Back to a Monolith",
        "microservices-back-to-monolith",
        "https://example.com/monolith-post",
        "",
        False,
        False,
        "webdev",
    ),
    (
        "Python 3.14 Free-Threading: Real-World Performance Results",
        "python-314-free-threading-results",
        "https://example.com/free-threading",
        "",
        False,
        False,
        "python",
    ),
)


async def _account(
    checker: PermissionChecker,
    username: str,
    email: str,
    display_name: str,
    karma: int,
) -> User:
    """A platform account and its member record."""
    user = await checker.create_user(username, seed_password(username), email=email)
    await Member(id=user.id, display_name=display_name, karma=karma).save()
    return user


async def _join(forum: Forum, user_id: int, role: ForumRole) -> None:
    """A forum membership (the forum's subscriber_count counts it)."""
    await ForumMember(forum_id=forum.id, user_id=user_id, role=role).save()


async def run(db=None) -> None:
    """Seed the demonstration community, or report that it already exists."""
    if db is None:
        db = get_db()
    logger.info("\nSeeding HyperNews...")

    await ensure_rbac_tables(db=db)
    checker = PermissionChecker(db)
    await ensure_trust_tiers()

    if await User.objects.filter(username="alice").exists():
        logger.info("  hypernews: already seeded")
        return

    # The site administrator is the platform's: staff + superuser roles.
    admin = await checker.ensure_admin_user()
    await Member(id=admin.id, display_name="Admin", karma=1000).save()
    accounts: dict[str, User] = {"admin": admin}
    for username, email, display_name, karma in _ACCOUNTS:
        accounts[username] = await _account(
            checker, username, email, display_name, karma
        )
    logger.info("  accounts: {n} (admin + seed users)", n=len(accounts))

    forums: dict[str, Forum] = {}
    for name, title, description, rules in _FORUMS:
        forum = Forum(
            name=name,
            title=title,
            description=description,
            rules=rules,
            created_by=admin.id,
        )
        await forum.save()
        forums[name] = forum
        # The creator administers the forum, as a forum created on the site does.
        await _join(forum, admin.id, ForumRole.ADMIN)
    for username, memberships in _MEMBERSHIPS.items():
        for forum_name, role in memberships:
            await _join(forums[forum_name], accounts[username].id, role)
    logger.info("  forums: {n}", n=len(forums))

    posts: list[Post] = []
    for title, slug, url, text, is_ask, is_show, forum_name in _POSTS:
        post = Post(
            title=title,
            slug=slug,
            url=url,
            text=text,
            author_id=admin.id,
            score=10 + len(title) % 50,
            is_ask=is_ask,
            is_show=is_show,
            forum_id=forums[forum_name].id,
        )
        await post.save()
        posts.append(post)
    logger.info("  posts: {n}", n=len(posts))

    first = posts[0]
    await Comment(
        post_id=first.id,
        author_id=accounts["alice"].id,
        text="This is amazing! The Zig integration really pays off in benchmarks.",
        score=5,
    ).save()
    await Comment(
        post_id=first.id,
        author_id=accounts["bob"].id,
        text="How does it compare to an async Python stack for raw throughput?",
        score=3,
    ).save()

    logger.success("HyperNews seed complete")
