"""
Example: a blog REST API built on the platform's own identity, auth and API layer.

Demonstrates:
- HyperApp with the native Zig HTTP server and pg.zig
- Accounts are the platform's ``hyper_users`` rows and the account endpoints
  are the platform's: ``mount_account_routes`` (``hyperdjango.auth.signin``)
  serves register / login / logout / password — the configured password policy
  is the only password rule, the login lockout is counted before a password is
  checked, failures and successes land in the security log. Registration's
  ``on_register`` hook grants the ``author`` role and creates the profile in
  the account's own transaction.
- The service's own view of an account lives in ``AuthorProfile``, a
  ``ProfileMixin`` row keyed by the platform user — no user table, no password
  column here
- Session auth: the default ``SessionAuth`` with a ``TokenEngine`` signer
- Roles are RBAC groups checked with ``@guard``: every registered account holds
  ``author``; ``staff`` (granted by ``ensure_admin_user``) reaches the admin
  and security surfaces
- Admin API keys: ``UserAPIKeyMixin`` rows owned by the staff account that
  minted them through the platform's key routes (``mount_user_api_key_routes``),
  HMAC-checked before any database read; ``UserAPIKeyAuth`` makes a presented
  key its owner, so the admin routes ask a key caller ``Require.staff()``
  exactly as they would a session
- Request and response shapes are platform serializers, documented by the
  generated OpenAPI spec at ``/docs``
- CRUD endpoints with HMAC-signed opaque IDs (``IDMixin``; unforgeable and
  enumeration-resistant — authorization is still checked on every write)
- One visibility rule on the model (``Post.visible_to``): a draft is listed and
  fetched by its author alone, and publishing is its own author-only act
- Cursor pagination, CORS, the security audit log, health probes
"""

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.auth.key_routes import mount_user_api_key_routes
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.profiles import ProfileMixin, register_profile
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import RegisterBody, mount_account_routes
from hyperdjango.auth.user import AnonymousUser, SessionUser, User
from hyperdjango.auth.user_api_keys import (
    UserAPIKeyAuth,
    UserAPIKeyMixin,
    UserKeyPrincipal,
)
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.database import Database, get_db
from hyperdjango.expressions import Q
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.openapi import api_input, api_output, mount_docs
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.query import QuerySet
from hyperdjango.rest import CursorPagination, ModelSerializer
from hyperdjango.security import SecurityEvent, SecurityLog, set_security_log
from hyperdjango.serializers import Serializer, SerializerField, read_serializer_body
from hyperdjango.services_runner import app_database_url
from hyperdjango.signing import api_key_signing_keys
from hyperdjango.standalone_middleware import CORSMiddleware
from hyperdjango.web_stack import WebProfile, use_web_stack

AUTHOR_ROLE = "author"
"""The RBAC group every account registered here holds: it may write posts."""

# --- App setup ---

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("rest_api")

app = HyperApp(
    title="Blog API",
    database=get_setting("DATABASE_URL"),
)


@app.get("/")
async def root(request):
    return Response.redirect("/docs/")


# OpenAPI docs at /docs
mount_docs(app)


# --- Models ---


class AuthorProfile(ProfileMixin, Model):
    """What the blog knows about an account beyond the account itself.

    Identity, credentials and roles are the platform's ``User`` and RBAC
    groups; this row carries only the name a post is signed with and a short
    biography. ``ProfileMixin`` makes it one per account, removed with it.
    """

    class Meta:
        table = "blog_author_profiles"

    id: int = Field(primary_key=True, auto=True)
    display_name: str = Field(default="")
    bio: str = Field(default="")


register_profile(AuthorProfile)


class Post(IDMixin, TimestampMixin, Model):
    class Meta:
        table = "posts"

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "jFwQGrxX8V2Pv6mHgM359cpqf4RJWCh7"
        offset = 3000

    id: int = Field(primary_key=True, auto=True)
    # The column declarations are the input rule: the write serializer reads
    # these validators, and `hyper setup` derives the CHECK constraints.
    title: str = Field(min_length=1)
    body: str = Field(min_length=1)
    author_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    published: bool = Field(default=False)

    @classmethod
    def visible_to(
        cls, user: User | SessionUser | UserKeyPrincipal | AnonymousUser | None
    ) -> QuerySet:
        """The posts ``user`` may read: every published post, and their own drafts.

        The one visibility rule every read route starts from, so a draft is
        never listed or fetched by anybody but its author — a route cannot
        forget the filter by building its own queryset.
        """
        visible = Q(published=True)
        if user is not None and user.is_authenticated:
            visible |= Q(author_id=user.id)
        return cls.objects.filter(visible)


