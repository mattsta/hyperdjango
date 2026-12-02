"""
HyperNews models — HackerNews/Reddit clone with multi-forum architecture.

Models with PostgreSQL-backed storage, prefixed tables to avoid conflicts.
IDMixin on Post for opaque external IDs (enumeration-resistant; still authorize every access — not IDOR protection on their own).

Accounts are the platform's: every author, voter, member and moderator column
is a foreign key to ``hyper_users`` (:class:`hyperdjango.auth.user.User`), and
the community's own per-account record is :class:`Member`, keyed by that id.

Forum model enables subreddit-style communities — each forum has its own posts,
rules, moderators, and settings. Posts are scoped to forums via forum_id FK.

Every reference is a real foreign key: a column that may name nothing is
nullable (a front-page post has no forum, an automod report no reporter), and
a row that is about a post OR a comment says which with exactly one of its two
keys, held by a CHECK (:func:`one_target`). Search documents are declared
(``Meta.search``), so the index and the query cannot differ.
"""

from datetime import datetime

from hyperdjango.auth.profiles import AccountProfileMixin, register_profile
from hyperdjango.auth.user import User
from hyperdjango.constraints import Check
from hyperdjango.counters import CounterCache
from hyperdjango.enums import Enum
from hyperdjango.expressions import F
from hyperdjango.fields import SlugField, create_field
from hyperdjango.mixins import SoftDeleteMixin, TimestampMixin
from hyperdjango.models import Field, Index, Model, Q
from hyperdjango.postgres import SearchSpec
from hyperdjango.public_id import IDMixin, IDMode
from hyperdjango.timeline import StatusTimelineMixin
from hyperdjango.types import JSONValue
from hyperdjango.write_authority import WriteAuthority, authority_objects


class ReportState(Enum):
    PENDING = "pending"
    REVIEWED = "reviewed"
    DISMISSED = "dismissed"
    ACTIONED = "actioned"


class ForumRole(Enum):
    SUBSCRIBER = "subscriber"
    MODERATOR = "moderator"
    ADMIN = "admin"


class PostState(Enum):
    DRAFT = "draft"
    PUBLISHED = "published"


class AwardType(Enum):
    INSIGHTFUL = "insightful"
    WELL_WRITTEN = "well_written"
    HELPFUL = "helpful"
    FUNNY = "funny"


class AutomodTrigger(Enum):
    NEW_POST = "new_post"
    NEW_COMMENT = "new_comment"
    REPORT_THRESHOLD = "report_threshold"


class AutomodAction(Enum):
    REMOVE = "remove"
    FLAG = "flag"
    NOTIFY_MODS = "notify_mods"


class PollType(Enum):
    SINGLE_CHOICE = "single_choice"
    MULTIPLE_CHOICE = "multiple_choice"


class Member(StatusTimelineMixin, AccountProfileMixin):
    """HyperNews's view of a platform account.

    The account itself — username, email, password, whether it is active, its
    RBAC roles — is :class:`hyperdjango.auth.user.User` (``hyper_users``).
    Staff is the platform ``staff`` role, read from the session
    (``request.user.in_group("staff")``) or ``Require.staff()``. What is left
    is the community's own record of a person: the name and bio shown on a
    profile, the karma their content earned, and their moderation history.

    The primary key IS the account's id (a one-to-one extension, not a second
    identity: :class:`~hyperdjango.auth.profiles.AccountProfileMixin`), so the
    moderation timeline this model declares is keyed by the same id every
    platform guard reads: ``Require.not_banned()`` and
    ``Require.not_muted()`` answer from events recorded through
    :meth:`set_status` here, with no translation between two id spaces.

    Status categories:
    - moderation: banned, muted, warned — enforced via Require.not_banned() / not_muted()
    """

    class Meta:
        table = "hn_members"
        # Karma moves only by an atomic ``karma = karma + delta``: a vote on
        # the account's content and an award it gives both go through
        # adjust_karma, so no concurrent change is overwritten and no form,
        # serializer, set-based update or save() writes the counter.
        write_authority = WriteAuthority(
            services=("services.hypernews.models.Member",),
            columns=frozenset({"karma"}),
            verbs=(("karma", "Member.adjust_karma"),),
        )

    class TimelineConfig:
        entity_type = "user"
        categories = {
            "moderation": ["banned", "muted", "warned"],
        }

    display_name: str = Field(default="")
    bio: str = Field(default="")
    karma: int = Field(default=0, editable=False)
    website: str = Field(default="")
    location: str = Field(default="")
    avatar_url: str = Field(default="")
    github_username: str = Field(default="")

    @classmethod
    async def for_account(cls, user_id: int) -> Member:
        """The member record of a platform account, created on first use.

        Accounts are made by the platform (registration here, the admin panel,
        ``ensure_admin_user``, another application sharing ``hyper_users``), so
        the community record is created the first time the account acts here
        rather than by every path that can create an account.
        """
        member, _created = await cls.objects.get_or_create(id=user_id)
        return member

    @classmethod
    async def adjust_karma(cls, user_id: int, delta: int) -> None:
        """Move an account's karma by ``delta`` — the one karma writer.

        A vote on the account's content and an award it gives both land
        here, as one atomic ``karma = karma + delta``, so a concurrent vote
        can never overwrite another's change.
        """
        await (
            authority_objects(Member, Member)
            .filter(id=user_id)
            .update(karma=F("karma") + delta)
        )


