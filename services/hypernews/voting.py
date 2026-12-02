"""
HyperNews Voting System — abuse prevention, trust tiers, social graph analytics.

Phase 1: Race condition fix, ban/mute enforcement, vote rate limiting,
         self-vote prevention, rapid-fire detection.
Phase 2: Time-decay ranking (hot_score, controversy, velocity).
Phase 3: Trust tiers + weighted votes.
Phase 4: Vote graph, social analytics, ring detection.
Phase 5: Meta-moderation (agree/disagree, tags, mod notes, auto-hide).
Phase 6: Eigenvector centrality, community detection, domain authority.
"""

from dataclasses import dataclass
from datetime import datetime
from datetime import timedelta as _timedelta

from hyperdjango import HTTPException
from hyperdjango.auth.user import User
from hyperdjango.clock import utc_now
from hyperdjango.database import get_db
from hyperdjango.enums import Enum
from hyperdjango.expressions import Avg, Coalesce, Count, Q, Sum
from hyperdjango.keybuilder import injective_join
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.ratelimit import admit
from hyperdjango.retention import Retention
from hyperdjango.security import (
    SecurityEvent,
    arecord_security_event,
    get_security_log,
    record_security_event,
)

from .models import (
    Comment,
    Forum,
    Member,
    Post,
    Vote,
    one_per_target,
    one_target,
    tallies,
    target_indexes,
)


class TargetType(Enum):
    POST = "post"
    COMMENT = "comment"


class Visibility(Enum):
    MOD_ONLY = "mod_only"
    AUTHOR_VISIBLE = "author_visible"
    PUBLIC = "public"


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

VOTE_RATE_LIMIT = 30  # max votes per window
VOTE_RATE_WINDOW = 60  # seconds
RAPID_FIRE_THRESHOLD = 10  # votes in RAPID_FIRE_WINDOW triggers flag
RAPID_FIRE_WINDOW = 10  # seconds
DOWNVOTE_MIN_ACCOUNT_AGE_DAYS = 7  # accounts must be 7+ days old to downvote
STAFF_VOTE_WEIGHT = 3.0  # minimum weight for staff votes


# ---------------------------------------------------------------------------
# Trust Tiers — karma-based privilege levels
# ---------------------------------------------------------------------------


class TrustTier(TimestampMixin, Model):
    class Meta:
        table = "hn_trust_tiers"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)
    min_karma: int = Field()
    max_karma: int = Field(default=-1)
    vote_weight: float = Field(default=1.0)
    can_downvote: bool = Field(default=False)
    can_flag: bool = Field(default=False)
    can_meta_moderate: bool = Field(default=False)
    mod_power: float = Field(default=0.0)


# In-process tier cache — loaded once at startup, rarely changes
_tier_cache: list[TrustTier] | None = None


async def get_user_tier(karma: int) -> TrustTier:
    """Resolve user's trust tier from karma. Uses in-process cache."""
    global _tier_cache
    if _tier_cache is None:
        _tier_cache = list(await TrustTier.objects.order_by("min_karma").all())
    if not _tier_cache:
        # Fallback if tiers not seeded — return a default
        return TrustTier(id=0, name="default", min_karma=0, vote_weight=1.0)
    for tier in reversed(_tier_cache):
        if karma >= tier.min_karma:
            return tier
    return _tier_cache[0]


def invalidate_tier_cache() -> None:
    """Call when trust tiers are modified via admin."""
    global _tier_cache
    _tier_cache = None


async def check_downvote_permission(member: Member, value: int) -> None:
    """Enforce downvote restrictions: tier + membership age.

    The age is the member record's: how long the account has been part of
    this community, which is what a downvote privilege is earned by.
    """
    if value >= 0:
        return
    tier = await get_user_tier(member.karma)
    if not tier.can_downvote:
        raise HTTPException(
            403, f"Downvoting requires {100}+ karma (your tier: {tier.name})"
        )
    account_age = (utc_now() - member.created_at).days
    if account_age < DOWNVOTE_MIN_ACCOUNT_AGE_DAYS:
        raise HTTPException(
            403,
            f"Account must be {DOWNVOTE_MIN_ACCOUNT_AGE_DAYS}+ days old to downvote",
        )


