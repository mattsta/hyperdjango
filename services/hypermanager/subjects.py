"""
HyperManager subject grammar + prefix-matching authority.

The GRAMMAR (what a subject, a prefix and a kind may be) is the platform's,
``hyperdjango.changefeed`` — one authority every producer checks a record
against before it is queued and this hub validates a request body with. The
prefix MATCHING (which grant or subscription covers which subject) is the
hub's and lives here. Kept dependency-free (no signing key, no ORM) so the
client can import it for delivery-side filtering — ``models`` re-exports
every name here.
"""

from hyperdjango.changefeed import (
    KIND_RE,
    MAX_PREFIX_LEN,
    MAX_SUBJECT_LEN,
    PREFIX_PATTERN,
    SUBJECT_PATTERN,
    valid_prefix,
    valid_subject,
)
from hyperdjango.changefeed import SEGMENT_RE as SUBJECT_SEGMENT_RE

__all__ = [
    "KIND_RE",
    "MAX_PREFIX_LEN",
    "MAX_SUBJECT_LEN",
    "PREFIX_PATTERN",
    "SUBJECT_PATTERN",
    "SUBJECT_SEGMENT_RE",
    "prefix_covered",
    "subject_matches",
    "valid_prefix",
    "valid_subject",
]


def subject_matches(prefix: str, subject: str) -> bool:
    """Prefix semantics: 'a/b/' covers the subtree; 'a/b' covers the exact
    subject and its subtree. Empty prefix matches nothing (fail closed)."""
    if not prefix:
        return False
    if prefix.endswith("/"):
        return subject.startswith(prefix)
    return subject == prefix or subject.startswith(prefix + "/")


def prefix_covered(grant: str, requested: str) -> bool:
    """True when a subscription for ``requested`` is authorized by ``grant``:
    every subject matching ``requested`` also matches ``grant``. Both are
    prefix strings (trailing slash optional). Fail closed on empties.

    ``subject_matches`` is the single matching authority. A requested exact
    prefix ("a/b") must have its EXACT node covered by the grant; a requested
    subtree ("a/b/") only requires its children covered — so the trailing slash
    is preserved here, never stripped from both sides. (Stripping widened a
    subtree-only grant "a/b/" to admit the exact node "a/b", which that grant
    excludes: a one-subject authorization leak.)"""
    if not grant or not requested:
        return False
    root = requested.rstrip("/")
    if not root:
        return False
    # Probe the grant with the tightest representative subject of the request:
    # the exact node for "a/b" (covering it covers the whole subtree too), or,
    # for the subtree form "a/b/", a child under it. \x00 is not a legal subject
    # character, so the probe can never spuriously complete a grant segment
    # boundary and widen coverage.
    probe = root + "/\x00" if requested.endswith("/") else root
    return subject_matches(grant, probe)
