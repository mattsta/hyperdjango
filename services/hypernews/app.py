"""
HyperNews — a HackerNews/Reddit clone built with HyperDjango.

Demonstrates:
- HyperApp with native Zig server, templates, static files
- Model definitions with SlugField, foreign keys
- Platform accounts (hyper_users): PermissionChecker.create_user/authenticate,
  the default SessionAuth + TokenEngine, change_password, RBAC staff role
- Community profile (Member) keyed by the account id, with a moderation
  status timeline enforced by Require.not_banned() / Require.not_muted()
- HTMX-powered voting, commenting, reply forms
- HyperAdmin with custom actions (ban, mute, delete spam)
- CSRF protection, rate limiting, security headers
- Threaded comments with depth tracking
- Karma system via signals
- Background spam detection task
"""

import contextlib
import enum
import re
import sys as _sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from hyperdjango import BaseModel as ValidatedModel
from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import Action
from hyperdjango.audit import EntityRef
from hyperdjango.auth import (
    CurrentPasswordIncorrect,
    KeptSession,
    PasswordAttemptsBlocked,
    PasswordValidationError,
    change_password,
)
from hyperdjango.auth.permissions import PermissionChecker
from hyperdjango.auth.profiles import profile_inlines
from hyperdjango.auth.sessions import (
    SessionAuth,
    build_session_data,
)
from hyperdjango.auth.signin import (
    AccountTemplates,
    RegisterBody,
    SessionData,
    mount_account_routes,
)
from hyperdjango.auth.user import User, normalize_username
from hyperdjango.body import QueryParams, read_body
from hyperdjango.cache import LocMemCache
from hyperdjango.clock import utc_now
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.context_processors import TemplateContext
from hyperdjango.counters import counter_drift
from hyperdjango.database import Database, get_db
from hyperdjango.db.pgzig_connection import IntegrityError
from hyperdjango.emailaddr import EMAIL_MAX_LENGTH, EMAIL_PATTERN
from hyperdjango.enums import Enum
from hyperdjango.expressions import Count, Exists, F, OuterRef, Q, Sum
from hyperdjango.guard import Require, guard
from hyperdjango.htmx import is_htmx, vary_on_htmx
from hyperdjango.humanize import naturaltime
from hyperdjango.jobs.queue import JobQueue
from hyperdjango.locks import locked_key
from hyperdjango.logging import logger
from hyperdjango.models import row_id_ceiling
from hyperdjango.notifications import (
    Notification,
    NotificationKind,
    inbox_page,
    install_notifications,
    mark_all_read,
    notify,
    register_kind,
    unread_count,
)
from hyperdjango.openapi import mount_docs
from hyperdjango.paginator import KeysetPage, keyset_page
from hyperdjango.security import SecurityLog, set_security_log
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.slugs import SlugError, slugify
from hyperdjango.syndication import Feed, feed_view
from hyperdjango.telemetry import configure_from_settings
from hyperdjango.timeline import (
    EscalationEngine,
    EscalationRule,
    active_status,
    get_timeline,
)
from hyperdjango.timeline_admin import make_timeline_actions, register_timeline_admin
from hyperdjango.types import JSONValue
from hyperdjango.validation.core.fields import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack

from .config import HyperNewsSiteConfig, load_hypernews_config
from .models import (
    AdminMessage,
    AutomodAction,
    AutomodRule,
    AutomodTrigger,
    Award,
    AwardType,
    Bookmark,
    Comment,
    Forum,
    ForumMember,
    ForumRole,
    Member,
    Poll,
    PollOption,
    PollType,
    PollVote,
    Post,
    PostRevision,
    PostState,
    ReportState,
    Sequence,
    SequenceEntry,
    SpamReport,
    UserFlair,
    Vote,
)
from .schedule import declare_schedules, reconcile_forum_counts
from .voting import (
    VOTE_RATE_LIMIT,
    VOTE_RATE_WINDOW,
    AgreementVote,
    ModAction,
    ModNote,
    TargetType,
    Visibility,
    apply_content_tag,
    check_downvote_permission,
    check_rapid_fire,
    check_self_vote,
    detect_voting_rings,
    get_vote_weight,
    query_centrality_leaders,
    query_communities,
    query_domain_authority,
    query_user_affinity,
    record_vote_event,
    refresh_hot_scores,
    run_graph_analytics,
)

# ---------------------------------------------------------------------------
# Validated input schemas (Pydantic v2-compatible BaseModel)
# ---------------------------------------------------------------------------


#: An account's email is empty or an address by the platform's one rule
#: (hyperdjango.emailaddr) — the same the hyper_users CHECK enforces — so a
#: form states it and the page answers a bad address instead of the database.
EMAIL_OR_NONE = r"\A\Z|" + EMAIL_PATTERN

#: The largest id each table's key holds. An id an input names is bounded by
#: the table it names, so a larger one is the 400 naming the field rather than
#: an "out of range" bind error when it reaches PostgreSQL.
_POST_ID_MAX = row_id_ceiling(Post)
_COMMENT_ID_MAX = row_id_ceiling(Comment)
_USER_ID_MAX = row_id_ceiling(User)
_POLL_OPTION_ID_MAX = row_id_ceiling(PollOption)


class AutomodConditionSchema(ValidatedModel):
    """Schema for automod rule conditions. Auto-validates types and rejects unknown keys."""

    model_config = {"extra": "forbid"}

    min_karma: int | None = None
    contains_words: list[str] | None = None
    link_count_gt: int | None = None


class CreateForumSchema(ValidatedModel):
    """POST /forums/create — forum name, title, description, rules."""

    name: str = VField(
        min_length=1,
        max_length=30,
        pattern=r"^[a-z0-9_-]+$",
        strip_whitespace=True,
        to_lower=True,
    )
    title: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    description: str = VField(default="", max_length=2000, strip_whitespace=True)
    rules: str = VField(default="", max_length=5000, strip_whitespace=True)


class ForumEditSchema(ValidatedModel):
    """POST /f/{name}/edit — forum settings update."""

    title: str = VField(min_length=1, max_length=100, strip_whitespace=True)
    description: str = VField(default="", max_length=2000, strip_whitespace=True)
    rules: str = VField(default="", max_length=5000, strip_whitespace=True)
    is_public: str = VField(default="")  # "on" or empty from checkbox
    is_archived: str = VField(default="")
    is_locked: str = VField(default="")
    is_hidden: str = VField(default="")


class SubmitPostSchema(ValidatedModel):
    """POST /submit — global post submission with optional forum."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    url: str = VField(default="", max_length=2000, strip_whitespace=True)
    text: str = VField(default="", max_length=10000, strip_whitespace=True)
    forum: str = VField(default="", strip_whitespace=True)


class ForumSubmitPostSchema(ValidatedModel):
    """POST /f/{name}/submit — post submission within a forum."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    url: str = VField(default="", max_length=2000, strip_whitespace=True)
    text: str = VField(default="", max_length=10000, strip_whitespace=True)


class CommentSchema(ValidatedModel):
    """POST /comment — add comment to a post."""

    post_id: int = VField(ge=1, le=_POST_ID_MAX)
    parent_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    text: str = VField(min_length=1, max_length=5000, strip_whitespace=True)


class ReplyFormQuery(QueryParams):
    """GET /reply-form — the post and comment a reply is to; they are echoed
    into the form, so only ids are taken."""

    post_id: int = VField(ge=1, le=_POST_ID_MAX)
    parent_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)


class VoteSchema(ValidatedModel):
    """POST /vote — upvote/downvote."""

    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    direction: str = VField(default="up", pattern=r"^(up|down)$")


class BookmarkSchema(ValidatedModel):
    """POST /bookmark — toggle bookmark."""

    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)


class ReportSchema(ValidatedModel):
    """POST /report — report spam/inappropriate content."""

    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    reason: str = VField(default="", max_length=500, strip_whitespace=True)


class EditPostSchema(ValidatedModel):
    """POST /post/{pid}/edit — edit a published post."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    text: str = VField(default="", max_length=10000, strip_whitespace=True)
    edit_reason: str = VField(default="", max_length=200, strip_whitespace=True)


class DraftSchema(ValidatedModel):
    """POST /draft — save a post as draft."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    text: str = VField(default="", max_length=10000, strip_whitespace=True)
    forum: str = VField(default="", strip_whitespace=True)


class PollCreateSchema(ValidatedModel):
    """POST /post/{pid}/poll/create — attach a poll to a post."""

    question: str = VField(min_length=1, max_length=500, strip_whitespace=True)
    poll_type: str = VField(
        default="single_choice", pattern=r"^(single_choice|multiple_choice)$"
    )
    options: str = VField(min_length=1, strip_whitespace=True)  # newline-separated


class CrosspostSchema(ValidatedModel):
    """POST /post/{pid}/crosspost — crosspost to another forum."""

    forum: str = VField(min_length=1, strip_whitespace=True)


class FlairSchema(ValidatedModel):
    """POST /f/{name}/flair — set user flair."""

    username: str = VField(default="", max_length=30, strip_whitespace=True)
    flair_text: str = VField(default="", max_length=50, strip_whitespace=True)
    css_class: str = VField(default="custom", max_length=20, strip_whitespace=True)


class AwardSchema(ValidatedModel):
    """POST /award — give an award to a post or comment."""

    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    award_type: str = VField(
        default="insightful", pattern=r"^(insightful|well_written|helpful|funny)$"
    )


class SequenceCreateSchema(ValidatedModel):
    """POST /sequences — create a new sequence."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    description: str = VField(default="", max_length=2000, strip_whitespace=True)


class AutomodCreateSchema(ValidatedModel):
    """POST /f/{name}/automod — create an automod rule."""

    trigger: str = VField(pattern=r"^(new_post|new_comment|report_threshold)$")
    action: str = VField(pattern=r"^(remove|flag|notify_mods)$")
    condition: str = VField(default="{}")


class AccountSchema(ValidatedModel):
    """POST /account — update account settings."""

    display_name: str = VField(default="", max_length=60, strip_whitespace=True)
    bio: str = VField(default="", max_length=500, strip_whitespace=True)
    email: str = VField(
        default="",
        max_length=EMAIL_MAX_LENGTH,
        pattern=EMAIL_OR_NONE,
        strip_whitespace=True,
    )
    current_password: str = VField(default="")
    new_password: str = VField(default="")


class ProfileSettingsSchema(ValidatedModel):
    """POST /settings/profile — update extended profile."""

    display_name: str = VField(default="", max_length=60, strip_whitespace=True)
    bio: str = VField(default="", max_length=500, strip_whitespace=True)
    email: str = VField(
        default="",
        max_length=EMAIL_MAX_LENGTH,
        pattern=EMAIL_OR_NONE,
        strip_whitespace=True,
    )
    website: str = VField(default="", max_length=500, strip_whitespace=True)
    location: str = VField(default="", max_length=100, strip_whitespace=True)
    avatar_url: str = VField(default="", max_length=500, strip_whitespace=True)
    github_username: str = VField(default="", max_length=40, strip_whitespace=True)


class ModAppointSchema(ValidatedModel):
    """POST /f/{name}/mod/appoint, /mod/remove, /mod/transfer — username target."""

    username: str = VField(min_length=1, max_length=30, strip_whitespace=True)


class ModNoteSchema(ValidatedModel):
    """POST /mod/note — add a moderator note."""

    target_user_id: int = VField(default=0, ge=0, le=_USER_ID_MAX)
    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    note: str = VField(min_length=1, max_length=2000, strip_whitespace=True)
    visibility: str = VField(default="mod_only")


class AgreeVoteSchema(ValidatedModel):
    """POST /agree — agree/disagree meta-vote."""

    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    direction: str = VField(default="agree", pattern=r"^(agree|disagree)$")


class TagSchema(ValidatedModel):
    """POST /tag — apply content tag."""

    post_id: int = VField(default=0, ge=0, le=_POST_ID_MAX)
    comment_id: int = VField(default=0, ge=0, le=_COMMENT_ID_MAX)
    tag: str = VField(min_length=1, strip_whitespace=True)


class PollVoteSchema(ValidatedModel):
    """POST /poll/{poll_id}/vote — vote on a poll option."""

    option_id: int = VField(ge=1, le=_POLL_OPTION_ID_MAX)


class SequenceAddSchema(ValidatedModel):
    """POST /sequence/{seq_id}/add and /remove — post ID for sequence ops."""

    pid: str = VField(min_length=1, strip_whitespace=True)


class MessageSchema(ValidatedModel):
    """POST /messages/send — send a direct message."""

    to_username: str = VField(min_length=1, strip_whitespace=True)
    subject: str = VField(min_length=1, max_length=200, strip_whitespace=True)
    body: str = VField(min_length=1, max_length=2000, strip_whitespace=True)


# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

_APP_DIR = Path(__file__).resolve().parent

_DEBUG = get_setting("DEBUG")

_site_config = load_hypernews_config()

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("hypernews")

app = HyperApp(
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    static=str(_APP_DIR / "static"),
    debug=_DEBUG,
    secret_key=get_setting("SECRET_KEY"),
    site_config=_site_config,
)

# --- Native telemetry (v0.15.1) -----------------------------------------------
# On, sampling everything, in DEBUG; in production set HYPER_TELEMETRY_ENABLED=1.
_telemetry = configure_from_settings(app, debug_defaults=True)
if _telemetry is not None and _telemetry.prometheus_sink is not None:
    app.mount_metrics(_telemetry.prometheus_sink.handler)

# Middleware stack (outermost first)
# The platform's session: accounts are hyper_users rows, and a session carries
# the account's RBAC roles (``staff`` among them), rebuilt by the framework
# whenever an authorization change or password change says it must be.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    csp="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:",
    # RATE_LIMIT_REQUESTS per RATE_LIMIT_WINDOW_SECONDS per caller; LOAD_TEST bypasses it.
    rate_limit=True,
)

# The platform notifications: an in-app inbox (the site has no sockets and
# sends no mail), rendered at /inbox, with the JSON routes and each member's
# per-kind preferences under /notifications.
install_notifications(app)


# ---------------------------------------------------------------------------
# Startup — escalation rules and the ranking refresh
# ---------------------------------------------------------------------------


# ── Escalation Engine ─────────────────────────────────────────────────────
# Auto-applies consequences when moderation events accumulate.
# Wired to the status_changed signal — fires after each set_status().

_escalation = EscalationEngine()
_esc = _site_config.escalation

# N warnings → auto-mute (configurable via EscalationConfig)
_escalation.add_rule(
    "user",
    EscalationRule(
        trigger_status="warned",
        threshold=_esc.warn_to_mute_threshold,
        window=timedelta(days=_esc.warn_to_mute_window_days),
        consequence_category="moderation",
        consequence_status="muted",
        consequence_expires_in=timedelta(days=_esc.mute_duration_days),
        consequence_reason=f"Auto-muted: {_esc.warn_to_mute_threshold} warnings accumulated",
    ),
)

# N mutes within window → auto-ban (configurable via EscalationConfig)
_escalation.add_rule(
    "user",
    EscalationRule(
        trigger_status="muted",
        threshold=_esc.mute_to_ban_threshold,
        window=timedelta(days=_esc.mute_to_ban_window_days),
        consequence_category="moderation",
        consequence_status="banned",
        consequence_reason=f"Auto-banned: {_esc.mute_to_ban_threshold} mutes within {_esc.mute_to_ban_window_days} days",
    ),
)


#: Ranking refresh, ring detection, counter reconciliation, graph analytics and
#: vote-event retention: schedules on this job queue, each fired once per tick
#: across every server process (readiness under the queue's own name and its
#: halves, ``hypernews.maintenance.workers`` / ``.housekeeping``).
_maintenance = JobQueue(app.db, name="hypernews.maintenance", workers=1)
declare_schedules(_maintenance)
_maintenance.install(app)


@app.on_startup
async def _startup():
    db = get_db()
    # The security audit trail (hyper_security_log, created by hyper setup from
    # its model): failed logins, rate-limit hits, CSRF violations, guard
    # denials, vote bursts and detected voting rings all land here.
    set_security_log(SecurityLog(db))
    _escalation.connect()
    await refresh_hot_scores(db)


@app.on_shutdown
async def _shutdown():
    # The maintenance queue is stopped by the platform's shutdown sequence
    # (shutdown_tasks); what is ours to undo is below.
    _escalation.disconnect()
    set_security_log(None)


# ---------------------------------------------------------------------------
# Cache — front page post lists cached for 10s, invalidated on new posts/votes
# ---------------------------------------------------------------------------

_cache = LocMemCache(max_size=256)
# The service's own cache lives as long as the process: pinned, and each
# thread keeps a front of the keys it reads (LocMemCache.pin_process_lifetime).
_cache.pin_process_lifetime()

# ---------------------------------------------------------------------------
# Admin setup
# ---------------------------------------------------------------------------

admin = HyperAdmin(app, prefix="/admin", title=f"{_site_config.name} Admin")


async def mark_spam_reviewed(config, request, selected_ids):
    """Mark spam reports as reviewed."""
    for sid in selected_ids:
        await SpamReport.objects.filter(id=int(sid)).update(
            state=ReportState.REVIEWED.value
        )
    return f"Marked {len(selected_ids)} report(s) as reviewed"


async def delete_spam_posts(config, request, selected_ids):
    """Delete (soft) the posts flagged as spam; each forum's post count
    follows the soft delete."""
    for sid in selected_ids:
        report = await SpamReport.objects.filter(id=int(sid)).first()
        if report and report.post_id:
            await Post.objects.filter(id=report.post_id).delete()
        await SpamReport.objects.filter(id=int(sid)).update(
            state=ReportState.ACTIONED.value
        )
    return f"Deleted {len(selected_ids)} spam post(s)"


admin.register(
    Post,
    list_display=[
        "id",
        "title",
        "author_id",
        "score",
        "comment_count",
        "created_at",
    ],
    search_fields=["title"],
    list_filter=["is_ask", "is_show"],
    # The tallies are counters the database keeps (Meta.counters).
    readonly_fields=[
        "id",
        "slug",
        "score",
        "comment_count",
        "upvotes",
        "downvotes",
        "agree_count",
        "disagree_count",
        "created_at",
    ],
)

admin.register(
    Comment,
    list_display=[
        "id",
        "post_id",
        "author_id",
        "depth",
        "score",
        "created_at",
    ],
    search_fields=["text"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    Vote,
    list_display=["id", "user_id", "post_id", "comment_id", "value", "created_at"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    AdminMessage,
    list_display=[
        "id",
        "from_user_id",
        "to_user_id",
        "subject",
        "is_read",
        "created_at",
    ],
    search_fields=["subject", "body"],
    list_filter=["is_read"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    SpamReport,
    list_display=["id", "reporter_id", "post_id", "comment_id", "state", "created_at"],
    search_fields=["reason"],
    list_filter=["state"],
    readonly_fields=["id", "created_at"],
    actions=[
        Action(
            name="mark_reviewed", label="Mark as reviewed", handler=mark_spam_reviewed
        ),
        Action(
            name="delete_spam",
            label="Delete spam posts",
            handler=delete_spam_posts,
            confirm=True,
        ),
    ],
)

admin.register(
    Forum,
    list_display=[
        "id",
        "name",
        "title",
        "is_public",
        "subscriber_count",
        "post_count",
        "created_at",
    ],
    search_fields=["name", "title", "description"],
    list_filter=["is_public"],
    readonly_fields=["id", "subscriber_count", "post_count", "created_at"],
)

admin.register(
    ForumMember,
    list_display=["id", "forum_id", "user_id", "role", "joined_at"],
    list_filter=["role"],
    readonly_fields=["id", "joined_at"],
)

admin.register(
    Bookmark,
    list_display=["id", "user_id", "post_id", "comment_id", "created_at"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    Notification,
    list_display=[
        "id",
        "recipient_id",
        "kind",
        "actor_id",
        "message",
        "read_at",
        "created_at",
    ],
    list_filter=["kind"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    PostRevision,
    list_display=["id", "post_id", "edited_by", "edit_reason", "created_at"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    Poll,
    list_display=["id", "post_id", "question", "poll_type", "created_at"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    UserFlair,
    list_display=["id", "user_id", "forum_id", "text", "css_class", "assigned_by"],
    readonly_fields=["id"],
)

admin.register(
    Award,
    list_display=["id", "post_id", "comment_id", "user_id", "award_type", "created_at"],
    list_filter=["award_type"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    Sequence,
    list_display=["id", "title", "author_id", "is_public", "created_at"],
    search_fields=["title"],
    readonly_fields=["id", "created_at"],
)

admin.register(
    AutomodRule,
    list_display=["id", "forum_id", "trigger", "action", "is_active", "created_at"],
    list_filter=["trigger", "action", "is_active"],
    readonly_fields=["id", "created_at"],
)

# Register StatusEvent list page + timeline admin actions
register_timeline_admin(admin)

# Register RBAC self-management (users, groups, permissions, audit, policy).
# A person is managed on the platform's one user page: the account (username,
# email, password, active flag, roles), the community record, and moderation.
admin.register_auth_models(
    # The account's community record: the registered profile (Member), one
    # row per account, not deleted from here.
    user_inlines=profile_inlines(),
    # Moderation is the platform's timeline, keyed by the account id: each
    # action records who/when/why as an event with the acting administrator
    # as its actor, and Require.not_banned() / not_muted() read it.
    user_actions=make_timeline_actions(
        Member, "moderation", ["warned", "banned", "muted"]
    ),
)

# Register rate limit rule management
admin.register_ratelimit_models()

# Register cache monitoring dashboard
admin.register_cache_dashboard()


# ---------------------------------------------------------------------------
# Limits (input lengths are the schemas' field declarations above)
# ---------------------------------------------------------------------------

MAX_COMMENT_DEPTH = 10
POSTS_PER_PAGE = 30

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def title_slug(title: str, fallback: str) -> str:
    """A post's slug from its title, by the platform's one slug rule
    (:func:`hyperdjango.slugs.slugify`: accents folded, cut at a word). A
    title it cannot slug without deleting letters -- a non-Latin script --
    gets ``fallback``; the post's identity is its id, not its slug."""
    try:
        return slugify(title, transliterate=True, truncate=True)
    except SlugError:
        return fallback


