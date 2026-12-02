"""Keyset (cursor) pagination: one implementation for every listing.

A keyset page asks for the rows that come after the last row the reader saw,
in a fixed order — ``WHERE (created_at, id) < ($1, $2) ORDER BY created_at
DESC, id DESC LIMIT n`` — so page 1000 costs what page 1 costs, where OFFSET
scans and throws away every row before it. The cursor that carries the
boundary between pages is minted here and read back here, for
``rest.CursorPagination`` and for :func:`keyset_page`, which a template view
or any other handler calls directly::

    page = await keyset_page(
        Post.objects.filter(forum_id=forum.id),
        ordering=("-hot_score", "-id"),
        cursor=request.GET.get("cursor"),
        limit=30,
    )
    page.items, page.next_cursor, page.prev_cursor

What the implementation guarantees:

* **Total order.** An ordering that is not unique by itself (``-hot_score``)
  gets the primary key appended as a tiebreaker (``QuerySet.is_totally_ordered``
  decides), so no row tied at a page boundary is skipped or repeated.
* **Row-value comparison.** A uniformly ordered key compares as
  ``(a, b) < ($1, $2)``, which a matching multi-column index serves; mixed
  directions expand to the lexicographic OR-chain it is shorthand for.
* **Exact values.** A cursor carries one type-tagged value per sort key, so a
  datetime, a Decimal, an enum member or a float comes back as itself.
* **Signed and bound.** The cursor is HMAC-signed (``HYPER_CURSOR_SECRET``, or
  ``SECRET_KEY``) over its values AND the listing it was minted for — the
  table and the resolved ordering — so a cursor from one tab of a page (hot)
  replayed on another (rising) is refused (400) instead of seeking into the
  wrong order with a boundary of the wrong column.
* **Computed keys.** A sort key may name an ``annotate()`` alias (a search
  rank, a distance); its boundary comparison states the annotation's own SQL,
  every column bound to the queried table, so it means the same beside a
  join. An annotation over a traversed column or another annotation is
  refused by name on every page, the first included.

A cursor that is present is a cursor of this listing or it is refused:
malformed, too long, tampered, minted for another listing or scope, signed
with a key since rotated, or shaped for another ordering, :func:`decode_cursor`
raises :class:`CursorRefused` naming why, and the request is a 400. Only an
ABSENT cursor (``None`` or ``""``) means the first page — reading a bad one as
the first page would hand a client paging forward page one as page N+1, and
it could not tell.
"""

import base64
import datetime
import decimal
import enum
import ipaddress
import re
import sys
import threading
import uuid
import zlib
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Any

from hyperdjango.conf import get_setting
from hyperdjango.enums import Enum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.exprcore import Expression
from hyperdjango.immortal import ProcessSlot, immortal, object_setattr, pin_class
from hyperdjango.limits import max_limit
from hyperdjango.logging import logger as _logger
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.native._crypto import (
    hmac_sha256_hex_truncated,
    hmac_sha256_verify_truncated,
    signing_key,
    token_hex,
)
from hyperdjango.query import ModelColumnScope
from hyperdjango.sqlident import validate_column_path
from hyperdjango.validation.core.coercion import (
    format_datetime,
    format_duration,
    format_time,
    parse_datetime,
    parse_duration,
)

CURSOR_DIRECTIONS = frozenset({"next", "prev"})

#: Truncated HMAC length, in hex characters, of a keyset cursor.
CURSOR_SIGNATURE_LENGTH = 32

#: The longest ``?cursor=`` a declared query model accepts: a cursor of a
#: handful of sort keys is a few hundred characters, so a longer one is no
#: cursor this module minted and is refused before it is decoded.
CURSOR_MAX_LENGTH = 2048


class KeysetError(ValueError):
    """A listing that cannot be paged by keyset: no ordering, or a NULL on a
    sort column (a NULL boundary makes every comparison NULL and would end the
    scan silently)."""


class CursorRefusal(Enum):
    """Why a present cursor was refused.

    The listing and the scope a cursor was minted for are signed into it, not
    carried, so a cursor of another listing, of another scope (another
    organization's members) and a tampered one are one refusal —
    ``SIGNATURE`` — because nothing can tell them apart, which is the point
    of signing. A keyset cursor carries no expiry: it names a row boundary,
    which stays meaningful for as long as the listing's ordering does.
    """

    #: Not a cursor at all: bad base64, wrong framing.
    MALFORMED = "malformed"
    #: Longer than :data:`CURSOR_MAX_LENGTH`, refused before it is decoded.
    TOO_LONG = "too_long"
    #: Does not verify for this listing: tampered, minted for another listing
    #: or scope, or signed with a key since rotated.
    SIGNATURE = "signature"
    #: Verifies, but its values do not fit this listing's sort keys (a cursor
    #: of an older shape of the listing or of the codec).
    STALE = "stale"