# The platform's user page shows the record inline (one row: its key is the
# account's). Karma is earned, not typed — Member.adjust_karma owns it — so it
# is not a field there.
register_profile(
    Member,
    admin_fields=(
        "display_name",
        "bio",
        "website",
        "location",
        "avatar_url",
        "github_username",
    ),
)


class Forum(StatusTimelineMixin, TimestampMixin):
    """A community forum (subreddit-style). Each forum has its own posts, rules, and mods.

    Status categories (separate so forums can be archived AND hidden simultaneously):
    - archive: archived — read-only, browsable
    - lock: locked — no new posts, comments still visible
    - visibility: hidden — invisible in directory, only via direct URL
    is_public stays as a model field (structural config, not temporal status).
    """

    class Meta:
        table = "hn_forums"
        search = SearchSpec(fields=("name", "title", "description"))

    class TimelineConfig:
        entity_type = "forum"
        categories = {
            "archive": ["archived"],
            "lock": ["locked"],
            "visibility": ["hidden"],
        }

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)  # URL-safe slug: "python", "rust", "startups"
    title: str = Field()  # Display title: "Python Programming"
    description: str = Field(default="")  # Sidebar text (markdown)
    rules: str = Field(default="")  # Community rules (rendered in sidebar)
    is_public: bool = Field(
        default=True
    )  # Private forums require membership (structural, not temporal)
    created_by: int = Field(foreign_key=User)
    # Kept by the database from the rows they count (Meta.counters on
    # ForumMember and Post); never written here.
    subscriber_count: int = Field(default=0)
    post_count: int = Field(default=0)


class ForumMember(TimestampMixin, Model):
    """Forum membership — tracks who belongs to which forum and their role."""

    class Meta:
        table = "hn_forum_members"
        indexes = [
            Index(fields=("forum_id", "user_id"), unique=True),
        ]
        # Every membership, whatever its role, is a subscriber.
        counters = (CounterCache(Forum, "subscriber_count", fk="forum_id"),)

    id: int = Field(primary_key=True, auto=True)
    forum_id: int = Field(foreign_key=Forum)
    user_id: int = Field(foreign_key=User)
    role: ForumRole = Field(default=ForumRole.SUBSCRIBER)
    joined_at: datetime = Field(default="now()")


