"""
Blog Platform — Sitemaps, Syndication, and i18n Example.

Showcases 3 platform features not covered by other services:

  - **XML Sitemaps** (sitemaps.py): sitemap.xml with per-section pagination
  - **RSS/Atom Feeds** (syndication.py): /feed/rss and /feed/atom endpoints
  - **Internationalization** (i18n.py): LocaleMiddleware, /en/ and /fr/ URL prefixes
  - **Humanize** (humanize.py): naturaltime template filter

Models:
  - Author (name, bio, language)
  - Post (title, slug, excerpt, body, author_id, published, published_at)
  - Category (name, slug)
  - PostCategory M2M (post_id, category_id)

Run:
    uv run hyper setup --app services.blog_platform.app:app --seed services.blog_platform.seed:run
    uv run hyper run --app services.blog_platform.app:app --port 8750

Endpoints:
    GET  /                       → Latest posts (language-aware)
    GET  /post/{slug}            → Single post
    GET  /category/{slug}        → Posts by category
    GET  /sitemap.xml            → XML sitemap index
    GET  /feed/rss               → RSS 2.0 feed
    GET  /feed/atom              → Atom 1.0 feed
    GET  /api/posts              → JSON API (paginated)
    GET  /health                 → Liveness (mount_health)
    GET  /ready                  → Readiness: the database and registered checks
    GET  /admin/                 → HyperAdmin panel
    GET  /docs/                  → Swagger UI
"""

from dataclasses import dataclass, field
from datetime import datetime

from hyperdjango import HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.auth.user import AnonymousUser, SessionUser, User
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.constraints import Check
from hyperdjango.expressions import Exists, OuterRef, Q
from hyperdjango.i18n import LocaleMiddleware, get_language
from hyperdjango.i18n import gettext as _
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.openapi import mount_docs
from hyperdjango.query import QuerySet
from hyperdjango.rest import (
    APIRouter,
    CursorPagination,
    ModelPermissionOrReadOnly,
    ModelSerializer,
    ModelViewSet,
)
from hyperdjango.services_runner import app_database_url
from hyperdjango.sitemaps import Sitemap, sitemap_view
from hyperdjango.syndication import Feed, feed_view
from hyperdjango.web_stack import WebProfile, use_web_stack

#: The permission an editor holds: it writes posts and reads drafts
#: (``hyper setup`` + the seed create it with the default model permissions).
EDIT_POSTS = "change_post"

# ─── Models ───────────────────────────────────────────────────────────────────


class Author(TimestampMixin, Model):
    class Meta:
        table = "bp_authors"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    bio: str = Field(max_length=500, default="")
    language: str = Field(max_length=5, default="en")


class Category(TimestampMixin, Model):
    class Meta:
        table = "bp_categories"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    slug: str = Field(max_length=100)


class Post(TimestampMixin, Model):
    class Meta:
        table = "bp_posts"
        cache_ttl_seconds = (
            120  # Cache post queries for 2 minutes (auto-invalidated on save/delete)
        )
        # A published post has a publication instant: the feeds and the
        # newest-first listings order by it, and a NULL would sort first.
        constraints = [
            Check(
                "chk_bp_posts_published_at",
                Q(published=False) | Q(published_at__isnull=False),
            )
        ]

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(max_length=200)
    slug: str = Field(max_length=200)
    excerpt: str = Field(max_length=500, default="")
    body: str = Field(default="")
    author_id: int = Field(foreign_key=Author)
    published: bool = Field(default=False)
    # When the post was published — an instant (TIMESTAMPTZ), so the feeds
    # carry it as a date and a listing orders by time, not by text.
    published_at: datetime | None = Field(default=None)
    language: str = Field(max_length=5, default="en")

    @classmethod
    def visible_to(cls, user: User | SessionUser | AnonymousUser | None) -> QuerySet:
        """The posts ``user`` may read: every published post, and every draft
        for an editor (``change_post``). The one visibility rule every read
        route starts from, so a draft is never listed or fetched by a reader."""
        if user is not None and user.has_perm(EDIT_POSTS):
            return cls.objects
        return cls.objects.filter(published=True)


class PostCategory(TimestampMixin, Model):
    """A post's place in a category: the through table, with the keys the
    database holds (a link to a post or category that does not exist cannot
    be written, and deleting either removes its links), one link per pair."""

    class Meta:
        table = "bp_post_categories"
        unique_together = [("post_id", "category_id")]

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(foreign_key=Post, on_delete="CASCADE")
    category_id: int = Field(foreign_key=Category, on_delete="CASCADE", index=True)


# ─── App Setup ────────────────────────────────────────────────────────────────

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("blog_platform")

app = HyperApp(
    title="Blog Platform",
    database=get_setting("DATABASE_URL"),
)

# Post reads go through the query cache (Post.Meta.cache_ttl_seconds), invalidated on
# every save and delete.

auth = SessionAuth.from_settings()
# A browser signed in to the admin carries the session cookie on every
# request, so a cross-site form could ride it: CSRF is on. HyperAdmin checks
# its own token under /admin/, and nothing here is a machine-only endpoint.
use_web_stack(app, WebProfile.BROWSER, session=auth)
# Editors sign in to write posts (the editor group, seeded); no self-service
# registration: an editor is added by an admin.
mount_account_routes(app, auth=auth, allow_register=False)
app.use(LocaleMiddleware())

admin = HyperAdmin(app, prefix="/admin", title="Blog Admin")
admin.register(Author, list_display=["id", "name", "language"], search_fields=["name"])
admin.register(Category, list_display=["id", "name", "slug"], search_fields=["name"])
admin.register(
    Post,
    list_display=["id", "title", "slug", "published", "language"],
    search_fields=["title"],
)
admin.register(PostCategory)


