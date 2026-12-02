"""Single authority for turning a Python string into XML 1.0 text.

Every XML emitter in the package — feeds, sitemaps — needs the same two things
of every value it interpolates, whether the value lands in element content or
in an attribute: the five markup characters escaped, and the characters XML 1.0
simply cannot represent removed.

The second half is the one that is easy to forget. XML 1.0's Char production
admits ``\\t``, ``\\n``, ``\\r`` and then nothing below ``\\x20``; ``\\x7f`` is
legal but pointless. There is no escape for the others — ``&#x0;`` is itself
invalid — so a stored value carrying one byte of ``\\x00`` does not corrupt its
own element, it makes the ENTIRE document unparseable. One bad character in one
item's title takes the whole feed or sitemap offline for every conforming
reader, which is a far worse failure than the item being wrong.

We STRIP those characters rather than raising. A feed endpoint that returns 500
because one row holds a stray byte is a worse outcome than a feed that drops
the byte: the loud rejection belongs at the input boundary, where the value is
still attributable to a form field, not at render time for every reader.

Use ``xml_text`` for EVERY value interpolated into XML, attributes included.
"""

import re

from hyperdjango.immortal_compat import immortal

__all__ = ["XML_ILLEGAL_CHARS_RE", "strip_xml_illegal_chars", "xml_text"]

# The C0 controls that XML 1.0 forbids. \t (\x09), \n (\x0a) and \r (\x0d) are
# legal Char values and must survive — stripping them would mangle legitimate
# multi-line descriptions.
XML_ILLEGAL_CHARS_RE = immortal(re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f]"))

_MARKUP_ESCAPES = (
    ("&", "&amp;"),  # first: later replacements introduce '&'
    ("<", "&lt;"),
    (">", "&gt;"),
    ('"', "&quot;"),
    ("'", "&apos;"),
)


def strip_xml_illegal_chars(value: str) -> str:
    """Remove every character XML 1.0 cannot represent, keeping \\t \\n \\r."""
    return XML_ILLEGAL_CHARS_RE.sub("", value)


def xml_text(value: str) -> str:
    """Make ``value`` safe to interpolate into XML content or an attribute.

    Strips the characters XML 1.0 forbids, then escapes the five markup
    characters. Quotes are escaped unconditionally so one function serves both
    element content and attribute values — an emitter should never have to pick
    between two escapers and never has to know which quote style the attribute
    uses.
    """
    result = XML_ILLEGAL_CHARS_RE.sub("", value)
    for char, entity in _MARKUP_ESCAPES:
        result = result.replace(char, entity)
    return result