class ApiKey(UserAPIKeyMixin, IDMixin, TimestampMixin, Model):
    """An admin API key, owned by the staff account that minted it.

    ``UserAPIKeyMixin`` owns the credential and its owner: the raw key is shown
    once, only its SHA-256 is stored, a presented key's HMAC signature is
    checked before the database is read, and ``UserAPIKeyAuth`` makes an
    accepted key the request's identity — its owner, with the owner's roles
    as they stand now. So the admin routes ask the same question of a key
    caller that they would of a session: ``Require.staff()``.
    """

    class Meta:
        table = "blog_api_keys"

    class TokenConfig:
        # Derived from the deployment's secrets (API_KEY_SECRETS, else
        # SECRET_KEY) under a label and table of its own, so a key minted here
        # never verifies as a session token, and a production process with no
        # secret refuses to start instead of signing with a per-process one.
        keys = api_key_signing_keys("blog_api_keys")
        key_display_prefix = "sk_blog_"

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "Wb7KqT3xHc9FmR2vJp8GdN4YzX6sLh5k"
        offset = 5000

    id: int = Field(primary_key=True, auto=True)


# --- Auth ---

# A presented key (Authorization: Bearer, or X-API-Key) becomes the request's
# identity: its owner, with the owner's roles now. Deactivating the account or
# revoking its staff role therefore disables its keys on the next request.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.API,
    session=auth,
    identities=(UserAPIKeyAuth(model=ApiKey),),
    cors=CORSMiddleware(
        origins=["http://localhost:3000", "https://myblog.example.com"],
        methods=["GET", "POST", "PUT", "DELETE"],
        headers=["Content-Type", "Authorization", "X-API-Key"],
    ),
)


# --- Serializers ---


class AccountSerializer(Serializer):
    """The signed-in account: platform identity plus the blog's profile."""

    username: str = SerializerField(read_only=True, source="user.username")
    email: str = SerializerField(read_only=True, source="user.email")
    display_name: str = SerializerField(read_only=True)
    bio: str = SerializerField(read_only=True)


class ProfileWriteSerializer(ModelSerializer):
    class Meta:
        model = AuthorProfile
        fields = ["display_name", "bio"]


class PostSerializer(Serializer):
    """A post as the API shows it: the opaque id, never the integer key."""

    id: str = SerializerField(read_only=True, source="external_id")
    title: str = SerializerField(read_only=True)
    body: str = SerializerField(read_only=True)
    author_id: int = SerializerField(read_only=True)
    published: bool = SerializerField(read_only=True)

    def external_id(self, obj: Post) -> str:
        return obj.get_external_id()


class PostWriteSerializer(ModelSerializer):
    """Post body for create and update: only the author's own fields."""

    class Meta:
        model = Post
        fields = ["title", "body"]


class AccountSummarySerializer(Serializer):
    username: str = SerializerField(read_only=True)
    email: str = SerializerField(read_only=True)
    is_active: bool = SerializerField(read_only=True)


class PostPagination(CursorPagination):
    page_size = 20
    ordering = "-id"


class AccountPagination(CursorPagination):
    page_size = 50
    ordering = "id"


# --- Auth endpoints ---


async def _grant_author(user: User, tx: Database, body: RegisterBody) -> None:
    """A new account writes posts: the author role and its profile, committed
    with the account itself."""
    checker = PermissionChecker(tx)
    author = await checker.ensure_group(AUTHOR_ROLE)
    await checker.grant_role(user.id, author)
    await AuthorProfile(user_id=user.id, display_name=user.username).save(db=tx)


# register / login / logout / password, JSON, with typed bodies.
mount_account_routes(app, auth=auth, on_register=_grant_author)


@app.get("/api/me")
@guard(Require.authenticated())
@api_output(AccountSerializer)
async def get_me(request):
    """The signed-in account and its author profile."""
    profile = await (
        AuthorProfile.objects.join_related(user="user_id")
        .filter(user_id=request.user.id)
        .first()
    )
    if profile is None:
        raise HTTPException(404, "No author profile for this account")
    return AccountSerializer(obj=profile).data


@app.put("/api/me")
@guard(Require.authenticated())
@api_input(ProfileWriteSerializer)
async def update_me(request):
    """Update the signed-in account's author profile."""
    changes = await read_serializer_body(request, ProfileWriteSerializer, partial=True)
    if not changes:
        raise HTTPException(400, "No fields to update")
    count = await AuthorProfile.objects.filter(user_id=request.user.id).update(
        **changes
    )
    if count == 0:
        raise HTTPException(404, "No author profile for this account")
    return Response.json({"updated": True})


# --- Post CRUD endpoints ---


def _decode_post_id(pid: str) -> int:
    try:
        return Post.decode_external_id(pid)
    except ValueError:
        raise HTTPException(404, "Post not found")


@app.get("/api/posts")
async def list_posts(request):
    """List the posts the caller may read, with cursor pagination: every
    published post, plus the caller's own drafts."""
    paginator = PostPagination()
    items = await paginator.paginate_queryset(Post.visible_to(request.user), request)
    return paginator.get_paginated_response(PostSerializer(obj=items, many=True).data)


