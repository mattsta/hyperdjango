"""THE bounds rule for the Python request path.

All input is user controlled and can be anything at any time anywhere. The
native half of that principle lives in ``zig/src/bounds.zig``: a buffer sized
for the input a function *expected* is one request away from being written
past. The Python half is the same principle applied to a different resource.
Python has no fixed buffers to overrun — it has numbers and sizes that a
client chooses and that the process then obeys:

``limit=2147483648``
    becomes ``LIMIT 2147483648``, and the database is asked to materialize a
    result set the process has no memory for.
``offset=9999999999``
    becomes ``OFFSET 9999999999``, a scan the planner cannot short-circuit.
``?ordering=id,id,id,…`` ten thousand times
    becomes an ``ORDER BY`` with ten thousand sort keys.
``{"ids": [ …100 000 values… ]}``
    becomes one ``= ANY($1)`` array, one statement, one plan.
``?search=`` a term per byte
    becomes one ``ILIKE`` fragment per term per searchable column.

None of those are wrong answers. They are the process, or the database, doing
work no one asked for on behalf of one request. A number that drives an
allocation, a loop, or a query plan must have a ceiling, and a value above the
ceiling must be REFUSED — naming the parameter, its value and the ceiling — not
silently clamped, because a clamp tells the client it got what it asked for.

Every ceiling here is a declared setting (``conf.py``, with a min and a max),
so an operator can raise one for a trusted internal deployment and lower one
for a public edge without editing code. The helpers are the only spelling:

    from hyperdjango.limits import bounded_int, bounded_len, max_limit

    limit = bounded_int(raw, name="limit", lo=1, hi=max_limit())
    bounded_len(ids, name="ids", hi=max_in_list())

Three sizes a client picks are NOT declared here, because each already has
exactly one enforcement point and a second declared ceiling would be a number
that looks configurable and changes nothing: request-body nesting (the native
JSON parser refuses past its own depth limit before any Python object exists),
query-string and form field counts (``DATA_UPLOAD_MAX_NUMBER_FIELDS``, passed
INTO the parser rather than counted after it), and body bytes
(``MAX_BODY_SIZE``, applied by the server before the body is a Python value).

``bounded_int`` also refuses a value that is not an integer at all, and a digit
string too long to be worth converting — ``int()`` on a million digits is
quadratic, and CPython's own ``int_max_str_digits`` guard raises a *different*
exception than a range failure, which callers then have to know about.

The distinction between this module and a view's own ``max_page_size`` is
deliberate. ``max_page_size`` is one view's policy and CLAMPS: a client asking
a small endpoint for 500 rows gets that endpoint's 100. The ceilings here are
the PLATFORM's, they are orders of magnitude larger, and crossing one is not a
preference, it is an attack or a bug — so it is refused.
"""

from __future__ import annotations

from collections.abc import Callable, Sized
from dataclasses import dataclass
from typing import Annotated, Final

from hyperdjango.conf import get_setting
from hyperdjango.exceptions import HTTPException

# The validation engine's field error, raised by a Ceiling on a model field.
# Lazy: the engine loads the native extension, and the request-path helpers
# here are read by modules that never validate a model.
lazy from hyperdjango.validation.core.validator import ValidationError

#: The longest digit string ``bounded_int`` will hand to ``int()``. A value
#: with more digits than this cannot be under any ceiling this module declares
#: (the largest is far below 10**64), so converting it is pure waste — and
#: CPython refuses above ``sys.get_int_max_str_digits()`` with a ValueError
#: whose message is about interpreter internals, not about the request.
MAX_INT_DIGITS: int = 64


def _refuse(name: str, message: str) -> HTTPException:
    """The one refusal shape: a 400 whose ``errors`` names the parameter."""
    return HTTPException(400, message, errors={name: [message]})


