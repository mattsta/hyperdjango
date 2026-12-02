"""
Content Hub — CMS example showcasing Q objects, profiles and Single-Table Inheritance.

Demonstrates:
  - Single-Table Inheritance: Article, Video, Link share one `contents` table
  - ProfileMixin: one profile per platform account (UNIQUE FK → hyper_users)
  - Q objects: Complex content queries (OR, NOT, nested conditions)
  - Enum fields: ContentState, ContentType
  - Request bodies and query strings validated by the validation engine
  - CursorPagination on list endpoints
  - Platform identity: hyper_users accounts, RBAC roles, SessionAuth + TokenEngine,
    the platform's account endpoints (mount_account_routes), HyperAdmin's own
    user management with the profile inline
  - Full middleware stack with CSRF

Accounts are the platform's. Content Hub declares no user table and no
password column, and no account endpoint of its own: ``mount_account_routes``
serves register / login / logout / password over ``hyperdjango.auth.signin``,
and the hub adds only what a new account is here — a profile row, created in
the account's transaction by the ``on_register`` hook. What an editor may do is an
RBAC role (the ``editor`` group) checked by ``@guard``. What the hub knows about
a person beyond that — the name shown on an article, a bio, a website — is
:class:`UserProfile`, one row per account.

Setup:
    uv run hyper setup --app services.content_hub.app:app --seed services.content_hub.seed:run

Run:
    uv run hyper run --app services.content_hub.app:app --port 8300
"""

import sys

from hyperdjango import BaseModel as Schema
from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin, display
from hyperdjango.admin.fields import Action, Fieldset
from hyperdjango.auth.profiles import (
    ProfileMixin,
    profile_inlines,
    register_profile,
)
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import RegisterBody, mount_account_routes
from hyperdjango.auth.user import SessionUser, User
from hyperdjango.body import QueryParams
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.database import Database
from hyperdjango.enums import Enum
from hyperdjango.expressions import Count, Q
from hyperdjango.guard import Require, guard
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.openapi import mount_docs
from hyperdjango.rest import CursorPagination
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.slugs import SlugError, slugify
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("content_hub")

app = HyperApp(
    title="Content Hub",
    database=get_setting("DATABASE_URL"),
    debug=get_setting("DEBUG"),
)

# Every state-changing request carries the double-submit token: the API is
# signed in with the session cookie, so a cross-site form could otherwise post
# content as whoever is signed in. HyperAdmin checks its own token. The limiter
# sits inside the session, so its key names the caller.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    rate_limit=True,
)


# ---------------------------------------------------------------------------
# Enums + role vocabulary
# ---------------------------------------------------------------------------


class ContentState(Enum):
    DRAFT = "draft"
    PUBLISHED = "published"
    ARCHIVED = "archived"


class ContentType(Enum):
    ARTICLE = "article"
    VIDEO = "video"
    LINK = "link"


class Role(Enum):
    """What an account is in the hub — a reading of its RBAC roles."""

    READER = "reader"
    EDITOR = "editor"
    ADMIN = "admin"


EDITOR_GROUP = Role.EDITOR.value
"""The RBAC group whose members may publish content.

Seniority is granted, not inferred: the seeded administrator holds this group
too, so the editor guard is one O(1) set lookup against the session.
"""


def role_of(user: SessionUser) -> Role:
    """The account's hub role, read from the RBAC roles its session carries
    (the platform's staff group is the hub's administrator)."""
    if user.in_group("staff"):
        return Role.ADMIN
    if user.in_group(EDITOR_GROUP):
        return Role.EDITOR
    return Role.READER


# ---------------------------------------------------------------------------
# Models — STI, ProfileMixin, Enums
# ---------------------------------------------------------------------------


class UserProfile(ProfileMixin, Model):
    """The hub's own view of an account: one row per platform user.

    Carries no identity and no authorization — the account is
    :class:`~hyperdjango.auth.user.User`, the roles are RBAC grants.
    ``ProfileMixin`` makes it one row per account, deleted with the account.
    """

    class Meta:
        table = "hub_profiles"

    id: int = Field(primary_key=True, auto=True)
    display_name: str = Field(default="")
    bio: str = Field(default="")
    website: str = Field(default="")
    avatar_url: str = Field(default="")