def domain_from_url(url):
    """Extract display domain from URL."""
    if not url:
        return ""
    parsed = urlparse(url)
    domain = parsed.netloc
    domain = domain.removeprefix("www.")
    return domain


# ---------------------------------------------------------------------------
# Guard requirements: who may act
# ---------------------------------------------------------------------------


async def _resolve_member(request, ctx) -> Member:
    """The acting account's community record, as ``request.guard.member``.

    Banned and muted accounts never reach here: the platform's
    ``Require.not_banned()`` / ``Require.not_muted()`` ahead of it in the
    chain read the moderation timeline :class:`Member` declares, keyed by the
    same account id.
    """
    return await Member.for_account(request.user.id)


# Reusable requirement chains — declared once, used across all routes.
REQUIRE_LOGIN = (Require.authenticated(redirect_url="/login"),)
REQUIRE_ACTIVE = (
    Require.authenticated(redirect_url="/login"),
    Require.not_banned(),
    Require.not_muted(),
    Require.resource("member", resolver=_resolve_member),
)


def get_uid(request) -> int:
    """Extract authenticated user ID from request session.

    Returns 0 if not authenticated. Use in routes behind @guard(*REQUIRE_LOGIN)
    or @guard(*REQUIRE_ACTIVE) where authentication is guaranteed.
    """
    return (request.user.id or 0) if request.user is not None else 0


def get_uid_or_none(request) -> int | None:
    """Extract user ID, returning None for anonymous users.

    Use in routes that serve both anonymous and authenticated users
    (e.g., viewing content where membership checks are optional).
    """
    return request.user.id if request.user is not None else None


def is_site_staff(request) -> bool:
    """Whether the caller holds the platform ``staff`` role.

    Read from the session's RBAC groups, which the platform rebuilds when a
    role is granted or revoked — so a revocation takes effect on the next
    request, with no query here.
    """
    return request.user is not None and request.user.in_group("staff")


async def account_named(username: str) -> User | None:
    """The platform account with this username (canonical form), or None.

    The platform stores usernames NFKC-normalized; a lookup canonicalizes
    its key the same way so every spelling of one name reaches one account.
    """
    return await User.objects.filter(username=normalize_username(username)).first()


async def usernames_of(user_ids: list[int | None]) -> dict[int, str]:
    """Account id -> username for every id given (None and unknown ids omitted)."""
    wanted = list({uid for uid in user_ids if uid})
    if not wanted:
        return {}
    rows = await User.objects.filter(id__in=wanted).values("id", "username").all()
    return {row["id"]: row["username"] for row in rows}


async def _member_or_blank(user_id: int) -> Member:
    """An account's member record for display, never written by a read.

    An account that has not acted here yet has no record; it reads as the
    record's defaults rather than creating one on a page view.
    """
    member = await Member.objects.filter(id=user_id).first()
    return member if member is not None else Member(id=user_id)


#: The site's stylesheet variables: built once, the site config lives for the
#: process.
SITE_CSS = (
    _site_config.theme.to_css_vars()
    + f"\n:root {{ --font-family: {_site_config.font_family};"
    + f" --base-font-size: {_site_config.base_font_size}; }}"
)


@app.context_processor
def _site_context(request) -> dict[str, HyperNewsSiteConfig | str]:
    """What every page shows of the site: its configuration and stylesheet."""
    return {"site": _site_config, "site_css": SITE_CSS}


def build_context(request, **extra) -> TemplateContext:
    """A page's context: the platform's context processors (the signed-in
    user, ``is_staff`` from the RBAC groups, the CSRF token, flash messages)
    and this site's (``site``, ``site_css``), under the page's own names."""
    return app.template_context(request, extra)


# ---------------------------------------------------------------------------
# Helpers: Forum context
# ---------------------------------------------------------------------------

FORUMS_PER_PAGE = 30
MIN_KARMA_TO_CREATE_FORUM = 50

_MOD_ROLES = frozenset({ForumRole.MODERATOR.value, ForumRole.ADMIN.value})


def _normalize_role(role) -> str:
    """Normalize ForumRole enum or string to string value."""
    return role.value if isinstance(role, ForumRole) else role


def _normalize_state(state) -> str:
    """Normalize PostState enum or string to string value."""
    return state.value if isinstance(state, PostState) else (state or "published")


async def get_forum_by_name(name: str) -> Forum | None:
    """Fetch a forum by its URL slug name."""
    return await Forum.objects.filter(name=name).first()


def _listed_forums():
    """Public forums not hidden right now — the forum directory's rows."""
    return Forum.objects.filter(is_public=True).exclude(
        active_status("forum", "hidden")
    )


async def _visible_forum_ids(uid: int | None) -> frozenset[int]:
    """The forums this user may read: the listed ones, and their own.

    Cached for 30s per user to avoid per-request ORM queries. A hidden forum
    is left out of the listed ones but still included for its members, so
    moderators and members keep seeing their own spaces. Front-page posts in
    no forum are visible to everyone and are not named here — see
    :func:`_visible_posts`.
    """
    cache_key = f"_visible:{uid or 0}"
    cached = _cache.get(cache_key)
    if cached is not None:
        return cached
    ids = {row["id"] for row in await _listed_forums().values("id").all()}
    if uid:
        memberships = await ForumMember.objects.filter(user_id=int(uid)).all()
        ids |= {m.forum_id for m in memberships}
    visible = frozenset(ids)
    _cache.set(cache_key, visible, ttl=30)
    return visible


def _visible_posts(visible: frozenset[int]) -> Q:
    """The posts in a visible forum, or in no forum (the front page)."""
    return Q(forum_id__in=list(visible)) | Q(forum_id__isnull=True)


async def get_membership(user_id: int, forum_id: int) -> tuple[bool, bool]:
    """Check membership and mod status in a single query.

    Returns (is_member, is_mod).
    """
    member = await ForumMember.objects.filter(
        forum_id=forum_id, user_id=user_id
    ).first()
    if not member:
        return False, False
    return True, _normalize_role(member.role) in _MOD_ROLES


async def _forum_to_dict(forum: Forum) -> dict[str, object]:
    """Convert Forum model to template-safe dict with timeline-derived statuses."""
    d = forum.to_dict()
    # Add computed timeline statuses (not stored as columns)
    d["is_archived"] = await forum.has_status("archive", "archived")
    d["is_locked"] = await forum.has_status("lock", "locked")
    d["is_hidden"] = await forum.has_status("visibility", "hidden")
    return d


# ---------------------------------------------------------------------------
# Purpose-based access control: resolve_forum / resolve_post
# ---------------------------------------------------------------------------


class ForumIntent(Enum):
    """What the caller intends to do with the forum.

    Each intent implies a set of access checks — the resolver enforces all
    of them in one call, eliminating scattered manual is_archived/is_locked checks.
    """

    READ = "read"  # View forum, list posts
    WRITE_POST = "write_post"  # Submit or crosspost (rejects archived+locked)
    WRITE_COMMENT = "write_comment"  # Add comment (rejects archived+locked)
    MODERATE = "moderate"  # Pin, flair others, etc. (requires mod/admin)
    ADMIN = "admin"  # Settings, automod, member management


@dataclass
class ForumAccess:
    """Result of resolving and validating forum access by intent."""

    forum: Forum
    is_member: bool
    is_mod: bool
    membership: ForumMember | None  # None if not a member


_WRITE_INTENTS = frozenset({ForumIntent.WRITE_POST, ForumIntent.WRITE_COMMENT})


async def resolve_forum(request, forum_name: str, intent: ForumIntent) -> ForumAccess:
    """Fetch a forum and enforce intent-specific access control.

    Centralizes the scattered pattern of get_forum_by_name → null check →
    require_public_or_member → is_archived → is_locked → require_forum_admin
    into ONE call with intent-driven checks.

    Intent rules:
        READ:          public/member check, reject hidden (unless member)
        WRITE_POST:    READ + reject archived + reject locked
        WRITE_COMMENT: READ + reject archived + reject locked
        MODERATE:      READ + require mod/admin role
        ADMIN:         READ + require admin role or site staff

    Returns ForumAccess with validated forum and membership info.
    Raises HTTPException on any access violation.
    """
    forum = await get_forum_by_name(forum_name)
    if not forum:
        raise HTTPException(404, "Forum not found")

    # Resolve membership in one query
    uid = get_uid_or_none(request)
    is_member = False
    is_mod = False
    membership = None

    if uid:
        member = await ForumMember.objects.filter(
            forum_id=forum.id, user_id=uid
        ).first()
        if member:
            is_member = True
            membership = member
            role = _normalize_role(member.role)
            is_mod = role in _MOD_ROLES

    # Hidden forum — only members can see it
    if await forum.has_status("visibility", "hidden") and not is_member:
        raise HTTPException(404, "Forum not found")

    # Private forum — require membership for all intents
    if not forum.is_public and not is_member:
        raise HTTPException(403, "This forum is private")

    # Write intents — reject archived and locked
    if intent in _WRITE_INTENTS:
        if await forum.has_status("archive", "archived"):
            raise HTTPException(403, "This forum is archived")
        if await forum.has_status("lock", "locked"):
            raise HTTPException(403, "This forum is not accepting new posts")

    # Moderate — require mod or admin role (or site staff)
    if intent == ForumIntent.MODERATE:
        if not is_mod and not is_site_staff(request):
            raise HTTPException(403, "Moderator access required")

    # Admin — require admin role or site staff
    if intent == ForumIntent.ADMIN:
        is_admin = (
            membership and _normalize_role(membership.role) == ForumRole.ADMIN.value
        )
        if not is_admin and not is_site_staff(request):
            raise HTTPException(403, "Only forum admins can perform this action")

    return ForumAccess(forum, is_member, is_mod, membership)


# Guard-compatible resolver factories for each intent.
# resolve_forum() already raises HTTPException, which the guard passes through.
def _make_forum_resolver(intent: ForumIntent):
    """Create a guard resource resolver for a specific forum intent."""

    async def resolver(request, ctx, forum_name):
        return await resolve_forum(request, forum_name, intent)

    return resolver


_resolve_forum_read = _make_forum_resolver(ForumIntent.READ)
_resolve_forum_write = _make_forum_resolver(ForumIntent.WRITE_POST)
_resolve_forum_write_comment = _make_forum_resolver(ForumIntent.WRITE_COMMENT)
_resolve_forum_moderate = _make_forum_resolver(ForumIntent.MODERATE)
_resolve_forum_admin = _make_forum_resolver(ForumIntent.ADMIN)


@dataclass
class PostAccess:
    """Result of resolving and validating a post by its external PID.

    Centralizes: decode PID → fetch post → check deleted → check draft visibility →
    check forum exists → check forum state → check private membership.
    Every route that operates on a post by PID uses this instead of duplicating checks.
    """

    post: Post
    forum: Forum | None  # None for a front-page post (forum_id None)


async def resolve_post(
    request,
    pid: str,
    *,
    require_author: bool = False,
    require_published: bool = False,
    require_not_archived: bool = False,
    require_not_locked: bool = False,
) -> PostAccess:
    """Resolve an external post ID with full access control.

    Args:
        pid: External (HMAC-signed) post ID from URL path.
        require_author: If True, caller must be the post author (or staff).
        require_published: If True, reject draft posts unless caller is author.
        require_not_archived: If True, reject if forum is archived (for edits).
        require_not_locked: If True, reject if forum is locked (for new content).

    Returns PostAccess with validated post and optional forum.
    Raises HTTPException on any access violation.
    """
    try:
        post_id = Post.decode_external_id(pid)
    except ValueError:
        raise HTTPException(404, "Post not found")

    post = await Post.objects.filter(id=post_id).first()
    if not post:
        raise HTTPException(404, "Post not found")

    # Draft visibility — only author can see their own drafts
    post_state = _normalize_state(post.state)
    if post_state == "draft":
        uid = get_uid_or_none(request)
        if uid != post.author_id:
            raise HTTPException(404, "Post not found")
    elif require_published and post_state != "published":
        raise HTTPException(400, "Post is not published")

    # Forum access — exists, private membership, writable state
    forum = None
    if post.forum_id:
        forum = await Forum.objects.filter(id=post.forum_id).first()
        if not forum:
            raise HTTPException(404, "Post not found")
        # Inline private forum check (can't use resolve_forum since we have forum by ID)
        if not forum.is_public:
            uid_check = get_uid_or_none(request)
            if not uid_check:
                raise HTTPException(403, "This forum is private")
            is_member, _ = await get_membership(uid_check, forum.id)
            if not is_member:
                raise HTTPException(403, "This forum is private")
        if require_not_archived and await forum.has_status("archive", "archived"):
            raise HTTPException(403, "This forum is archived")
        if require_not_locked and await forum.has_status("lock", "locked"):
            raise HTTPException(403, "This forum is locked")

    # Author check
    if require_author:
        uid = get_uid_or_none(request)
        if uid != post.author_id and not is_site_staff(request):
            raise HTTPException(403, "You can only modify your own posts")

    return PostAccess(post, forum)


def _make_post_resolver(**flags):
    """Create a guard resource resolver for resolve_post with specific flags."""

    async def resolver(request, ctx, pid):
        return await resolve_post(request, pid, **flags)

    return resolver


# Common post resolver variants
_resolve_post_view = _make_post_resolver()
_resolve_post_author = _make_post_resolver(require_author=True)
_resolve_post_edit = _make_post_resolver(
    require_author=True, require_not_archived=True, require_not_locked=True
)
_resolve_post_publish = _make_post_resolver(
    require_author=True, require_published=False
)
_resolve_post_published = _make_post_resolver(require_published=True)
_resolve_post_author_not_archived = _make_post_resolver(
    require_author=True, require_not_archived=True
)