async def get_vote_weight(member: Member, *, is_staff: bool) -> float:
    """The vote weight multiplier: the member's tier, raised for site staff.

    ``is_staff`` is the platform ``staff`` role of the voting session
    (``request.user.in_group("staff")``).
    """
    tier = await get_user_tier(member.karma)
    weight = tier.vote_weight
    if is_staff:
        weight = max(weight, STAFF_VOTE_WEIGHT)
    return weight


# ---------------------------------------------------------------------------
# Vote abuse checks
#
# Per-action limits (votes, submissions, comments, ...) are the routes'
# ``Require.rate(...)`` guards: the platform's configured limiter
# (RATE_LIMIT_BACKEND), one budget per account per action across every
# server process when it is the database.
# ---------------------------------------------------------------------------


async def check_self_vote(
    db, uid: int, post_id: int | None, comment_id: int | None
) -> None:
    """Prevent users from voting on their own content."""
    if post_id:
        post = await Post.objects.filter(id=post_id).first()
        if post is not None and post.author_id == uid:
            raise HTTPException(400, "Cannot vote on your own content")
    if comment_id:
        comment = await Comment.objects.filter(id=comment_id).first()
        if comment is not None and comment.author_id == uid:
            raise HTTPException(400, "Cannot vote on your own content")


async def check_rapid_fire(uid: int) -> None:
    """Refuse a burst of votes (more than RAPID_FIRE_THRESHOLD in
    RAPID_FIRE_WINDOW seconds) and record it as suspicious.

    The platform's configured limiter, as every other per-account limit
    here, under its own key and window.
    """
    admission = await admit(
        injective_join([f"member:{uid}", "vote_burst"]),
        RAPID_FIRE_THRESHOLD,
        RAPID_FIRE_WINDOW,
    )
    if not admission.allowed:
        record_security_event(
            SecurityEvent.SUSPICIOUS_INPUT,
            user_id=uid,
            detail=(
                f"rapid-fire voting: over {RAPID_FIRE_THRESHOLD} votes in "
                f"{RAPID_FIRE_WINDOW}s"
            ),
        )
        raise HTTPException(429, "Voting too fast")


async def ensure_trust_tiers() -> None:
    """Seed the trust tiers (idempotent) — called by the service's seed.

    Tables, indexes and the vote-tally CHECK constraints come from the model
    definitions through ``hyper setup``; the tiers are data, written here
    once, by the seed.
    """
    existing_tiers = await TrustTier.objects.count()
    if existing_tiers == 0:
        for name, min_k, max_k, weight, down, flag, meta, power in [
            ("new", 0, 9, 1.0, False, False, False, 0.0),
            ("established", 10, 99, 1.2, False, True, False, 0.5),
            ("trusted", 100, 499, 1.5, True, True, True, 1.0),
            ("authority", 500, -1, 2.0, True, True, True, 2.0),
        ]:
            tier = TrustTier(
                name=name,
                min_karma=min_k,
                max_karma=max_k,
                vote_weight=weight,
                can_downvote=down,
                can_flag=flag,
                can_meta_moderate=meta,
                mod_power=power,
            )
            await tier.save()

    invalidate_tier_cache()


