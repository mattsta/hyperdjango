"""Slugs — the ONE rule for turning text into ``[a-z0-9]+(-[a-z0-9]+)*``.

Every slug the platform makes goes through :func:`slugify`: an organization's
slug (``orgs.normalize_slug``), a content slug derived from a title (the
bundled services), and the slug the admin's prepopulate fills in as an editor
types (the admin asks the server, ``GET <admin>/<model>/slugify/``). There
used to be three rules and a fourth in JavaScript: ``fields.slugify`` deleted
every non-ASCII letter (``аcme`` became ``cme``, ``Café`` became ``caf``),
``orgs.normalize_slug`` refused them -- its docstring calls the deletion the
look-alike-squatting bug -- HyperNews decomposed accents first, and the admin
JavaScript decomposed, kept ``_`` and allowed 200 characters where the server
allowed 50.

The rule:

* text is lowercased; every run of ASCII punctuation or whitespace becomes one
  hyphen, and hyphens are trimmed from both ends;
* a letter is never deleted. A non-ASCII letter or digit is REFUSED
  (:class:`SlugError`), and so is a control, format (invisible, bidirectional)
  or unassigned character. ``аcme`` (a Cyrillic ``а``) is refused, never
  ``cme``;
* ``transliterate=True`` first decomposes the text (NFKD) and drops the
  combining marks, so a Latin letter with an accent folds to its base letter
  (``Café`` → ``cafe``, ``Ärger`` → ``arger``); non-ASCII punctuation, symbols
  and spaces (``—``, ``’``, a no-break space) then separate words as ASCII
  punctuation does. What is still a non-ASCII letter (Cyrillic, CJK) is
  refused -- the caller of a derived slug falls back to a name of its own;
* a result longer than ``max_length`` is refused, or with ``truncate=True``
  cut at the last hyphen that fits (a derived slug is a convenience; an
  identifier someone asked for is not cut without saying so);
* an empty result is refused.

A slug an editor types into a ``SlugField`` is validated by the field, which
accepts exactly what this function can produce.
"""

from __future__ import annotations

import re
import unicodedata

from hyperdjango.immortal_compat import immortal

__all__ = ["SLUG_PATTERN", "SlugError", "slugify"]

#: What a slug is: the grammar :func:`slugify` produces and ``SlugField``
#: accepts.
SLUG_PATTERN = r"[a-z0-9]+(?:-[a-z0-9]+)*"

_SEPARATORS = immortal(re.compile(r"[^a-z0-9]+"))


class SlugError(ValueError):
    """Text :func:`slugify` cannot turn into a slug without changing what it says."""


def _refuse(raw: str, char: str) -> SlugError:
    return SlugError(
        f"{raw[:64]!r} contains {char!r} (U+{ord(char):04X}), which a slug "
        "cannot carry; a slug is ASCII letters, digits and hyphens"
    )


def _fold(text: str, raw: str) -> str:
    """``transliterate``'s step: accents dropped, non-ASCII separators to a
    space, any other non-ASCII character refused."""
    out: list[str] = []
    for char in unicodedata.normalize("NFKD", text):
        if char.isascii():
            out.append(char)
            continue
        category = unicodedata.category(char)
        if category[0] == "M":
            continue  # a combining mark NFKD split off its base letter
        if category[0] in "PSZ":
            out.append(" ")
            continue
        raise _refuse(raw, char)
    return "".join(out)


def slugify(
    text: str,
    *,
    max_length: int = 50,
    transliterate: bool = False,
    truncate: bool = False,
) -> str:
    """``text`` as a slug, or :class:`SlugError` naming why it cannot be one.

    See the module docstring for the rule. ``max_length`` must be at least 1.
    """
    if not isinstance(text, str):
        raise SlugError(f"a slug is made from text, got {type(text).__name__}")
    if max_length < 1:
        raise SlugError(f"max_length must be at least 1, got {max_length}")
    lowered = text.strip().lower()
    if transliterate:
        lowered = _fold(lowered, text)
    for char in lowered:
        if not char.isascii() or ord(char) < 0x20 or ord(char) == 0x7F:
            raise _refuse(text, char)
    slug = _SEPARATORS.sub("-", lowered).strip("-")
    if not slug:
        raise SlugError(
            f"{text[:64]!r} contains no letter or digit to build a slug from"
        )
    if len(slug) > max_length:
        if not truncate:
            raise SlugError(
                f"{slug[:16]!r}... is {len(slug)} characters; a slug here is at "
                f"most {max_length}"
            )
        cut = slug[: max_length + 1]
        boundary = cut.rfind("-")
        slug = cut[:boundary] if boundary > 0 else slug[:max_length]
    return slug