async def require_target_forum_access(
    request, post_id: int | None = None, comment_id: int | None = None
) -> int | None:
    """Verify the caller can access the forum that a post or comment belongs to.

    Used by all write operations (vote, comment, report, tag, agree) that
    accept a raw post_id/comment_id, to prevent actions on private forum
    content. Deleted content is not found. Returns the forum id, or None for
    a front-page post (or when no target is named).
    """
    if comment_id:
        comment = await Comment.objects.filter(id=comment_id).first()
        if comment is None:
            raise HTTPException(404, "Content not found")
        post_id = comment.post_id
    if not post_id:
        return None
    post = await Post.objects.filter(id=post_id).join_related(forum="forum_id").first()
    if post is None:
        raise HTTPException(404, "Content not found")
    if post.forum_id is None:
        return None  # Front-page post — no forum restriction
    forum_id = post.forum_id
    if post.forum.is_public:
        return forum_id  # Public forum — no membership needed
    # Private forum — must be a member
    uid = get_uid_or_none(request)
    if not uid:
        raise HTTPException(403, "This content is in a private forum")
    is_member, _ = await get_membership(uid, forum_id)
    if not is_member:
        raise HTTPException(403, "This content is in a private forum")
    return forum_id


#: What a member is told about, each a platform notification kind: the inbox
#: at /inbox lists them, and /notifications/preferences lets a member turn a
#: kind off.
REPLY = register_kind(NotificationKind("hypernews.reply", "Replies to your comments"))
MENTION = register_kind(NotificationKind("hypernews.mention", "Mentions of you"))
AWARD = register_kind(
    NotificationKind("hypernews.award", "Awards given to your posts and comments")
)
AUTOMOD = register_kind(
    NotificationKind("hypernews.automod", "Automod alerts in forums you moderate")
)


def _about(post_id: int | None, comment_id: int | None) -> EntityRef:
    """The content a notification is about: the comment, else the post."""
    if comment_id is not None:
        return EntityRef("comment", comment_id)
    if post_id is None:
        raise ValueError("a content notification names a post or a comment")
    return EntityRef("post", post_id)


def _extract_mentions(text: str) -> list[str]:
    """Extract @username mentions from text. Returns list of unique usernames."""
    return list(dict.fromkeys(re.findall(r"@([a-zA-Z0-9_-]+)", text)))


async def _log_forum_action(
    moderator_id: int | None,
    forum_id: int,
    action: str,
    reason: str = "",
    target_user_id: int | None = None,
) -> None:
    """Write an auditable ModAction record for a forum-level operation.

    ``moderator_id`` None: automod took it, not an account.
    """
    await ModAction(
        moderator_id=moderator_id,
        forum_id=forum_id,
        action=action,
        reason=reason,
        target_user_id=target_user_id,
    ).save()


async def build_forum_context(request, forum: Forum, **extra):
    """Build template context with forum info included."""
    ctx = build_context(request)
    ctx["forum"] = await _forum_to_dict(forum)
    ctx.update(extra)
    return ctx


#: Each front-page / forum tab's order. keyset_page appends the id where an
#: ordering is not unique by itself, and binds a tab's cursors to its order.
_TAB_ORDERING: frozendict[str, tuple[str, ...]] = frozendict(
    {
        "hot": ("-hot_score", "-id"),
        "new": ("-created_at", "-id"),
        "ask": ("-created_at", "-id"),
        "top": ("-score", "-created_at", "-id"),
        "controversial": ("-controversy", "-id"),
        "rising": ("-velocity", "-id"),
    }
)


async def _posts_page(
    tab: str,
    cursor: str,
    per_page: int,
    forum_id: int | None = None,
    visible_forum_ids: frozenset[int] | None = None,
) -> KeysetPage[Post]:
    """One page of a tab's published, unpinned posts (keyset-paged).

    ``forum_id`` scopes it to one forum; otherwise ``visible_forum_ids``
    restricts the aggregate front page to the forums the reader may see (and
    the front-page posts in no forum).
    """
    qs = Post.objects.filter(state=PostState.PUBLISHED.value, is_pinned=False)
    if forum_id is not None:
        qs = qs.filter(forum_id=forum_id)
    elif visible_forum_ids is not None:
        qs = qs.filter(_visible_posts(visible_forum_ids))
    if tab == "ask":
        qs = qs.filter(is_ask=True)
    elif tab == "controversial":
        # At least two votes cast: upvotes + downvotes >= 2.
        qs = qs.filter(upvotes__gte=2 - F("downvotes"))
    elif tab == "rising":
        qs = qs.filter(created_at__gt=utc_now() - timedelta(hours=24))
    ordering = _TAB_ORDERING.get(tab, _TAB_ORDERING["hot"])
    return await keyset_page(qs, ordering=ordering, cursor=cursor, limit=per_page)


async def _post_list(posts: list[Post]) -> list[dict]:
    """Template-ready dicts for posts, with their authors' and forums' names
    fetched in one query each."""
    authors = await usernames_of([p.author_id for p in posts])
    forum_ids = list({p.forum_id for p in posts if p.forum_id is not None})
    forums: dict[int, str] = {}
    if forum_ids:
        forum_rows = await Forum.objects.filter(id__in=forum_ids).all()
        forums = {f.id: f.name for f in forum_rows}
    return [
        {
            "rank": i + 1,
            "id": p.id,
            "pid": p.get_external_id(),
            "title": p.title,
            "slug": p.slug,
            "url": p.url,
            "domain": domain_from_url(p.url),
            "score": p.score,
            "author": authors.get(p.author_id, "unknown"),
            "comment_count": p.comment_count,
            "time_ago": naturaltime(p.created_at),
            "is_ask": p.is_ask,
            "forum_name": forums.get(p.forum_id, "") if p.forum_id else "",
        }
        for i, p in enumerate(posts)
    ]


# ---------------------------------------------------------------------------
# Routes: Front page (aggregated from all public forums)
# ---------------------------------------------------------------------------


@app.get("/")
async def index(request):
    """Front page — aggregated posts from all public forums.

    Supports 6 tabs with HMAC-signed keyset cursor pagination.
    Cursor-based pagination is O(1) regardless of depth — no OFFSET scanning.
    """
    tab = request.GET.get("tab", "hot")
    cursor_param = request.GET.get("cursor", "")
    per_page = POSTS_PER_PAGE

    # Compute visible forums (public + user's memberships) for private isolation
    uid = get_uid_or_none(request)
    visible = await _visible_forum_ids(uid)

    # Cache per cursor+tab+user — 10s TTL. Keyed by user to respect private forum access.
    cache_key = f"index:{tab}:{cursor_param or 'first'}:u{uid or 0}"
    cached = _cache.get(cache_key)
    if cached is not None:
        post_list, next_cursor, prev_cursor = cached
    else:
        page = await _posts_page(tab, cursor_param, per_page, visible_forum_ids=visible)
        post_list = await _post_list(page.items)
        next_cursor, prev_cursor = page.next_cursor, page.prev_cursor
        _cache.set(cache_key, (post_list, next_cursor, prev_cursor), ttl=10)

    ctx = build_context(
        request,
        posts=post_list,
        tab=tab,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
    )
    return app.render("index.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Forum directory
# ---------------------------------------------------------------------------


@app.get("/forums")
async def forum_directory(request):
    """Browsable forum directory sorted by subscriber count or creation date."""
    sort = request.GET.get("sort", "popular")
    ordering = ("-created_at", "-id") if sort == "new" else ("-subscriber_count", "-id")
    page = await keyset_page(
        _listed_forums(),
        ordering=ordering,
        cursor=request.GET.get("cursor", ""),
        limit=FORUMS_PER_PAGE,
    )
    ctx = build_context(
        request,
        forums=[_forum_listing(f) for f in page.items],
        sort=sort,
        next_cursor=page.next_cursor,
    )
    return app.render("forums.html", ctx)


def _forum_listing(forum: Forum) -> dict[str, str | int]:
    """A forum as the directory and the forum search list it."""
    return {
        "id": forum.id,
        "name": forum.name,
        "title": forum.title,
        "description": forum.description[:200],
        "subscriber_count": forum.subscriber_count,
        "post_count": forum.post_count,
        "time_ago": naturaltime(forum.created_at),
    }


@app.get("/forums/create")
@guard(*REQUIRE_LOGIN)
async def create_forum_form(request):
    """Forum creation form (karma-gated)."""
    user = await Member.for_account(get_uid(request))
    if user.karma < MIN_KARMA_TO_CREATE_FORUM and not is_site_staff(request):
        ctx = build_context(
            request,
            error=f"You need at least {MIN_KARMA_TO_CREATE_FORUM} karma to create a forum (you have {user.karma})",
        )
        return app.render("create_forum.html", ctx, status=403)
    ctx = build_context(request)
    return app.render("create_forum.html", ctx)


@app.post("/forums/create")
@guard(*REQUIRE_ACTIVE, Require.rate("forum_create", 10, window_seconds=3600))
async def create_forum_handler(request):
    """Handle forum creation."""
    user = request.guard.member
    if user.karma < MIN_KARMA_TO_CREATE_FORUM and not is_site_staff(request):
        raise HTTPException(
            403, f"Need {MIN_KARMA_TO_CREATE_FORUM} karma to create forums"
        )

    try:
        data = await read_body(request, CreateForumSchema)
    except ValidationErrors as exc:
        ctx = build_context(request, errors=[str(e) for e in exc.errors])
        return app.render("create_forum.html", ctx, status=400)

    name = data.name
    title = data.title
    description = data.description
    rules = data.rules

    # Business logic: DB uniqueness check. `.exists()` uses
    # SELECT 1 ... LIMIT 1 and is cheaper than pulling the full row
    # just to check presence.
    if await Forum.objects.filter(name=name).exists():
        ctx = build_context(
            request,
            errors=["A forum with that name already exists"],
            name=name,
            title=title,
            description=description,
            rules=rules,
        )
        return app.render("create_forum.html", ctx, status=400)

    db = get_db()
    try:
        async with db.transaction():
            forum = Forum(
                name=name,
                title=title,
                description=description,
                rules=rules,
                created_by=user.id,
            )
            await forum.save()
            # Creator is auto-admin (and the forum's first subscriber: the
            # membership row is what subscriber_count counts)
            await ForumMember(
                forum_id=forum.id,
                user_id=user.id,
                role=ForumRole.ADMIN,
            ).save()
    except IntegrityError:
        # Race condition: another request created the same forum name
        ctx = build_context(
            request,
            errors=["A forum with that name already exists"],
            name=name,
            title=title,
            description=description,
            rules=rules,
        )
        return app.render("create_forum.html", ctx, status=400)

    return Response.redirect(f"/f/{name}/")


# ---------------------------------------------------------------------------
# Routes: Forum home (/f/{name}/)
# ---------------------------------------------------------------------------


@app.get("/f/{forum_name}/")
async def forum_home(request, forum_name: str):
    """Forum front page with tab-sorted posts, scoped to this forum."""
    try:
        access = await resolve_forum(request, forum_name, ForumIntent.READ)
    except HTTPException as exc:
        if exc.status_code == 404:
            return app.render("404.html", build_context(request), status=404)
        raise
    forum = access.forum

    tab = request.GET.get("tab", "hot")
    cursor_param = request.GET.get("cursor", "")
    per_page = POSTS_PER_PAGE

    cache_key = f"forum:{forum_name}:{tab}:{cursor_param or 'first'}"
    cached = _cache.get(cache_key)
    if cached is not None:
        pinned_list, post_list, next_cursor, prev_cursor = cached
    else:
        # Pinned posts — always at top, separate from pagination
        pinned = (
            await Post.objects.filter(
                forum_id=forum.id,
                is_pinned=True,
                state=PostState.PUBLISHED.value,
            )
            .order_by("-created_at")
            .limit(MAX_PINNED_PER_FORUM)
            .all()
        )
        pinned_list = await _post_list(pinned)
        for p in pinned_list:
            p["is_pinned"] = True

        page = await _posts_page(tab, cursor_param, per_page, forum_id=forum.id)
        post_list = await _post_list(page.items)
        next_cursor, prev_cursor = page.next_cursor, page.prev_cursor
        _cache.set(
            cache_key, (pinned_list, post_list, next_cursor, prev_cursor), ttl=10
        )

    ctx = await build_forum_context(
        request,
        forum,
        pinned_posts=pinned_list,
        posts=post_list,
        tab=tab,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        is_member=access.is_member,
        is_mod=access.is_mod,
    )
    return app.render("forum_home.html", ctx)


@app.get("/f/{forum_name}/about")
async def forum_about(request, forum_name: str):
    """Forum about page — description, rules, mod list."""
    try:
        access = await resolve_forum(request, forum_name, ForumIntent.READ)
    except HTTPException as exc:
        if exc.status_code == 404:
            return app.render("404.html", build_context(request), status=404)
        raise
    forum = access.forum

    # Moderators and admins, with their account names (one IN query).
    staff = await ForumMember.objects.filter(
        forum_id=forum.id,
        role__in=[ForumRole.ADMIN.value, ForumRole.MODERATOR.value],
    ).all()
    names = await usernames_of([m.user_id for m in staff])
    mod_list = sorted(
        (
            {"username": names.get(m.user_id, ""), "role": _normalize_role(m.role)}
            for m in staff
        ),
        key=lambda row: (row["role"], row["username"]),
    )

    # Check if current user can edit — reuse membership from resolve_forum
    is_forum_admin = (
        access.membership
        and _normalize_role(access.membership.role) == ForumRole.ADMIN.value
    )
    can_edit = is_forum_admin or is_site_staff(request)

    ctx = await build_forum_context(
        request, forum, moderators=mod_list, can_edit=can_edit
    )
    return app.render("forum_about.html", ctx)


@app.get("/f/{forum_name}/edit")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_edit_form(request, forum_name: str):
    """Forum settings form (forum admin or site staff only)."""
    access = request.guard.access
    forum = access.forum
    ctx = await build_forum_context(request, forum)
    return app.render("forum_edit.html", ctx)


@app.post("/f/{forum_name}/edit")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_edit_handler(request, forum_name: str):
    """Handle forum settings update."""
    access = request.guard.access
    forum = access.forum

    try:
        data = await read_body(request, ForumEditSchema)
    except ValidationErrors as exc:
        ctx = await build_forum_context(
            request, forum, errors=[str(e) for e in exc.errors]
        )
        return app.render("forum_edit.html", ctx, status=400)

    title = data.title
    description = data.description
    rules = data.rules
    is_public = data.is_public == "on"
    want_archived = data.is_archived == "on"
    want_locked = data.is_locked == "on"
    want_hidden = data.is_hidden == "on"

    # Build change description for audit log
    uid = get_uid(request)
    changes = []
    if forum.title != title:
        changes.append(f"title: {forum.title!r} -> {title!r}")
    if forum.is_public != is_public:
        changes.append(f"public: {is_public}")
    if forum.description != description:
        changes.append("description updated")
    if forum.rules != rules:
        changes.append("rules updated")

    # Update model fields (is_public stays as a field)
    await Forum.objects.filter(id=forum.id).update(
        title=title,
        description=description,
        rules=rules,
        is_public=is_public,
    )

    # Update timeline statuses for archived/locked/hidden
    cur_archived = await forum.has_status("archive", "archived")
    cur_locked = await forum.has_status("lock", "locked")
    cur_hidden = await forum.has_status("visibility", "hidden")

    if want_archived and not cur_archived:
        await forum.set_status(
            "archive", "archived", reason="Forum settings", actor_id=uid
        )
        changes.append("archived: True")
    elif not want_archived and cur_archived:
        await forum.clear_status("archive", reason="Forum settings", actor_id=uid)
        changes.append("archived: False")

    if want_locked and not cur_locked:
        await forum.set_status("lock", "locked", reason="Forum settings", actor_id=uid)
        changes.append("locked: True")
    elif not want_locked and cur_locked:
        await forum.clear_status("lock", reason="Forum settings", actor_id=uid)
        changes.append("locked: False")

    if want_hidden and not cur_hidden:
        await forum.set_status(
            "visibility", "hidden", reason="Forum settings", actor_id=uid
        )
        changes.append("hidden: True")
    elif not want_hidden and cur_hidden:
        await forum.clear_status("visibility", reason="Forum settings", actor_id=uid)
        changes.append("hidden: False")
    if changes:
        await _log_forum_action(uid, forum.id, "forum_edit", reason="; ".join(changes))
    _cache.clear()
    return Response.redirect(f"/f/{forum_name}/about")


@app.post("/f/{forum_name}/join")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_read, from_path="forum_name"),
    Require.rate("join_leave", 10, window_seconds=300),
)
async def forum_join(request, forum_name: str):
    """Subscribe to a forum."""
    access = request.guard.access
    forum = access.forum
    uid = get_uid(request)
    if not uid:
        return Response.redirect("/login")

    # Use access.membership from resolve_forum instead of querying again
    if access.membership:
        return Response.redirect(f"/f/{forum_name}/")

    # The membership row is what the forum's subscriber_count counts. A
    # concurrent join already made it (the unique (forum, user) index).
    with contextlib.suppress(IntegrityError):
        await ForumMember(
            forum_id=forum.id, user_id=uid, role=ForumRole.SUBSCRIBER
        ).save()
    _cache.clear()
    return Response.redirect(f"/f/{forum_name}/")


@app.post("/f/{forum_name}/leave")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_read, from_path="forum_name"),
    Require.rate("join_leave", 10, window_seconds=300),
)
async def forum_leave(request, forum_name: str):
    """Unsubscribe from a forum."""
    access = request.guard.access
    forum = access.forum
    uid = get_uid(request)

    # Reuse membership from resolve_forum instead of querying again
    if not access.membership:
        return Response.redirect(f"/f/{forum_name}/")

    membership = access.membership
    # Don't let the last admin leave — single COUNT query, not fetch-all
    if _normalize_role(membership.role) == ForumRole.ADMIN.value:
        admin_count = await ForumMember.objects.filter(
            forum_id=forum.id,
            role=ForumRole.ADMIN.value,
        ).count()
        if admin_count <= 1:
            raise HTTPException(
                400, "Cannot leave — you are the last admin. Transfer ownership first."
            )

    await ForumMember.objects.filter(id=membership.id).delete()
    _cache.clear()
    return Response.redirect(f"/f/{forum_name}/")