register_profile(
    UserProfile, admin_fields=("display_name", "bio", "website", "avatar_url")
)

PROFILE_FIELDS = frozenset({"user_id", "display_name", "bio", "website", "avatar_url"})


class Content(TimestampMixin, Model):
    """Base content model — parent for STI.

    All content types share this table with a `type` discriminator column.
    """

    class Meta:
        table = "hub_contents"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    slug: str = Field(default="")
    body: str = Field(default="")
    type: ContentType = Field(default=ContentType.ARTICLE)
    state: ContentState = Field(default=ContentState.DRAFT)
    author_id: int = Field(foreign_key=User)
    featured: bool = Field(default=False)
    view_count: int = Field(default=0)


class Article(Content):
    """Long-form written content. STI child of Content."""

    class Meta:
        sti = True
        sti_type = "article"

    reading_time_mins: int = Field(default=0)


class Video(Content):
    """Video content with URL and duration. STI child of Content."""

    class Meta:
        sti = True
        sti_type = "video"

    video_url: str = Field(default="")
    duration_secs: int = Field(default=0)


class Link(Content):
    """External link with description. STI child of Content."""

    class Meta:
        sti = True
        sti_type = "link"

    external_url: str = Field(default="")


class Tag(TimestampMixin, Model):
    class Meta:
        table = "hub_tags"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)


# STI model dispatch — each content type is written through its own class, so
# the discriminator and the child's columns are the model's to set.
_STI_MODEL_MAP: frozendict[ContentType, type[Content]] = frozendict(
    {
        ContentType.ARTICLE: Article,
        ContentType.VIDEO: Video,
        ContentType.LINK: Link,
    }
)

CONTENT_FIELDS = frozenset(
    {
        "id",
        "title",
        "slug",
        "body",
        "type",
        "state",
        "author_id",
        "featured",
        "view_count",
        "created_at",
    }
)
LISTING_FIELDS = CONTENT_FIELDS - {"slug", "body", "author_id"}


class ContentPagination(CursorPagination):
    page_size = 20
    ordering = "-id"


# ---------------------------------------------------------------------------
# Request shapes — validated by the validation engine; a violation is the
# platform's 400 with an ``errors`` map naming the field.
# ---------------------------------------------------------------------------


class HubRegistration(RegisterBody):
    """The platform's registration body, plus the name shown on articles."""

    display_name: str = VField(default="", max_length=100, strip_whitespace=True)


class ContentFilter(QueryParams):
    """GET /api/contents query string: read before the handler runs; a value
    that does not parse, or one sent twice, is the 400 naming it."""

    type: ContentType | None = None
    state: ContentState | None = None
    featured: bool = False
    q: str = VField(default="", max_length=200, strip_whitespace=True)


class ContentCreate(Schema):
    title: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    type: ContentType = ContentType.ARTICLE
    state: ContentState = ContentState.DRAFT
    slug: str = VField(default="", max_length=80, strip_whitespace=True)
    body: str = ""
    featured: bool = False


class SearchBody(Schema):
    q: str = VField(default="", max_length=200, strip_whitespace=True)
    types: list[ContentType] = VField(default_factory=list)
    exclude_archived: bool = True
    featured_only: bool = False
    min_views: int = VField(default=0, ge=0)


class ProfileUpdate(Schema):
    display_name: str = VField(default="", max_length=100, strip_whitespace=True)
    bio: str = VField(default="", max_length=2000)
    website: str = VField(default="", max_length=500, strip_whitespace=True)
    avatar_url: str = VField(default="", max_length=500, strip_whitespace=True)


# ---------------------------------------------------------------------------
# Startup
# ---------------------------------------------------------------------------


@app.on_startup
async def _startup():
    count = await Content.objects.count()
    logger.info("Content Hub ready: {count} content items", count=count)


# ---------------------------------------------------------------------------
# Root redirect
# ---------------------------------------------------------------------------