# ─── Sitemaps ─────────────────────────────────────────────────────────────────


class PostSitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.8

    def __init__(self, posts: list[dict[str, str | int]]) -> None:
        # Built per request from the handler's read: the sitemap is the
        # published posts as they are now, never a snapshot of an earlier one.
        self._items = posts

    def items(self) -> list[dict[str, str | int]]:
        return self._items

    def location(self, item: dict[str, str | int]) -> str:
        return f"/post/{item['slug']}"

    def lastmod(self, item: dict[str, str | int]) -> str | None:
        return item.get("updated_at")


class CategorySitemap(Sitemap):
    changefreq = "daily"
    priority = 0.5

    def __init__(self, categories: list[dict[str, str | int]]) -> None:
        self._items = categories

    def items(self) -> list[dict[str, str | int]]:
        return self._items

    def location(self, item: dict[str, str | int]) -> str:
        return f"/category/{item['slug']}"


@app.get("/sitemap.xml")
async def sitemap(request):
    posts = await Post.objects.filter(published=True).values("slug", "updated_at").all()
    cats = await Category.objects.values("slug").all()
    return sitemap_view(
        request,
        {"posts": PostSitemap(list(posts)), "categories": CategorySitemap(list(cats))},
    )


# ─── RSS / Atom Feeds ────────────────────────────────────────────────────────

#: How many posts a feed carries, and the home page lists.
FEED_POSTS = 50
HOME_POSTS = 20


@dataclass
class BlogFeed(Feed):
    """The latest published posts, as RSS or Atom (``feed_type``): one feed
    class, two renderings."""

    feed_type: str = "rss"
    language: str = "en"
    #: The published posts, newest first, read by the handler for this request.
    posts: list[Post] = field(default_factory=list)

    def title(self) -> str:
        return "Blog Platform — Latest Posts"

    def link(self) -> str:
        return "/"

    def description(self) -> str:
        return "Latest posts from the Blog Platform"

    def feed_url(self) -> str:
        return f"/feed/{self.feed_type}"

    def items(self) -> list[Post]:
        return self.posts

    def item_title(self, item: Post) -> str:
        return item.title

    def item_description(self, item: Post) -> str:
        return item.excerpt

    def item_link(self, item: Post) -> str:
        return f"/post/{item.slug}"

    def item_pubdate(self, item: Post) -> datetime | None:
        return item.published_at

    def item_guid(self, item: Post) -> str:
        return f"post-{item.id}"


def _published_newest_first() -> QuerySet:
    """The published posts, newest publication first (the CHECK on the table
    gives every one a publication instant)."""
    return Post.objects.filter(published=True).order_by("-published_at", "-id")


@app.get("/feed/rss")
async def rss_feed(request):
    posts = await _published_newest_first().limit(FEED_POSTS).all()
    return feed_view(request, BlogFeed(feed_type="rss", posts=posts))


@app.get("/feed/atom")
async def atom_feed(request):
    posts = await _published_newest_first().limit(FEED_POSTS).all()
    return feed_view(request, BlogFeed(feed_type="atom", posts=posts))


# ─── i18n-aware Views ────────────────────────────────────────────────────────


@app.get("/")
async def index(request):
    """The latest published posts; the page's title is in the request's
    language (LocaleMiddleware)."""
    lang = get_language()
    posts = await _published_newest_first().limit(HOME_POSTS).all()
    return Response.json(
        {
            "title": _("Latest Posts"),
            "language": lang,
            "count": len(posts),
            "posts": [p.to_dict() for p in posts],
        }
    )


@app.get("/post/{slug}")
async def post_detail(request, slug: str):
    """Single post by slug."""
    post = await Post.visible_to(request.user).filter(slug=slug).first()
    if post is None:
        return Response.error(404, _("Post not found"))
    return Response.json(post.to_dict())


@app.get("/category/{slug}")
async def category_posts(request, slug: str):
    """The posts in a category the caller may read, newest first: one query,
    the membership an EXISTS over the link table."""
    cat = await Category.objects.filter(slug=slug).first()
    if cat is None:
        return Response.error(404, _("Category not found"))
    posts = (
        await Post.visible_to(request.user)
        .filter(
            Exists(
                PostCategory.objects.filter(post_id=OuterRef("id"), category_id=cat.id)
            )
        )
        .order_by("-published_at", "-id")
        .limit(FEED_POSTS)
        .all()
    )
    return Response.json(
        {"category": cat.to_dict(), "posts": [p.to_dict() for p in posts]}
    )


# ─── REST API ─────────────────────────────────────────────────────────────────


class PostSerializer(ModelSerializer):
    class Meta:
        model = Post
        fields = [
            "id",
            "title",
            "slug",
            "excerpt",
            "author_id",
            "published",
            "published_at",
            "language",
        ]


class PostViewSet(ModelViewSet):
    """Posts over REST: anyone reads the published ones; an editor
    (``add_`` / ``change_`` / ``delete_post``, the ``editor`` group) writes
    and also reads drafts."""

    serializer_class = PostSerializer
    pagination_class = CursorPagination
    permission_classes = (ModelPermissionOrReadOnly,)
    model = Post

    def get_queryset(self) -> QuerySet:
        return Post.visible_to(self.request.user)


api = APIRouter(prefix="/api")
api.register("posts", PostViewSet, basename="bp_post")
api.mount(app.router, namespace="api")

mount_docs(app)


app.mount_health()