@app.get("/f/{forum_name}/submit")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_write, from_path="forum_name"),
)
async def forum_submit_form(request, forum_name: str):
    """Show post submission form scoped to a forum."""
    access = request.guard.access
    forum = access.forum
    ctx = await build_forum_context(request, forum)
    return app.render("forum_submit.html", ctx)


@app.post("/f/{forum_name}/submit")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_write, from_path="forum_name"),
    Require.rate("submit", 3, window_seconds=60),
)
async def forum_submit_post(request, forum_name: str):
    """Handle post submission to a specific forum."""
    access = request.guard.access
    forum = access.forum

    user = request.guard.member

    try:
        data = await read_body(request, ForumSubmitPostSchema)
    except ValidationErrors as exc:
        ctx = await build_forum_context(
            request, forum, errors=[str(e) for e in exc.errors]
        )
        return app.render("forum_submit.html", ctx, status=400)

    title = data.title
    url = data.url
    text = data.text

    # Cross-field check: url or text required
    if not url and not text:
        ctx = await build_forum_context(
            request,
            forum,
            errors=["Either URL or text is required"],
            title=title,
            url=url,
            text=text,
        )
        return app.render("forum_submit.html", ctx, status=400)

    is_ask = title.lower().startswith("ask hn:") or title.lower().startswith(
        "ask hypernews:"
    )
    is_show = title.lower().startswith("show hn:") or title.lower().startswith(
        "show hypernews:"
    )

    # The forum's post count follows the insert (Post.Meta.counters).
    post = Post(
        title=title,
        slug=title_slug(title, "post"),
        url=url,
        text=text,
        author_id=user.id,
        forum_id=forum.id,
        is_ask=is_ask,
        is_show=is_show,
    )
    await post.save()
    _cache.clear()

    # Run automod rules for new post
    await _run_automod(forum.id, AutomodTrigger.NEW_POST, post=post, user=user)

    return Response.redirect(f"/post/{post.get_external_id()}")