_REFUSAL_TEXT: frozendict[CursorRefusal, str] = frozendict(
    {
        CursorRefusal.MALFORMED: "is not a cursor",
        CursorRefusal.TOO_LONG: f"is longer than {CURSOR_MAX_LENGTH} characters",
        CursorRefusal.SIGNATURE: (
            "does not verify for this listing (tampered, minted for another "
            "listing or scope, or signed with a key since rotated)"
        ),
        CursorRefusal.STALE: "does not fit this listing's sort keys",
    }
)


class CursorRefused(ValueError):
    """A present ``?cursor=`` that is not a cursor of this listing (400).

    ``reason`` says which rule; the message tells the client to start the
    listing again without one. Never read as the first page.
    """

    def __init__(self, reason: CursorRefusal) -> None:
        super().__init__(
            f"cursor {reason.value}: the cursor {_REFUSAL_TEXT[reason]}; "
            f"start the listing again without one"
        )
        self.reason = reason


register_exception_status(CursorRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True, init=False)
class CursorKey:
    """One resolved sort key of a keyset page: a column and its direction.

    Constructor written out: a frozen dataclass assigns through
    ``object.__setattr__``, and the generated constructor reaches that name
    through a closure cell — one shared read per field per sort key per
    paginated request.
    """

    column: str
    descending: bool

    def __init__(self, column: str, descending: bool) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "column", column)
        object_setattr(self, "descending", descending)


@dataclass(frozen=True, slots=True, init=False)
class CursorPayload:
    """A decoded cursor: the paging direction plus one value per sort key."""

    direction: str
    values: tuple[Any, ...]

    def __init__(self, direction: str, values: tuple[Any, ...]) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "direction", direction)
        object_setattr(self, "values", values)


@dataclass(frozen=True, slots=True, init=False)
class KeysetListing:
    """What a listing's cursors are bound to, resolved once per model and
    ordering: the sort keys (the ordering with its tiebreaker), the scope
    (``table:ordering``) and the scope's fingerprint, the prefix every
    cursor's signed message carries (:func:`listing_fingerprint`)."""

    keys: tuple[CursorKey, ...]
    scope: str
    fingerprint: str

    def __init__(
        self, keys: tuple[CursorKey, ...], scope: str, fingerprint: str
    ) -> None:
        """The signature ``@dataclass`` would have generated, written out."""
        object_setattr(self, "keys", keys)
        object_setattr(self, "scope", scope)
        object_setattr(self, "fingerprint", fingerprint)


# The records a keyset page decodes per request: one `CursorKey` per sort
# key, one `CursorPayload` per cursor, and the `KeysetListing` it pages.
pin_class(CursorKey)
pin_class(CursorPayload)
pin_class(KeysetListing)


@dataclass(slots=True)
class KeysetPage[T]:
    """One page of a keyset listing.

    ``next_cursor`` / ``prev_cursor`` are None when there is no page that
    way; pass one back as ``cursor=`` for that page.
    """

    items: list[T]
    next_cursor: str | None
    prev_cursor: str | None
    has_next: bool
    has_previous: bool


pin_class(KeysetPage)


pin_class(KeysetPage)


# ── The signing key ───────────────────────────────────────────────────────────

_cached_cursor_key: ProcessSlot[bytes] = immortal(ProcessSlot())
_cursor_secret_lock = threading.Lock()


def cursor_signing_key() -> bytes:
    """The HMAC key cursor tokens are signed with. Resolved once, then cached.

    Uses HYPER_CURSOR_SECRET, or falls back to HYPER_SECRET_KEY.

    The cache holds the KEY BYTES, encoded once and pinned by ``signing_key``,
    not the secret string: every cursor mint and every cursor verify signs with
    it, and a ``secret.encode()`` per call takes a reference on one shared
    ordinary ``str`` (the ephemeral fallback is never pinned) — a count every
    signing thread writes.

    Thread-safe via double-checked locking: the resolution runs exactly once even
    under concurrent first-callers on a free-threaded build. A non-atomic
    check-then-init would let two threads each mint a *different* ephemeral secret
    — one wins the cache, and tokens signed with the loser's secret then fail HMAC
    verification ("Tampered cursor token"). The generated key is never written back
    into os.environ: the process environment (a shared global) is not mutated at
    request time.
    """
    # Fast path: already resolved. Reference load is atomic; no lock needed.
    cached = _cached_cursor_key.value
    if cached is not None:
        return cached

    with _cursor_secret_lock:
        # Re-check under the lock — another thread may have resolved it while we
        # were blocked on acquire().
        if _cached_cursor_key.value is not None:
            return _cached_cursor_key.value

        secret = get_setting("CURSOR_SECRET") or get_setting("SECRET_KEY")
        if not secret or len(secret.strip()) < 16:
            # Generate an ephemeral key — valid only for this process lifetime.
            # Do NOT write it back to os.environ: that mutates shared global state
            # from a request thread and races other readers/writers of the env.
            secret = token_hex(32)
            _logger.warning(
                "HYPER_CURSOR_SECRET not set (or too short) — using ephemeral key. "
                "Cursors will NOT survive server restarts or work across cluster nodes. "
                "Set HYPER_SECRET_KEY (16+ chars) for production."
            )
        key = signing_key(secret)
        _cached_cursor_key.value = key
        return key