async def refresh_hot_scores(db) -> None:
    """Recompute hot_score, controversy, velocity for recent posts.

    HN gravity: score / (age_hours + 2) ^ 1.8
    Controversy: (up + down) / (|up - down| + 1) — higher = more balanced votes
    Velocity: votes in last 2 hours / age in hours — detects rising content

    Only recomputes posts from last 7 days (older posts have near-zero hot scores).

    One set-based UPDATE in SQL: the scores are POWER and EXTRACT(EPOCH ...)
    arithmetic over each row's age, and the ORM has no expression for either
    function, so the ORM form would read every recent post into Python and
    write each one back.

    The rows are taken through ``FOR UPDATE SKIP LOCKED``: the refresh never
    waits on a post another writer holds (a vote, an edit, a moderator's bulk
    delete). A plain UPDATE locked the week's posts in scan order, and a bulk
    delete locking an overlapping set in another order deadlocked with it —
    PostgreSQL aborted one of the two. A score is derived and recomputed every
    tick, so a post skipped because it was being written is scored on the
    next one; a refresh that never waits cannot be half of a deadlock.

    A post's age is measured from a bound ``utc_now()``, not SQL ``now()``:
    ``created_at`` is stamped by ``save()`` on the platform clock, so the
    window and the age are judged on the clock that wrote it.
    """
    await db.execute(
        """
        UPDATE hn_posts AS p SET
            hot_score = GREATEST(p.weighted_score, p.score)::float / POWER(GREATEST(EXTRACT(EPOCH FROM ($1::timestamptz - p.created_at)) / 3600.0 + 2, 0.001), 1.8),
            controversy = CASE WHEN (p.upvotes + p.downvotes) >= 2
                THEN (p.upvotes + p.downvotes)::float / (ABS(p.upvotes - p.downvotes) + 1)
                ELSE 0 END,
            velocity = CASE WHEN EXTRACT(EPOCH FROM ($1::timestamptz - p.created_at)) > 0
                THEN GREATEST(p.weighted_score, p.score)::float / GREATEST(EXTRACT(EPOCH FROM ($1::timestamptz - p.created_at)) / 3600.0, 0.1)
                ELSE 0 END
        FROM (
            SELECT id FROM hn_posts
            WHERE is_deleted = false AND created_at > $1::timestamptz - INTERVAL '7 days'
            ORDER BY id
            FOR UPDATE SKIP LOCKED
        ) AS due
        WHERE p.id = due.id
    """,
        utc_now(),
    )


# ---------------------------------------------------------------------------
# Phase 4: Vote Graph — rich vote event tracking + social analytics
# ---------------------------------------------------------------------------


class VoteEvent(TimestampMixin, Model):
    """Rich vote audit trail for social graph analytics.

    Records who voted, what they voted on, who authored the target,
    the vote weight at time of casting, and the domain (for URL posts).
    Enables: user affinity graphs, domain authority, voting ring detection.
    """

    class Meta:
        table = "hn_vote_events"
        # Graph analytics reads 90 days; a vote event lives 180, then the
        # platform retention sweep (on the site scheduler) removes it.
        retention = Retention(keep=_timedelta(days=180))
        indexes = [
            Index(fields=("voter_id", "-created_at")),
            Index(fields=("voter_id", "target_author_id")),
            Index(fields=("target_author_id", "-created_at")),
            Index(fields=("domain",), where="domain != ''"),
        ]

    id: int = Field(primary_key=True, auto=True)
    voter_id: int = Field(foreign_key=User)
    target_type: TargetType = Field()
    target_id: int = Field()
    target_author_id: int = Field(foreign_key=User, on_delete="CASCADE")
    value: int = Field()  # +1 or -1
    weight: float = Field(default=1.0)
    voter_karma_at_time: int = Field()
    domain: str = Field(default="")
    created_at: datetime = Field(default="now()")


async def record_vote_event(
    db,
    voter_id: int,
    target_type: str,
    target_id: int,
    target_author_id: int,
    value: int,
    weight: float,
    voter_karma: int,
    domain: str,
) -> None:
    """Insert a rich vote event into the analytics table."""
    event = VoteEvent(
        voter_id=voter_id,
        target_type=target_type,
        target_id=target_id,
        target_author_id=target_author_id,
        value=value,
        weight=weight,
        voter_karma_at_time=voter_karma,
        domain=domain,
    )
    await event.save()


@dataclass(frozen=True, slots=True)
class AuthorAffinity:
    """How one voter has voted on one author's content."""

    author_id: int
    vote_count: int
    net_sentiment: int
    avg_weight: float


@dataclass(frozen=True, slots=True)
class DomainPreference:
    """How one voter has voted on one domain's links."""

    domain: str
    total_votes: int
    upvotes: int
    downvotes: int


@dataclass(frozen=True, slots=True)
class DomainAuthority:
    """A domain's standing: the weight of the upvotes its links drew."""

    domain: str
    total_votes: int
    weighted_upvotes: float
    avg_voter_karma: float | None


async def query_user_affinity(user_id: int, limit: int = 20) -> list[AuthorAffinity]:
    """The authors ``user_id`` votes on most, most-voted first."""
    rows = (
        await VoteEvent.objects.filter(voter_id=user_id)
        .values("target_author_id")
        .annotate(
            vote_count=Count("id"),
            net_sentiment=Sum("value"),
            avg_weight=Avg("weight"),
        )
        .order_by("-vote_count")
        .limit(limit)
        .all()
    )
    return [
        AuthorAffinity(
            author_id=r["target_author_id"],
            vote_count=r["vote_count"],
            net_sentiment=r["net_sentiment"],
            avg_weight=float(r["avg_weight"]),
        )
        for r in rows
    ]