@app.get("/f/{forum_name}/members")
async def forum_members(request, forum_name: str):
    """Paginated member list for a forum."""
    try:
        access = await resolve_forum(request, forum_name, ForumIntent.READ)
    except HTTPException as exc:
        if exc.status_code == 404:
            return app.render("404.html", build_context(request), status=404)
        raise
    forum = access.forum

    page = await keyset_page(
        ForumMember.objects.filter(forum_id=forum.id),
        ordering="-id",
        cursor=request.GET.get("cursor", ""),
        limit=POSTS_PER_PAGE,
    )
    names = await usernames_of([m.user_id for m in page.items])
    member_list = [
        {
            "id": m.id,
            "username": names.get(m.user_id, ""),
            "role": _normalize_role(m.role),
            "joined": naturaltime(m.joined_at),
        }
        for m in page.items
    ]
    ctx = await build_forum_context(
        request, forum, members=member_list, next_cursor=page.next_cursor
    )
    return app.render("forum_members.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Forum moderation
# ---------------------------------------------------------------------------


async def _audit_rows(actions: list[ModAction]) -> list[dict[str, str | int]]:
    """Moderation actions as the audit views and APIs show them.

    One shape for the forum dashboard, the forum audit log and a user's
    action history, so the three can never disagree about a field's name.
    An action with no moderator is an automated one (auto-hide by flags).
    """
    names = await usernames_of(
        [a.moderator_id for a in actions] + [a.target_user_id for a in actions]
    )
    forum_names: dict[int, str] = {}
    forum_ids = list({a.forum_id for a in actions if a.forum_id})
    if forum_ids:
        forum_rows = await Forum.objects.filter(id__in=forum_ids).all()
        forum_names = {f.id: f.name for f in forum_rows}
    return [
        {
            "id": a.id,
            "moderator": names.get(a.moderator_id, "automod"),
            "action": a.action,
            "reason": a.reason,
            "target_user": names.get(a.target_user_id, ""),
            "forum_name": forum_names.get(a.forum_id, ""),
            "post_id": a.post_id,
            "comment_id": a.comment_id,
            "time_ago": naturaltime(a.created_at),
        }
        for a in actions
    ]


async def _forum_mod_actions(forum_id: int, limit: int) -> list[dict[str, str | int]]:
    """A forum's most recent moderation actions, newest first."""
    actions = (
        await ModAction.objects.filter(forum_id=forum_id)
        .order_by("-created_at")
        .limit(limit)
        .all()
    )
    return await _audit_rows(actions)


@app.get("/f/{forum_name}/mod")
@guard(
    *REQUIRE_LOGIN,
    Require.resource(
        "access", resolver=_resolve_forum_moderate, from_path="forum_name"
    ),
)
async def mod_dashboard(request, forum_name: str):
    """Moderator dashboard — stats, recent actions, quick links."""
    access = request.guard.access
    forum = access.forum

    recent_reports = (
        await SpamReport.objects.filter(state=ReportState.PENDING.value)
        .filter(Exists(Post.objects.filter(id=OuterRef("post_id"), forum_id=forum.id)))
        .count()
    )
    active_automod_rules = await AutomodRule.objects.filter(
        forum_id=forum.id, is_active=True
    ).count()

    ctx = build_context(
        request,
        forum=await _forum_to_dict(forum),
        stats={
            "member_count": forum.subscriber_count,
            "post_count": forum.post_count,
            "recent_reports": recent_reports,
            "active_automod_rules": active_automod_rules,
        },
        recent_actions=await _forum_mod_actions(forum.id, 10),
    )
    return app.render("mod_panel.html", ctx)


@app.post("/f/{forum_name}/mod/appoint")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_appoint_mod(request, forum_name: str, data: ModAppointSchema):
    """Appoint a moderator (forum admin only)."""
    access = request.guard.access
    forum = access.forum

    target = await account_named(data.username)
    if not target:
        raise HTTPException(404, "User not found")

    uid = get_uid(request)
    target_member = await ForumMember.objects.filter(
        forum_id=forum.id, user_id=target.id
    ).first()
    if target_member:
        await ForumMember.objects.filter(id=target_member.id).update(
            role=ForumRole.MODERATOR.value
        )
    else:
        await ForumMember(
            forum_id=forum.id, user_id=target.id, role=ForumRole.MODERATOR
        ).save()
    await _log_forum_action(uid, forum.id, "appoint_mod", target_user_id=target.id)
    return Response.redirect(f"/f/{forum_name}/about")


@app.post("/f/{forum_name}/mod/remove")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_remove_mod(request, forum_name: str, data: ModAppointSchema):
    """Remove a moderator (forum admin only). Demotes to subscriber."""
    access = request.guard.access
    forum = access.forum

    target = await account_named(data.username)
    if not target:
        raise HTTPException(404, "User not found")

    uid = get_uid(request)
    target_member = await ForumMember.objects.filter(
        forum_id=forum.id, user_id=target.id
    ).first()
    if not target_member:
        raise HTTPException(404, "User is not a member of this forum")

    # Check if target is the last admin — prevent orphaning the forum
    if _normalize_role(target_member.role) == ForumRole.ADMIN.value:
        admin_count = await ForumMember.objects.filter(
            forum_id=forum.id, role=ForumRole.ADMIN.value
        ).count()
        if admin_count <= 1:
            raise HTTPException(400, "Cannot remove the last admin of a forum")

    await ForumMember.objects.filter(id=target_member.id).update(
        role=ForumRole.SUBSCRIBER.value
    )
    await _log_forum_action(uid, forum.id, "remove_mod", target_user_id=target.id)
    return Response.redirect(f"/f/{forum_name}/about")


@app.post("/f/{forum_name}/mod/transfer")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_transfer_admin(request, forum_name: str, data: ModAppointSchema):
    """Transfer forum admin role to another user. Current admin becomes moderator."""
    access = request.guard.access
    forum = access.forum

    target = await account_named(data.username)
    if not target:
        raise HTTPException(404, "User not found")

    uid = get_uid(request)
    if target.id == uid:
        raise HTTPException(400, "Cannot transfer to yourself")

    db = get_db()
    async with db.transaction():
        # Promote target to admin
        target_member = await ForumMember.objects.filter(
            forum_id=forum.id, user_id=target.id
        ).first()
        if target_member:
            await ForumMember.objects.filter(id=target_member.id).update(
                role=ForumRole.ADMIN.value
            )
        else:
            await ForumMember(
                forum_id=forum.id, user_id=target.id, role=ForumRole.ADMIN
            ).save()
        # Demote caller to moderator
        await ForumMember.objects.filter(forum_id=forum.id, user_id=uid).update(
            role=ForumRole.MODERATOR.value
        )
    await _log_forum_action(
        uid,
        forum.id,
        "transfer_admin",
        target_user_id=target.id,
        reason=f"admin transferred from user {uid} to user {target.id}",
    )
    _cache.clear()
    return Response.redirect(f"/f/{forum_name}/about")


@app.post("/f/{forum_name}/delete")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_delete(request, forum_name: str):
    """Delete a forum (site staff only). Soft-deletes by hiding + archiving.

    Posts remain accessible via direct links but forum is removed from directory.
    Fully destructive deletion requires database-level access.
    """
    access = request.guard.access
    forum = access.forum
    # Only site staff can delete forums (not just forum admins). The session
    # roles are current: revoking staff re-materialises the session.
    if not is_site_staff(request):
        raise HTTPException(403, "Only site staff can delete forums")

    uid = get_uid(request)
    await forum.set_status(
        "archive", "archived", reason="Soft-deleted by staff", actor_id=uid
    )
    await forum.set_status(
        "lock", "locked", reason="Soft-deleted by staff", actor_id=uid
    )
    await forum.set_status(
        "visibility", "hidden", reason="Soft-deleted by staff", actor_id=uid
    )
    await _log_forum_action(
        uid,
        forum.id,
        "forum_delete",
        reason=f"forum '{forum_name}' soft-deleted by staff",
    )
    _cache.clear()
    return Response.redirect("/forums")


@app.get("/f/{forum_name}/audit")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_audit_log(request, forum_name: str):
    """View audit log of all moderation actions on this forum. Admin/staff only."""
    access = request.guard.access
    actions = await _forum_mod_actions(access.forum.id, 100)
    return Response.json({"actions": actions})


@app.get("/f/{forum_name}/audit/view")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def forum_audit_log_view(request, forum_name: str):
    """Render HTML audit log page for a forum. Admin/staff only."""
    access = request.guard.access
    actions = await _forum_mod_actions(access.forum.id, 100)
    ctx = build_context(
        request, forum=await _forum_to_dict(access.forum), actions=actions
    )
    return app.render("mod_audit_log.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Forum search
# ---------------------------------------------------------------------------


@app.get("/forums/search")
async def forum_search(request):
    """Full-text search across forum names, titles and descriptions.

    Includes private forums the current user is a member of. Hidden forums
    are excluded unless the user is a member. The match is ``Forum``'s
    declared search document, which its GIN index holds.
    """
    query = (request.GET.get("q") or "").strip()
    if not query:
        return Response.redirect("/forums")

    visible = await _visible_forum_ids(get_uid_or_none(request))
    forums = (
        await Forum.objects.search(query, rank=None)
        .filter(id__in=list(visible))
        .order_by("-subscriber_count", "-id")
        .limit(FORUMS_PER_PAGE)
        .all()
    )
    ctx = build_context(
        request,
        forums=[_forum_listing(f) for f in forums],
        query=query,
        sort="search",
    )
    return app.render("forums.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Search (PostgreSQL full-text search)
# ---------------------------------------------------------------------------


@app.get("/search")
async def search(request):
    """Full-text search across published post titles and text.

    The match is ``Post``'s declared search document (title weighted above
    the text), which its GIN index holds; pages are keyset pages in rank
    order, so a deep page costs what the first does.
    """
    query = (request.GET.get("q") or "").strip()
    if not query:
        return app.render(
            "search.html",
            build_context(
                request,
                query="",
                posts=[],
                total=0,
                next_cursor="",
                prev_cursor="",
            ),
        )

    # Private forum filter — only show posts from visible forums
    visible = await _visible_forum_ids(get_uid_or_none(request))
    matching = Post.objects.filter(state=PostState.PUBLISHED.value).filter(
        _visible_posts(visible)
    )
    total = await matching.search(query, rank=None).count()
    page = await keyset_page(
        matching.search(query),
        ordering=("-rank", "-score", "-id"),
        cursor=request.GET.get("cursor", ""),
        limit=POSTS_PER_PAGE,
    )
    ctx = build_context(
        request,
        query=query,
        posts=await _post_list(page.items),
        total=total,
        next_cursor=page.next_cursor,
        prev_cursor=page.prev_cursor,
    )
    return app.render("search.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Post detail
# ---------------------------------------------------------------------------


@app.get("/post/{pid}")
async def post_detail(request, pid):
    """Post detail with threaded comments."""
    access = await resolve_post(request, pid)
    post = access.post

    comments_raw = (
        await Comment.objects.filter(post_id=post.id).order_by("created_at").all()
    )

    # Batch fetch ALL authors (post author + comment authors) — single IN query
    all_author_ids = list({post.author_id} | {c.author_id for c in comments_raw})
    author_rows = await User.objects.filter(id__in=all_author_ids).all()
    author_map: dict[int, str] = {u.id: u.username for u in author_rows}

    author = author_map.get(post.author_id, "deleted")

    # Build threaded comment tree
    comment_map = {}
    for c in comments_raw:
        comment_map[c.id] = {
            "id": c.id,
            "text": c.text,
            "author": author_map.get(c.author_id, "deleted"),
            "score": c.score,
            "depth": c.depth,
            "parent_id": c.parent_id,
            "time_ago": naturaltime(c.created_at),
            "children": [],
        }

    root_comments = []
    for c in comments_raw:
        cd = comment_map[c.id]
        if c.parent_id and c.parent_id in comment_map:
            comment_map[c.parent_id]["children"].append(cd)
        else:
            root_comments.append(cd)

    # Check if current user has voted — single query with LIMIT 1
    user_vote = None
    if request.user:
        uid = get_uid_or_none(request)
        if uid:
            existing = await Vote.objects.filter(user_id=uid, post_id=post.id).first()
            if existing:
                user_vote = existing.value

    # Reuse forum from resolve_post
    forum_info = None
    if access.forum:
        forum_info = {"name": access.forum.name, "title": access.forum.title}

    ctx = build_context(
        request,
        post={
            "id": post.id,
            "pid": post.get_external_id(),
            "title": post.title,
            "url": post.url,
            "domain": domain_from_url(post.url),
            "text": post.text,
            "score": post.score,
            "author": author,
            "comment_count": post.comment_count,
            "time_ago": naturaltime(post.created_at),
            "is_ask": post.is_ask,
            "forum": forum_info,
        },
        comments=root_comments,
        user_vote=user_vote,
    )
    return app.render("post_detail.html", ctx)


# ---------------------------------------------------------------------------
# Helpers: active public forums (for submit dropdowns)
# ---------------------------------------------------------------------------


async def _active_public_forums() -> list[Forum]:
    """Return public forums that are not archived (via timeline status)."""
    return (
        await Forum.objects.filter(is_public=True)
        .exclude(active_status("forum", "archived"))
        .order_by("name")
        .all()
    )


# ---------------------------------------------------------------------------
# Routes: Submit post
# ---------------------------------------------------------------------------


@app.get("/submit")
@guard(*REQUIRE_LOGIN)
async def submit_form(request):
    """Show post submission form with forum picker."""
    # Fetch all public forums for the dropdown
    forums = await _active_public_forums()
    forum_list = [{"id": f.id, "name": f.name, "title": f.title} for f in forums]
    preselect = request.GET.get("forum", "")
    ctx = build_context(request, forums=forum_list, preselect_forum=preselect)
    return app.render("submit.html", ctx)


@app.post("/submit")
@guard(*REQUIRE_ACTIVE, Require.rate("submit", 3, window_seconds=60))
async def submit_post(request):
    """Handle post submission with forum selection."""

    try:
        data = await read_body(request, SubmitPostSchema)
    except ValidationErrors as exc:
        forums = await _active_public_forums()
        forum_list = [{"id": f.id, "name": f.name, "title": f.title} for f in forums]
        ctx = build_context(
            request, errors=[str(e) for e in exc.errors], forums=forum_list
        )
        return app.render("submit.html", ctx, status=400)

    title = data.title
    url = data.url
    text = data.text
    forum_name = data.forum

    # Cross-field check: url or text required
    errors = []
    if not url and not text:
        errors.append("Either URL or text is required")

    # Validate forum via purpose-based resolver (checks archived, locked, private)
    forum_id: int | None = None
    if forum_name:
        try:
            forum_access = await resolve_forum(
                request, forum_name, ForumIntent.WRITE_POST
            )
            forum_id = forum_access.forum.id
        except HTTPException as exc:
            errors.append(exc.detail)

    if errors:
        forums = await _active_public_forums()
        forum_list = [{"id": f.id, "name": f.name, "title": f.title} for f in forums]
        ctx = build_context(
            request,
            errors=errors,
            title=title,
            url=url,
            text=text,
            forums=forum_list,
            preselect_forum=forum_name,
        )
        return app.render("submit.html", ctx, status=400)

    # ban/mute already enforced by @guard(*REQUIRE_ACTIVE)
    is_ask = title.lower().startswith("ask hn:") or title.lower().startswith(
        "ask hypernews:"
    )
    is_show = title.lower().startswith("show hn:") or title.lower().startswith(
        "show hypernews:"
    )

    # The forum's post count follows the insert (Post.Meta.counters).
    post = Post(
        title=title,
        slug=title_slug(title, "post"),
        url=url,
        text=text,
        author_id=request.guard.member.id,
        forum_id=forum_id,
        is_ask=is_ask,
        is_show=is_show,
    )
    await post.save()
    _cache.clear()

    return Response.redirect(f"/post/{post.get_external_id()}")


# ---------------------------------------------------------------------------
# Routes: Voting (HTMX)
# ---------------------------------------------------------------------------


@app.post("/vote")
@guard(
    *REQUIRE_ACTIVE,
    Require.rate("vote", VOTE_RATE_LIMIT, window_seconds=VOTE_RATE_WINDOW),
)
async def vote(request, data: VoteSchema):
    """Handle upvote/downvote via HTMX.

    Hardened: a per-voter-and-target lock (race-safe), ban/mute check,
    per-user rate limit, self-vote prevention, rapid-fire detection. The
    target's upvote and downvote tallies are counters of its votes
    (``Vote.Meta.counters``), moved by the database with the vote row itself;
    the handler moves the score and the author's karma.
    """
    post_id = data.post_id or None
    comment_id = None if post_id else (data.comment_id or None)
    if post_id is None and comment_id is None:
        raise HTTPException(400, "Must specify post_id or comment_id")
    value = 1 if data.direction == "up" else -1

    user = request.guard.member
    uid = user.id
    db = get_db()

    # Verify forum access for the target post/comment
    await require_target_forum_access(request, post_id=post_id, comment_id=comment_id)

    # Self-vote prevention
    await check_self_vote(db, uid, post_id, comment_id)

    # Vote weight from trust tier (1.0–2.0 based on karma, 3.0 for staff)
    weight = await get_vote_weight(user, is_staff=is_site_staff(request))

    # Rapid-fire detection (logs to SecurityLog if >10 in 10s)
    await check_rapid_fire(uid)

    mine = Vote.objects.filter(user_id=uid, post_id=post_id, comment_id=comment_id)
    # Read existing vote OUTSIDE transaction (for permission check)
    old_vote = await mine.first()

    # Downvote permission check BEFORE transaction (avoids poisoning prep cache on rollback)
    # Toggle-off is always allowed. Only check for new downvotes or flips to downvote.
    if value == -1 and (not old_vote or old_vote.value != value):
        await check_downvote_permission(user, value)

    target = TargetType.POST if post_id else TargetType.COMMENT
    target_id = post_id or comment_id
    async with db.transaction():
        # One voter's votes on one target are serialised: the read below and
        # the write after it see no other vote of theirs in between.
        await locked_key(db, "hypernews.vote", uid, target.value, target_id)
        old_vote = await mine.first()

        if old_vote:
            if old_vote.value == value:
                # Toggle off — ALWAYS allowed regardless of karma
                await Vote.objects.filter(id=old_vote.id).delete()
                delta = -value
            else:
                # Flip direction
                await Vote.objects.filter(id=old_vote.id).update(value=value)
                delta = value * 2
        else:
            # New vote
            await Vote(
                user_id=uid, post_id=post_id, comment_id=comment_id, value=value
            ).save()
            delta = value

        # score moves by ±1 per vote, weighted_score by ±weight; one
        # UPDATE ... RETURNING also reads the author and the post's URL (for
        # the vote event's domain).
        if post_id:
            rows = await Post.objects.filter(id=post_id).update(
                score=F("score") + delta,
                weighted_score=F("weighted_score") + delta * weight,
                returning=["score", "author_id", "url"],
            )
        else:
            rows = await Comment.objects.filter(id=comment_id).update(
                score=F("score") + delta,
                weighted_score=F("weighted_score") + delta * weight,
                returning=["score", "author_id"],
            )
        if not rows:
            raise HTTPException(404, "Content not found")
        new_score = rows[0]["score"]
        target_author = rows[0]["author_id"]
        post_url = rows[0]["url"] if post_id else ""
        if target_author != uid:
            await Member.adjust_karma(target_author, delta)

    # After transaction commits: record analytics event + invalidate cache
    await record_vote_event(
        db,
        uid,
        target,
        target_id,
        target_author,
        value,
        weight,
        user.karma,
        domain_from_url(post_url),
    )
    _cache.clear()

    return app.render(
        "_partials/score.html",
        {
            "target": target.value,
            "target_id": target_id,
            "score": new_score,
        },
    )


# ---------------------------------------------------------------------------
# Routes: Comments
# ---------------------------------------------------------------------------


@app.post("/comment")
@guard(*REQUIRE_ACTIVE, Require.rate("comment", 10, window_seconds=60))
@vary_on_htmx
async def add_comment(request, data: CommentSchema):
    """Add a comment to a post (or reply to a comment on it).

    The post's comment count is a counter of its live comments
    (``Comment.Meta.counters``): the insert moves it.
    """
    post_id = data.post_id
    text = data.text

    user = request.guard.member
    uid = user.id
    db = get_db()
    target_forum_id = await require_target_forum_access(request, post_id=post_id)

    depth = 0
    parent: Comment | None = None
    if data.parent_id:
        parent = await Comment.objects.filter(
            id=data.parent_id, post_id=post_id
        ).first()
        if parent is None:
            raise HTTPException(400, "The comment replied to is not on this post")
        depth = parent.depth + 1
        if depth > MAX_COMMENT_DEPTH:
            raise HTTPException(
                400, f"Reply too deeply nested (max {MAX_COMMENT_DEPTH} levels)"
            )

    comment = Comment(
        post_id=post_id,
        author_id=uid,
        parent_id=parent.id if parent is not None else None,
        depth=depth,
        text=text,
    )
    await comment.save()
    _cache.clear()

    # Run automod for new comment (use forum_id from access check — no re-fetch needed)
    if target_forum_id:
        await _run_automod(
            target_forum_id, AutomodTrigger.NEW_COMMENT, comment=comment, user=user
        )

    # Notify the parent comment's author (reply notification): the parent was
    # read above for the depth; the post's title is one column.
    if parent is not None:
        titled = await Post.objects.filter(id=post_id).values("title").first()
        if titled is not None:
            post_title = titled["title"][:80]
            await notify(
                parent.author_id,
                REPLY.name,
                actor_id=uid,
                target=_about(post_id, comment.id),
                message=f'{request.user.username} replied to your comment on "{post_title}"',
                data={"post_id": post_id},
            )

    # Notify @mentioned users — batch lookup
    mention_names = _extract_mentions(text)
    if mention_names:
        mentioned_users = await User.objects.filter(username__in=mention_names).all()
        await notify(
            [mentioned.id for mentioned in mentioned_users],
            MENTION.name,
            actor_id=uid,
            target=_about(post_id, comment.id),
            message=f"{request.user.username} mentioned you in a comment",
            data={"post_id": post_id},
        )

    # If HTMX request, return just the new comment partial
    if is_htmx(request):
        # The same partial the post page renders its thread with (autoescaped).
        return app.render(
            "_partials/comment.html",
            build_context(
                request,
                post={"id": post_id},
                comment={
                    "id": comment.id,
                    "depth": depth,
                    "author": request.user.username,
                    "score": comment.score,
                    "time_ago": "just now",
                    "text": text,
                    "children": [],
                },
            ),
        )

    return Response.redirect(f"/post/{Post.encode_external_id(post_id)}")


@app.get("/reply-form")
@guard(*REQUIRE_LOGIN)
async def reply_form(request, reply: ReplyFormQuery):
    """Return a reply form partial (HTMX) for the post and comment named."""
    return app.render(
        "_partials/reply_form.html",
        build_context(request, post_id=reply.post_id, parent_id=reply.parent_id),
    )


# ---------------------------------------------------------------------------
# Routes: User profile
# ---------------------------------------------------------------------------


@app.get("/user/{username}")
async def user_profile(request, username):
    """Public user profile page — lookup by unique username.

    Sequential data queries after resolving the user. ``asyncio.gather``
    parallelization showed no benefit on this endpoint: each query is ~100 μs
    and the asyncio task-creation overhead per gather entry exceeds the saved
    sequential DB wait. Parallelization wins when query latency dominates
    scheduling cost — not the case here.

    Only what the viewer may see is shown: published posts and live comments
    in forums visible to the viewer (or on the front page), and memberships
    of listed forums.
    """
    profile_user = await account_named(username)
    if not profile_user:
        return app.render("404.html", build_context(request), status=404)

    # Filter by visible forums to prevent private forum content leaking
    viewer_uid = get_uid_or_none(request)
    visible = await _visible_forum_ids(viewer_uid)
    user_id = profile_user.id

    readable_posts = Post.objects.filter(state=PostState.PUBLISHED.value).filter(
        _visible_posts(visible)
    )
    recent_posts = (
        await readable_posts.filter(author_id=user_id)
        .order_by("-created_at")
        .limit(20)
        .all()
    )
    recent_comments = (
        await Comment.objects.filter(
            author_id=user_id, post_id__in=readable_posts.values("id")
        )
        .order_by("-created_at")
        .limit(20)
        .all()
    )
    member = await _member_or_blank(user_id)
    forum_memberships = await _listed_memberships(user_id, 20)
    is_staff = await PermissionChecker(get_db()).is_in_group(user_id, "staff")

    post_list = [
        {
            "id": p.id,
            "pid": p.get_external_id(),
            "title": p.title,
            "score": p.score,
            "comment_count": p.comment_count,
            "time_ago": naturaltime(p.created_at),
        }
        for p in recent_posts
    ]

    comment_list = [
        {
            "id": c.id,
            "post_pid": Post.encode_external_id(c.post_id),
            "text": c.text[:200],
            "score": c.score,
            "time_ago": naturaltime(c.created_at),
        }
        for c in recent_comments
    ]

    ctx = build_context(
        request,
        profile={
            "id": profile_user.id,
            "username": profile_user.username,
            "display_name": member.display_name,
            "bio": member.bio,
            "karma": member.karma,
            "created_at": naturaltime(profile_user.created_at),
            "has_staff_status": is_staff,
            "website": member.website,
            "location": member.location,
            "avatar_url": member.avatar_url,
            "github_username": member.github_username,
        },
        recent_posts=post_list,
        recent_comments=comment_list,
        forums=forum_memberships,
    )
    return app.render("user_profile.html", ctx)


async def _listed_memberships(user_id: int, limit: int) -> list[dict[str, str]]:
    """A member's memberships of listed forums (public, not hidden), by name."""
    memberships = await ForumMember.objects.filter(user_id=user_id).all()
    roles = {m.forum_id: _normalize_role(m.role) for m in memberships}
    if not roles:
        return []
    forums = (
        await _listed_forums()
        .filter(id__in=list(roles))
        .order_by("name")
        .limit(limit)
        .all()
    )
    return [{"name": f.name, "title": f.title, "role": roles[f.id]} for f in forums]


# ---------------------------------------------------------------------------
# Routes: Account settings
# ---------------------------------------------------------------------------


async def _account_fields(user_id: int) -> dict[str, str]:
    """The account-page fields: the member's name and bio, the account's email."""
    account = await User.objects.filter(id=user_id).first()
    member = await _member_or_blank(user_id)
    return {
        "display_name": member.display_name,
        "bio": member.bio,
        "email": account.email if account is not None else "",
    }


@app.get("/account")
@guard(*REQUIRE_LOGIN)
async def account_page(request):
    """Account settings page."""
    ctx = build_context(request, account=await _account_fields(get_uid(request)))
    return app.render("account.html", ctx)


@app.post("/account")
@guard(*REQUIRE_ACTIVE)
async def update_account(request):
    """Handle account settings update.

    The name and bio are the member record's; the email and the password are
    the platform account's, and the password changes through the platform's
    one verb (:func:`hyperdjango.auth.change_password`), which validates it,
    writes it, ends the account's other sessions once it commits and keeps
    this one — re-issued on the response under a new id.
    """
    member = request.guard.member

    try:
        data = await read_body(request, AccountSchema)
    except ValidationErrors as exc:
        ctx = build_context(
            request,
            account=await _account_fields(member.id),
            errors=[str(e) for e in exc.errors],
        )
        return app.render("account.html", ctx, status=400)

    fields = {"display_name": data.display_name, "bio": data.bio, "email": data.email}
    account = await User.objects.filter(id=member.id).first()
    if account is None:
        raise HTTPException(404, "Account not found")

    # The password change goes first in the transaction: a wrong current
    # password (proved by change_password itself, under the sign-in lockout),
    # a refused new one or a change that lost a race leaves the whole account
    # as it was. The change and the profile fields commit together.
    response = app.render(
        "account.html",
        build_context(request, account=fields, success="Account updated successfully"),
    )
    try:
        async with get_db().transaction():
            if data.new_password and not await change_password(
                account,
                data.new_password,
                current_password=data.current_password,
                keep_session=KeptSession(auth, request, response),
            ):
                raise _PasswordChangedMeanwhile
            await User.objects.filter(id=member.id).update(email=data.email)
            await Member.objects.filter(id=member.id).update(
                display_name=data.display_name, bio=data.bio
            )
    except CurrentPasswordIncorrect:
        return _account_refused(request, fields, "Current password is incorrect", 400)
    except PasswordAttemptsBlocked as exc:
        return _account_refused(request, fields, str(exc), 429)
    except _PasswordChangedMeanwhile:
        return _account_refused(
            request, fields, "The password was changed meanwhile — try again", 409
        )
    except PasswordValidationError as exc:
        return _account_refused(request, fields, " ".join(exc.messages), 400)
    return response


class _PasswordChangedMeanwhile(Exception):
    """The account's password changed between the proof and the write; the
    transaction is abandoned so the profile fields are not written alone."""


def _account_refused(
    request, fields: dict[str, str], error: str, status: int
) -> Response:
    """The account page again, with why the update was refused."""
    ctx = build_context(request, account=fields, error=error)
    return app.render("account.html", ctx, status=status)


# ---------------------------------------------------------------------------
# Routes: Auth (login, register, logout)
# ---------------------------------------------------------------------------


class Registration(RegisterBody):
    """The platform's registration body with this site's username rule:
    letters, digits, hyphens and underscores, at most 30. The password's only
    rule is the configured policy; the email (optional) is the platform's."""

    username: str = VField(
        min_length=1, max_length=30, pattern=r"^[a-zA-Z0-9_-]+$", strip_whitespace=True
    )


async def _create_member(user: User, tx: Database, body: RegisterBody) -> None:
    """The member record, in the account's own transaction: an account
    registered here never exists without one."""
    await Member(id=user.id).save(db=tx)


async def _unless_banned(user: User, db: Database) -> SessionData | None:
    """The session for an account that may sign in — None for a banned
    member, which the platform refuses exactly as a wrong password."""
    if await get_timeline().is_active("user", user.id, "banned"):
        return None
    return await build_session_data(user.id, db, username=user.username)


# /login, /register, /logout and /password are the platform's account routes
# rendering this site's login.html and register.html: the lockout counted
# before a password is checked, the configured password policy the only
# password rule, the safe `next` honoured, a banned member refused.
mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html", register="register.html"),
    prefix="",
    register_body=Registration,
    on_register=_create_member,
    session=_unless_banned,
)


# ---------------------------------------------------------------------------
# Routes: Admin messaging
# ---------------------------------------------------------------------------


@app.get("/messages")
@guard(*REQUIRE_LOGIN)
async def messages_inbox(request):
    """View messages inbox."""
    uid = get_uid(request)
    messages = (
        await AdminMessage.objects.filter(to_user_id=uid)
        .order_by("-created_at")
        .limit(50)
        .all()
    )

    # Batch fetch senders — single IN query instead of N+1
    sender_ids = list({m.from_user_id for m in messages})
    sender_map: dict[int, str] = {}
    if sender_ids:
        sender_rows = await User.objects.filter(id__in=sender_ids).all()
        sender_map = {u.id: u.username for u in sender_rows}

    msg_list = []
    for m in messages:
        msg_list.append(
            {
                "id": m.id,
                "from_user": sender_map.get(m.from_user_id, "system"),
                "subject": m.subject,
                "body": m.body,
                "is_read": m.is_read,
                "time_ago": naturaltime(m.created_at),
            }
        )

    # Mark all as read
    await AdminMessage.objects.filter(to_user_id=uid, is_read=False).update(
        is_read=True
    )

    ctx = build_context(request, messages=msg_list)
    return app.render("messages.html", ctx)


@app.post("/messages/send")
@guard(*REQUIRE_ACTIVE, Require.staff(), Require.rate("message", 10, window_seconds=60))
async def send_message(request, data: MessageSchema):
    """Send a message to another user (staff only)."""
    uid = get_uid(request)

    to_user = await account_named(data.to_username)
    if not to_user:
        raise HTTPException(404, "Recipient not found")

    msg = AdminMessage(
        from_user_id=uid,
        to_user_id=to_user.id,
        subject=data.subject,
        body=data.body,
    )
    await msg.save()
    return Response.redirect("/messages")


# ---------------------------------------------------------------------------
# Routes: Spam reporting
# ---------------------------------------------------------------------------


@app.post("/report")
@guard(*REQUIRE_ACTIVE, Require.rate("report", 10, window_seconds=60))
@vary_on_htmx
async def report_spam(request, data: ReportSchema):
    """Report a post or comment as spam."""
    user = request.guard.member

    post_id, comment_id = _content_target(data.post_id, data.comment_id)
    await require_target_forum_access(request, post_id=post_id, comment_id=comment_id)

    # Dedup: check if already reported by this user
    existing = await SpamReport.objects.filter(
        reporter_id=user.id,
        post_id=post_id,
        comment_id=comment_id,
    ).first()
    if existing:
        return Response.json({"ok": True, "message": "Already reported"})

    await SpamReport(
        reporter_id=user.id,
        post_id=post_id,
        comment_id=comment_id,
        reason=data.reason,
    ).save()

    if is_htmx(request):
        return Response.html('<span class="reported">Reported. Thank you.</span>')
    return Response.redirect(
        f"/post/{Post.encode_external_id(post_id)}" if post_id else "/"
    )


def _content_target(post_id: int, comment_id: int) -> tuple[int | None, int | None]:
    """The one post or comment a request names, as the (post_id, comment_id)
    pair a row about content stores: the post when both are sent, a 400 when
    neither is."""
    if post_id:
        return post_id, None
    if comment_id:
        return None, comment_id
    raise HTTPException(400, "post_id or comment_id required")


# ---------------------------------------------------------------------------
# Meta-Moderation (Phase 5)
# ---------------------------------------------------------------------------


@app.post("/agree")
@guard(
    *REQUIRE_ACTIVE,
    Require.rate("vote", VOTE_RATE_LIMIT, window_seconds=VOTE_RATE_WINDOW),
)
async def agree_vote(request, data: AgreeVoteSchema):
    """Cast an agree/disagree vote on content (separate from quality votes).

    Hardened: rate limit, self-vote prevention, a per-voter-and-target lock.
    The target's agree and disagree tallies are counters
    of its agreement votes (``AgreementVote.Meta.counters``).
    """
    post_id, comment_id = _content_target(data.post_id, data.comment_id)
    direction = data.direction
    value = 1 if direction == "agree" else -1

    user = request.guard.member
    db = get_db()

    await require_target_forum_access(request, post_id=post_id, comment_id=comment_id)
    await check_self_vote(db, user.id, post_id, comment_id)

    target = TargetType.POST if post_id else TargetType.COMMENT
    mine = AgreementVote.objects.filter(
        user_id=user.id, post_id=post_id, comment_id=comment_id
    )
    async with db.transaction():
        await locked_key(
            db, "hypernews.agree", user.id, target.value, post_id or comment_id
        )
        old = await mine.first()
        if old is None:
            await AgreementVote(
                user_id=user.id, post_id=post_id, comment_id=comment_id, value=value
            ).save()
        elif old.value == value:
            await AgreementVote.objects.filter(id=old.id).delete()
        else:
            await AgreementVote.objects.filter(id=old.id).update(value=value)
    return Response.json({"ok": True, "direction": direction})


@app.post("/tag")
@guard(*REQUIRE_ACTIVE, Require.rate("tag", 20, window_seconds=60))
async def tag_content(request, data: TagSchema):
    """Apply a quality tag to content. Requires 'established' tier (can_flag)."""
    post_id, comment_id = _content_target(data.post_id, data.comment_id)
    tag = data.tag

    user = request.guard.member
    await require_target_forum_access(request, post_id=post_id, comment_id=comment_id)
    await apply_content_tag(get_db(), user, post_id, comment_id, tag)
    return Response.json({"ok": True, "tag": tag})


@app.post("/mod/note")
@guard(*REQUIRE_ACTIVE, Require.staff())
async def add_mod_note(request, data: ModNoteSchema):
    """Add a moderator note. Staff only."""
    user = request.guard.member

    try:
        visibility = Visibility(data.visibility)
    except ValueError:
        raise HTTPException(400, "Invalid visibility")

    note = ModNote(
        moderator_id=user.id,
        target_user_id=data.target_user_id or None,
        post_id=data.post_id or None,
        comment_id=data.comment_id or None,
        note=data.note,
        visibility=visibility,
    )
    await note.save()
    return Response.json({"ok": True, "id": note.id})


async def _fetch_mod_actions_data(username: str) -> list[dict[str, str | int]]:
    """Fetch mod action history for a user. Shared by JSON and HTML routes."""
    target = await account_named(username)
    if not target:
        raise HTTPException(404, "User not found")

    actions = (
        await ModAction.objects.filter(target_user_id=target.id)
        .order_by("-created_at")
        .limit(50)
        .all()
    )
    return await _audit_rows(actions)


@app.get("/mod/actions/{username}")
@guard(*REQUIRE_LOGIN, Require.staff())
async def mod_actions_for_user(request, username: str):
    """View moderation action history for a user. Staff only."""
    action_list = await _fetch_mod_actions_data(username)
    return Response.json(action_list)


@app.get("/mod/actions/{username}/view")
@guard(*REQUIRE_LOGIN, Require.staff())
async def mod_actions_for_user_view(request, username: str):
    """Render HTML page of moderation action history for a user. Staff only."""
    action_list = await _fetch_mod_actions_data(username)
    ctx = build_context(request, target_username=username, actions=action_list)
    return app.render("mod_actions.html", ctx)


# ---------------------------------------------------------------------------
# Analytics (staff only)
# ---------------------------------------------------------------------------


@app.get("/analytics/rings")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_rings(request):
    """View detected voting rings. Staff only."""
    db = get_db()
    rings = await detect_voting_rings(db)
    results = [
        {
            "user_a": r[0],
            "user_b": r[1],
            "a_votes_b": r[2],
            "b_votes_a": r[3],
            "reciprocity": round(r[4], 3),
        }
        for r in rings
    ]
    return Response.json(results)


@app.get("/analytics/domains")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_domains(request):
    """View domain authority rankings. Staff only."""
    return Response.json(
        [
            {
                "domain": d.domain,
                "total_votes": d.total_votes,
                "weighted_upvotes": round(d.weighted_upvotes, 2),
                "avg_voter_karma": round(d.avg_voter_karma, 1)
                if d.avg_voter_karma is not None
                else 0,
            }
            for d in await query_domain_authority()
        ]
    )


@app.get("/analytics/affinity/{username}")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_affinity(request, username: str):
    """View a user's voting affinity graph. Staff only."""
    target_user = await account_named(username)
    if not target_user:
        raise HTTPException(404, "User not found")
    rows = await query_user_affinity(target_user.id)
    authors = await usernames_of([r.author_id for r in rows])
    return Response.json(
        [
            {
                "author": authors.get(r.author_id, f"user_{r.author_id}"),
                "vote_count": r.vote_count,
                "net_sentiment": r.net_sentiment,
                "avg_weight": round(r.avg_weight, 2),
            }
            for r in rows
        ]
    )


@app.get("/analytics/centrality")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_centrality(request):
    """View users with highest eigenvector centrality. Staff only."""
    return Response.json(
        [
            {"username": r.username, "centrality": round(r.score, 4), "karma": r.karma}
            for r in await query_centrality_leaders()
        ]
    )


@app.get("/analytics/communities")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_communities(request):
    """View detected community clusters. Staff only."""
    db = get_db()
    rows = await query_communities(db)
    return Response.json(
        [
            {
                "community_id": r[0],
                "member_count": r[1],
                "members": r[2] if isinstance(r[2], list) else [],
            }
            for r in rows
        ]
    )


@app.post("/analytics/refresh-graph")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_refresh_graph(request):
    """Manually trigger graph analytics refresh. Staff only."""
    db = get_db()
    await run_graph_analytics(db)
    return Response.json({"ok": True, "message": "Graph analytics refreshed"})


@app.post("/analytics/reconcile-counts")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_reconcile_counts(request):
    """Reconcile forum counters with their rows. Staff only.

    The counters are kept by the database with every write
    (``Meta.counters``); a count that drifted was written some other way.
    Safe to run at any time.
    """
    result = await reconcile_forum_counts()
    _cache.clear()
    return Response.json({"ok": True, **result})


@app.get("/analytics/count-drift")
@guard(*REQUIRE_LOGIN, Require.staff())
async def analytics_count_drift(request):
    """Forums whose stored counters differ from their rows. Staff only.

    Read-only — useful for monitoring before triggering reconciliation.
    """
    drift = await counter_drift(Forum)
    names = {
        f.id: f.name
        for f in await Forum.objects.filter(
            id__in=list({d.parent_key for d in drift})
        ).all()
    }
    forums = [
        {
            "forum": names.get(d.parent_key, ""),
            "counter": d.column,
            "stored": d.stored,
            "actual": d.counted,
            "drift": d.counted - d.stored,
        }
        for d in drift
    ]
    return Response.json(
        {"drifted_forums": len({d.parent_key for d in drift}), "forums": forums}
    )


# ---------------------------------------------------------------------------
# Routes: Bookmarks
# ---------------------------------------------------------------------------


@app.post("/bookmark")
@guard(*REQUIRE_ACTIVE)
@vary_on_htmx
async def toggle_bookmark(request, data: BookmarkSchema):
    """Toggle a bookmark on a post or comment. Idempotent — add or remove."""
    post_id, comment_id = _content_target(data.post_id, data.comment_id)
    uid = request.guard.member.id

    # Verify forum access
    await require_target_forum_access(request, post_id=post_id, comment_id=comment_id)

    mine = Bookmark.objects.filter(user_id=uid, post_id=post_id, comment_id=comment_id)
    existing = await mine.first()
    if existing:
        await Bookmark.objects.filter(id=existing.id).delete()
        action = "removed"
    else:
        try:
            await Bookmark(user_id=uid, post_id=post_id, comment_id=comment_id).save()
        except IntegrityError:
            # Race: another request already created the bookmark, treat as toggle-off
            await mine.delete()
            action = "removed"
        else:
            action = "added"

    if is_htmx(request):
        label = "Unsave" if action == "added" else "Save"
        return Response.html(f'<span class="bookmark-status">{label}</span>')
    return Response.json({"ok": True, "action": action})


@app.get("/saved")
@guard(*REQUIRE_LOGIN)
async def saved_list(request):
    """Keyset-paged list of bookmarked posts and comments, newest first.

    Only live content in forums the reader may see is listed.
    """
    uid = get_uid(request)
    filter_type = request.GET.get("type", "")  # "posts", "comments", or "" (all)
    visible = await _visible_forum_ids(uid)
    readable_posts = Post.objects.filter(_visible_posts(visible)).values("id")
    readable_comments = Comment.objects.filter(post_id__in=readable_posts).values("id")
    on_post = Q(post_id__in=readable_posts)
    on_comment = Q(comment_id__in=readable_comments)
    if filter_type == "posts":
        condition = on_post
    elif filter_type == "comments":
        condition = on_comment
    else:
        condition = on_post | on_comment
    page = await keyset_page(
        Bookmark.objects.filter(condition, user_id=uid),
        ordering="-id",
        cursor=request.GET.get("cursor", ""),
        limit=POSTS_PER_PAGE,
    )

    comment_ids = [b.comment_id for b in page.items if b.comment_id is not None]
    comments = {c.id: c for c in await Comment.objects.filter(id__in=comment_ids).all()}
    post_ids = {b.post_id for b in page.items if b.post_id is not None}
    post_ids |= {c.post_id for c in comments.values()}
    posts = {p.id: p for p in await Post.objects.filter(id__in=list(post_ids)).all()}

    items = []
    for bookmark in page.items:
        if bookmark.post_id is not None:
            post = posts[bookmark.post_id]
            items.append(
                {
                    "bookmark_id": bookmark.id,
                    "type": "post",
                    "post_id": post.id,
                    "pid": post.get_external_id(),
                    "post_pid": post.get_external_id(),
                    "title": post.title,
                    "post_title": post.title,
                    "score": post.score,
                    "comment_count": post.comment_count,
                    "domain": domain_from_url(post.url),
                    "time_ago": naturaltime(bookmark.created_at),
                }
            )
        else:
            comment = comments[bookmark.comment_id]
            post = posts[comment.post_id]
            items.append(
                {
                    "bookmark_id": bookmark.id,
                    "type": "comment",
                    "comment_id": comment.id,
                    "text": comment.text[:200],
                    "score": comment.score,
                    "post_pid": post.get_external_id(),
                    "post_title": post.title,
                    "time_ago": naturaltime(bookmark.created_at),
                }
            )

    ctx = build_context(
        request, items=items, filter_type=filter_type, next_cursor=page.next_cursor
    )
    return app.render("saved.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Notifications
# ---------------------------------------------------------------------------


@app.get("/inbox")
@guard(*REQUIRE_LOGIN)
async def inbox(request):
    """Keyset-paged notification inbox, newest first (the platform inbox)."""
    page = await inbox_page(
        get_uid(request), cursor=request.GET.get("cursor") or None, limit=POSTS_PER_PAGE
    )
    actors = await usernames_of([n.actor_id for n in page.items])
    labels = {k.name: k.label for k in (REPLY, MENTION, AWARD, AUTOMOD)}

    notifications = []
    for n in page.items:
        notif = {
            "id": n.id,
            "type": labels.get(n.kind, n.kind),
            "actor": actors.get(n.actor_id, ""),
            "message": n.message,
            "is_read": n.read_at is not None,
            "time_ago": naturaltime(n.created_at),
        }
        post_id = n.data.get("post_id")
        if isinstance(post_id, int):
            notif["post_pid"] = Post.encode_external_id(post_id)
        if n.target_type == "comment":
            notif["comment_id"] = n.target_id
        notifications.append(notif)

    ctx = build_context(
        request, notifications=notifications, next_cursor=page.next_cursor
    )
    return app.render("inbox.html", ctx)


@app.post("/inbox/read")
@guard(*REQUIRE_LOGIN)
async def inbox_mark_read(request):
    """Mark all notifications as read."""
    await mark_all_read(get_uid(request))
    return Response.redirect("/inbox")


@app.get("/inbox/count")
@guard(*REQUIRE_LOGIN)
@vary_on_htmx
async def inbox_count(request):
    """Return unread notification count. HTML for HTMX badge, JSON for API."""
    n = await unread_count(get_uid(request))
    if is_htmx(request):
        badge = f"({n})" if n else ""
        return Response.html(badge)
    return Response.json({"unread": n})


# ---------------------------------------------------------------------------
# Routes: Extended user profile
# ---------------------------------------------------------------------------


@app.get("/user/{username}/karma")
async def user_karma(request, username: str):
    """Karma breakdown by forum (published posts in forums the reader sees)."""
    profile_user = await account_named(username)
    if not profile_user:
        raise HTTPException(404, "User not found")
    visible = await _visible_forum_ids(get_uid_or_none(request))
    rows = (
        await Post.objects.filter(
            author_id=profile_user.id, state=PostState.PUBLISHED.value
        )
        .filter(_visible_posts(visible))
        .values("forum_id")
        .annotate(total_score=Sum("score"), post_count=Count("id"))
        .order_by("-total_score")
        .all()
    )
    forum_ids = [r["forum_id"] for r in rows if r["forum_id"] is not None]
    names = {f.id: f.name for f in await Forum.objects.filter(id__in=forum_ids).all()}
    breakdown = [
        {
            "forum": names.get(r["forum_id"], "global"),
            "score": r["total_score"],
            "posts": r["post_count"],
        }
        for r in rows
    ]
    return Response.json(
        {
            "username": profile_user.username,
            "total_karma": (await _member_or_blank(profile_user.id)).karma,
            "by_forum": breakdown,
        }
    )


@app.get("/settings/profile")
@guard(*REQUIRE_LOGIN)
async def profile_settings_form(request):
    """Extended profile settings form."""
    ctx = build_context(request, account=await _profile_fields(get_uid(request)))
    return app.render("profile_settings.html", ctx)


async def _profile_fields(user_id: int) -> dict[str, str]:
    """The profile-settings fields: the member record plus the account's email."""
    member = await _member_or_blank(user_id)
    fields = await _account_fields(user_id)
    fields.update(
        website=member.website,
        location=member.location,
        avatar_url=member.avatar_url,
        github_username=member.github_username,
    )
    return fields


@app.post("/settings/profile")
@guard(*REQUIRE_ACTIVE)
async def profile_settings_handler(request):
    """Handle extended profile settings update.

    Everything but the email is the member record's; the email is the
    platform account's. Both writes commit together.
    """
    uid = request.guard.member.id

    try:
        data = await read_body(request, ProfileSettingsSchema)
    except ValidationErrors as exc:
        ctx = build_context(
            request,
            account=await _profile_fields(uid),
            errors=[str(e) for e in exc.errors],
        )
        return app.render("profile_settings.html", ctx, status=400)

    async with get_db().transaction():
        await User.objects.filter(id=uid).update(email=data.email)
        await Member.objects.filter(id=uid).update(
            display_name=data.display_name,
            bio=data.bio,
            website=data.website,
            location=data.location,
            avatar_url=data.avatar_url,
            github_username=data.github_username,
        )

    ctx = build_context(
        request,
        account={
            "display_name": data.display_name,
            "bio": data.bio,
            "email": data.email,
            "website": data.website,
            "location": data.location,
            "avatar_url": data.avatar_url,
            "github_username": data.github_username,
        },
        success="Profile updated",
    )
    return app.render("profile_settings.html", ctx)


# ---------------------------------------------------------------------------
# Routes: Drafts & Post Editing (P2)
# ---------------------------------------------------------------------------


@app.post("/post/{pid}/edit")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("post_access", resolver=_resolve_post_edit, from_path="pid"),
)
async def edit_post(request, pid: str, data: EditPostSchema):
    """Edit a post. Creates a revision for history tracking."""
    access = request.guard.post_access
    post = access.post

    title = data.title
    text = data.text
    edit_reason = data.edit_reason

    # Save revision before updating — transaction ensures atomicity
    db = get_db()
    async with db.transaction():
        await PostRevision(
            post_id=post.id,
            title=post.title,
            text=post.text,
            edited_by=request.guard.member.id,
            edit_reason=edit_reason,
        ).save()
        await Post.objects.filter(id=post.id).update(title=title, text=text)
    _cache.clear()
    return Response.redirect(f"/post/{pid}")


async def _fetch_post_history_data(post_id: int) -> list[dict[str, str]]:
    """Fetch post revision history with editor names. Shared by JSON and HTML routes."""
    revisions = (
        await PostRevision.objects.filter(post_id=post_id).order_by("-created_at").all()
    )

    # Batch fetch editor usernames
    editor_ids = list({r.edited_by for r in revisions})
    editors: dict[int, str] = {}
    if editor_ids:
        editor_rows = await User.objects.filter(id__in=editor_ids).all()
        editors = {u.id: u.username for u in editor_rows}

    return [
        {
            "title": r.title,
            "text": r.text[:500],
            "editor": editors.get(r.edited_by, "unknown"),
            "reason": r.edit_reason,
            "time_ago": naturaltime(r.created_at),
        }
        for r in revisions
    ]


@app.get("/post/{pid}/history")
async def post_history(request, pid: str):
    """View edit history for a post."""
    access = await resolve_post(request, pid)
    rev_list = await _fetch_post_history_data(access.post.id)
    return Response.json(
        {
            "revision_count": len(rev_list),
            "revisions": rev_list,
        }
    )


@app.get("/post/{pid}/history/view")
async def post_history_view(request, pid: str):
    """Render HTML edit history page for a post."""
    access = await resolve_post(request, pid)
    rev_list = await _fetch_post_history_data(access.post.id)
    ctx = build_context(
        request, post={"pid": pid, "title": access.post.title}, revisions=rev_list
    )
    return app.render("post_history.html", ctx)


@app.post("/draft")
@guard(*REQUIRE_ACTIVE)
async def save_draft(request, data: DraftSchema):
    """Save a post as draft (not publicly visible)."""
    user = request.guard.member
    title = data.title
    text = data.text
    forum_name = data.forum

    forum_id: int | None = None
    if forum_name:
        # SECURITY FIX: enforce forum access (private, archived, locked) for drafts too
        forum_access = await resolve_forum(request, forum_name, ForumIntent.WRITE_POST)
        forum_id = forum_access.forum.id

    slug = title_slug(title, "draft")
    post = Post(
        title=title,
        slug=slug,
        text=text,
        author_id=user.id,
        forum_id=forum_id,
        state=PostState.DRAFT,
    )
    await post.save()
    return Response.redirect("/drafts")


@app.get("/drafts")
@guard(*REQUIRE_LOGIN)
async def drafts_list(request):
    """List the current user's draft posts."""
    uid = get_uid(request)
    drafts = (
        await Post.objects.filter(author_id=uid, state=PostState.DRAFT.value)
        .order_by("-created_at")
        .limit(50)
        .all()
    )
    draft_list = [
        {
            "pid": d.get_external_id(),
            "title": d.title,
            "text": d.text[:200] if d.text else "",
            "time_ago": naturaltime(d.created_at),
        }
        for d in drafts
    ]
    ctx = build_context(request, drafts=draft_list)
    return app.render("drafts.html", ctx)


@app.post("/post/{pid}/publish")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("post_access", resolver=_resolve_post_edit, from_path="pid"),
)
async def publish_draft(request, pid: str):
    """Publish a draft post (its forum's post count follows the status)."""
    access = request.guard.post_access
    post = access.post
    post_state = _normalize_state(post.state)
    if post_state != "draft":
        raise HTTPException(400, "Post is already published")

    await Post.objects.filter(id=post.id).update(state=PostState.PUBLISHED.value)
    _cache.clear()
    return Response.redirect(f"/post/{pid}")


# ---------------------------------------------------------------------------
# Routes: Polls (P2)
# ---------------------------------------------------------------------------


@app.get("/post/{pid}/poll/create")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("post_access", resolver=_resolve_post_author, from_path="pid"),
)
async def poll_create_page(request, pid: str):
    """Form to create a poll on an existing post (author only)."""
    access = request.guard.post_access
    post = access.post
    ctx = build_context(request, post={"pid": pid, "title": post.title})
    return app.render("poll_create.html", ctx)


@app.post("/post/{pid}/poll")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource(
        "post_access", resolver=_resolve_post_author_not_archived, from_path="pid"
    ),
)
async def create_poll(request, pid: str, data: PollCreateSchema):
    """Attach a poll to an existing post (post author only)."""
    access = request.guard.post_access
    post = access.post

    # Check no poll exists yet. Presence-only → `.exists()` is cheaper.
    if await Poll.objects.filter(post_id=post.id).exists():
        raise HTTPException(400, "This post already has a poll")

    try:
        poll_type = PollType(data.poll_type)
    except ValueError:
        poll_type = PollType.SINGLE_CHOICE
    options_raw = data.options

    options = [o.strip() for o in options_raw.split("\n") if o.strip()]
    if len(options) < 2:
        raise HTTPException(400, "At least 2 options required")

    db = get_db()
    async with db.transaction():
        poll = Poll(post_id=post.id, question=data.question, poll_type=poll_type)
        await poll.save()
        for i, opt_text in enumerate(options):
            await PollOption(poll_id=poll.id, text=opt_text, position=i).save()

    return Response.redirect(f"/post/{pid}")