class Post(SoftDeleteMixin, IDMixin, TimestampMixin, Model):
    """A submission. Removal is a soft delete (``SoftDeleteMixin``): every ORM
    query sees live posts only — ``with_deleted()`` widens it — and
    ``delete()`` sets ``is_deleted``/``deleted_at`` once. The partial indexes
    and the few set-based raw SQL statements state ``NOT is_deleted``
    themselves."""

    class Meta:
        table = "hn_posts"
        indexes = [
            Index(fields=("forum_id", "-hot_score", "-id"), where="NOT is_deleted"),
            Index(fields=("forum_id", "-created_at", "-id"), where="NOT is_deleted"),
            # Serves the duplicate-crosspost lookup and the foreign-key check a
            # delete of the source post makes (so no NOT is_deleted here).
            Index(
                fields=("crosspost_source_id", "forum_id"),
                where="crosspost_source_id IS NOT NULL",
            ),
            Index(fields=("author_id", "-created_at"), where="NOT is_deleted"),
            # The aggregate front page's New and Ask tabs (no forum to prefix
            # by), newest first, keyset-paged on (created_at, id).
            Index(fields=("-created_at", "-id"), where="NOT is_deleted"),
            # The aggregate front page's ranked tabs, each covering the tab's
            # FULL sort key (the tie-breakers included): an index on the
            # first column alone leaves the planner an incremental sort to
            # break ties, chosen or not by the statistics of the moment.
            Index(fields=("-hot_score", "-id"), where="NOT is_deleted"),
            Index(fields=("-controversy", "-id"), where="NOT is_deleted"),
            Index(fields=("-velocity", "-id"), where="NOT is_deleted"),
            Index(fields=("-score", "-created_at", "-id")),
            Index(fields=("slug",)),
        ]
        # The search document: its GIN index (idx_hn_posts_search) and
        # Post.objects.search() are rendered from this one declaration.
        search = SearchSpec(fields=("title", "text"), weights={"title": "A"})
        # A forum's post count is its live, published posts: the insert, a
        # publish, a soft delete, a restore and a move between forums move
        # it, in the statement that makes the change.
        counters = (
            CounterCache(
                Forum,
                "post_count",
                fk="forum_id",
                where=Q(is_deleted=False, state=PostState.PUBLISHED),
            ),
        )
        # A vote tally never goes below zero — a write that decrements twice
        # is refused by the database instead of leaving a negative count.
        constraints = [
            Check("chk_hn_posts_upvotes_nonneg", Q(upvotes__gte=0)),
            Check("chk_hn_posts_downvotes_nonneg", Q(downvotes__gte=0)),
        ]

    class IDConfig:
        mode = IDMode.SIGNED
        alphabet = "CQ2VFx34f79pPr8hMcWjv5HgGwJRqX6m"
        # Keys derived per table from PUBLIC_ID_SECRETS (else SECRET_KEY).
        offset = 10000

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    slug: str = create_field(SlugField())
    url: str = Field(default="")
    text: str = Field(default="")
    author_id: int = Field(foreign_key=User)
    # None: a front-page post in no forum.
    forum_id: int | None = Field(default=None, foreign_key=Forum)
    score: int = Field(default=1)
    weighted_score: float = Field(default=0.0)
    upvotes: int = Field(default=0)
    downvotes: int = Field(default=0)
    hot_score: float = Field(default=0.0)
    controversy: float = Field(default=0.0)
    velocity: float = Field(default=0.0)
    comment_count: int = Field(default=0)
    state: PostState = Field(default=PostState.PUBLISHED)
    # The post this one crossposts, if it is a crosspost.
    crosspost_source_id: int | None = Field(
        default=None, foreign_key="hn_posts", on_delete="SET NULL"
    )
    is_pinned: bool = Field(default=False)
    pinned_by: int | None = Field(default=None, foreign_key=User, on_delete="SET NULL")
    agree_count: int = Field(default=0)
    disagree_count: int = Field(default=0)
    is_ask: bool = Field(default=False)
    is_show: bool = Field(default=False)


class Comment(SoftDeleteMixin, TimestampMixin, Model):
    """A reply on a post; soft-deleted like :class:`Post`."""

    class Meta:
        table = "hn_comments"
        indexes = [
            Index(fields=("post_id", "created_at")),
            # The replies of a comment: the thread's cascade on delete.
            Index(fields=("parent_id",), where="parent_id IS NOT NULL"),
        ]
        # A post's comment count is its live comments.
        counters = (
            CounterCache(
                Post, "comment_count", fk="post_id", where=Q(is_deleted=False)
            ),
        )
        constraints = [
            Check("chk_hn_comments_upvotes_nonneg", Q(upvotes__gte=0)),
            Check("chk_hn_comments_downvotes_nonneg", Q(downvotes__gte=0)),
        ]

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(foreign_key=Post)
    author_id: int = Field(foreign_key=User)
    # The comment this one replies to; None for a top-level comment.
    parent_id: int | None = Field(
        default=None, foreign_key="hn_comments", on_delete="CASCADE"
    )
    depth: int = Field(default=0)
    text: str = Field()
    score: int = Field(default=1)
    weighted_score: float = Field(default=0.0)
    upvotes: int = Field(default=0)
    downvotes: int = Field(default=0)
    agree_count: int = Field(default=0)
    disagree_count: int = Field(default=0)