async def query_domain_preferences(
    user_id: int, limit: int = 20
) -> list[DomainPreference]:
    """The domains ``user_id`` votes on, most-upvoted first."""
    rows = (
        await VoteEvent.objects.filter(voter_id=user_id)
        .exclude(domain="")
        .values("domain")
        .annotate(
            total_votes=Count("id"),
            upvotes=Count("id", filter=Q(value__gt=0)),
            downvotes=Count("id", filter=Q(value__lt=0)),
        )
        .order_by("-upvotes")
        .limit(limit)
        .all()
    )
    return [
        DomainPreference(
            domain=r["domain"],
            total_votes=r["total_votes"],
            upvotes=r["upvotes"],
            downvotes=r["downvotes"],
        )
        for r in rows
    ]


async def detect_voting_rings(db) -> list[tuple]:
    """Find mutual upvote pairs with high reciprocity (potential voting rings).

    Returns: [(user_a, user_b, a_votes_b, b_votes_a, reciprocity), ...]
    Reciprocity = min(a→b, b→a) / max(a→b, b→a) — 1.0 = perfectly mutual.

    Stays one SQL statement: it joins the grouped pair counts to themselves
    (a→b against b→a), which the ORM states only as a CTE body anyway, and
    the whole pass is one round trip over the vote history.
    """
    return await db.query_tuples(
        """
        WITH pair_counts AS (
            SELECT voter_id, target_author_id, COUNT(*) AS cnt
            FROM hn_vote_events
            WHERE value > 0 AND created_at > $1::timestamptz - INTERVAL '30 days'
            GROUP BY voter_id, target_author_id
            HAVING COUNT(*) >= 3
        ),
        mutual AS (
            SELECT a.voter_id AS user_a, a.target_author_id AS user_b,
                   a.cnt AS a_votes_b, b.cnt AS b_votes_a
            FROM pair_counts a
            JOIN pair_counts b ON a.voter_id = b.target_author_id
                              AND a.target_author_id = b.voter_id
            WHERE a.voter_id < a.target_author_id
        )
        SELECT user_a, user_b, a_votes_b, b_votes_a,
               LEAST(a_votes_b, b_votes_a)::float / GREATEST(a_votes_b, b_votes_a) AS reciprocity
        FROM mutual
        WHERE LEAST(a_votes_b, b_votes_a) >= 3
        ORDER BY (a_votes_b + b_votes_a) DESC
        LIMIT 50
    """,
        utc_now(),
    )


async def query_domain_authority(limit: int = 30) -> list[DomainAuthority]:
    """Domains most upvoted (by vote weight) in the last 30 days, with at
    least three votes."""
    since = utc_now() - _timedelta(days=30)
    rows = (
        await VoteEvent.objects.filter(created_at__gt=since)
        .exclude(domain="")
        .values("domain")
        .annotate(
            total_votes=Count("id"),
            weighted_upvotes=Coalesce(Sum("weight", filter=Q(value__gt=0)), 0.0),
            avg_voter_karma=Avg("voter_karma_at_time", filter=Q(value__gt=0)),
        )
        .filter(total_votes__gte=3)
        .order_by("-weighted_upvotes")
        .limit(limit)
        .all()
    )
    return [
        DomainAuthority(
            domain=r["domain"],
            total_votes=r["total_votes"],
            weighted_upvotes=float(r["weighted_upvotes"]),
            avg_voter_karma=None
            if r["avg_voter_karma"] is None
            else float(r["avg_voter_karma"]),
        )
        for r in rows
    ]


