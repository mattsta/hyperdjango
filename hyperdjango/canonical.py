"""Canonical JSON and the content digest, written once.

A value's content digest -- a DAG's version, a migration snapshot's
checksum, a rule set's content, a price lock's prices, a federated ad's
body, a usage receipt's numbers -- is the SHA-256 of ONE byte string for
that value. Six writers produced that string with different rules (key order
for astral characters, ``1e+21`` against ``1e21``, ASCII escapes against
UTF-8, NaN accepted or refused, spaces or none), so two components hashing
"the same" value could disagree. There is now one: :func:`jcs`.

:func:`jcs` is RFC 8785 (JSON Canonicalization Scheme): object members
sorted by their UTF-16 code units, no whitespace, strings escaped minimally
(UTF-8 otherwise), numbers in ECMAScript's shortest round-tripping form. A
value with no canonical form is refused by name (:class:`NotCanonical`)
rather than rounded or substituted: an integer beyond ±(2⁵³−1) (it is no
IEEE double), a non-finite float, a ``Decimal`` (money travels as decimal
strings), a non-string object key, a lone surrogate, any other type.

:func:`content_digest` is the SHA-256 of a value's canonical bytes (an integer
past ±(2⁵³−1) written as its exact digits there, not refused), hex,
optionally truncated -- the platform's one "digest of this JSON value".
Signed JSON (:mod:`hyperdjango.jws`) is canonicalized here too.
"""

from __future__ import annotations

import math
from decimal import Decimal

from hyperdjango.types import JSONValue

# Lazy: a digest needs the hash helpers (and their native extension) only
# when one is computed; canonicalizing alone does not.
lazy from hyperdjango.native._crypto import sha256_hex, sha256_hex_truncated

__all__ = ["I_JSON_MAX", "NotCanonical", "content_digest", "jcs"]

#: The largest integer magnitude an IEEE double holds exactly (RFC 7493,
#: I-JSON): past it a JSON number is no longer one value.
I_JSON_MAX = 2**53 - 1

_CONTROL_ESCAPES: frozendict[int, str] = frozendict(
    {0x08: "\\b", 0x09: "\\t", 0x0A: "\\n", 0x0C: "\\f", 0x0D: "\\r"}
)


class NotCanonical(ValueError):
    """A value with no canonical JSON form; the message says why."""


def _jcs_string(text: str) -> str:
    out = ['"']
    for ch in text:
        code = ord(ch)
        if ch == '"':
            out.append('\\"')
        elif ch == "\\":
            out.append("\\\\")
        elif code < 0x20:
            escape = _CONTROL_ESCAPES.get(code)
            out.append(f"\\u{code:04x}" if escape is None else escape)
        elif 0xD800 <= code <= 0xDFFF:
            raise NotCanonical("a lone surrogate in a string")
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _jcs_number(value: float) -> str:
    """ECMAScript's Number::toString of a finite double (RFC 8785 §3.2.2.3):
    the shortest digits that round-trip, fixed notation for exponents in
    [-6, 21), exponent notation outside."""
    if value == 0:
        return "0"
    sign = "-" if value < 0 else ""
    digits_tuple = Decimal(repr(abs(value))).normalize().as_tuple()
    digits = "".join(str(d) for d in digits_tuple.digits)
    k = len(digits)
    n = digits_tuple.exponent + k  # the decimal point's position
    if k <= n <= 21:
        body = digits + "0" * (n - k)
    elif 0 < n <= 21:
        body = f"{digits[:n]}.{digits[n:]}"
    elif -6 < n <= 0:
        body = "0." + "0" * (-n) + digits
    else:
        exponent = n - 1
        mantissa = digits[0] if k == 1 else f"{digits[0]}.{digits[1:]}"
        body = f"{mantissa}e{'+' if exponent > 0 else '-'}{abs(exponent)}"
    return sign + body


def _utf16_order(key: str) -> bytes:
    return key.encode("utf-16-be")


def _jcs_into(value: JSONValue, out: list[str], exact_integers: bool) -> None:
    if value is None:
        out.append("null")
    elif value is True:
        out.append("true")
    elif value is False:
        out.append("false")
    elif isinstance(value, int):
        if abs(value) <= I_JSON_MAX:
            out.append(str(value))
        elif not exact_integers:
            raise NotCanonical(
                f"an integer beyond ±(2**53 - 1) has no exact JSON number "
                f"({value.bit_length()} bits)"
            )
        else:
            try:
                out.append(str(value))
            except ValueError:
                # Past CPython's int-to-text digit limit: no digits to write.
                raise NotCanonical(
                    f"an integer of {value.bit_length()} bits is past the "
                    "interpreter's digit limit"
                ) from None
    elif isinstance(value, float):
        if not math.isfinite(value):
            raise NotCanonical(f"a non-finite number: {value}")
        out.append(_jcs_number(value))
    elif isinstance(value, str):
        out.append(_jcs_string(value))
    elif isinstance(value, list | tuple):
        out.append("[")
        for n, item in enumerate(value):
            if n:
                out.append(",")
            _jcs_into(item, out, exact_integers)
        out.append("]")
    elif isinstance(value, dict):
        for key in value:
            if not isinstance(key, str):
                raise NotCanonical(f"an object key that is not a string: {key!r}")
        out.append("{")
        for n, key in enumerate(sorted(value, key=_utf16_order)):
            if n:
                out.append(",")
            out.append(_jcs_string(key))
            out.append(":")
            _jcs_into(value[key], out, exact_integers)
        out.append("}")
    else:
        raise NotCanonical(
            f"{type(value).__name__} has no canonical JSON form (a decimal "
            "travels as its string)"
        )


def _canonical(value: JSONValue, *, exact_integers: bool) -> bytes:
    out: list[str] = []
    _jcs_into(value, out, exact_integers)
    return "".join(out).encode("utf-8")


def jcs(value: JSONValue) -> bytes:
    """``value`` as RFC 8785 canonical JSON, UTF-8 (module docstring): what a
    signature covers, so another implementation can rebuild the same bytes."""
    return _canonical(value, exact_integers=False)


def content_digest(value: JSONValue, *, length: int | None = None) -> str:
    """The SHA-256 of ``value``'s canonical JSON, hex; its first ``length``
    hex characters when given. Equal for equal values however their keys
    were ordered; :class:`NotCanonical` for a value with no canonical form.

    The bytes are :func:`jcs`'s with one widening: an integer beyond
    ±(2⁵³−1) is written as its exact digits rather than refused. RFC 8785
    refuses it because another implementation would read it as a double; a
    digest is compared only with digests this function made, and a value the
    platform carries losslessly (a DAG node's int64 argument) must have one.
    Every value :func:`jcs` takes digests the same bytes either way."""
    canonical = _canonical(value, exact_integers=True)
    if length is None:
        return sha256_hex(canonical)
    return sha256_hex_truncated(canonical, length)
