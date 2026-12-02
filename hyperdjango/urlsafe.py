"""The one place a URL is made safe to print.

A connection string is the most commonly printed configuration value the
platform has — a doctor hint, a diagnostic banner, an install preview, a
failure message — and it carries a password in the middle of it. Three
different pieces of code had worked that out independently and written their
own masker, each with its own replacement text, and a fourth (the doctor's
``database/db_connect`` FAIL hint) had not worked it out at all and printed
the first 40 characters of the DSN verbatim: for
``postgresql://svcuser:Sup3rS3cret@db.internal:5432/prod`` that is
``postgresql://svcuser:Sup3rS3cret@db.inte``. It fires on the
database-unreachable path, which is exactly when the output is pasted into a
ticket or captured as a CI artifact, and ``hyper doctor --json`` writes it to
a file.

So this module, and every site that prints a URL routes through it. Two
entry points, because output comes in two shapes: a value that IS a URL
(:func:`redact_url_password`) and a sentence that may CONTAIN one
(:func:`redact_urls_in_text`) — a driver's failure message, for instance,
which quotes the connection string it could not use.

Both fail closed. A URL this cannot parse is withheld entirely rather than
returned unchanged, because "I could not find a password in it" and "it has
no password" are different statements and only one of them is safe to act on.

A connection string does not have to be a URL. PostgreSQL accepts, and this
platform passes through, libpq's KEYWORD form — ``host=db user=app
password=secret dbname=orders`` — and the userinfo rule above finds nothing
in it, so such a ``DATABASE_URL`` used to print whole. The same keyword can
also appear in a URL's query, where libpq reads it as the same parameter. So
:func:`redact_conninfo_secrets` masks the value of every keyword that IS a
credential (:data:`SECRET_CONNINFO_KEYWORDS`) wherever one appears, and both
entry points run it before the userinfo rule. ``db.zig``'s ``redactDsn``
implements the identical rule on the native side, and
``scripts/test_conninfo_keyword_redaction.py`` holds the two to the same
answer byte for byte.
"""

from __future__ import annotations

import re
import string
from urllib.parse import urlsplit, urlunsplit

from hyperdjango.immortal_compat import immortal

#: What stands in for a withheld credential. One spelling, everywhere: an
#: operator who has learned to read it in one surface reads it in all of them.
REDACTED = "<redacted>"

#: What stands in for a URL that could not be parsed well enough to redact.
#: Withholding the whole value is the only safe answer — a string that failed
#: to parse as a URL may still be one, with a password in it.
REDACTED_URL = "<unparseable URL, redacted>"

#: libpq connection keywords whose value IS the credential. ``passfile``,
#: ``sslcert`` and ``sslkey`` name files rather than secrets, and an operator
#: reading a failure needs to see which file was used, so they are not here.
SECRET_CONNINFO_KEYWORDS: frozenset[str] = frozenset({"password", "sslpassword"})

#: libpq connection keywords whose value may CARRY a credential: a user name
#: typed as ``name:password`` -- a URL's userinfo pasted into the user field.
#: PostgreSQL looks a role up by that whole name and echoes it in its refusal,
#: so what follows the first colon (or, in a URL query, the ``%3A`` that
#: decodes to one) is withheld like a password. ``db.zig``'s
#: ``PAIRED_CONNINFO_KEYWORD`` is the same rule.
PAIRED_CONNINFO_KEYWORDS: frozenset[str] = frozenset({"user"})

#: ASCII whitespace, which is what libpq's conninfo parser separates on. Spelled
#: out rather than using :meth:`str.isspace`, which is Unicode-aware and would
#: end a value at a non-breaking space libpq reads as part of it.
_CONNINFO_SPACE: str = string.whitespace

#: What may introduce a keyword: the start of the string, ASCII whitespace, or
#: a URL query separator. Anything else means the text merely ENDS in the
#: keyword (``reset_password=1``), which is not a libpq parameter.
_QUERY_INTRODUCERS: str = "?&;"

#: Where an unquoted value ends in a URL query. A conninfo value ends only at
#: whitespace — ``&`` and ``;`` are ordinary password characters there — so the
#: two forms get different terminators and a password containing ``&`` is not
#: half-printed.
_QUERY_TERMINATORS: str = "&;#"

