"""Single authority for reading HTTP caching headers: the directive NAMES of a
Cache-Control header, and whether an If-None-Match already holds an ETag
(:func:`not_modified`, the end of this module).

Every caching or transforming component has to answer the same question — "did
the origin say ``no-store`` / ``private`` / ``no-transform``?" — and the answer
must not depend on how the sender spelled the header.

RFC 9111 lets a directive carry an argument (``max-age=600``) and lets that
argument be a quoted string naming header fields
(``private="Set-Cookie"``, ``no-cache="Set-Cookie"``). RFC 9110's ABNF also
permits optional whitespace around the ``=``, so ``private ="Set-Cookie"`` is a
legal spelling of the same directive.

The failure this prevents: normalizing before splitting. ``tok.strip().lower()``
followed by ``.split("=", 1)[0]`` leaves the whitespace that sat *before* the
``=`` attached to the name, so ``'private ="Set-Cookie"'`` yields the token
``'private '`` — which matches nothing, and the response is treated as freely
cacheable and freely transformable. Splitting FIRST and stripping the name
afterwards is the only order that is correct for every legal spelling.

Use ``split_directive_names`` for EVERY Cache-Control directive test. Do not
hand-roll ``directive.strip().lower() == ...``.
"""

from collections.abc import Mapping

__all__ = ["IF_NONE_MATCH", "not_modified", "split_directive_names"]


def split_directive_names(value: str) -> frozenset[str]:
    """Return the lower-cased directive names present in a Cache-Control value.

    Arguments are discarded — only the names are returned — so a caller asks
    ``"no-store" in split_directive_names(hdr)`` and gets the same answer for
    ``no-store``, ``no-store=x`` and ``no-store = "x"``.

    Args:
        value: a raw Cache-Control header value, possibly empty.

    Returns:
        The set of directive names, lower-cased and stripped of surrounding
        whitespace. Empty list items are dropped, so a trailing comma is fine.
    """
    names: set[str] = set()
    for token in value.split(","):
        # Split on the FIRST '=' before any normalization: whitespace preceding
        # the '=' belongs to the name's padding, not to the name.
        name = token.split("=", 1)[0].strip().lower()
        if name:
            names.add(name)
    return frozenset(names)


# ── If-None-Match ─────────────────────────────────────────────────────────────

#: The request header :func:`not_modified` reads. Named once: no other module
#: reads it (``tests/test_if_none_match_one_owner.py``).
IF_NONE_MATCH = "if-none-match"


def _opaque_tags(value: str) -> list[str] | None:
    """The opaque tags of an If-None-Match list, each with its quotes and
    without a weak prefix, or None for ``*``.

    RFC 9110 §8.8.3: ``entity-tag = [ "W/" ] DQUOTE *etagc DQUOTE``, where an
    ``etagc`` may be a comma — so the list is scanned tag by tag, never split
    on commas. A member that is not a quoted tag ends the scan: what follows
    it cannot be read as a tag of this list.
    """
    text = value.strip()
    if text == "*":
        return None
    tags: list[str] = []
    at = 0
    end = len(text)
    # bounded: If-None-Match is part of the request head, which the native
    # server refuses past its 8 KiB connection buffer (431), so one scan reads
    # at most that many characters
    while at < end:
        while at < end and text[at] in " \t,":
            at += 1
        if at >= end:
            break
        if text.startswith("W/", at):
            at += 2
        if at >= end or text[at] != '"':
            break
        close = text.find('"', at + 1)
        if close == -1:
            break
        tags.append(text[at : close + 1])
        at = close + 1
    return tags


def _opaque(etag: str) -> str:
    """``etag`` without its weak prefix: what weak comparison compares."""
    stripped = etag.strip()
    return stripped.removeprefix("W/")


def not_modified(headers: Mapping[str, str], etag: str) -> bool:
    """Whether a request carrying ``headers`` already holds the
    representation tagged ``etag`` — its If-None-Match is ``*`` or lists a
    tag that weakly matches — so the answer is a 304.

    The one If-None-Match reader (RFC 9110 §13.1.2): weak comparison (``W/``
    ignored on both sides), a member list read tag by tag (a quoted tag may
    hold a comma), ``"1"`` never matching ``"12"``. ``etag`` is the
    response's ETag header value, quoted, weak or strong.
    """
    value = headers.get(IF_NONE_MATCH)
    if not value:
        return False
    tags = _opaque_tags(value)
    if tags is None:
        return True
    own = _opaque(etag)
    return own in tags
