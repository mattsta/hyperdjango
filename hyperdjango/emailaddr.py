"""The one rule for whether a string is an email address.

Four places used to answer this and no two agreed, which mattered because they
sit in front of different sinks. The validation engine's ``EmailStr`` accepted a
trailing newline, a NUL, a tab, a DEL and a C0 control; the form field accepted
a full ``\\r\\n``-separated header block and then handed it to a mailer; the model
field rejected all of them. Two of the four were byte-identical regexes, one of
them dead code that carried the comment explaining the very attack its own
module then let through.

An address that reaches a sink with a control character in it is not a
formatting problem. ``a@b.co\\r\\nBcc: attacker@example.com`` is a mail header
injection; a trailing newline carries into a log line, a shell argument, an
``Set-Cookie`` value, anything that is line-delimited. So the rule is anchored
with ``\\Z`` rather than ``$``: ``$`` also matches immediately before a trailing
newline, which is exactly the byte that must not pass.

This is deliberately a syntactic check of the addr-spec shape, not a claim that
the mailbox exists or that the address is one RFC 5322 would accept in full
generality (quoted local parts, comments and folding whitespace are refused).
Delivery is what proves an address, and the only useful job here is to make sure
nothing downstream is handed a string it will mis-parse.
"""

import re

from hyperdjango.immortal_compat import immortal

__all__ = ["EMAIL_MAX_LENGTH", "EMAIL_PATTERN", "is_valid_email"]

EMAIL_MAX_LENGTH = 320
"""Longest address accepted: 64-octet local part + "@" + 255-octet domain."""

EMAIL_PATTERN = (
    r"^[a-zA-Z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-zA-Z0-9]"
    r"(?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?"
    r"(?:\.[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?)+\Z"
)
"""The address grammar, as one pattern both engines read.

Python compiles it for :func:`is_valid_email`; a model that stores an address
declares it as the column's CHECK (``Q(email__regex=EMAIL_PATTERN)``), and
PostgreSQL's regex engine reads the same text the same way: the character
classes, ``(?:...)`` and ``\\Z`` (end of string, not before a final newline)
mean the same in both. The domain needs at least one dot — the ``+`` on the
dotted-label group: a bare hostname is resolvable inside one network and
meaningless as an address anywhere a message actually leaves.

`\\Z`, not `$`: `$` also matches before a trailing newline, so "a@b.co\\n"
would validate as an address and carry the newline into every sink.
"""

# Pinned: every account construction, form email field and EmailField write
# reads this pattern, and an ordinary module-level pattern is one reference
# count every validating thread writes — `is_valid_email` read 7 % of the
# machine's control at 24 threads with it ordinary (rule 1,
# docs/performance-ramp.md).
_EMAIL_RE = immortal(re.compile(EMAIL_PATTERN))
# 320 is past the interpreter's immortal small ints, and the length check
# reads it by name on every call.


def is_valid_email(value: str) -> bool:
    """Whether ``value`` is a syntactically valid email address."""
    if not value or len(value) > EMAIL_MAX_LENGTH:
        return False
    return _EMAIL_RE.match(value) is not None