async def run_ring_detection(db) -> None:
    """Run ring detection and record suspicious pairs in the security log.

    The process's configured :class:`SecurityLog` (``set_security_log``) is
    the record; with none configured there is nowhere to write and nothing
    is computed.
    """
    if get_security_log() is None:
        return
    rings = await detect_voting_rings(db)
    for ring in rings:
        user_a, user_b, a_votes_b, b_votes_a, reciprocity = ring
        if reciprocity > 0.7:
            # A failed write is warned and the scan goes on to the next pair.
            await arecord_security_event(
                SecurityEvent.SUSPICIOUS_INPUT,
                detail=f"Voting ring: users {user_a}↔{user_b}, "
                f"mutual votes {a_votes_b}/{b_votes_a}, reciprocity {reciprocity:.2f}",
            )


# ---------------------------------------------------------------------------
# Phase 5: Meta-Moderation (LessWrong-inspired)
# ---------------------------------------------------------------------------

# Valid content quality tags
VALID_CONTENT_TAGS = frozenset(
    {
        "insightful",
        "needs-citation",
        "off-topic",
        "personal-attack",
        "factual-error",
        "spam",
        "duplicate",
    }
)

# Tags that trigger auto-hide when threshold reached
FLAG_TAGS = frozenset({"off-topic", "personal-attack", "spam"})
FLAG_HIDE_THRESHOLD = 3  # 3+ flag-type tags → auto-hide


class AgreementVote(TimestampMixin, Model):
    """Agree/disagree axis — separate from quality votes (LessWrong-style)."""

    class Meta:
        table = "hn_agreement_votes"
        indexes = one_per_target("user_id")
        constraints = [one_target("hn_agreement_votes")]
        counters = tallies("agree_count", "disagree_count")

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="CASCADE")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="CASCADE"
    )
    value: int = Field()  # +1 agree, -1 disagree
    created_at: datetime = Field(default="now()")


class ContentTag(TimestampMixin, Model):
    """Quality tags on content: insightful, off-topic, spam, etc."""

    class Meta:
        table = "hn_content_tags"
        indexes = [
            Index(fields=("post_id", "tag"), where="post_id IS NOT NULL"),
            Index(fields=("comment_id", "tag"), where="comment_id IS NOT NULL"),
        ]
        constraints = [one_target("hn_content_tags")]

    id: int = Field(primary_key=True, auto=True)
    user_id: int = Field(foreign_key=User)
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="CASCADE")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="CASCADE"
    )
    tag: str = Field()
    created_at: datetime = Field(default="now()")


class ModNote(TimestampMixin, Model):
    """Moderator notes on content or users. The note outlives what it is
    about: a deleted account or post leaves its column None."""

    class Meta:
        table = "hn_mod_notes"
        indexes = [
            Index(fields=("target_user_id",)),
            *target_indexes(),
        ]

    id: int = Field(primary_key=True, auto=True)
    moderator_id: int = Field(foreign_key=User)
    target_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="SET NULL")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="SET NULL"
    )
    note: str = Field()
    visibility: Visibility = Field(default=Visibility.MOD_ONLY)
    created_at: datetime = Field(default="now()")


class ModAction(TimestampMixin, Model):
    """Moderation action log for transparency.

    Covers both user-level actions (ban, mute) and forum-level actions
    (archive, lock, delete, transfer_admin, appoint_mod, remove_mod). Every
    target is a nullable foreign key: the record outlives the account, post,
    comment or forum it names (SET NULL), and names only what it is about.
    """

    class Meta:
        table = "hn_mod_actions"
        indexes = [
            Index(fields=("target_user_id", "-created_at")),
            Index(fields=("forum_id", "-created_at"), where="forum_id IS NOT NULL"),
            *target_indexes(),
        ]

    id: int = Field(primary_key=True, auto=True)
    # NULL: an automated action (auto-hide by community flags, automod), taken
    # by no account.
    moderator_id: int | None = Field(default=None, foreign_key=User)
    target_user_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL"
    )
    action: str = Field()
    reason: str = Field(default="")
    post_id: int | None = Field(default=None, foreign_key=Post, on_delete="SET NULL")
    comment_id: int | None = Field(
        default=None, foreign_key=Comment, on_delete="SET NULL"
    )
    forum_id: int | None = Field(default=None, foreign_key=Forum, on_delete="SET NULL")
    created_at: datetime = Field(default="now()")


class UserAffinity(TimestampMixin, Model):
    """Pairwise vote sentiment between users. UNLOGGED — recomputed from vote events."""

    class Meta:
        table = "hn_user_affinity"
        unlogged = True

    user_a: int = Field(primary_key=True)
    user_b: int = Field(primary_key=True)
    upvote_count: int = Field(default=0)
    downvote_count: int = Field(default=0)
    net_sentiment: int = Field(default=0)