def reset_cursor_signing_key() -> None:
    """Forget the resolved key, so the next cursor resolves it again from the
    settings (a test that changes ``CURSOR_SECRET``)."""
    with _cursor_secret_lock:
        _cached_cursor_key.value = None


# ── The cursor codec ──────────────────────────────────────────────────────────


def _resolve_cursor_enum(module: str, qualname: str) -> type[enum.Enum]:
    """The enum class ``module``.``qualname`` names, from the modules already
    loaded — the cursor never imports. ValueError when it is not there or is
    not an enum (a cursor minted by a process that had it loaded, read by one
    that has not, is stale)."""
    found = sys.modules.get(module)
    if found is None:
        raise ValueError(f"cursor enum module {module!r} is not loaded")
    target: object = found
    for part in qualname.split("."):
        # dynamic-attr: the class is named by text carried in the cursor; its
        # attribute path is only known here.
        target = getattr(target, part, None)
        if target is None:
            raise ValueError(f"cursor enum {module}.{qualname} does not exist")
    if not isinstance(target, type) or not issubclass(target, enum.Enum):
        raise ValueError(f"cursor enum {module}.{qualname} is not an enum class")
    return target


def tag_cursor_value(value: Any) -> list[str]:
    """Serialize one cursor value to a ``[type_tag, text]`` pair that reads back
    as the same value of the same type (:func:`coerce_cursor_value`).

    Carries None, bool, int, float (the sign of zero and NaN included), str,
    bytes, datetime (a ZoneInfo zone by name), date, time (a fixed offset;
    a zoned time has no offset and is refused by ``format_time``), timedelta,
    Decimal (its exponent and NaN kind), UUID, an ipaddress address, network
    or interface, and an enum member of a class reachable by its module and
    qualified name (tagged with that name and its value's own tag, so it reads
    back as the member). Anything else is refused with a TypeError naming its
    type — ``str()`` of it would read back as a string.
    """
    if value is None:
        return ["none", ""]
    if isinstance(value, enum.Enum):
        cls = type(value)
        module, qualname = cls.__module__, cls.__qualname__
        if _resolve_cursor_enum(module, qualname) is not cls:
            raise ValueError(
                f"cursor enum {module}.{qualname} is not reachable by its name"
            )
        inner_tag, inner_text = tag_cursor_value(value.value)
        return [f"enum:{inner_tag}:{module}:{qualname}", inner_text]
    if isinstance(value, bool):
        # bool is an int subclass; tag it first so True/False round-trip as
        # themselves rather than as 1/0.
        return ["bool", "1" if value else "0"]
    if isinstance(value, int):
        return ["int", str(value)]
    if isinstance(value, float):
        return ["float", repr(value)]
    if isinstance(value, str):
        return ["str", str(value)]
    if isinstance(value, bytes):
        return ["bytes", base64.urlsafe_b64encode(value).decode("ascii")]
    if isinstance(value, datetime.datetime):
        return ["datetime", format_datetime(value)]
    if isinstance(value, datetime.date):
        return ["date", value.isoformat()]
    if isinstance(value, datetime.time):
        return ["time", format_time(value)]
    if isinstance(value, datetime.timedelta):
        return ["timedelta", format_duration(value)]
    if isinstance(value, decimal.Decimal):
        return ["decimal", str(value)]
    if isinstance(value, uuid.UUID):
        return ["uuid", str(value)]
    # An interface is a subclass of its address class; tested first.
    if isinstance(value, (ipaddress.IPv4Interface, ipaddress.IPv6Interface)):
        return ["ip_interface", str(value)]
    if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
        return ["ip_address", str(value)]
    if isinstance(value, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
        return ["ip_network", str(value)]
    raise TypeError(
        f"a cursor cannot carry a {type(value).__name__} sort value; order by "
        f"a column of a scalar type"
    )


def coerce_cursor_value(type_tag: str, raw_value: str) -> Any:
    """Coerce a decoded cursor value back to its original Python type.

    Only called AFTER HMAC verification, so the type_tag and raw_value
    are trusted (server-generated, not user-forged). A tag this reader does
    not know raises ValueError: the cursor was minted by another shape of the
    codec and is stale.
    """
    match type_tag:
        case "int":
            return int(raw_value)
        case "bool":
            return raw_value == "1"
        case "float":
            return float(raw_value)
        case "str":
            return raw_value
        case "none":
            return None
        case "bytes":
            return base64.urlsafe_b64decode(raw_value.encode("ascii"))
        case "datetime":
            return parse_datetime(raw_value)
        case "date":
            return datetime.date.fromisoformat(raw_value)
        case "time":
            return datetime.time.fromisoformat(raw_value)
        case "timedelta":
            return parse_duration(raw_value)
        case "decimal":
            return decimal.Decimal(raw_value)
        case "uuid":
            return uuid.UUID(raw_value)
        case "ip_address":
            return ipaddress.ip_address(raw_value)
        case "ip_network":
            return ipaddress.ip_network(raw_value)
        case "ip_interface":
            return ipaddress.ip_interface(raw_value)
    if type_tag.startswith("enum:"):
        parts = type_tag.split(":", 3)
        if len(parts) != 4:
            raise ValueError(f"malformed cursor enum tag {type_tag!r}")
        _, inner_tag, module, qualname = parts
        cls = _resolve_cursor_enum(module, qualname)
        return cls(coerce_cursor_value(inner_tag, raw_value))
    raise ValueError(f"unknown cursor value tag {type_tag!r}")


def listing_fingerprint(scope: str) -> str:
    """The prefix a cursor bound to ``scope`` signs ahead of its payload: a
    CRC of the scope (8 hex characters and a ``|``, keeping the signed message
    short; the HMAC is what makes it unforgeable), or nothing for an unbound
    cursor."""
    if not scope:
        return ""
    return f"{zlib.crc32(scope.encode()):08x}|"


def _signed_message(payload: str, fingerprint: str) -> bytes:
    """What a cursor's HMAC covers: its payload, and — for a cursor bound to a
    listing — that listing's fingerprint, so the same values minted for
    another listing do not verify here."""
    return f"{fingerprint}{payload}".encode()


def encode_cursor(
    direction: str,
    values: tuple[Any, ...],
    scope: str = "",
    *,
    fingerprint: str | None = None,
) -> str:
    """Encode and HMAC-sign a keyset page boundary for tamper-proof pagination.

    Format: base64("direction:base64(json[[tag, text], ...]):hmac_signature")

    One ``[tag, text]`` pair per sort key, in sort-key order. The values are
    carried as a JSON array inside an inner base64 layer so a value containing
    the ``:`` field separator (a datetime, a free-text column) cannot shift the
    frame. ``scope`` binds the cursor to the listing it pages
    (:func:`keyset_scope`): it is signed, not carried, and
    :func:`decode_cursor` must be given the same one. ``fingerprint`` is that
    scope's :func:`listing_fingerprint`, when the caller holds it already (a
    :class:`KeysetListing`), in place of ``scope``.

    The HMAC prevents users from forging cursor values or injecting unexpected
    types/values. The cursor is stateless and works across servers in a cluster
    as long as HYPER_SECRET_KEY is the same.

    A cursor longer than :data:`CURSOR_MAX_LENGTH` is refused here, by
    :class:`KeysetError` — :func:`decode_cursor` refuses one, so minting it
    would hand the reader a ``next_cursor`` it cannot follow. A sort key that
    long is a listing to order by a shorter column.
    """
    tagged = [tag_cursor_value(v) for v in values]
    body = base64.urlsafe_b64encode(fast_json_dumps(tagged)).decode()
    payload = f"{direction}:{body}"
    if fingerprint is None:
        fingerprint = listing_fingerprint(scope)
    signature = hmac_sha256_hex_truncated(
        cursor_signing_key(),
        _signed_message(payload, fingerprint),
        CURSOR_SIGNATURE_LENGTH,
    )
    raw = f"{payload}:{signature}"
    token = base64.urlsafe_b64encode(raw.encode()).decode()
    if len(token) > CURSOR_MAX_LENGTH:
        raise KeysetError(
            f"a cursor over these sort values is {len(token)} characters, past "
            f"CURSOR_MAX_LENGTH ({CURSOR_MAX_LENGTH}); order the listing by a "
            f"shorter key"
        )
    return token


def decode_cursor(
    cursor_str: str, scope: str = "", *, fingerprint: str | None = None
) -> CursorPayload:
    """Decode and verify an HMAC-signed cursor token (``fingerprint`` as for
    :func:`encode_cursor`).

    Returns the :class:`CursorPayload`, or raises :class:`CursorRefused`
    naming why (:class:`CursorRefusal`) — a cursor that is present never
    becomes the first page. An absent cursor (``None`` / ``""``) is the
    caller's to recognise before it decodes: that is the first page.

    This is safe against:
    - Cursor forgery (HMAC prevents arbitrary value injection)
    - SQL injection (values are parameterized by the ORM, AND HMAC prevents type spoofing)
    - Cross-server usage (stateless, works as long as secret is shared)
    """
    if len(cursor_str) > CURSOR_MAX_LENGTH:
        raise CursorRefused(CursorRefusal.TOO_LONG)
    try:
        decoded = base64.urlsafe_b64decode(cursor_str).decode("utf-8")
    except ValueError, UnicodeDecodeError:
        # binascii.Error (bad base64) and UnicodeDecodeError both subclass
        # ValueError.
        raise CursorRefused(CursorRefusal.MALFORMED) from None

    # Format: "direction:base64(json):signature"
    parts = decoded.rsplit(":", 1)
    if len(parts) != 2:
        raise CursorRefused(CursorRefusal.MALFORMED)

    payload, provided_sig = parts

    if fingerprint is None:
        fingerprint = listing_fingerprint(scope)
    # Verify HMAC via unified constant-time helper
    if not hmac_sha256_verify_truncated(
        cursor_signing_key(),
        _signed_message(payload, fingerprint),
        provided_sig,
        CURSOR_SIGNATURE_LENGTH,
    ):
        raise CursorRefused(CursorRefusal.SIGNATURE)

    # Past the HMAC gate the payload is server-minted, so a failure here means
    # a cursor issued by an older shape of the codec rather than an attack.
    payload_parts = payload.split(":", 1)
    if len(payload_parts) != 2:
        raise CursorRefused(CursorRefusal.STALE)

    direction, body = payload_parts
    if direction not in CURSOR_DIRECTIONS:
        raise CursorRefused(CursorRefusal.STALE)

    try:
        tagged = fast_json_loads(base64.urlsafe_b64decode(body).decode("utf-8"))
    except ValueError, UnicodeDecodeError:
        raise CursorRefused(CursorRefusal.STALE) from None
    if not isinstance(tagged, list) or not tagged:
        raise CursorRefused(CursorRefusal.STALE)

    values: list[Any] = []
    for entry in tagged:
        if not isinstance(entry, list) or len(entry) != 2:
            raise CursorRefused(CursorRefusal.STALE)
        type_tag, raw_value = entry
        if not isinstance(type_tag, str) or not isinstance(raw_value, str):
            raise CursorRefused(CursorRefusal.STALE)
        try:
            values.append(coerce_cursor_value(type_tag, raw_value))
        except ValueError, ArithmeticError:
            # int/float/uuid/fromisoformat raise ValueError; Decimal raises
            # decimal.InvalidOperation (ArithmeticError) on malformed input.
            raise CursorRefused(CursorRefusal.STALE) from None

    return CursorPayload(direction=direction, values=tuple(values))


def decode_boundary[T](cursor: str, scope: str, value_type: type[T]) -> T:
    """The one sort-key value a single-key listing's ``next`` cursor carries.

    For a listing paged by hand on one unique column (an event id, a slug,
    a request id): the cursor must verify for ``scope``, page forward, and
    carry exactly one value of exactly ``value_type`` — anything else is
    :class:`CursorRefused`. The caller passes only a PRESENT cursor; an
    absent one is its first page.
    """
    payload = decode_cursor(cursor, scope)
    if payload.direction != "next" or len(payload.values) != 1:
        raise CursorRefused(CursorRefusal.STALE)
    value = payload.values[0]
    # Exact type: a bool is an int, and a listing keyed on an int column
    # never minted one.
    if type(value) is not value_type:
        raise CursorRefused(CursorRefusal.STALE)
    return value


# ── Sort keys and the boundary comparison ─────────────────────────────────────


def resolve_keys(
    queryset: Any, ordering: str | tuple[str, ...], source: str
) -> tuple[CursorKey, ...]:
    """Expand ``ordering`` into sort keys that uniquely position every row.

    ``source`` names the configuration in a refusal (``"PostList.ordering"``).
    """
    keys = _ordering_keys(queryset, ordering, source)
    _check_annotation_keys(queryset, keys, source)
    return keys


def _ordering_keys(
    queryset: Any, ordering: str | tuple[str, ...], source: str
) -> tuple[CursorKey, ...]:
    """:func:`resolve_keys` without the annotation check: a function of the
    model and the ordering alone, which :func:`keyset_listing` keeps."""
    tokens = (ordering,) if isinstance(ordering, str) else tuple(ordering)
    if not tokens:
        raise KeysetError(f"{source} must name at least one column")
    if not queryset.is_totally_ordered(tokens):
        # Ordering alone leaves ties, and a tie at a page boundary is exactly
        # what a strict keyset comparison drops. Append the primary key so the
        # combined sort key is unique. It takes the trailing token's direction
        # so the common single-direction ordering stays a row-value compare.
        named = {t.removeprefix("-") for t in tokens}
        descending = tokens[-1].startswith("-")
        tokens += tuple(
            f"-{name}" if descending else name
            for name in queryset._model._meta.pk_fields
            if name not in named
        )
    keys: list[CursorKey] = []
    for token in tokens:
        column = token.removeprefix("-")
        # Sort columns land in SQL identifier position (ORDER BY and the
        # keyset comparison), never as bind values — validate before use.
        validate_column_path(column, source=source)
        keys.append(CursorKey(column=column, descending=token.startswith("-")))
    return tuple(keys)


def _check_annotation_keys(
    queryset: Any, keys: tuple[CursorKey, ...], source: str
) -> None:
    """Refuse each sort key that names an annotation the boundary condition
    cannot restate (:func:`_check_annotation_key`)."""
    annotations = queryset._annotations
    if not annotations:
        return
    for key in keys:
        if key.column in annotations:
            _check_annotation_key(queryset, key.column, source)


def _check_annotation_key(queryset: Any, column: str, source: str) -> None:
    """Refuse a sort key whose annotation the boundary condition cannot
    restate: one over a traversed column or over another annotation (see
    ``_key_operand``). Checked for every page, so the first page is refused
    too rather than the second."""
    annotations = queryset._annotations
    expression = annotations[column]
    if not isinstance(expression, Expression):
        raise KeysetError(
            f"{source}: sort key {column!r} is a raw SQL annotation, which the "
            f"page boundary's condition cannot bind to its table; annotate it "
            f"as an expression"
        )
    unbound = [
        path
        for path in expression.column_paths()
        if "__" in path or path in annotations
    ]
    if unbound:
        raise KeysetError(
            f"{source}: sort key {column!r} is an annotation over {unbound}; a "
            f"traversed column or another annotation cannot be restated in the "
            f"page boundary's condition, whose join aliases are chosen later — "
            f"order by an annotation over {queryset._model.__name__}'s own columns"
        )


def keyset_scope(queryset: Any, keys: tuple[CursorKey, ...]) -> str:
    """The listing a cursor belongs to: the table and the resolved ordering."""
    ordering = ",".join(f"-{k.column}" if k.descending else k.column for k in keys)
    return f"{queryset._model._meta.table}:{ordering}"


#: Every listing :func:`keyset_listing` has resolved, by model and ordering.
#: Orderings come from program text (a paginator's ``ordering``, a view's
#: ``keyset_page(ordering=...)``), so the table is small and stable; it is
#: read on every page of every keyset listing, on every thread, so it and
#: each key and listing it holds are pinned, and it stops growing at
#: ``_LISTINGS_MAX`` (past which a listing is resolved per page, as before).
_listings: dict[tuple[type, str | tuple[str, ...]], KeysetListing] = immortal({})
_listings_lock = threading.Lock()
_LISTINGS_MAX = 4096


def keyset_listing(
    queryset: Any, ordering: str | tuple[str, ...], source: str
) -> KeysetListing:
    """The sort keys, scope and fingerprint of ``queryset``'s listing in
    ``ordering``, resolved on the first page of that listing and read back
    after.

    A listing is a function of the model and the ordering — the tiebreaker
    comes from the model's unique keys, the scope from its table — so each
    page does not re-derive it (the total-order test, identifier
    validation, the scope join and a CRC of it). What does depend on the
    queryset, whether an annotation sort key can be restated, is checked on
    every page.
    """
    if not isinstance(ordering, (str, tuple)):
        ordering = tuple(ordering)
    lookup = (queryset._model, ordering)
    listing = _listings.get(lookup)
    if listing is None:
        keys = _ordering_keys(queryset, ordering, source)
        scope = keyset_scope(queryset, keys)
        listing = KeysetListing(keys, scope, listing_fingerprint(scope))
        _store_listing(lookup, listing)
    _check_annotation_keys(queryset, listing.keys, source)
    return listing


def _store_listing(
    lookup: tuple[type, str | tuple[str, ...]], listing: KeysetListing
) -> None:
    """Keep ``listing`` for ``lookup``, pinned, unless the table is full."""
    with _listings_lock:
        if lookup in _listings or len(_listings) >= _LISTINGS_MAX:
            return
        for key in listing.keys:
            immortal(key.column)
            immortal(key)
        immortal(listing.keys)
        immortal(listing.scope)
        immortal(listing.fingerprint)
        _listings[immortal(lookup)] = immortal(listing)


def order_tokens(keys: tuple[CursorKey, ...], reverse: bool) -> tuple[str, ...]:
    """Render sort keys as order_by() tokens, optionally flipped."""
    return tuple(f"-{k.column}" if k.descending != reverse else k.column for k in keys)


_PARAM_RE = immortal(re.compile(r"\$(\d+)"))


def _key_operand(queryset: Any, table: str, key: CursorKey) -> tuple[str, list[Any]]:
    """The SQL a sort key compares, with ``{idx}`` for each value it binds.

    A column of the table is ``table.column``; an ``annotate()`` alias is the
    annotation's own expression, since a WHERE cannot name an output alias.

    The expression is bound to the base table before it is rendered, each
    column it names written ``"table"."column"``: rendered bare, a column the
    queryset's joined tables also have (``select_related``, ``join_related``,
    a filter across a foreign key) is ambiguous, or reads the joined column.
    The join aliases are chosen when the statement compiles, after this
    condition is written, so an annotation over a traversed column
    (``author__name``) or over another annotation cannot be restated here and
    is refused by name.
    """
    model = queryset._model
    if key.column in model._meta.fields:
        return f"{table}.{key.column}", []
    annotations = queryset._annotations
    expression = annotations.get(key.column)
    if expression is None:
        return f"{table}.{key.column}", []
    # resolve_keys refused an annotation this cannot bind (_check_annotation_key).
    scope = ModelColumnScope(
        table, {}, frozenset(annotations), model._meta.key_splitter, model, table
    )
    sql, params = expression.qualify(scope).as_sql(0)
    ordered: list[Any] = []

    def _placeholder(match: re.Match[str]) -> str:
        ordered.append(params[int(match.group(1)) - 1])
        return "{idx}"

    return f"({_PARAM_RE.sub(_placeholder, sql)})", ordered


def apply_keyset(
    queryset: Any,
    keys: tuple[CursorKey, ...],
    values: tuple[Any, ...],
    reverse: bool,
) -> Any:
    """Restrict ``queryset`` to the rows that follow ``values`` in scan order."""
    table = queryset._model._meta.table
    operands = [_key_operand(queryset, table, k) for k in keys]
    # ``reverse`` flips every key at once (the backward scan), so a uniformly
    # ordered key list stays uniform and keeps the row-value comparison.
    descending = [k.descending != reverse for k in keys]
    params: list[Any] = []
    if all(d == descending[0] for d in descending):
        operator = "<" if descending[0] else ">"
        lhs = ", ".join(sql for sql, _ in operands)
        rhs = ", ".join("{idx}" for _ in operands)
        for _, bound in operands:
            params.extend(bound)
        params.extend(values)
        return queryset.where_raw(f"({lhs}) {operator} ({rhs})", *params, tables=())

    # Mixed ASC/DESC keys have no single row-value form — PostgreSQL compares
    # a row constructor with one operator for the whole tuple. Expand to the
    # lexicographic chain the row comparison is shorthand for.
    clauses: list[str] = []
    for index, (sql, bound) in enumerate(operands):
        operator = "<" if descending[index] else ">"
        prefix = "".join(f"{p} = {{idx}} AND " for p, _ in operands[:index])
        clauses.append(f"({prefix}{sql} {operator} {{idx}})")
        for position in range(index):
            params.extend(operands[position][1])
            params.append(values[position])
        params.extend(bound)
        params.append(values[index])
    return queryset.where_raw("(" + " OR ".join(clauses) + ")", *params, tables=())


def boundary_values(item: object, keys: tuple[CursorKey, ...]) -> tuple[Any, ...]:
    """Read the sort-key values off a result row (model instance or dict)."""
    values: list[Any] = []
    for key in keys:
        if isinstance(item, dict):
            value = item.get(key.column)
        else:
            # dynamic-attr: the sort columns are configured at runtime via
            # ``ordering``, so the attribute name is only known here.
            value = getattr(item, key.column, None)
        if value is None:
            raise KeysetError(
                f"Cursor pagination requires a NOT NULL sort column: "
                f"{key.column!r} is NULL on a page boundary row. Order by a "
                f"non-nullable column (or add one as a tiebreaker)."
            )
        values.append(value)
    return tuple(values)


def _page_cursor(
    listing: KeysetListing, cursor: str | None, scope: str
) -> tuple[str, CursorPayload | None]:
    """The fingerprint ``listing`` read within ``scope`` signs its cursors
    with, and ``cursor`` decoded against it (None: absent, the first page).
    A present cursor that does not verify, or whose value count does not
    match the sort keys (minted by another shape of this listing), is
    refused — never read as page one."""
    fingerprint = (
        listing_fingerprint(f"{listing.scope}@{scope}")
        if scope
        else listing.fingerprint
    )
    if not cursor:
        return fingerprint, None
    payload = decode_cursor(cursor, fingerprint=fingerprint)
    if len(payload.values) != len(listing.keys):
        raise CursorRefused(CursorRefusal.STALE)
    return fingerprint, payload


def check_cursor(
    queryset: Any,
    *,
    ordering: str | tuple[str, ...],
    cursor: str | None,
    scope: str = "",
) -> None:
    """Refuse ``cursor`` exactly as :func:`keyset_page` would, without reading
    a row — for a caller that knows its page is empty before it reads (a
    filter that provably matches nothing). A bad cursor is the 400 whatever
    the filter: answering an empty page first would leave it unchecked on
    that path. An absent cursor passes."""
    _page_cursor(
        keyset_listing(queryset, ordering, "keyset_page ordering"), cursor, scope
    )


async def keyset_page(
    queryset: Any,
    *,
    ordering: str | tuple[str, ...],
    cursor: str | None,
    limit: int,
    scope: str = "",
) -> KeysetPage:
    """One page of ``queryset`` in ``ordering``, after ``cursor``.

    ``ordering`` is ``order_by()`` tokens (``"-hot_score"``,
    ``("-created_at", "-id")``); the primary key is appended when they are not
    unique by themselves. ``cursor`` is a ``next_cursor`` / ``prev_cursor`` of
    an earlier page of the same listing, or None / "" for the first page.
    ``limit`` is the page size, capped by ``REQUEST_MAX_LIMIT``.

    ``scope`` names what the listing is read within when one table and
    ordering are listed per owner — an organization's members (``"organization:7"``),
    a user's inbox (``"user:42"``). It is signed into every cursor beside the
    listing, so a cursor minted on one organization's listing does not verify
    on another's: it is refused (:class:`CursorRefused`, a 400) — never a
    seek into it with a boundary from somewhere else, never its first page.
    """
    if limit < 1:
        raise KeysetError(f"a keyset page holds at least one row, got limit={limit}")
    listing = keyset_listing(queryset, ordering, "keyset_page ordering")
    keys = listing.keys
    fingerprint, payload = _page_cursor(listing, cursor, scope)

    # Backward ("prev") paging is keyset-symmetric: a forward-ordered scan
    # after the reversed filter would return the FIRST matching region (i.e.
    # the first page) instead of the page immediately preceding the cursor.
    # So for prev we scan in the REVERSED ordering (rows nearest the cursor
    # come first), take limit(+1), then flip back to display order.
    is_prev = payload is not None and payload.direction == "prev"
    if payload is not None:
        queryset = apply_keyset(queryset, keys, payload.values, is_prev)
    queryset = queryset.order_by(*order_tokens(keys, is_prev))

    # Fetch one extra to detect a further page in the scan direction.
    size = min(limit, max_limit())
    # bounded: size is the caller's limit capped by REQUEST_MAX_LIMIT
    items = await queryset.limit(size + 1).all()
    has_more = len(items) > size
    if has_more:
        # bounded: size is the caller's limit capped by REQUEST_MAX_LIMIT
        items = items[:size]

    if is_prev:
        # Rows came back nearest-cursor-first in reversed order; flip to the
        # normal display order. The extra row (has_more) means a page exists
        # BEFORE this window; a next page always exists (we came from one).
        # bounded: at most limit + 1 rows, the limit applied to the query above
        items = list(reversed(items))
        has_previous, has_next = has_more, True
    else:
        has_next, has_previous = has_more, payload is not None

    next_cursor: str | None = None
    prev_cursor: str | None = None
    if items:
        if has_next:
            next_cursor = encode_cursor(
                "next", boundary_values(items[-1], keys), fingerprint=fingerprint
            )
        if has_previous:
            prev_cursor = encode_cursor(
                "prev", boundary_values(items[0], keys), fingerprint=fingerprint
            )
    return KeysetPage(
        items=items,
        next_cursor=next_cursor,
        prev_cursor=prev_cursor,
        has_next=has_next,
        has_previous=has_previous,
    )


async def keyset_batches(
    queryset: Any, *, ordering: str | tuple[str, ...], size: int
) -> AsyncIterator[list[Any]]:
    """Every row of ``queryset`` in ``ordering``, ``size`` rows at a time.

    The in-process walk — a sweep over every tenant, a batch job over every
    holder of a status — that :func:`keyset_page` is for a reader across
    requests: the same total order (the primary key appended to an ordering
    that is not unique by itself) and the same boundary comparison, with the
    boundary kept in the process instead of signed into a cursor, since
    nothing leaves it. Each batch is one statement; one batch is held at a
    time; a row inserted or deleted behind the walk never shifts the batches
    ahead of it. ``size`` is capped by ``REQUEST_MAX_LIMIT``.

    ``queryset`` may be a ``values()`` queryset (each row a dict) as long as
    it selects every sort column.
    """
    if size < 1:
        raise KeysetError(f"a keyset batch holds at least one row, got size={size}")
    listing = keyset_listing(queryset, ordering, "keyset_batches ordering")
    keys = listing.keys
    tokens = order_tokens(keys, False)
    step = min(size, max_limit())
    boundary: tuple[Any, ...] | None = None
    while True:
        scan = (
            queryset
            if boundary is None
            else apply_keyset(queryset, keys, boundary, False)
        )
        # bounded: step is the caller's size capped by REQUEST_MAX_LIMIT
        rows = await scan.order_by(*tokens).limit(step).all()
        if not rows:
            return
        yield rows
        if len(rows) < step:
            return
        boundary = boundary_values(rows[-1], keys)