def bounded_int(value: object, *, name: str, lo: int, hi: int) -> int:
    """Return ``value`` as an int in ``[lo, hi]``, or raise the unified 400.

    ``value`` is whatever arrived — a query-string str, a form value, a JSON
    number, an int already. Anything that is not an integer in range is
    refused with a message naming the parameter, what it was, and the ceiling,
    so the client can correct the request without guessing.
    """
    if isinstance(value, bool) or not isinstance(value, (int, str)):
        raise _refuse(name, f"'{name}' must be an integer.")
    if isinstance(value, str):
        text = value.strip()
        digits = text[1:] if text[:1] in ("-", "+") else text
        # ASCII only: str.isdigit() also accepts other scripts' digits and
        # superscripts, which int() reads as a different number or refuses
        # with a raw ValueError.
        if not (digits.isascii() and digits.isdigit()):
            raise _refuse(name, f"'{name}' must be an integer, got {value!r}.")
        if len(digits) > MAX_INT_DIGITS:
            raise _refuse(
                name,
                f"'{name}' has {len(digits)} digits; the maximum is {hi}.",
            )
        number = int(text)
    else:
        number = value
    if number < lo or number > hi:
        raise _refuse(
            name,
            f"'{name}' is {number}; it must be between {lo} and {hi}.",
        )
    return number


def bounded_row_id(value: object, *, name: str, hi: int, lo: int = 1) -> int:
    """Return ``value`` as a row identifier in range, or raise the unified 400.

    ``hi`` is the largest id the table's key column holds —
    ``hyperdjango.models.row_id_ceiling(Model)``, read from the column's own
    type. It is not a policy and not a setting: a request that names a row
    names an integer, refused above that ceiling and naming the parameter,
    rather than handed to the driver to fail on as "out of range" or to
    ``int()`` to spend a million digits converting. There is no one platform
    ceiling: the default auto key is a 32-bit SERIAL, a ``big=True`` key a
    64-bit one.

    ``lo`` defaults to 1 because identity columns start there; pass ``lo=0``
    where zero is the caller's own "no row named" sentinel.
    """
    return bounded_int(value, name=name, lo=lo, hi=hi)


#: ``10 ** hi`` per ceiling, so the digit test is one big-int comparison rather
#: than an exponentiation per call. A concurrent double-compute stores the same
#: value, so the write needs no lock.
_POW10: dict[int, int] = {}


def bounded_digits(value: int, *, name: str, hi: int) -> int:
    """Return ``value`` when it has at most ``hi`` decimal digits, else refuse.

    For a number on its way to being RENDERED. ``str()`` of a large enough int
    is quadratic and CPython refuses it outright above
    ``sys.get_int_max_str_digits()``; ``float()`` of one raises OverflowError.
    Either way the thing that ends the response is the formatting, long after
    the value was accepted, so the ceiling belongs before the conversion.

    The refusal deliberately does NOT quote the value: rendering it into the
    message is the exact operation being refused.
    """
    limit = _POW10.get(hi)
    if limit is None:
        limit = 10**hi
        _POW10[hi] = limit
    if value >= limit or value <= -limit:
        raise _refuse(
            name,
            f"'{name}' has more than {hi} digits; it is too large to render.",
        )
    return value


def bounded_len(items: Sized, *, name: str, hi: int) -> int:
    """Return ``len(items)`` when it is at or under ``hi``, else refuse.

    For a collection that ALREADY exists — a decoded list of ids, a split
    query parameter. Where the collection has not been built yet, bound the
    count before building it; counting what the ceiling exists to prevent is
    the work the ceiling exists to prevent.
    """
    count = len(items)
    if count > hi:
        raise _refuse(
            name,
            f"'{name}' has {count} entries; the maximum is {hi}.",
        )
    return count


# ── The declared ceilings ────────────────────────────────────────────────────
#
# Each is a thin reader so the setting is resolved per call (an operator can
# change one at runtime through Django's ``setting_changed`` path and the next
# request obeys it), and so the gate in tests/ can see exactly one reader per
# setting.


def max_limit() -> int:
    """Rows one request may ask a single query to return."""
    return int(get_setting("REQUEST_MAX_LIMIT"))


def max_offset() -> int:
    """Rows one request may ask the database to skip."""
    return int(get_setting("REQUEST_MAX_OFFSET"))


def max_in_list() -> int:
    """Values one request may put on the right-hand side of an ``IN``."""
    return int(get_setting("REQUEST_MAX_IN_LIST"))


def max_bulk_rows() -> int:
    """Rows one request may create, update or delete in a bulk operation."""
    return int(get_setting("REQUEST_MAX_BULK_ROWS"))