class UserCentrality(TimestampMixin, Model):
    """Eigenvector centrality scores. UNLOGGED — recomputed from affinity graph."""

    class Meta:
        table = "hn_user_centrality"
        unlogged = True

    user_id: int = Field(primary_key=True)
    score: float = Field(default=1.0)
    prev_score: float = Field(default=0.0)
    iteration: int = Field(default=0)


class UserCommunity(TimestampMixin, Model):
    """Community detection assignments. UNLOGGED — recomputed from affinity graph."""

    class Meta:
        table = "hn_user_community"
        unlogged = True

    user_id: int = Field(primary_key=True)
    community_id: int = Field()
    iteration: int = Field(default=0)


async def apply_content_tag(
    db, user: Member, post_id: int | None, comment_id: int | None, tag: str
) -> None:
    """Apply a content quality tag. Checks tier permission and triggers auto-hide."""
    if tag not in VALID_CONTENT_TAGS:
        raise HTTPException(400, f"Invalid tag: {tag}")

    tier = await get_user_tier(user.karma)
    if not tier.can_flag:
        raise HTTPException(403, "Tagging requires 'established' tier (10+ karma)")

    # Check if tag already exists for this user+target (ORM-level dedup)
    existing = await ContentTag.objects.filter(
        user_id=user.id,
        post_id=post_id,
        comment_id=comment_id,
        tag=tag,
    ).first()
    if not existing:
        ct = ContentTag(
            user_id=user.id, post_id=post_id, comment_id=comment_id, tag=tag
        )
        await ct.save()

    # Auto-hide check: count flag-type tags on this content
    if tag in FLAG_TAGS:
        await check_auto_hide(post_id=post_id, comment_id=comment_id)


async def cleanup_orphaned_data(
    db, post_id: int | None = None, comment_id: int | None = None
) -> None:
    """Clean up votes, events, tags, agreements when content is soft-deleted."""
    if post_id:
        await Vote.objects.filter(post_id=post_id).delete()
        await AgreementVote.objects.filter(post_id=post_id).delete()
        await ContentTag.objects.filter(post_id=post_id).delete()
        await VoteEvent.objects.filter(
            target_type=TargetType.POST.value, target_id=post_id
        ).delete()
    if comment_id:
        await Vote.objects.filter(comment_id=comment_id).delete()
        await AgreementVote.objects.filter(comment_id=comment_id).delete()
        await ContentTag.objects.filter(comment_id=comment_id).delete()
        await VoteEvent.objects.filter(
            target_type=TargetType.COMMENT.value, target_id=comment_id
        ).delete()


async def check_auto_hide(
    post_id: int | None = None, comment_id: int | None = None
) -> None:
    """Auto-hide content when flag-type tags reach the threshold.

    The hide, the cleanup of the content's votes and tags and the audit line
    commit together; the forum's post count follows the soft delete in the
    same statement (``Post.Meta.counters``). The audit line names no
    moderator (``moderator_id`` NULL): the community's flags hid it, not an
    account, and the column is a foreign key to the platform's accounts.
    """
    db = get_db()

    if post_id:
        flag_count = await ContentTag.objects.filter(
            post_id=post_id,
            tag__in=list(FLAG_TAGS),
        ).count()
        if flag_count >= FLAG_HIDE_THRESHOLD:
            post = await Post.objects.filter(id=post_id).first()
            if post is None:
                return
            async with db.transaction():
                # The soft delete moves only a live row: a post something
                # else hid meanwhile is left as it is, and nothing is counted.
                if not await Post.objects.filter(id=post_id).delete():
                    return
                await cleanup_orphaned_data(db, post_id=post_id)
                await ModAction(
                    moderator_id=None,
                    action="auto_hide",
                    post_id=post_id,
                    forum_id=post.forum_id,
                    reason=f"Auto-hidden: {flag_count} flags",
                ).save()

    if comment_id:
        flag_count = await ContentTag.objects.filter(
            comment_id=comment_id,
            tag__in=list(FLAG_TAGS),
        ).count()
        if flag_count >= FLAG_HIDE_THRESHOLD:
            comment = await Comment.objects.filter(id=comment_id).first()
            if comment is None:
                return
            post = await Post.objects.with_deleted().filter(id=comment.post_id).first()
            async with db.transaction():
                if not await Comment.objects.filter(id=comment_id).delete():
                    return
                await cleanup_orphaned_data(db, comment_id=comment_id)
                await ModAction(
                    moderator_id=None,
                    action="auto_hide",
                    comment_id=comment_id,
                    forum_id=post.forum_id if post is not None else None,
                    reason=f"Auto-hidden: {flag_count} flags",
                ).save()