@app.get("/")
async def root(request):
    return Response.redirect("/api/contents")


# ---------------------------------------------------------------------------
# Auth routes — platform accounts, platform session
# ---------------------------------------------------------------------------


async def _open_reader(user: User, tx: Database, body: HubRegistration) -> None:
    """A new account is a reader with a profile: the profile row is written in
    the account's own transaction, so neither exists without the other."""
    await UserProfile(
        user_id=user.id, display_name=body.display_name or user.username
    ).save(db=tx)


# register / login / logout / password, JSON, with typed bodies.
mount_account_routes(
    app, auth=auth, register_body=HubRegistration, on_register=_open_reader
)


@app.get("/auth/me")
@guard(Require.authenticated())
async def me(request):
    user = request.user
    # The account's profile row (ProfileMixin, one per account)
    profile = await UserProfile.objects.filter(user_id=user.id).first()
    return Response.json(
        {
            "id": user.id,
            "username": user.username,
            "role": role_of(user).value,
            "groups": sorted(user.groups),
            "profile": profile.to_dict(include=PROFILE_FIELDS) if profile else None,
        }
    )


# ---------------------------------------------------------------------------
# Content CRUD — showcasing Q objects and STI
# ---------------------------------------------------------------------------


@app.get("/api/contents")
async def list_contents(request, params: ContentFilter):
    """List all content with cursor pagination and Q-based filtering.

    Query params:
        type: article|video|link (filter by content type)
        state: draft|published|archived
        featured: true|false
        q: search query (title or body icontains)
    """
    qs = Content.objects.join_related(author="author_id")
    if params.type is not None:
        qs = qs.filter(type=params.type)
    if params.state is not None:
        qs = qs.filter(state=params.state)
    if params.featured:
        qs = qs.filter(featured=True)
    if params.q:
        # Q object: search title OR body
        qs = qs.filter(Q(title__icontains=params.q) | Q(body__icontains=params.q))

    paginator = ContentPagination()
    items = await paginator.paginate_queryset(qs, request)
    data = []
    for item in items:
        d = item.to_dict(include=LISTING_FIELDS)
        d["author"] = item.author.username if item.author is not None else None
        data.append(d)
    return paginator.get_paginated_response(data)


@app.get("/api/contents/{id:int}")
async def get_content(request, id):
    """Get single content item with author profile (one profile row per account)."""
    content = (
        await Content.objects.join_related(author="author_id").filter(id=id).first()
    )
    if content is None:
        raise HTTPException(404, "Content not found")

    result = content.to_dict(include=CONTENT_FIELDS)
    author = content.author
    profile = await UserProfile.objects.filter(user_id=content.author_id).first()
    result["author"] = {
        "username": author.username if author is not None else None,
        "display_name": profile.display_name if profile else "",
        "bio": profile.bio if profile else "",
    }
    return Response.json(result)


@app.post("/api/contents")
@guard(
    Require.authenticated(),
    Require.role(EDITOR_GROUP, deny_message="Editor role required"),
)
async def create_content(request, data: ContentCreate):
    """Create content. Requires the editor role."""
    # No slug given: derive one from the title by the platform's slug rule
    # (accents folded, nothing deleted); a title that cannot become one --
    # a non-Latin script -- asks the caller for the slug by name.
    slug = data.slug
    if not slug:
        try:
            slug = slugify(data.title, max_length=80, transliterate=True, truncate=True)
        except SlugError as exc:
            return Response.error(400, f"slug: give one explicitly ({exc})")
    # Each type is written through its own STI class: the discriminator is the
    # class's, never the caller's.
    content = _STI_MODEL_MAP[data.type](
        title=data.title,
        slug=slug,
        body=data.body,
        state=data.state,
        author_id=request.user.id,
        featured=data.featured,
    )
    await content.save()
    return Response.json(content.to_dict(include=CONTENT_FIELDS), status=201)


# ---------------------------------------------------------------------------
# Advanced Q object search
# ---------------------------------------------------------------------------