def max_headers() -> int:
    """Headers one request may carry."""
    return int(get_setting("REQUEST_MAX_HEADERS"))


def max_cookies() -> int:
    """Cookies one request may carry."""
    return int(get_setting("REQUEST_MAX_COOKIES"))


def max_search_len() -> int:
    """Characters a free-text search parameter may contain."""
    return int(get_setting("REQUEST_MAX_SEARCH_LEN"))


def max_search_terms() -> int:
    """Terms a free-text search parameter may split into.

    Separate from the length: a search string at the length ceiling still
    splits into one term per two characters, and each term becomes its own
    ``AND`` group of one ``ILIKE`` per searchable column — so the term count,
    not the byte count, is what multiplies the query.
    """
    return int(get_setting("REQUEST_MAX_SEARCH_TERMS"))


def max_nesting() -> int:
    """Structural keys a request may ask the ORM to traverse in one query —
    ordering keys, related-field path segments. Each one is another sort key
    or another join, and the database pays for all of them together."""
    return int(get_setting("REQUEST_MAX_NESTING"))


@dataclass(frozen=True, slots=True)
class Ceiling:
    """A declared ceiling as a field bound, read where it is enforced.

    Metadata on an ``Annotated`` type: a ``QueryParams`` field (the validation
    engine calls :meth:`validate`) and a command's option (the command parser
    reads :meth:`refusal`) both enforce ``[lo, read()]`` with the setting's
    CURRENT value -- a ``le=1000`` written beside a model is the operator's
    setting copied, and lowering ``REQUEST_MAX_LIMIT`` for a public edge
    did not bound it. A list is bounded by its length. Use the shared
    types below, never a literal ceiling: gate
    ``tests/test_page_bounds_through_the_platform.py``.
    """

    #: The setting the ceiling is, named in every refusal.
    setting: str
    #: Its one reader (above): the gate holds each setting to one reader.
    read: Callable[[], int]
    lo: int

    def refusal(self, value: int | Sized) -> str | None:
        """Why ``value`` is refused, or None when it is within."""
        if isinstance(value, Sized):
            count = len(value)
            hi = self.read()
            if count < self.lo:
                return f"needs at least {self.lo} entries; got {count}"
            if count > hi:
                return f"has {count} entries; the maximum is {hi} ({self.setting})"
            return None
        if value < self.lo:
            return f"must be at least {self.lo}; got {value}"
        hi = self.read()
        if value > hi:
            return f"must be at most {hi} ({self.setting}); got {value}"
        return None

    def validate[T: (int, list[int], list[str])](self, value: T, field_name: str) -> T:
        """The validation engine's field check: the value, or the field's
        ValidationError (a 400 naming the field on a request)."""
        refused = self.refusal(value)
        if refused is not None:
            raise ValidationError(field_name, refused)
        return value


#: Rows a listing answers at once: ``1..REQUEST_MAX_LIMIT``. A page of zero is
#: not a page, so ``limit=0`` is refused, never "an empty page" or "the
#: default".
PAGE_LIMIT: Final = Ceiling("REQUEST_MAX_LIMIT", max_limit, lo=1)
#: Rows an OFFSET listing skips: ``0..REQUEST_MAX_OFFSET``.
PAGE_OFFSET: Final = Ceiling("REQUEST_MAX_OFFSET", max_offset, lo=0)
#: Values one request names in a list (ids to act on): ``1..REQUEST_MAX_IN_LIST``.
IN_LIST: Final = Ceiling("REQUEST_MAX_IN_LIST", max_in_list, lo=1)

#: The shared field types: ``limit: PageLimit = 50`` on a ``QueryParams``, or
#: ``Annotated[PageLimit, Option("Max rows", short="l")]`` on a command.
PageLimit = Annotated[int, PAGE_LIMIT]
PageOffset = Annotated[int, PAGE_OFFSET]


def max_render_digits() -> int:
    """Decimal digits a humanizing filter will render a number as.

    ``str()`` of a sufficiently large int is quadratic and CPython refuses it
    outright above ``int_max_str_digits``; ``float()`` of one raises
    OverflowError. Either way a template filter handed a number from a request
    must not be the thing that ends the response.
    """
    return int(get_setting("REQUEST_MAX_RENDER_DIGITS"))