# ---------------------------------------------------------------------------
# Phase 6: Eigenvector Centrality + Community Detection + Domain Authority
# ---------------------------------------------------------------------------
#
# The graph passes below stay set-based SQL on purpose. Each is an
# INSERT ... SELECT ... GROUP BY into an UNLOGGED scratch table, or one power /
# label-propagation iteration as UPDATE ... FROM a CTE over the whole graph:
# the ORM has neither INSERT-from-SELECT nor UPDATE-from-a-CTE, and the ORM
# form would pull every edge into Python once per iteration.

CENTRALITY_ITERATIONS = 15
CENTRALITY_CONVERGENCE = 0.001
COMMUNITY_ITERATIONS = 10


async def refresh_user_affinity(db) -> None:
    """Refresh the UNLOGGED user affinity matrix from vote events (last 90 days).

    Aggregates voter→author pairs with upvote/downvote counts and net sentiment.
    """
    await db.execute("DELETE FROM hn_user_affinity")
    await db.execute(
        """
        INSERT INTO hn_user_affinity (user_a, user_b, upvote_count, downvote_count, net_sentiment)
        SELECT voter_id, target_author_id,
               SUM(CASE WHEN value > 0 THEN 1 ELSE 0 END),
               SUM(CASE WHEN value < 0 THEN 1 ELSE 0 END),
               SUM(value)
        FROM hn_vote_events
        WHERE created_at > $1::timestamptz - INTERVAL '90 days'
        GROUP BY voter_id, target_author_id
        HAVING COUNT(*) >= 2
    """,
        utc_now(),
    )


async def compute_eigenvector_centrality(db) -> None:
    """Compute eigenvector centrality via power iteration (pure SQL).

    Each user's score = normalized sum of (neighbor_score * edge_weight)
    for all incoming positive edges. Converges in ~10-15 iterations.
    """
    # Initialize all active users with score 1.0. A ban's expiry is judged
    # on the platform clock it was written on (the timeline's), never the
    # database's now().
    await db.execute("DELETE FROM hn_user_centrality")
    await db.execute(
        """
        INSERT INTO hn_user_centrality (user_id, score, prev_score)
        SELECT DISTINCT id, 1.0, 0.0 FROM hn_members u
        WHERE NOT EXISTS (
            SELECT 1 FROM hyper_status_events e
            WHERE e.entity_type = 'user' AND e.entity_id = u.id
            AND e.status = 'banned' AND e.ended_at IS NULL
            AND (e.expires_at IS NULL OR e.expires_at > $1::timestamptz)
        )
    """,
        utc_now(),
    )

    for i in range(CENTRALITY_ITERATIONS):
        # One power iteration: new_score = Σ(neighbor_score × edge_weight) / L2_norm
        await db.execute(
            """
            WITH incoming AS (
                SELECT a.user_b AS user_id,
                       SUM(c.score * a.net_sentiment::float
                           / GREATEST(a.upvote_count + a.downvote_count, 1))
                       AS weighted_sum
                FROM hn_user_affinity a
                JOIN hn_user_centrality c ON c.user_id = a.user_a
                WHERE a.net_sentiment > 0
                GROUP BY a.user_b
            ),
            norm AS (
                SELECT GREATEST(SQRT(SUM(weighted_sum * weighted_sum)), 1e-10) AS l2
                FROM incoming
            )
            UPDATE hn_user_centrality uc
            SET prev_score = uc.score,
                score = COALESCE(i.weighted_sum / n.l2, 0.001),
                iteration = $1
            FROM incoming i, norm n
            WHERE uc.user_id = i.user_id
        """,
            i + 1,
        )

        # Check convergence
        delta = await db.query_tuples(
            "SELECT MAX(ABS(score - prev_score)) FROM hn_user_centrality"
        )
        if delta and delta[0][0] is not None and delta[0][0] < CENTRALITY_CONVERGENCE:
            break