@app.get("/api/posts/{pid}")
@api_output(PostSerializer)
async def get_post(request, pid: str):
    """Get a single post by opaque ID. A draft is its author's alone: to
    anybody else it does not exist."""
    post = await Post.visible_to(request.user).filter(id=_decode_post_id(pid)).first()
    if post is None:
        raise HTTPException(404, "Post not found")
    return PostSerializer(obj=post).data


@app.post("/api/posts/{pid}/publish")
@guard(Require.role(AUTHOR_ROLE))
async def publish_post(request, pid: str):
    """Publish one of the caller's own posts. Requires the author role and
    ownership; publishing is its own act, never a field a write body sets."""
    count = await Post.objects.filter(
        id=_decode_post_id(pid), author_id=request.user.id
    ).update(published=True)
    if count == 0:
        raise HTTPException(404, "Post not found or not authorized")
    return Response.json({"published": True})


@app.post("/api/posts")
@guard(Require.role(AUTHOR_ROLE))
@api_input(PostWriteSerializer)
@api_output(PostSerializer)
async def create_post(request):
    """Create a post. Requires the author role."""
    fields = await read_serializer_body(request, PostWriteSerializer)
    post = Post(**fields, author_id=request.user.id)
    await post.save()
    return Response.json(PostSerializer(obj=post).data, status=201)


@app.put("/api/posts/{pid}")
@guard(Require.role(AUTHOR_ROLE))
@api_input(PostWriteSerializer)
async def update_post(request, pid: str):
    """Update a post. Requires the author role and ownership."""
    post_id = _decode_post_id(pid)
    changes = await read_serializer_body(request, PostWriteSerializer, partial=True)
    if not changes:
        raise HTTPException(400, "No fields to update")
    count = await Post.objects.filter(id=post_id, author_id=request.user.id).update(
        **changes
    )
    if count == 0:
        raise HTTPException(404, "Post not found or not authorized")
    return Response.json({"updated": True})


@app.delete("/api/posts/{pid}")
@guard(Require.role(AUTHOR_ROLE))
async def delete_post(request, pid: str):
    """Delete a post. Requires the author role and ownership."""
    post_id = _decode_post_id(pid)
    count = await Post.objects.filter(id=post_id, author_id=request.user.id).delete()
    if count == 0:
        raise HTTPException(404, "Post not found or not authorized")
    return Response.empty()


# --- API keys (minted by staff, through the platform's key routes) ---

# Mint (the key shown once), list (prefixes only) and revoke by public id, for
# the signed-in staff account's own keys. The platform bounds each key's
# lifetime and an account's live keys, refuses a key minting a key, and writes
# every minting and revocation to the security log.
mount_user_api_key_routes(
    app, model=ApiKey, prefix="/api/admin/keys", guard=Require.staff()
)


# --- Admin endpoints (API key) ---


@app.get("/api/admin/stats")
@guard(Require.api_key(), Require.staff())
async def admin_stats(request):
    """Admin stats. Requires a staff account's API key (Bearer or X-API-Key)."""
    return {
        "user_count": await User.objects.count(),
        "post_count": await Post.objects.count(),
    }


@app.get("/api/admin/users")
@guard(Require.api_key(), Require.staff())
async def admin_list_users(request):
    """List every account. Requires a staff API key. Cursor-paginated."""
    paginator = AccountPagination()
    items = await paginator.paginate_queryset(User.objects, request)
    return paginator.get_paginated_response(
        AccountSummarySerializer(obj=items, many=True).data
    )


# --- Security Audit Log (staff) ---

_security_log: SecurityLog | None = None


@app.on_startup
async def _init_security_log():
    global _security_log
    db = get_db()
    # Its table (hyper_security_log) is hyper setup's, from SecurityLogEntry.
    _security_log = SecurityLog(db)
    set_security_log(_security_log)


@app.get("/api/security/recent")
@guard(Require.staff())
async def security_recent(request):
    """Recent security events (last 50)."""
    if _security_log is None:
        raise HTTPException(503, "Security log not initialized")
    events = await _security_log.get_recent(limit=50)
    return Response.json({"events": events, "count": len(events)})


@app.get("/api/security/failed-logins")
@guard(Require.staff())
async def security_failed_logins(request):
    """Failed sign-in attempts in the last hour."""
    if _security_log is None:
        raise HTTPException(503, "Security log not initialized")
    events = await _security_log.get_by_event(SecurityEvent.LOGIN_FAILED, since_hours=1)
    count = await _security_log.count_by_event(
        SecurityEvent.LOGIN_FAILED, since_hours=1
    )
    return Response.json({"events": events, "count": count})


app.mount_health()


if __name__ == "__main__":
    app.run()