@app.post("/poll/{poll_id:int}/vote")
@guard(*REQUIRE_ACTIVE)
async def poll_vote(request, poll_id: int, data: PollVoteSchema):
    """Vote on a poll option.

    An option's vote count is a counter of its votes
    (``PollVote.Meta.counters``): the vote rows moved here move it.
    """
    poll = await Poll.objects.filter(id=poll_id).first()
    if not poll:
        raise HTTPException(404, "Poll not found")

    # Enforce forum access via post
    await require_target_forum_access(request, post_id=poll.post_id)

    uid = request.guard.member.id
    option_id = data.option_id

    option = await PollOption.objects.filter(id=option_id, poll_id=poll.id).first()
    if not option:
        raise HTTPException(400, "Invalid option")

    # Check if already voted on this option
    existing = await PollVote.objects.filter(
        poll_id=poll.id, user_id=uid, option_id=option_id
    ).first()
    if existing:
        # Toggle off
        await PollVote.objects.filter(id=existing.id).delete()
        return Response.json({"ok": True, "action": "removed"})

    # Single transaction: remove old votes (single-choice) + add new vote
    async with get_db().transaction():
        if poll.poll_type == PollType.SINGLE_CHOICE:
            await PollVote.objects.filter(poll_id=poll.id, user_id=uid).delete()
        await PollVote(poll_id=poll.id, option_id=option_id, user_id=uid).save()

    return Response.json({"ok": True, "action": "voted"})