def one_target(table: str) -> Check:
    """Exactly one of ``post_id`` / ``comment_id`` names the row's target.

    A vote, bookmark, report, award, agreement or tag is about a post or about
    a comment, never both and never neither; both columns are real nullable
    foreign keys, so the database holds the rule rather than a ``0`` meaning
    "not this one".
    """
    return Check(
        f"chk_{table}_one_target",
        Q(post_id__isnull=False, comment_id__isnull=True)
        | Q(post_id__isnull=True, comment_id__isnull=False),
    )


def one_per_target(*owner: str) -> list[Index]:
    """One row per ``owner`` columns per target: a unique index per arm.

    The target leads, so the same index serves the foreign-key check a delete
    of a post or comment makes (``WHERE post_id = $1``); led by the owner, that
    check would read the whole table once per deleted row.
    """
    return [
        Index(fields=("post_id", *owner), unique=True, where="post_id IS NOT NULL"),
        Index(
            fields=("comment_id", *owner),
            unique=True,
            where="comment_id IS NOT NULL",
        ),
    ]


def target_indexes() -> list[Index]:
    """An index on each arm of a post-or-comment reference, for the
    foreign-key check a delete of the target makes."""
    return [
        Index(fields=("post_id",), where="post_id IS NOT NULL"),
        Index(fields=("comment_id",), where="comment_id IS NOT NULL"),
    ]


def tallies(up: str, down: str) -> tuple[CounterCache, ...]:
    """A +1/-1 vote row counted into its post's or its comment's ``up`` and
    ``down`` columns — kept by the database with every insert, flip and
    removal of the vote."""
    return tuple(
        CounterCache(target, column, fk=fk, where=Q(value=value))
        for target, fk in ((Post, "post_id"), (Comment, "comment_id"))
        for column, value in ((up, 1), (down, -1))
    )


class Vote(TimestampMixin, Model):
    class Meta:
        table = "hn_votes"
        indexes = one_per_target("user_id")
        constraints = [one_target("hn_votes")]
        counters = tallies("upvotes", "downvotes")

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="CASCADE")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="CASCADE"
    )
    value: int = Field(default=1)


class AdminMessage(TimestampMixin, Model):
    class Meta:
        table = "hn_admin_messages"
        indexes = [
            Index(fields=("to_user_id",)),
        ]

    id: int = Field(primary_key=True, auto=True)
    from_user_id: int = Field(foreign_key=User)
    to_user_id: int = Field(foreign_key=User)
    subject: str = Field()
    body: str = Field()
    is_read: bool = Field(default=False)


class SpamReport(TimestampMixin, Model):
    """A report of a post or comment. ``reporter_id`` None: filed by automod."""

    class Meta:
        table = "hn_spam_reports"
        indexes = one_per_target("reporter_id")
        constraints = [one_target("hn_spam_reports")]

    id: int = Field(primary_key=True, auto=True)
    reporter_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="CASCADE")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="CASCADE"
    )
    reason: str = Field(default="")
    state: ReportState = Field(default=ReportState.PENDING)
    reviewed_by_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )


class Bookmark(TimestampMixin, Model):
    """Saved posts and comments. One per user+post or user+comment."""

    class Meta:
        table = "hn_bookmarks"
        indexes = one_per_target("user_id")
        constraints = [one_target("hn_bookmarks")]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="CASCADE")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="CASCADE"
    )


class PostRevision(TimestampMixin, Model):
    """Edit history for posts — every edit creates a new revision."""

    class Meta:
        table = "hn_post_revisions"
        indexes = [
            Index(fields=("post_id", "-created_at")),
        ]

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(foreign_key=Post)
    title: str = Field()
    text: str = Field(default="")
    edited_by: int = Field(foreign_key=User)
    edit_reason: str = Field(default="")