#: A secret keyword at a boundary, with libpq's optional blanks around the
#: ``=``. The value is NOT part of this pattern: its grammar depends on which
#: form introduced the keyword, so it is scanned by hand from the match end.
#:
#: ``re.ASCII`` is load-bearing rather than tidy: it keeps ``\s`` and the
#: case-insensitive comparison ASCII-only, which is what libpq does and what
#: the Zig twin does. Without it a non-breaking space would introduce a
#: keyword here and not there, and ``ſ`` would match ``s``.
_SECRET_KEYWORD = immortal(
    re.compile(
        r"(?:^|(?<=[\s?&;]))(?:(?P<secret>"
        + "|".join(sorted(SECRET_CONNINFO_KEYWORDS))
        + r")|(?P<paired>"
        + "|".join(sorted(PAIRED_CONNINFO_KEYWORDS))
        + r"))\s*=\s*",
        re.IGNORECASE | re.ASCII,
    )
)

#: ``scheme://user:password@`` anywhere inside a larger string. The user part
#: stops at the first colon, matching how :func:`urllib.parse.urlsplit` splits
#: userinfo, so a password containing a colon is still captured whole.
_EMBEDDED_CREDENTIALS = immortal(
    re.compile(
        r"(?P<scheme>[A-Za-z][A-Za-z0-9+.\-]*://)"
        r"(?P<user>[^\s:/?#@]+)"
        r":(?P<password>[^\s/?#@]*)@"
    )
)


def _end_of_secret_value(text: str, start: int, query_mode: bool) -> int:
    """Index just past the value that begins at *start*.

    libpq's two value grammars, which is why *query_mode* exists. In a
    connection string a value may be single-quoted (``password='se cret'``,
    with ``\\`` escaping the next character) and otherwise runs to the next
    unescaped blank; in a URL query it is percent-encoded, never quoted, and
    runs to the next separator. An unterminated quote consumes the rest of the
    string — withholding too much is the safe direction.
    """
    end = len(text)
    if start >= end:
        return start
    if not query_mode and text[start] == "'":
        i = start + 1
        while i < end:
            if text[i] == "\\":
                i += 2
                continue
            if text[i] == "'":
                return i + 1
            i += 1
        return end
    i = start
    while i < end:
        ch = text[i]
        if not query_mode and ch == "\\":
            i += 2
            continue
        if ch in _CONNINFO_SPACE:
            return i
        if query_mode and ch in _QUERY_TERMINATORS:
            return i
        i += 1
    return end


def _paired_secret_span(
    text: str, start: int, end: int, query_mode: bool
) -> tuple[int, int] | None:
    """The credential inside a user name value spanning ``start..end``: what
    follows its first colon (in a URL query also a ``%3A``), to the end of the
    value or of its quotes. None when the name holds no colon."""
    inner_start, inner_end = start, end
    if (
        not query_mode
        and end - start >= 2
        and text[start] == "'"
        and text[end - 1] == "'"
    ):
        inner_start, inner_end = start + 1, end - 1
    i = inner_start
    while i < inner_end:
        if text[i] == ":":
            return i + 1, inner_end
        if (
            query_mode
            and text[i] == "%"
            and inner_end - i >= 3
            and text[i + 1] == "3"
            and text[i + 2] in "Aa"
        ):
            return i + 3, inner_end
        i += 1
    return None


def redact_conninfo_secrets(text: str) -> str:
    """*text* with the value of every libpq secret keyword replaced.

    Covers the keyword connection string (``host=db password=secret``) that
    :func:`redact_url_password`'s userinfo rule cannot see, and the same
    parameter spelled in a URL's query (``postgresql://h/db?password=secret``),
    which libpq reads as the password just the same.

    A ``user`` whose value is ``name:password`` (:data:`PAIRED_CONNINFO_KEYWORDS`)
    keeps its name and loses what follows the colon.

    Everything else survives: the keyword, its ``=``, the blanks libpq allows
    around it, and every other parameter. A keyword that only ends a longer
    word (``reset_password=1``) is not one, and neither is one inside a value
    already masked.
    """
    if not text:
        return text
    pieces: list[str] = []
    pos = 0
    for match in _SECRET_KEYWORD.finditer(text):
        if match.start() < pos:
            # Inside a value this loop already withheld — a second `password=`
            # in there is that value's bytes, not a second parameter.
            continue
        start = match.start()
        query_mode = start > 0 and text[start - 1] in _QUERY_INTRODUCERS
        value_start = match.end()
        value_end = _end_of_secret_value(text, value_start, query_mode)
        if match["paired"] is not None:
            span = _paired_secret_span(text, value_start, value_end, query_mode)
            if span is None:
                continue
            pieces.append(text[pos : span[0]])
            pieces.append(REDACTED)
            pos = span[1]
            continue
        pieces.append(text[pos:value_start])
        pieces.append(REDACTED)
        pos = value_end
    if not pieces:
        return text
    pieces.append(text[pos:])
    return "".join(pieces)