@app.post("/api/search")
async def search_content(request, data: SearchBody):
    """Advanced search with Q objects.

    Body: {
        "q": "search text",
        "types": ["article", "video"],     // optional, OR across types
        "exclude_archived": true,           // optional
        "featured_only": false,             // optional
        "min_views": 0                      // optional
    }
    """
    qs = Content.objects

    # Text search with Q OR
    if data.q:
        qs = qs.filter(Q(title__icontains=data.q) | Q(body__icontains=data.q))

    # Type filter with Q OR across multiple types
    if data.types:
        type_q = Q(type=data.types[0])
        for t in data.types[1:]:
            type_q = type_q | Q(type=t)
        qs = qs.filter(type_q)

    # Exclude archived with NOT
    if data.exclude_archived:
        qs = qs.filter(~Q(state=ContentState.ARCHIVED))

    if data.featured_only:
        qs = qs.filter(featured=True)

    if data.min_views > 0:
        qs = qs.filter(view_count__gte=data.min_views)

    paginator = ContentPagination()
    results = await paginator.paginate_queryset(qs, request)
    return paginator.get_paginated_response(
        [r.to_dict(include=LISTING_FIELDS) for r in results]
    )


# ---------------------------------------------------------------------------
# STI-specific endpoints
# ---------------------------------------------------------------------------


async def _list_sti(request, model: type[Content], fields: frozenset[str]):
    """One page of an STI child (the discriminator filter is the model's)."""
    paginator = ContentPagination()
    items = await paginator.paginate_queryset(model.objects, request)
    return paginator.get_paginated_response([i.to_dict(include=fields) for i in items])


@app.get("/api/articles")
async def list_articles(request):
    """List only articles (STI auto-filters by discriminator)."""
    return await _list_sti(
        request, Article, frozenset({"id", "title", "state", "reading_time_mins"})
    )


@app.get("/api/videos")
async def list_videos(request):
    """List only videos (STI auto-filters by discriminator)."""
    return await _list_sti(
        request,
        Video,
        frozenset({"id", "title", "state", "video_url", "duration_secs"}),
    )


@app.get("/api/links")
async def list_links(request):
    """List only links (STI auto-filters by discriminator)."""
    return await _list_sti(
        request, Link, frozenset({"id", "title", "state", "external_url"})
    )


# ---------------------------------------------------------------------------
# Profile endpoints (ProfileMixin)
# ---------------------------------------------------------------------------


@app.get("/api/profiles/{user_id:int}")
async def get_profile(request, user_id):
    """Get a user's profile row."""
    profile = await UserProfile.objects.filter(user_id=user_id).first()
    if profile is None:
        raise HTTPException(404, "Profile not found")
    return Response.json(profile.to_dict(include=PROFILE_FIELDS))


@app.put("/api/profiles/{user_id:int}")
@guard(Require.authenticated())
async def update_profile(request, user_id: int, data: ProfileUpdate):
    """Update own profile. Requires auth + must be own profile."""
    if request.user.id != user_id:
        raise HTTPException(403, "Can only update own profile")
    # Only the fields the caller sent change; user_id is the profile's unique
    # key, so the upsert is race-safe (a concurrent first write re-reads).
    profile, _created = await UserProfile.objects.update_or_create(
        user_id=user_id, defaults=data.model_dump(exclude_unset=True)
    )
    return Response.json(profile.to_dict(include=PROFILE_FIELDS))


# ---------------------------------------------------------------------------
# Stats + Health
# ---------------------------------------------------------------------------


@app.get("/api/stats")
async def stats(request):
    """Content statistics — one statement, a FILTER aggregate per figure."""
    published = Q(state=ContentState.PUBLISHED)
    counts = await Content.objects.aggregate(
        total=Count("id"),
        articles=Count("id", filter=Q(type=ContentType.ARTICLE)),
        videos=Count("id", filter=Q(type=ContentType.VIDEO)),
        links=Count("id", filter=Q(type=ContentType.LINK)),
        published=Count("id", filter=published),
        featured=Count("id", filter=Q(featured=True)),
        # Published AND (article OR video).
        pub_av=Count(
            "id",
            filter=published
            & (Q(type=ContentType.ARTICLE) | Q(type=ContentType.VIDEO)),
        ),
    )

    return Response.json(
        {
            "total": counts["total"],
            "by_type": {
                "articles": counts["articles"],
                "videos": counts["videos"],
                "links": counts["links"],
            },
            "published": counts["published"],
            "featured": counts["featured"],
            "published_articles_and_videos": counts["pub_av"],
        }
    )