class Poll(TimestampMixin, Model):
    """Poll attached to a post — one poll per post."""

    class Meta:
        table = "hn_polls"

    id: int = Field(primary_key=True, auto=True)
    post_id: int = Field(unique=True, foreign_key=Post)
    question: str = Field()
    poll_type: PollType = Field(default=PollType.SINGLE_CHOICE)
    closes_at: str = Field(default="")  # ISO timestamp or "" for open-ended
    allow_add_options: bool = Field(default=False)


class PollOption(TimestampMixin, Model):
    """A choice in a poll."""

    class Meta:
        table = "hn_poll_options"

    id: int = Field(primary_key=True, auto=True)
    poll_id: int = Field(foreign_key=Poll)
    text: str = Field()
    position: int = Field(default=0)
    vote_count: int = Field(default=0)


class PollVote(TimestampMixin, Model):
    """A user's vote on a poll option."""

    class Meta:
        table = "hn_poll_votes"
        indexes = [
            Index(fields=("poll_id", "user_id", "option_id"), unique=True),
        ]
        counters = (CounterCache(PollOption, "vote_count", fk="option_id"),)

    id: int = Field(primary_key=True, auto=True)
    poll_id: int = Field(foreign_key=Poll)
    option_id: int = Field(foreign_key=PollOption)
    user_id: int = Field(foreign_key=User)


class UserFlair(TimestampMixin, Model):
    """Per-forum identity marker — assigned by mods or self-assigned."""

    class Meta:
        table = "hn_user_flairs"
        indexes = [
            Index(fields=("user_id", "forum_id"), unique=True),
        ]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    forum_id: int = Field(foreign_key=Forum)
    text: str = Field(default="")
    css_class: str = Field(default="custom")  # mod, admin, verified, custom
    # Who set it: the member themself for a self-assigned flair, a moderator
    # otherwise; None once that moderator's account is gone.
    assigned_by: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )

    @property
    def self_assigned(self) -> bool:
        return self.assigned_by == self.user_id


class Award(TimestampMixin, Model):
    """Community recognition — karma-gated badges on posts/comments."""

    class Meta:
        table = "hn_awards"
        indexes = [
            Index(fields=("post_id",), where="post_id IS NOT NULL"),
            Index(fields=("comment_id",), where="comment_id IS NOT NULL"),
        ]
        constraints = [one_target("hn_awards")]

    id: int = Field(primary_key=True, auto=True)
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="CASCADE")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="CASCADE"
    )
    user_id: int = Field(foreign_key=User)  # Who gave it
    award_type: AwardType = Field(default=AwardType.INSIGHTFUL)


class Sequence(TimestampMixin, Model):
    """Ordered collection of posts — LessWrong-style series."""

    class Meta:
        table = "hn_sequences"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    description: str = Field(default="")
    author_id: int = Field(foreign_key=User)
    is_public: bool = Field(default=True)


class SequenceEntry(TimestampMixin, Model):
    """A post's position in a sequence."""

    class Meta:
        table = "hn_sequence_entries"
        indexes = [
            Index(fields=("sequence_id", "post_id"), unique=True),
            Index(fields=("post_id",)),
        ]

    id: int = Field(primary_key=True, auto=True)
    sequence_id: int = Field(foreign_key=Sequence)
    post_id: int = Field(foreign_key=Post)
    position: int = Field(default=0)


class AutomodRule(TimestampMixin, Model):
    """Per-forum automated moderation rule."""

    class Meta:
        table = "hn_automod_rules"
        indexes = [
            Index(fields=("forum_id", "is_active"), where="is_active"),
        ]

    id: int = Field(primary_key=True, auto=True)
    forum_id: int = Field(foreign_key=Forum)
    trigger: AutomodTrigger = Field(default=AutomodTrigger.NEW_POST)
    # What the rule matches, as a JSONB document validated by
    # AutomodConditionSchema on the way in: {"min_karma": 10,
    # "contains_words": [...]}. A document, never JSON text.
    condition: dict[str, JSONValue] = Field(default_factory=dict)
    action: AutomodAction = Field(default=AutomodAction.FLAG)
    is_active: bool = Field(default=True)
    created_by: int = Field(foreign_key=User)