@app.get("/poll/{poll_id:int}/results")
async def poll_results(request, poll_id: int):
    """Get poll results as JSON."""
    poll = await Poll.objects.filter(id=poll_id).first()
    if not poll:
        raise HTTPException(404, "Poll not found")

    db = get_db()
    await require_target_forum_access(request, post_id=poll.post_id)

    options = (
        await PollOption.objects.filter(poll_id=poll.id).order_by("position").all()
    )
    total = sum(o.vote_count for o in options)

    return Response.json(
        {
            "question": poll.question,
            "poll_type": poll.poll_type
            if isinstance(poll.poll_type, str)
            else poll.poll_type.value,
            "total_votes": total,
            "options": [
                {
                    "id": o.id,
                    "text": o.text,
                    "votes": o.vote_count,
                    "percent": round(o.vote_count / total * 100, 1) if total else 0,
                }
                for o in options
            ],
        }
    )


# ---------------------------------------------------------------------------
# Routes: Crossposting (P2)
# ---------------------------------------------------------------------------


@app.get("/post/{pid}/crosspost")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("post_access", resolver=_resolve_post_view, from_path="pid"),
)
async def crosspost_page(request, pid: str):
    """Form to crosspost a post to another forum."""
    access = request.guard.post_access
    post = access.post
    uid = get_uid(request)

    # The forums the user belongs to and can post in (not archived or locked),
    # other than the post's own.
    forums = (
        await Forum.objects.filter(
            id__in=ForumMember.objects.filter(user_id=uid).values("forum_id")
        )
        .exclude(active_status("forum", "archived"))
        .exclude(active_status("forum", "locked"))
        .order_by("name")
        .all()
    )
    target_forums = [
        {"name": f.name, "title": f.title} for f in forums if f.id != post.forum_id
    ]

    ctx = build_context(
        request, post={"pid": pid, "title": post.title}, target_forums=target_forums
    )
    return app.render("crosspost.html", ctx)


@app.post("/post/{pid}/crosspost")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("post_access", resolver=_resolve_post_published, from_path="pid"),
)
async def crosspost(request, pid: str, data: CrosspostSchema):
    """Crosspost a post to another forum."""
    access = request.guard.post_access
    source = access.post

    target_access = await resolve_forum(request, data.forum, ForumIntent.WRITE_POST)
    target_forum = target_access.forum

    # Prevent crossposting to the same forum
    if target_forum.id == source.forum_id:
        raise HTTPException(400, "Cannot crosspost to the same forum")

    # Prevent duplicate crosspost to same forum
    existing_xpost = await Post.objects.filter(
        crosspost_source_id=source.id, forum_id=target_forum.id
    ).first()
    if existing_xpost:
        raise HTTPException(400, "This post has already been crossposted to that forum")

    xpost = Post(
        title=source.title,
        slug=title_slug(source.title, "crosspost"),
        url=source.url,
        text=source.text,
        author_id=request.guard.member.id,
        forum_id=target_forum.id,
        crosspost_source_id=source.id,
    )
    await xpost.save()
    _cache.clear()
    return Response.redirect(f"/post/{xpost.get_external_id()}")


# ---------------------------------------------------------------------------
# Routes: User Flairs (P2)
# ---------------------------------------------------------------------------


_FLAIR_CSS_CLASSES = frozenset({"custom", "verified", "contributor", "patron"})
_FLAIR_MOD_CSS_CLASSES = frozenset({"mod", "admin"}) | _FLAIR_CSS_CLASSES


@app.get("/f/{forum_name}/flair")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_read, from_path="forum_name"),
)
async def flair_manage_page(request, forum_name: str):
    """Flair management page — view/set flair. Mods see all flairs."""
    access = request.guard.access
    forum = access.forum
    uid = get_uid(request)

    # Get current user's flair for this forum
    my_flair = await UserFlair.objects.filter(user_id=uid, forum_id=forum.id).first()
    my_flair_dict = None
    if my_flair:
        my_flair_dict = {
            "text": my_flair.text,
            "css_class": my_flair.css_class,
            "self_assigned": my_flair.self_assigned,
        }

    # If mod, get all flairs for this forum
    all_flairs = []
    if access.is_mod:
        flairs = await UserFlair.objects.filter(forum_id=forum.id).all()
        flair_user_ids = list({f.user_id for f in flairs})
        flair_users: dict[int, str] = {}
        if flair_user_ids:
            flair_user_rows = await User.objects.filter(id__in=flair_user_ids).all()
            flair_users = {u.id: u.username for u in flair_user_rows}
        all_flairs = [
            {
                "username": flair_users.get(f.user_id, "unknown"),
                "text": f.text,
                "css_class": f.css_class,
                "self_assigned": f.self_assigned,
            }
            for f in flairs
        ]

    ctx = build_context(
        request,
        forum=await _forum_to_dict(forum),
        my_flair=my_flair_dict,
        all_flairs=all_flairs,
        is_mod=access.is_mod,
    )
    return app.render("flair_manage.html", ctx)


@app.post("/f/{forum_name}/flair")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_read, from_path="forum_name"),
)
async def set_flair(request, forum_name: str, data: FlairSchema):
    """Set or update a user's flair in a forum. Mods can set for others."""
    access = request.guard.access
    forum = access.forum
    if not access.is_member:
        raise HTTPException(403, "You must be a forum member to set flair")

    target_username = data.username
    flair_text = data.flair_text
    css_class = data.css_class

    uid = request.guard.member.id
    caller_is_mod = access.is_mod

    # CSS class whitelist — mods can use "mod"/"admin", regular users cannot
    allowed = _FLAIR_MOD_CSS_CLASSES if caller_is_mod else _FLAIR_CSS_CLASSES
    if css_class not in allowed:
        css_class = "custom"

    # Determine target user
    if target_username and target_username != request.user.username:
        # Setting flair for another user — must be mod
        if not caller_is_mod:
            raise HTTPException(403, "Only moderators can set flairs for other users")
        target = await account_named(target_username)
        if not target:
            raise HTTPException(404, "User not found")
        target_uid = target.id
        assigned_by = uid
    else:
        target_uid = uid
        assigned_by = uid  # Self-assigned: set by the member themself

    existing = await UserFlair.objects.filter(
        user_id=target_uid, forum_id=forum.id
    ).first()
    if existing:
        await UserFlair.objects.filter(id=existing.id).update(
            text=flair_text,
            css_class=css_class,
            assigned_by=assigned_by,
        )
    else:
        await UserFlair(
            user_id=target_uid,
            forum_id=forum.id,
            text=flair_text,
            css_class=css_class,
            assigned_by=assigned_by,
        ).save()

    return Response.json({"ok": True, "flair": flair_text})


@app.get("/f/{forum_name}/flair/{username}")
async def get_flair(request, forum_name: str, username: str):
    """Get a user's flair for a specific forum."""
    access = await resolve_forum(request, forum_name, ForumIntent.READ)
    forum = access.forum
    user = await account_named(username)
    if not user:
        raise HTTPException(404, "User not found")

    flair = await UserFlair.objects.filter(user_id=user.id, forum_id=forum.id).first()
    if not flair:
        return Response.json({"flair": None})
    return Response.json(
        {
            "flair": flair.text,
            "css_class": flair.css_class,
            "self_assigned": flair.self_assigned,
        }
    )


# ---------------------------------------------------------------------------
# Routes: RSS Feeds (P2)
# ---------------------------------------------------------------------------


@app.get("/feed/rss")
async def rss_feed_global(request):
    """Global RSS feed — hot posts from all public forums."""
    visible = await _visible_forum_ids(None)  # Public only for RSS
    posts = (
        await Post.objects.filter(state=PostState.PUBLISHED.value)
        .filter(_visible_posts(visible))
        .order_by("-hot_score", "-id")
        .limit(30)
        .all()
    )
    return await _rss(request, "HyperNews", "Latest from HyperNews", "/", posts)


@app.get("/f/{forum_name}/feed/rss")
async def rss_feed_forum(request, forum_name: str):
    """Per-forum RSS feed."""
    access = await resolve_forum(request, forum_name, ForumIntent.READ)
    forum = access.forum
    if not forum.is_public:
        raise HTTPException(404, "Forum not found")
    posts = (
        await Post.objects.filter(forum_id=forum.id, state=PostState.PUBLISHED.value)
        .order_by("-created_at")
        .limit(30)
        .all()
    )
    return await _rss(
        request, f"f/{forum.name}", forum.title, f"/f/{forum.name}/", posts
    )


@app.get("/user/{username}/feed/rss")
async def rss_feed_user(request, username: str):
    """Per-user RSS feed (public posts only)."""
    user = await account_named(username)
    if not user:
        raise HTTPException(404, "User not found")
    visible = await _visible_forum_ids(None)
    posts = (
        await Post.objects.filter(author_id=user.id, state=PostState.PUBLISHED.value)
        .filter(_visible_posts(visible))
        .order_by("-created_at")
        .limit(30)
        .all()
    )
    return await _rss(
        request,
        f"{username}'s posts",
        f"Posts by {username}",
        f"/user/{username}",
        posts,
    )


@dataclass
class PostFeed(Feed):
    """An RSS feed of posts, built by the handler that read them.

    The platform's :func:`feed_view` renders it — RFC 822 dates, XML text
    escaping, a guid per item, conditional GET — so this names only what a
    post contributes.
    """

    feed_title: str = ""
    feed_description: str = ""
    feed_link: str = "/"
    posts: list[Post] = field(default_factory=list)
    authors: dict[int, str] = field(default_factory=dict)

    def title(self) -> str:
        return self.feed_title

    def link(self) -> str:
        return self.feed_link

    def description(self) -> str:
        return self.feed_description

    def items(self) -> list[Post]:
        return self.posts

    def item_title(self, item: Post) -> str:
        return item.title

    def item_link(self, item: Post) -> str:
        return item.url or f"/post/{item.get_external_id()}"

    def item_description(self, item: Post) -> str:
        return item.text[:500] if item.text else f"{item.score} points"

    def item_author_name(self, item: Post) -> str | None:
        return self.authors.get(item.author_id)

    def item_pubdate(self, item: Post) -> datetime | None:
        return item.created_at


async def _rss(
    request, title: str, description: str, link: str, posts: list[Post]
) -> Response:
    """The RSS response for ``posts``, their authors' names read in one query."""
    feed = PostFeed(
        feed_title=title,
        feed_description=description,
        feed_link=link,
        posts=posts,
        authors=await usernames_of([p.author_id for p in posts]),
    )
    return feed_view(request, feed)


# ---------------------------------------------------------------------------
# Routes: Content Pinning (P3)
# ---------------------------------------------------------------------------

MAX_PINNED_PER_FORUM = 3


@app.post("/f/{forum_name}/pin/{pid}")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource(
        "forum_access", resolver=_resolve_forum_moderate, from_path="forum_name"
    ),
    Require.resource("post_access", resolver=_resolve_post_view, from_path="pid"),
    Require.rate("pin", 10, window_seconds=60),
)
async def pin_post(request, forum_name: str, pid: str):
    """Pin a post to the top of a forum (mod/admin only). Max 3 pinned."""
    forum_access = request.guard.forum_access
    forum = forum_access.forum
    uid = get_uid(request)

    post_access = request.guard.post_access
    post = post_access.post
    if post.forum_id != forum.id:
        raise HTTPException(400, "Post does not belong to this forum")

    # Check pin limit
    pinned_count = await Post.objects.filter(forum_id=forum.id, is_pinned=True).count()
    if pinned_count >= MAX_PINNED_PER_FORUM and not post.is_pinned:
        raise HTTPException(
            400, f"Maximum {MAX_PINNED_PER_FORUM} pinned posts per forum"
        )

    new_state = not post.is_pinned  # Toggle
    await Post.objects.filter(id=post.id).update(
        is_pinned=new_state, pinned_by=uid if new_state else None
    )
    await _log_forum_action(
        uid, forum.id, "pin" if new_state else "unpin", reason=f"post {pid}"
    )
    _cache.clear()
    return Response.json({"ok": True, "is_pinned": new_state})


# ---------------------------------------------------------------------------
# Routes: Post Awards (P3)
# ---------------------------------------------------------------------------

AWARD_KARMA_COST = 10


@app.get("/post/{pid}/award")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("post_access", resolver=_resolve_post_view, from_path="pid"),
)
async def award_page(request, pid: str):
    """Form to give an award to a post."""
    access = request.guard.post_access
    post = access.post
    award_types = [
        {"value": at.value, "label": at.value.replace("_", " ").title()}
        for at in AwardType
    ]
    ctx = build_context(
        request,
        post={"pid": pid, "title": post.title, "id": post.id},
        award_types=award_types,
    )
    return app.render("award_give.html", ctx)