app.mount_health()
mount_docs(app)

# One declaration of each JSON body's shape: the pre-view validation middleware
# and (with PRE_VALIDATION) the native server read it, the handler validates
# with the same model.
create_content.hyper_schema = ContentCreate
search_content.hyper_schema = SearchBody
update_profile.hyper_schema = ProfileUpdate


# ---------------------------------------------------------------------------
# HyperAdmin — auto-CRUD panel with RBAC, custom actions, fieldsets
# ---------------------------------------------------------------------------

admin = HyperAdmin(
    app,
    prefix="/admin",
    title="Content Hub Admin",
)


def _selected(selected_ids) -> list[int]:
    return [int(pk) for pk in selected_ids]


# Custom actions — one UPDATE per action, whatever the selection size.
async def publish_selected(config, request, selected_ids):
    """Publish selected content items."""
    n = await Content.objects.filter(id__in=_selected(selected_ids)).update(
        state=ContentState.PUBLISHED
    )
    return f"Published {n} item(s)"


async def archive_selected(config, request, selected_ids):
    """Archive selected content items."""
    n = await Content.objects.filter(id__in=_selected(selected_ids)).update(
        state=ContentState.ARCHIVED
    )
    return f"Archived {n} item(s)"


async def feature_selected(config, request, selected_ids):
    """Mark selected content as featured."""
    n = await Content.objects.filter(id__in=_selected(selected_ids)).update(
        featured=True
    )
    return f"Featured {n} item(s)"


# ── @display decorator for computed columns ──────────────────────────────


@display(description="Popularity", ordering="view_count")
def popularity(obj):
    views = obj.get("view_count", 0)
    if views > 100:
        return f"{views} views (trending)"
    return f"{views} views"


# ── Dynamic hooks ────────────────────────────────────────────────────────


def content_readonly_fields(request, obj):
    """Lock slug after creation — prevents URL breakage."""
    if obj is not None:
        return ["slug"]
    return []


# Register Content with actions, fieldsets, and new admin features
admin.register(
    Content,
    list_display=[
        "id",
        "title",
        "type",
        "state",
        "featured",
        "popularity",
    ],
    list_display_callables={"popularity": popularity},
    list_display_links=["id", "title"],
    search_fields=["title", "body"],
    list_filter=["type", "state", "featured"],
    ordering="-id",
    fieldsets=[
        Fieldset(title="Content", fields=["title", "slug", "body"]),
        Fieldset(title="Classification", fields=["type", "state", "featured"]),
        Fieldset(
            title="Metadata", fields=["author_id", "view_count"], classes=["collapse"]
        ),
    ],
    actions=[
        Action(name="publish", label="Publish selected", handler=publish_selected),
        Action(
            name="archive",
            label="Archive selected",
            handler=archive_selected,
            confirm=True,
        ),
        Action(name="feature", label="Mark featured", handler=feature_selected),
    ],
    get_readonly_fields=content_readonly_fields,
    save_as=True,
    view_on_site=lambda obj: f"/api/contents/{obj.get('id')}",
    radio_fields={"state": "horizontal"},
    response_add="continue",
    empty_value_display="(not set)",
)

# Register Tag
admin.register(
    Tag,
    list_display=["id", "name"],
    search_fields=["name"],
)

# Accounts, roles and permissions: the platform's self-managing user admin
# (password changes through change_password, privilege grants through the
# permission checker). What the hub knows about an account — its profile — is
# edited on that same page, one row per account (its unique key caps it).
admin.register_auth_models(user_inlines=profile_inlines())


if __name__ == "__main__":
    _port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("content_hub").port
    app.run(port=_port)