async def compute_community_detection(db) -> None:
    """Community detection via label propagation (pure SQL).

    Each user starts as their own community. Iteratively adopts the
    most common label among positively-connected neighbors.
    """
    # Initialize: each user is their own community (a ban judged on the
    # platform clock, as above)
    await db.execute("DELETE FROM hn_user_community")
    await db.execute(
        """
        INSERT INTO hn_user_community (user_id, community_id)
        SELECT id, id FROM hn_members u
        WHERE NOT EXISTS (
            SELECT 1 FROM hyper_status_events e
            WHERE e.entity_type = 'user' AND e.entity_id = u.id
            AND e.status = 'banned' AND e.ended_at IS NULL
            AND (e.expires_at IS NULL OR e.expires_at > $1::timestamptz)
        )
    """,
        utc_now(),
    )

    for i in range(COMMUNITY_ITERATIONS):
        # One iteration: adopt most common neighbor label
        changed = await db.execute(
            """
            WITH neighbor_labels AS (
                SELECT a.user_a AS user_id,
                       c.community_id AS neighbor_community,
                       SUM(a.net_sentiment) AS weight
                FROM hn_user_affinity a
                JOIN hn_user_community c ON c.user_id = a.user_b
                WHERE a.net_sentiment > 0
                GROUP BY a.user_a, c.community_id
            ),
            best_label AS (
                SELECT DISTINCT ON (user_id) user_id, neighbor_community
                FROM neighbor_labels
                ORDER BY user_id, weight DESC
            )
            UPDATE hn_user_community uc
            SET community_id = bl.neighbor_community,
                iteration = $1
            FROM best_label bl
            WHERE uc.user_id = bl.user_id AND uc.community_id != bl.neighbor_community
        """,
            i + 1,
        )
        # db.execute() returns the affected-row count; zero rows changed = converged
        if changed == 0:
            break


async def query_communities(db, limit: int = 20) -> list[tuple]:
    """Get community clusters with member counts.

    Returns: [(community_id, member_count, member_usernames), ...]

    Stays one SQL statement: each cluster's usernames are aggregated in karma
    order (``ARRAY_AGG(... ORDER BY ...)``) over a three-table join, which
    has no ORM aggregate — the platform ``ArrayAgg`` is not an expression a
    ``values().annotate()`` takes.
    """
    return await db.query_tuples(
        """
        SELECT uc.community_id, COUNT(*) AS members,
               ARRAY_AGG(u.username ORDER BY m.karma DESC) AS usernames
        FROM hn_user_community uc
        JOIN hyper_users u ON u.id = uc.user_id
        JOIN hn_members m ON m.id = uc.user_id
        GROUP BY uc.community_id
        HAVING COUNT(*) >= 2
        ORDER BY members DESC
        LIMIT $1
    """,
        limit,
    )


@dataclass(frozen=True, slots=True)
class CentralityLeader:
    """A member ranked by eigenvector centrality in the vote graph."""

    user_id: int
    username: str
    score: float
    karma: int


async def query_centrality_leaders(limit: int = 20) -> list[CentralityLeader]:
    """The members with the highest eigenvector centrality, highest first."""
    ranked = await UserCentrality.objects.order_by("-score").limit(limit).all()
    ids = [r.user_id for r in ranked]
    names = {
        u["id"]: u["username"]
        for u in await User.objects.filter(id__in=ids).values("id", "username").all()
    }
    karma = {m.id: m.karma for m in await Member.objects.filter(id__in=ids).all()}
    return [
        CentralityLeader(
            user_id=r.user_id,
            username=names[r.user_id],
            score=r.score,
            karma=karma[r.user_id],
        )
        for r in ranked
        if r.user_id in names and r.user_id in karma
    ]


async def run_graph_analytics(db) -> None:
    """Full graph analytics pipeline: affinity → centrality → communities.

    Called periodically (daily) from the background refresh thread.
    """
    await refresh_user_affinity(db)
    await compute_eigenvector_centrality(db)
    await compute_community_detection(db)