@app.post("/award")
@guard(*REQUIRE_ACTIVE, Require.rate("award", 5, window_seconds=60))
async def give_award(request, data: AwardSchema):
    """Give an award to a post or comment. Costs karma."""
    uid = request.guard.member.id

    post_id, comment_id = _content_target(data.post_id, data.comment_id)

    try:
        award_type = AwardType(data.award_type)
    except ValueError:
        award_type = AwardType.INSIGHTFUL

    user = request.guard.member
    if user.karma < AWARD_KARMA_COST:
        raise HTTPException(
            400,
            f"Need at least {AWARD_KARMA_COST} karma to give awards (you have {user.karma})",
        )

    await require_target_forum_access(request, post_id=post_id, comment_id=comment_id)

    # The awarded content's author (live content only — access found it).
    target: Post | Comment | None = (
        await Post.objects.filter(id=post_id).first()
        if post_id
        else await Comment.objects.filter(id=comment_id).first()
    )
    if target is None:
        raise HTTPException(404, "Content not found")
    if target.author_id == user.id:
        raise HTTPException(400, "Cannot award your own content")

    # Duplicate award prevention
    if await Award.objects.filter(
        user_id=user.id,
        post_id=post_id,
        comment_id=comment_id,
        award_type=award_type.value,
    ).exists():
        raise HTTPException(400, "You already gave this award to this content")

    # Deduct karma, create the award and notify the author atomically
    async with get_db().transaction():
        await Member.adjust_karma(user.id, -AWARD_KARMA_COST)
        await Award(
            post_id=post_id,
            comment_id=comment_id,
            user_id=user.id,
            award_type=award_type,
        ).save()
        kind = "post" if post_id else "comment"
        await notify(
            target.author_id,
            AWARD.name,
            actor_id=user.id,
            target=_about(post_id, comment_id),
            message=f"{request.user.username} gave your {kind} a '{award_type.value}' award",
            data={"post_id": target.id if post_id else target.post_id},
        )

    return Response.json({"ok": True, "award_type": award_type.value})


@app.get("/awards/{content_id:int}")
async def get_awards(request, content_id: int):
    """Grouped award counts for a post."""
    # Enforce private forum access — prevent info disclosure from private forums
    await require_target_forum_access(request, post_id=content_id)
    rows = (
        await Award.objects.filter(post_id=content_id)
        .values("award_type")
        .annotate(count=Count("id"))
        .order_by("award_type")
        .all()
    )
    return Response.json(
        {
            "awards": [
                {"type": _enum_value(r["award_type"]), "count": r["count"]}
                for r in rows
            ]
        }
    )


def _enum_value(value: enum.Enum | str) -> str:
    """An enum column's stored value, however the row was read."""
    return value.value if isinstance(value, enum.Enum) else value


# ---------------------------------------------------------------------------
# Routes: Sequences / Series (P3)
# ---------------------------------------------------------------------------


async def _fetch_sequences_list_data() -> list[dict[str, str | int]]:
    """Fetch public sequences with author names. Shared by JSON and HTML routes."""
    sequences = (
        await Sequence.objects.filter(is_public=True)
        .order_by("-created_at")
        .limit(50)
        .all()
    )
    # Batch fetch authors
    author_ids = list({s.author_id for s in sequences})
    authors: dict[int, str] = {}
    if author_ids:
        author_rows = await User.objects.filter(id__in=author_ids).all()
        authors = {u.id: u.username for u in author_rows}

    return [
        {
            "id": s.id,
            "title": s.title,
            "description": s.description[:200] if s.description else "",
            "author": authors.get(s.author_id, "unknown"),
            "time_ago": naturaltime(s.created_at),
        }
        for s in sequences
    ]


@app.get("/sequences")
async def sequences_list(request):
    """Browse all public sequences."""
    seq_list = await _fetch_sequences_list_data()
    return Response.json({"sequences": seq_list})


@app.get("/sequences/browse")
async def sequences_list_view(request):
    """Render HTML page to browse all public sequences."""
    seq_list = await _fetch_sequences_list_data()
    ctx = build_context(request, sequences=seq_list)
    return app.render("sequences.html", ctx)


@app.get("/sequences/create")
@guard(*REQUIRE_LOGIN)
async def sequence_create_page(request):
    """Form to create a new sequence."""
    ctx = build_context(request)
    return app.render("sequence_create.html", ctx)


@app.post("/sequences")
@guard(*REQUIRE_ACTIVE, Require.rate("sequence", 3, window_seconds=60))
async def create_sequence(request, data: SequenceCreateSchema):
    """Create a new sequence."""

    seq = Sequence(
        title=data.title,
        description=data.description,
        author_id=request.guard.member.id,
    )
    await seq.save()
    return Response.json({"ok": True, "id": seq.id})


async def _fetch_sequence_data(
    request, seq_id: int
) -> tuple[Sequence, str, list[dict[str, str | int]], bool]:
    """Fetch sequence, author name, entries, and is_author flag. Shared by JSON and HTML routes.

    Returns (sequence, author_name, post_list, is_author).
    Raises HTTPException if not found or not visible.
    """
    seq = await Sequence.objects.filter(id=seq_id).first()
    if not seq:
        raise HTTPException(404, "Sequence not found")
    uid = get_uid_or_none(request)
    if not seq.is_public:
        if uid != seq.author_id:
            raise HTTPException(404, "Sequence not found")

    visible = await _visible_forum_ids(uid)
    readable_posts = Post.objects.filter(_visible_posts(visible))
    entries = (
        await SequenceEntry.objects.filter(
            sequence_id=seq.id, post_id__in=readable_posts.values("id")
        )
        .order_by("position")
        .all()
    )
    posts = {
        p.id: p
        for p in await Post.objects.filter(id__in=[e.post_id for e in entries]).all()
    }

    author = await User.objects.filter(id=seq.author_id).first()
    author_name = author.username if author else "unknown"

    post_list = [
        {
            "position": e.position,
            "pid": posts[e.post_id].get_external_id(),
            "title": posts[e.post_id].title,
            "score": posts[e.post_id].score,
            "comment_count": posts[e.post_id].comment_count,
        }
        for e in entries
        if e.post_id in posts
    ]

    return seq, author_name, post_list, uid == seq.author_id


@app.get("/sequence/{seq_id:int}")
async def sequence_detail(request, seq_id: int):
    """View a sequence — table of contents with posts."""
    seq, author_name, post_list, is_author = await _fetch_sequence_data(request, seq_id)
    return Response.json(
        {
            "id": seq.id,
            "title": seq.title,
            "description": seq.description,
            "author": author_name,
            "entry_count": len(post_list),
            "entries": post_list,
            "is_author": is_author,
        }
    )


@app.get("/sequence/{seq_id:int}/view")
async def sequence_detail_view(request, seq_id: int):
    """Render HTML page for a sequence — table of contents with posts."""
    seq, author_name, post_list, is_author = await _fetch_sequence_data(request, seq_id)
    ctx = build_context(
        request,
        sequence={
            "id": seq.id,
            "title": seq.title,
            "description": seq.description,
            "author": author_name,
            "entry_count": len(post_list),
        },
        entries=post_list,
        is_author=is_author,
    )
    return app.render("sequence_detail.html", ctx)


@app.post("/sequence/{seq_id:int}/add")
@guard(*REQUIRE_ACTIVE)
async def sequence_add_post(request, seq_id: int, data: SequenceAddSchema):
    """Add a post to a sequence (author only)."""
    seq = await Sequence.objects.filter(id=seq_id).first()
    if not seq:
        raise HTTPException(404, "Sequence not found")
    if seq.author_id != request.guard.member.id:
        raise HTTPException(403, "Only the sequence author can add posts")

    pid = data.pid
    access = await resolve_post(request, pid, require_published=True)

    # Check not already in sequence
    existing = await SequenceEntry.objects.filter(
        sequence_id=seq.id, post_id=access.post.id
    ).first()
    if existing:
        raise HTTPException(400, "Post already in this sequence")

    # Get next position
    last = (
        await SequenceEntry.objects.filter(sequence_id=seq.id)
        .order_by("-position")
        .first()
    )
    next_pos = (last.position + 1) if last else 0

    await SequenceEntry(
        sequence_id=seq.id,
        post_id=access.post.id,
        position=next_pos,
    ).save()
    return Response.json({"ok": True, "position": next_pos})


@app.post("/sequence/{seq_id:int}/remove")
@guard(*REQUIRE_ACTIVE)
async def sequence_remove_post(request, seq_id: int, data: SequenceAddSchema):
    """Remove a post from a sequence (author only)."""
    seq = await Sequence.objects.filter(id=seq_id).first()
    if not seq:
        raise HTTPException(404, "Sequence not found")
    if seq.author_id != request.guard.member.id:
        raise HTTPException(403, "Only the sequence author can remove posts")

    pid = data.pid
    access = await resolve_post(request, pid)

    await SequenceEntry.objects.filter(
        sequence_id=seq.id, post_id=access.post.id
    ).delete()
    return Response.json({"ok": True})


# ---------------------------------------------------------------------------
# Routes: Related Posts (P3)
# ---------------------------------------------------------------------------


@app.get("/post/{pid}/related")
async def related_posts(request, pid: str):
    """Get related posts — same forum, similar score range, recent."""
    access = await resolve_post(request, pid)
    post = access.post

    # Strategy: posts in the same forum (or, for a front-page post, in the
    # forums the reader sees) with a similar score, newest first.
    score_range = max(post.score // 2, 20)  # Dynamic range based on post score
    candidates = Post.objects.filter(
        state=PostState.PUBLISHED.value,
        is_pinned=False,
        score__range=(post.score - score_range, post.score + score_range),
    ).exclude(id=post.id)
    if post.forum_id is not None:
        candidates = candidates.filter(forum_id=post.forum_id)
    else:
        visible = await _visible_forum_ids(get_uid_or_none(request))
        candidates = candidates.filter(_visible_posts(visible))
    rows = await candidates.order_by("-created_at").limit(5).all()
    related = [
        {
            "pid": p.get_external_id(),
            "title": p.title,
            "score": p.score,
            "comment_count": p.comment_count,
        }
        for p in rows
    ]
    return Response.json({"related": related})


# ---------------------------------------------------------------------------
# Routes: Automod Rules (P3)
# ---------------------------------------------------------------------------


async def _fetch_automod_rules_data(forum_id: int) -> list[dict[str, JSONValue]]:
    """Fetch automod rules for a forum. Shared by JSON and HTML routes."""
    rules = (
        await AutomodRule.objects.filter(forum_id=forum_id)
        .order_by("-created_at")
        .all()
    )
    return [
        {
            "id": r.id,
            "trigger": r.trigger if isinstance(r.trigger, str) else r.trigger.value,
            "condition": r.condition,
            "action": r.action if isinstance(r.action, str) else r.action.value,
            "is_active": r.is_active,
        }
        for r in rules
    ]


@app.get("/f/{forum_name}/automod")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def automod_list(request, forum_name: str):
    """List automod rules for a forum (mod/admin only)."""
    access = request.guard.access
    rule_list = await _fetch_automod_rules_data(access.forum.id)
    return Response.json({"rules": rule_list})


@app.get("/f/{forum_name}/automod/view")
@guard(
    *REQUIRE_LOGIN,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def automod_list_view(request, forum_name: str):
    """Render HTML automod management page for a forum (mod/admin only)."""
    access = request.guard.access
    rule_list = await _fetch_automod_rules_data(access.forum.id)
    ctx = build_context(
        request, forum=await _forum_to_dict(access.forum), rules=rule_list
    )
    return app.render("automod_manage.html", ctx)


@app.post("/f/{forum_name}/automod")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
    Require.rate("automod", 10, window_seconds=60),
)
async def automod_create(request, forum_name: str, data: AutomodCreateSchema):
    """Create an automod rule (mod/admin only)."""
    access = request.guard.access
    forum = access.forum

    uid = get_uid(request)

    trigger_str = data.trigger
    action_str = data.action
    condition_str = data.condition

    try:
        trigger = AutomodTrigger(trigger_str)
    except ValueError:
        raise HTTPException(400, f"Invalid trigger: {trigger_str}")
    try:
        action = AutomodAction(action_str)
    except ValueError:
        raise HTTPException(400, f"Invalid action: {action_str}")

    # Validate condition JSON via schema (BaseModel auto-validates types + rejects unknown keys)
    try:
        validated = AutomodConditionSchema.model_validate_json(condition_str)
    except Exception as exc:
        raise HTTPException(400, f"Invalid condition: {exc}")

    rule = AutomodRule(
        forum_id=forum.id,
        trigger=trigger,
        condition=validated.model_dump(exclude_none=True),
        action=action,
        created_by=uid,
    )
    await rule.save()
    await _log_forum_action(
        uid,
        forum.id,
        "automod_create",
        reason=f"trigger={trigger_str} action={action_str}",
    )
    return Response.json({"ok": True, "id": rule.id})


@app.post("/f/{forum_name}/automod/{rule_id:int}/toggle")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def automod_toggle(request, forum_name: str, rule_id: int):
    """Enable/disable an automod rule."""
    access = request.guard.access
    forum = access.forum

    rule = await AutomodRule.objects.filter(id=rule_id, forum_id=forum.id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")

    new_state = not rule.is_active
    await AutomodRule.objects.filter(id=rule.id).update(is_active=new_state)

    uid = get_uid(request)
    await _log_forum_action(
        uid,
        forum.id,
        "automod_toggle",
        reason=f"rule {rule_id} {'enabled' if new_state else 'disabled'}",
    )
    return Response.json({"ok": True, "is_active": new_state})


@app.post("/f/{forum_name}/automod/{rule_id:int}/delete")
@guard(
    *REQUIRE_ACTIVE,
    Require.resource("access", resolver=_resolve_forum_admin, from_path="forum_name"),
)
async def automod_delete(request, forum_name: str, rule_id: int):
    """Delete an automod rule."""
    access = request.guard.access
    forum = access.forum

    rule = await AutomodRule.objects.filter(id=rule_id, forum_id=forum.id).first()
    if not rule:
        raise HTTPException(404, "Rule not found")

    await AutomodRule.objects.filter(id=rule.id).delete()

    uid = get_uid(request)
    await _log_forum_action(
        uid, forum.id, "automod_delete", reason=f"rule {rule_id} deleted"
    )
    return Response.json({"ok": True})


async def _run_automod(
    forum_id: int,
    trigger: AutomodTrigger,
    post: Post | None = None,
    comment: Comment | None = None,
    user: Member | None = None,
) -> list[str]:
    """Execute automod rules for a forum event. Returns list of actions taken."""
    rules = await AutomodRule.objects.filter(
        forum_id=forum_id,
        trigger=trigger.value,
        is_active=True,
    ).all()
    actions_taken = []

    for rule in rules:
        try:
            condition = AutomodConditionSchema.model_validate(rule.condition)
        # A stored condition that no longer validates is that rule's defect:
        # skip the rule, keep moderating with the rest. Nothing else is caught.
        except (ValidationError, ValidationErrors) as exc:
            logger.warning(
                "Automod rule {rid}: invalid condition: {err}",
                rid=rule.id,
                err=str(exc),
            )
            continue

        # Evaluate conditions against validated schema fields
        matched = True
        if condition.min_karma is not None:
            # Automod triggers ONLY if user karma is BELOW threshold (spam from low-karma users)
            user_karma = user.karma if user else 0
            if user_karma >= condition.min_karma:
                matched = False
        if condition.contains_words is not None:
            text = ""
            if post:
                text = (post.title + " " + post.text).lower()
            elif comment:
                text = comment.text.lower()
            if not any(w.lower() in text for w in condition.contains_words):
                matched = False
        if condition.link_count_gt is not None and post:
            link_count = post.text.count("http://") + post.text.count("https://")
            if post.url:
                link_count += 1
            if link_count <= condition.link_count_gt:
                matched = False

        if not matched:
            continue

        # Execute action
        action_val = rule.action if isinstance(rule.action, str) else rule.action.value
        target_user_id = user.id if user else None
        if action_val == AutomodAction.REMOVE.value:
            if post:
                # The soft delete moves the forum's post count with it.
                await Post.objects.filter(id=post.id).delete()
                action_desc = f"removed post {post.id}"
            elif comment:
                await Comment.objects.filter(id=comment.id).delete()
                action_desc = f"removed comment {comment.id}"
            else:
                continue
            actions_taken.append(action_desc)
            await _log_forum_action(
                None,
                forum_id,
                f"automod_{action_val}",
                reason=f"Rule {rule.id}: {action_desc}",
                target_user_id=target_user_id,
            )
        elif action_val == AutomodAction.FLAG.value:
            target_post_id = post.id if post else None
            target_comment_id = None if post else comment.id
            await SpamReport(
                reporter_id=None,  # automod, not an account
                post_id=target_post_id,
                comment_id=target_comment_id,
                reason=f"automod: rule {rule.id}",
            ).save()
            action_desc = "flagged for review"
            actions_taken.append(action_desc)
            await _log_forum_action(
                None,
                forum_id,
                f"automod_{action_val}",
                reason=f"Rule {rule.id}: {action_desc}",
                target_user_id=target_user_id,
            )
        elif action_val == AutomodAction.NOTIFY_MODS.value:
            # Notify mods/admins only — SQL-level filter
            mods = await ForumMember.objects.filter(
                forum_id=forum_id,
                role__in=[ForumRole.MODERATOR.value, ForumRole.ADMIN.value],
            ).all()
            await notify(
                [m.user_id for m in mods],
                AUTOMOD.name,
                target=(_about(post.id, None) if post else _about(None, comment.id)),
                message=f"Automod triggered on {'post' if post else 'comment'}",
                data={"post_id": post.id if post else comment.post_id},
            )
            action_desc = f"notified {len(mods)} mods"
            actions_taken.append(action_desc)
            await _log_forum_action(
                None,
                forum_id,
                f"automod_{action_val}",
                reason=f"Rule {rule.id}: {action_desc}",
                target_user_id=target_user_id,
            )

    if actions_taken:
        _cache.clear()
    return actions_taken


# ---------------------------------------------------------------------------
# Health check
# ---------------------------------------------------------------------------


app.mount_health()
mount_docs(app)
app.mount_version()


@app.get("/robots.txt")
async def robots_txt(request):
    """Crawler rules."""
    body = "User-agent: *\nAllow: /\nDisallow: /admin/\nDisallow: /account\nDisallow: /messages\n"
    return Response(body=body.encode(), content_type="text/plain")


@app.get("/.well-known/security.txt")
async def security_txt(request):
    """Security contact information (RFC 9116)."""
    body = "Contact: security@example.com\nPreferred-Languages: en\n"
    return Response(body=body.encode(), content_type="text/plain")


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

if __name__ == "__main__":
    _port = int(_sys.argv[1]) if len(_sys.argv) > 1 else get_service("hypernews").port
    app.run(port=_port)