def _userinfo_region(url: str) -> tuple[int, int, bool] | None:
    """Where a URL's userinfo may be -- the authority, or with no authority
    the widened region -- as ``db.zig``'s ``userinfoRegion`` finds it."""
    sep = url.find("://")
    if sep >= 0:
        start, terminators = sep + 3, "/?#"
    else:
        colon = url.find(":")
        if colon < 0:
            return None
        start, terminators = colon + 1, "?#"
    end = len(url)
    for i in range(start, len(url)):
        if url[i] in terminators:
            end = i
            break
    return start, end, sep >= 0


def _misplaced_credential_spans(url: str) -> list[tuple[int, int]]:
    """The credentials a malformed URL put where a NAME goes, which the server
    echoes in its refusal: after a percent-encoded colon in the user name
    (``svc%3Asecret@host``), and the password of a ``name:password@`` written
    into the database name (``postgresql://host:5432/svc:secret@host/db``),
    whether or not the authority has userinfo of its own. In order (the
    authority's first). ``db.zig``'s ``misplacedUrlSecrets`` is the identical
    scan."""
    spans: list[tuple[int, int]] = []
    region = _userinfo_region(url)
    if region is None:
        return spans
    start, end, has_authority = region
    text = url[start:end]
    at = text.rfind("@")
    if at >= 0:
        colon = text.find(":", 0, at)
        user_end = colon if colon >= 0 else at
        i = 0
        while i + 3 <= user_end:
            if text[i] == "%" and text[i + 1] == "3" and text[i + 2] in "Aa":
                spans.append((start + i + 3, start + user_end))
                break
            i += 1
    if not has_authority or end >= len(url) or url[end] != "/":
        return spans
    path_start = end + 1
    path_end = len(url)
    for i in range(path_start, len(url)):
        if url[i] in "?#":
            path_end = i
            break
    path = url[path_start:path_end]
    at = path.rfind("@")
    if at < 0:
        return spans
    colon = path.find(":", 0, at)
    if colon >= 0:
        spans.append((path_start + colon + 1, path_start + at))
    return spans


def _redact_misplaced_credentials(url: str) -> str:
    pieces: list[str] = []
    copied = 0
    for begin, finish in _misplaced_credential_spans(url):
        pieces.append(url[copied:begin])
        pieces.append(REDACTED)
        copied = finish
    if not pieces:
        return url
    pieces.append(url[copied:])
    return "".join(pieces)


def redact_url_password(url: str) -> str:
    """*url* with its password replaced by :data:`REDACTED`.

    Everything an operator needs in order to act — scheme, user, host, port,
    database, query — survives; only the one component that is a credential
    does not. A credential a malformed URL put where a name goes -- a user
    name ``svc%3Asecret``, a database name ``svc:secret@host/db`` -- is withheld
    too: the server echoes those names in its refusal. A URL with no password is returned unchanged, so this is safe to
    apply unconditionally to anything that might be a connection string.

    The replacement is made on the netloc rather than on the whole string, so
    a password that also happens to appear in the path or the query is not
    substituted by accident in the wrong place.

    A value that is not a URL at all is still handled: libpq's keyword form
    carries its password in a ``password=`` parameter, and so does a URL that
    spells it in the query, and :func:`redact_conninfo_secrets` masks both
    before the userinfo rule runs.
    """
    if not url:
        return url
    url = redact_conninfo_secrets(url)
    try:
        parts = urlsplit(url)
        password = parts.password
    except ValueError:
        return REDACTED_URL
    if password:
        netloc = parts.netloc.replace(f":{password}@", f":{REDACTED}@", 1)
        url = urlunsplit(parts._replace(netloc=netloc))
    return _redact_misplaced_credentials(url)


def redact_urls_in_text(text: str) -> str:
    """*text* with the password of every URL inside it replaced.

    For output that quotes a URL rather than being one. The driver's
    connect-failure message is the case that forces this to exist: it names
    the connection string it could not use, password included, and that
    message is what the doctor reports and what ends up in the ``--json``
    file. A message quoting a KEYWORD connection string is covered too, by the
    same keyword rule :func:`redact_url_password` uses.
    """
    if not text:
        return text
    return _EMBEDDED_CREDENTIALS.sub(
        lambda m: f"{m['scheme']}{m['user']}:{REDACTED}@",
        redact_conninfo_secrets(text),
    )
