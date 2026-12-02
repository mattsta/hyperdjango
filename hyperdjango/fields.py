"""
Custom model fields framework for HyperDjango.

Lets users create domain-specific field types that integrate with Model,
ModelSerializer, Form, and Admin. Each CustomField defines its own DB type
mapping, Python/DB conversion, validation, serialization, and form rendering.

Usage:
    from hyperdjango.fields import (
        CustomField, create_field, MoneyField, ColorField, EmailField,
        URLField, SlugField, PhoneField, IPAddressField, CIDRField,
        UUIDField, JSONField, ChoiceField, EncryptedField, DurationField,
        PercentField,
    )
    from decimal import Decimal

    class Product(Model):
        class Meta:
            table = "products"

        id: int = Field(primary_key=True, auto=True)
        name: str = Field()
        price: Decimal = create_field(MoneyField(currency="USD"))
        color: str = create_field(ColorField())
        slug: str = create_field(SlugField(max_length=100))

    # Custom field types
    class TemperatureField(CustomField):
        unit: str = "celsius"

        def db_type(self) -> str:
            return "numeric(5,2)"

        def validate(self, value: object) -> object:
            if not isinstance(value, (int, float)):
                raise ValueError(f"Expected numeric value, got {type(value).__name__}")
            v = float(value)
            if self.unit == "celsius" and not (-273.15 <= v <= 1000.0):
                raise ValueError(f"Temperature {v}C out of range")
            return v

        def to_representation(self, value: object) -> object:
            return {"value": float(value), "unit": self.unit}
"""

import base64
import binascii
import ipaddress
import re
import uuid
from dataclasses import dataclass, field
from datetime import timedelta
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse

from hyperdjango.immortal_compat import immortal
from hyperdjango.native._crypto import sha256_bytes
from hyperdjango.slugs import SLUG_PATTERN

try:
    from cryptography.fernet import Fernet as _Fernet
    from cryptography.fernet import InvalidToken, MultiFernet
except ModuleNotFoundError:
    # The optional ``crypto`` extra is not installed: EncryptedField refuses
    # by name when used (``_ring``); every other field works.
    _Fernet = None  # type: ignore[assignment,misc]
    InvalidToken = ValueError  # type: ignore[assignment,misc]
    MultiFernet = None  # type: ignore[assignment,misc]

from hyperdjango.conf import get_setting
from hyperdjango.currency import currency_of
from hyperdjango.database import Database
from hyperdjango.emailaddr import is_valid_email
from hyperdjango.extensions import Registry
from hyperdjango.jsonvalue import require_json_value
from hyperdjango.native import json_dumps_bind
from hyperdjango.padded import TWO_DIGITS
from hyperdjango.sketch import (
    MAX_ENCODED_BYTES,
    ExpHistogram,
    SketchDecodeError,
    SketchSpec,
)
from hyperdjango.sqlident import qi
from hyperdjango.validation.core import Field as _DhiField
from hyperdjango.validation.core.fields import FieldInfo

# ---------------------------------------------------------------------------
# Base class
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class CustomField:
    """Base class for user-defined model fields.

    Subclass this to create domain-specific field types that integrate
    with Model, ModelSerializer, Form, and Admin.

    Subclasses MUST be @dataclass(slots=True).
    """

    def db_type(self) -> str:
        """Return the PostgreSQL column type (e.g., 'varchar(7)', 'numeric(10,2)')."""
        raise NotImplementedError("Subclass must implement db_type()")

    def to_db_value(self, value: object) -> object:
        """Convert Python value to database-storable value."""
        return value

    def from_db_value(self, value: object) -> object:
        """Convert database value back to Python object."""
        return value

    def validate(self, value: object) -> object:
        """Validate and clean the value. Return cleaned value or raise ValueError."""
        return value

    def to_representation(self, value: object) -> object:
        """Convert to JSON-serializable representation."""
        return value

    def to_internal_value(self, data: object) -> object:
        """Convert from JSON input to Python object."""
        return data

    def form_field_type(self) -> str:
        """Return form field type name (e.g., 'text', 'number', 'select')."""
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        """Return HTML widget attributes."""
        return {}

    def supported_lookups(self) -> frozenset[str] | None:
        """Which lookups a WHERE clause may ask this field's COLUMN.

        A filter is answered by the database against the stored form, never
        against the Python value, so a field whose stored form cannot answer a
        question says so here and the query is refused where it is written
        instead of quietly returning no rows. ``None`` — the default, and what
        a field written outside this module gets until it says otherwise —
        means no restriction: every registered lookup is offered, which is
        what a field whose stored form is text of the same shape as its Python
        value wants.

        The names are lookup names as the registry spells them (``exact``,
        ``icontains``, ``in``). A field that returns a set restricts itself to
        it, and a key carrying a transform is refused as well, because the
        transform of a stored form is a third form again and this field has
        said nothing about answering for it.
        """
        return None

    def stored_form_note(self) -> str:
        """One sentence on what the column holds, for a refused lookup's message.

        Empty by default; a field whose stored form surprises the person
        writing the filter overrides it so the error explains the refusal
        rather than merely stating it.
        """
        return ""


# ---------------------------------------------------------------------------
# Registry — thread-safe mapping of Python type -> CustomField
# ---------------------------------------------------------------------------

_field_registry: Registry[type, CustomField] = Registry(
    subject="field type", call="register_field"
)


def register_field(
    python_type: type, custom_field: CustomField, *, replace: bool = False
) -> None:
    """Register a custom field for a Python type.

    Duplicate policy: the same field object for the same type is a no-op, and a
    different one raises unless ``replace=True``. This used to overwrite
    silently, which for a type-keyed registry means a second library deciding
    what every model annotated with that type stores.
    """
    _field_registry.register(python_type, custom_field, replace=replace)


def get_custom_field(python_type: type) -> CustomField | None:
    """Look up the custom field for a Python type. Returns None if not found."""
    return _field_registry.get(python_type)


def unregister_field(python_type: type) -> bool:
    """Remove a custom field registration. Returns True if it existed."""
    return _field_registry.unregister(python_type)


# ---------------------------------------------------------------------------
# create_field() — attaches CustomField to FieldInfo
# ---------------------------------------------------------------------------


def create_field(custom_field: CustomField, **kwargs: object) -> FieldInfo:
    """Create a model Field() with a custom field type attached.

    The CustomField instance is stored on the FieldInfo so that ModelMeta,
    ModelSerializer, and Form can discover it via field_info.custom_field.

    Usage:
        class Product(Model):
            price: Decimal = create_field(MoneyField(currency="USD"))
            color: str = create_field(ColorField())
    """
    return _DhiField(custom_field=custom_field, **kwargs)


# ---------------------------------------------------------------------------
# Integration helpers
# ---------------------------------------------------------------------------


def _effective_custom_field(field_info: FieldInfo) -> CustomField | None:
    """Resolve the CustomField that applies to a field.

    An explicit custom field (attached via create_field) always wins. Otherwise
    fall back to the type registry so that register_field(SomeType, SomeField())
    takes effect for plainly-annotated fields of that Python type.
    """
    cf = field_info.custom_field
    if cf is not None:
        return cf
    annotation = field_info.annotation
    if annotation is not None:
        return get_custom_field(annotation)
    return None


def get_column_type(field_info: FieldInfo) -> str | None:
    """If a custom field applies to field_info, return its db_type(). Otherwise None."""
    cf = _effective_custom_field(field_info)
    if cf is not None:
        return cf.db_type()
    return None


def apply_to_db(custom_field: CustomField, value: object) -> object:
    """Translate one Python value into the value its column stores.

    The single definition of the outbound half of a custom field's
    translation, and the one the ORM write path calls once per column per
    write. ``validate`` runs first because it is where a field states what it
    accepts and what the clean form of an accepted value is, and ``to_db_value``
    is written against that clean form — ``CIDRField.to_db_value`` says so in
    as many words, and ``EncryptedField`` would otherwise encrypt whatever
    object it was handed, including one that is not a string at all.

    ``to_db_value`` is applied exactly once per write. That is not a
    micro-optimisation: ``EncryptedField.to_db_value`` is not idempotent, so a
    second application would store a ciphertext of a ciphertext that no read
    can undo.
    """
    return custom_field.to_db_value(custom_field.validate(value))


def apply_from_db(custom_field: CustomField, value: object) -> object:
    """Translate one stored column value back into its Python form.

    The inbound half, and the exact inverse of :func:`apply_to_db` — it is what
    turns the ciphertext an ``EncryptedField`` column holds back into the clear
    string an attribute read is supposed to give, and a PostgreSQL interval or
    a ``uuid`` text column into a ``timedelta`` or a ``UUID``.

    There is no ``validate`` here. A stored value was validated on the way in,
    and its stored form is frequently one ``validate`` would refuse — a Fernet
    token is not the plaintext the field accepts.
    """
    return custom_field.from_db_value(value)


# The lookups whose right-hand side is a COMPLETE field value — the same kind
# of thing the attribute holds — and therefore the ones whose value a custom
# field translates into its stored form before it is bound. Every other lookup
# takes something else: a pattern over the stored text (``contains``,
# ``startswith``, ``regex``), a case-folded comparison of it (``iexact``), or
# no value at all (``isnull``). Handing those to a field's ``validate`` would
# reject a fragment that was never meant to be a whole value.
WHOLE_VALUE_LOOKUPS: frozenset[str] = frozenset(
    {"exact", "gt", "gte", "lt", "lte", "in", "range"}
)

# The two whole-value lookups whose right-hand side is a COLLECTION of values,
# each of which is translated on its own.
COLLECTION_LOOKUPS: frozenset[str] = frozenset({"in", "range"})

# What a column holding a non-text scalar — a numeric, an interval, a uuid, an
# inet or a cidr — can be asked. Equality, ordering and membership are answered
# by the type's own operators; a LIKE pattern is not a question about such a
# value at all, and PostgreSQL would refuse it as a type error at the far end
# of a request rather than at the filter that wrote it.
STORED_SCALAR_LOOKUPS: frozenset[str] = frozenset(
    {"exact", "gt", "gte", "lt", "lte", "in", "range", "isnull"}
)

# What a column can be asked when its stored form carries no recoverable
# relation to the value: whether a row has one.
STORED_OPAQUE_LOOKUPS: frozenset[str] = frozenset({"isnull"})


class UnsupportedLookupError(ValueError):
    """Raised when a filter asks a custom field's column a question it cannot answer.

    A ``ValueError``, because that is what the query builder raises for every
    other filter key it cannot make sense of, and callers that already handle
    a malformed filter keep handling this one.
    """


def check_lookup_supported(
    custom_field: CustomField, field_name: str, lookup: str, transformed: bool
) -> None:
    """Refuse a lookup the field's stored form cannot answer.

    The single gate. Both the keyword and the ``Q()`` entry point run every
    condition on a custom-field column through it before the condition is
    stored, so a question that cannot be answered fails at the ``filter()``
    that wrote it, with the column, the lookup and the alternatives named —
    rather than at the end of a request that returned no rows and looked like
    an empty table.

    A field that returns ``None`` from ``supported_lookups`` is unrestricted
    and nothing is refused.
    """
    supported = custom_field.supported_lookups()
    if supported is None:
        return
    if not transformed and lookup in supported:
        return
    note = custom_field.stored_form_note()
    asked = (
        f"a transform of {field_name!r}" if transformed else f"{field_name}__{lookup}"
    )
    raise UnsupportedLookupError(
        f"{type(custom_field).__name__} column {field_name!r} cannot answer "
        f"{asked}: a WHERE clause compares the STORED form of the column, and "
        f"this field stores {custom_field.db_type()}"
        + (f" — {note}" if note else "")
        + f". Supported lookups: {', '.join(sorted(supported))}."
    )


def lookup_value_to_db(custom_field: CustomField, lookup: str, value: object) -> object:
    """Translate one filter value into the form its column stores.

    The read half of the translation the write path has always done. A column
    declared with ``create_field(...)`` holds what its field says it holds — a
    lowercased e-mail domain, an ``interval`` literal, a ``uuid`` string, a
    Fernet token — so a value compared against that column has to arrive in the
    same form the column was written in, or the comparison is between two
    different encodings and matches nothing while raising nothing.

    Only a whole-value lookup is translated. The right-hand side of a
    ``contains`` or a ``startswith`` is a fragment of the stored text, not a
    field value, and ``validate`` would reject it for not being one; those pass
    through untouched, which is what compares them against the stored text.

    ``None`` passes through on every lookup: it compiles to ``IS NULL``, which
    is a question about the column's presence, and every field stores ``None``
    as NULL. A collection lookup translates each member and keeps ``None``
    members as they are, so the NULL-aware ``__in`` shapes are unaffected.
    """
    if value is None or lookup not in WHOLE_VALUE_LOOKUPS:
        return value
    if lookup in COLLECTION_LOOKUPS:
        if not isinstance(value, (list, tuple, set, frozenset)):
            return value
        return [
            None if item is None else apply_to_db(custom_field, item) for item in value
        ]
    return apply_to_db(custom_field, value)


def convert_to_db(field_info: FieldInfo, value: object) -> object:
    """Convert a Python value to DB value using the custom field, if present.

    If no custom field applies (explicitly attached or registered for the
    annotated type), returns the value unchanged.
    """
    cf = _effective_custom_field(field_info)
    if cf is not None:
        return apply_to_db(cf, value)
    return value


def convert_from_db(field_info: FieldInfo, value: object) -> object:
    """Convert a DB value to Python value using the custom field, if present.

    If no custom field applies (explicitly attached or registered for the
    annotated type), returns the value unchanged.
    """
    cf = _effective_custom_field(field_info)
    if cf is not None:
        return apply_from_db(cf, value)
    return value


# ---------------------------------------------------------------------------
# Built-in custom fields
# ---------------------------------------------------------------------------

# Regex patterns compiled once at module level.
# Every full-match validator below ends in `\Z`, never `$`: `$` also matches
# immediately BEFORE a trailing newline, so a `$`-anchored validator accepts
# "a@b.co\n" — a value that then flows into headers, HTML and XML.
_HEX_COLOR_RE = immortal(re.compile(r"^#[0-9a-fA-F]{6}\Z"))
_SLUG_RE = immortal(re.compile(rf"{SLUG_PATTERN}\Z"))
_E164_RE = immortal(re.compile(r"^\+[1-9]\d{1,14}\Z"))
_PHONE_STRIP_RE = immortal(re.compile(r"[\s\-\(\).]"))

# Any C0 control character or DEL. A validated address or URL is a value we
# hand on to header builders, HTML hrefs and XML attributes, none of which can
# carry these bytes safely: NUL truncates C-string consumers (so
# "http://example.com/\x00@evil.com/" reads as two different hosts depending on
# who parses it), CR/LF split a header, and the XML 1.0 grammar forbids them
# outright — one of them makes a whole feed unparseable.
_CONTROL_CHARS_RE = immortal(re.compile(r"[\x00-\x1f\x7f]"))


def _require_text(value: object, label: str) -> str:
    """A text field's input, which must BE text.

    ``str(value)`` would turn an int into "0", a date into "2024-01-01" and a
    Decimal into "1" — and a slug or a choice that happens to match stores a
    string the caller never wrote, reading back as a different type. A value
    that is not a str is refused; a str subclass (a StrEnum member) is its
    text.
    """
    if not isinstance(value, str):
        raise ValueError(f"{label} takes a str, not {type(value).__name__}")
    return str.__str__(value)


def _reject_control_chars(value: str, label: str) -> None:
    """Raise if ``value`` contains any C0 control character or DEL.

    Checked against the RAW value, before any whitespace stripping: ``strip()``
    would silently absorb a trailing CR, LF or TAB, which is exactly the
    ambiguity that lets a hostile value look clean here and mean something else
    at the sink.
    """
    found = _CONTROL_CHARS_RE.search(value)
    if found is not None:
        raise ValueError(
            f"{label} contains a control character "
            f"({found.group()!r} at position {found.start()}): {value!r}"
        )


# 1. MoneyField — NUMERIC(max_digits, decimal_places), exact Decimal both ways


@dataclass(slots=True)
class MoneyField(CustomField):
    """Money stored as ``NUMERIC(max_digits, decimal_places)``, exposed as Decimal.

    There is no minor-unit ("cents") representation anywhere in this field. A
    price is whatever decimal the product charges: a subscription line of
    ``19.99``, a token price of ``0.0000003`` per token (0.30 per million), a
    picodollar rate of ``0.000000000001``. PostgreSQL ``NUMERIC`` stores all of
    them exactly, the native driver decodes ``NUMERIC`` straight to
    :class:`decimal.Decimal`, and Decimal parameters are sent as their exact
    textual form — so a value round-trips bit-for-bit with no scaling step to
    lose digits.

    Defaults are ``NUMERIC(38, 18)``:

    - **18 decimal places** hold sub-picodollar unit prices exactly
      (a picodollar is 1e-12; 18 places leaves six more orders of magnitude for
      per-token and per-byte rates derived by division).
    - **38 total digits** leave 20 integer digits, which comfortably holds any
      aggregate total (1e20 units of any real currency) while fitting the
      common fixed-width NUMERIC budget other systems agree on.

    Nothing here assumes two decimal places. Two-place presentation is a
    *display* concern and lives in ``hyperdjango.pricing.round_for_display``.

    Validation rules:

    - Non-finite values (NaN / Infinity) are rejected.
    - Values are non-negative unless ``allow_negative=True``. Ledgers need
      negatives for credits, refunds and adjustments, so a charge ledger
      declares ``MoneyField(allow_negative=True)``; a catalog price column
      keeps the non-negative default.
    - A value carrying MORE decimal places than the field's scale is rejected
      rather than rounded. Silently rounding money is how precision is lost;
      the caller decides what to do (quantize deliberately, or widen the
      field).
    - A value whose magnitude exceeds the field's integer digits is rejected.
    """

    currency: str = "USD"
    max_digits: int = 38
    decimal_places: int = 18
    allow_negative: bool = False

    def __post_init__(self) -> None:
        # The field's currency is a code the currency authority knows: a
        # money column in a currency nobody can be paid in is refused where
        # it is declared.
        self.currency = currency_of(self.currency).code

    def db_type(self) -> str:
        return f"numeric({self.max_digits}, {self.decimal_places})"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        return Decimal(str(value))

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, Decimal):
            return value
        return Decimal(str(value))

    def validate(self, value: object) -> object:
        if value is None:
            return value
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Invalid money value: {value!r}") from exc
        if not d.is_finite():
            raise ValueError(f"Money value must be finite, got {d}")
        if d < 0 and not self.allow_negative:
            raise ValueError(f"Money value must be non-negative, got {d}")
        scale = -d.as_tuple().exponent
        if scale > self.decimal_places:
            raise ValueError(
                f"Money value {d} has {scale} decimal places, more than the "
                f"field's scale of {self.decimal_places}. Rounding is a "
                f"presentation concern — quantize deliberately or widen the field."
            )
        max_value = Decimal(10) ** (self.max_digits - self.decimal_places)
        if abs(d) >= max_value:
            raise ValueError(
                f"Money value {d} exceeds maximum "
                f"({self.max_digits} digits, {self.decimal_places} decimal places)"
            )
        return d

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return {"amount": str(Decimal(str(value))), "currency": self.currency}

    def to_internal_value(self, data: object) -> object:
        if isinstance(data, dict):
            # An amount is only this field's value in this field's currency:
            # 5 EUR read as 5 USD is a different sum of money.
            currency = data.get("currency", self.currency)
            if currency != self.currency:
                raise ValueError(
                    f"Money value is in {currency!r}; this field holds {self.currency!r}"
                )
            return Decimal(str(data["amount"]))
        return Decimal(str(data))

    def form_field_type(self) -> str:
        return "number"

    def form_widget_attrs(self) -> dict[str, str]:
        step = f"{Decimal(1).scaleb(-self.decimal_places):f}"
        attrs = {"step": step}
        if not self.allow_negative:
            attrs["min"] = "0"
        return attrs


# 1b. CurrencyField — an ISO 4217 code, known to the currency authority


@dataclass(slots=True)
class CurrencyField(CustomField):
    """An ISO 4217 currency code, stored as the text it is.

    Every value is resolved through :func:`hyperdjango.currency.currency_of`,
    on construction and on every write, so a row can only ever name a
    currency the platform prices in: ``"usd"`` or ``"XAU"`` is refused by
    name, never stored. The column is ``TEXT``, the same column a plain ``str``
    field has, so declaring a field with it changes what may be written, not
    the schema.
    """

    def db_type(self) -> str:
        return "TEXT"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def validate(self, value: object) -> object:
        if value is None:
            return value
        return currency_of(_require_text(value, "CurrencyField")).code

    def to_db_value(self, value: object) -> object:
        return value

    def from_db_value(self, value: object) -> object:
        return value

    def to_representation(self, value: object) -> object:
        return value

    def to_internal_value(self, data: object) -> object:
        return self.validate(data)


# 2. ColorField — CSS hex color


@dataclass(slots=True)
class ColorField(CustomField):
    """CSS hex color (#RRGGBB format)."""

    def db_type(self) -> str:
        return "varchar(7)"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        s = _require_text(value, "ColorField").strip()
        if not _HEX_COLOR_RE.match(s):
            raise ValueError(
                f"Invalid color format: {s!r}. Expected #RRGGBB (e.g., #ff5733)"
            )
        return s.lower()

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value).lower()

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "color"

    def form_widget_attrs(self) -> dict[str, str]:
        return {}


# 3. EmailField — validated email with normalization


@dataclass(slots=True)
class EmailField(CustomField):
    """Email address with validation and domain normalization."""

    max_length: int = 254

    def db_type(self) -> str:
        return f"varchar({self.max_length})"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        raw = _require_text(value, "EmailField")
        _reject_control_chars(raw, "Email address")
        s = raw.strip()
        if len(s) > self.max_length:
            raise ValueError(
                f"Email exceeds maximum length of {self.max_length} characters"
            )
        if not is_valid_email(s):
            raise ValueError(f"Invalid email address: {s!r}")
        return s

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        s = str(value).strip()
        # Normalize: lowercase the domain part
        parts = s.split("@", 1)
        if len(parts) == 2:
            return f"{parts[0]}@{parts[1].lower()}"
        return s

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "email"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"maxlength": str(self.max_length)}


# 4. URLField — validated URL


@dataclass(slots=True)
class URLField(CustomField):
    """URL with scheme validation."""

    max_length: int = 2048
    allowed_schemes: frozenset[str] = frozenset({"http", "https"})

    def db_type(self) -> str:
        return f"varchar({self.max_length})"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        raw = _require_text(value, "URLField")
        # Before urlparse, not after: urlparse silently DISCARDS \t, \r and \n
        # while parsing, so a URL carrying them passes the scheme and netloc
        # checks below and is then stored verbatim, controls and all.
        _reject_control_chars(raw, "URL")
        s = raw.strip()
        if len(s) > self.max_length:
            raise ValueError(
                f"URL exceeds maximum length of {self.max_length} characters"
            )
        parsed = urlparse(s)
        if not parsed.scheme:
            raise ValueError(f"URL missing scheme: {s!r}")
        if parsed.scheme not in self.allowed_schemes:
            raise ValueError(
                f"URL scheme {parsed.scheme!r} not allowed. "
                f"Allowed: {', '.join(sorted(self.allowed_schemes))}"
            )
        if not parsed.netloc:
            raise ValueError(f"URL missing host: {s!r}")
        return s

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "url"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"maxlength": str(self.max_length)}


# 5. SlugField — URL-safe slug


@dataclass(slots=True)
class SlugField(CustomField):
    """URL-safe slug (lowercase alphanumeric with hyphens)."""

    max_length: int = 50

    def db_type(self) -> str:
        return f"varchar({self.max_length})"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        s = _require_text(value, "SlugField").strip()
        if len(s) > self.max_length:
            raise ValueError(
                f"Slug exceeds maximum length of {self.max_length} characters"
            )
        if not s:
            raise ValueError("Slug cannot be empty")
        if not _SLUG_RE.match(s):
            raise ValueError(
                f"Invalid slug: {s!r}. "
                "Must be lowercase alphanumeric with hyphens (e.g., 'my-page')"
            )
        return s

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        return {
            "maxlength": str(self.max_length),
            "pattern": SLUG_PATTERN,
        }


# 6. PhoneField — E.164 phone numbers


@dataclass(slots=True)
class PhoneField(CustomField):
    """E.164 international phone number (+1234567890)."""

    def db_type(self) -> str:
        return "varchar(20)"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        s = _PHONE_STRIP_RE.sub("", _require_text(value, "PhoneField").strip())
        if not _E164_RE.match(s):
            raise ValueError(
                f"Invalid phone number: {value!r}. "
                "Expected E.164 format (e.g., +14155551234)"
            )
        return s

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        return _PHONE_STRIP_RE.sub("", str(value).strip())

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "tel"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"pattern": r"\+[1-9]\d{1,14}"}


# 7. IPAddressField — IPv4/IPv6

_VALID_IP_PROTOCOLS = frozenset({"ipv4", "ipv6", "both"})


@dataclass(slots=True)
class IPAddressField(CustomField):
    """IPv4 or IPv6 address using PostgreSQL inet type."""

    protocol: str = "both"  # "ipv4", "ipv6", "both"

    def __post_init__(self) -> None:
        if self.protocol not in _VALID_IP_PROTOCOLS:
            raise ValueError(
                f"Invalid protocol {self.protocol!r}. "
                f"Must be one of: {', '.join(sorted(_VALID_IP_PROTOCOLS))}"
            )

    def db_type(self) -> str:
        return "inet"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def validate(self, value: object) -> object:
        """The address as the text an ``inet`` column holds.

        An ``inet`` value is an address and a prefix length, and the column
        reads back a prefix shorter than the family's width as an
        ``IPv4Interface``/``IPv6Interface`` (``10.1.2.3/24``) — so that value,
        or its text, is accepted and KEPT with its prefix: refusing it would
        make a row that was read unsaveable, and dropping the prefix would
        write a different value. At the full width (``/32``, ``/128``) the
        prefix says nothing more, and the text is the bare address.
        """
        if value is None:
            return value
        if isinstance(value, (ipaddress.IPv4Address, ipaddress.IPv6Address)):
            # An interface is an address subclass; its str carries the prefix.
            s = str(value)
        else:
            s = _require_text(value, "IPAddressField").strip()
        try:
            iface = ipaddress.ip_interface(s)
        except ValueError as exc:
            raise ValueError(f"Invalid IP address: {s!r}") from exc
        if self.protocol == "ipv4" and iface.version != 4:
            raise ValueError(f"Expected IPv4 address, got IPv6: {s!r}")
        if self.protocol == "ipv6" and iface.version != 6:
            raise ValueError(f"Expected IPv6 address, got IPv4: {s!r}")
        if iface.version == 6 and iface.scope_id is not None:
            # An inet column has no place for a zone id: storing the value
            # would give back a different address, so it is refused here.
            raise ValueError(
                f"IPAddressField cannot store an IPv6 zone id (an inet column drops it): {s!r}"
            )
        if iface.network.prefixlen == iface.max_prefixlen:
            return str(iface.ip)
        return str(iface)

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"placeholder": "192.168.1.1 or ::1"}


# 8. CIDRField — network ranges


@dataclass(slots=True)
class CIDRField(CustomField):
    """CIDR network range (e.g., 192.168.0.0/24, 2001:db8::/32)."""

    def db_type(self) -> str:
        return "cidr"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def validate(self, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, (ipaddress.IPv4Network, ipaddress.IPv6Network)):
            s = str(value)
        else:
            s = _require_text(value, "CIDRField").strip()
        try:
            # strict: an address with host bits set is not a network. Masking
            # them (192.168.1.5/24 → 192.168.1.0/24) would store a different
            # value, and PostgreSQL's cidr refuses the same input.
            network = ipaddress.ip_network(s, strict=True)
        except ValueError as exc:
            raise ValueError(f"Invalid CIDR network: {s!r}") from exc
        return str(network)

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        # Value is already normalized by validate() to str(ip_network(...))
        return str(value)

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"placeholder": "192.168.0.0/24"}


# 9. UUIDField — UUID type


@dataclass(slots=True)
class UUIDField(CustomField):
    """UUID field with optional version constraint."""

    version: int | None = None  # None = any UUID, 4 = UUIDv4 only

    def db_type(self) -> str:
        return "uuid"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def validate(self, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, uuid.UUID):
            u = value
        else:
            try:
                u = uuid.UUID(str(value))
            except (ValueError, AttributeError) as exc:
                raise ValueError(f"Invalid UUID: {value!r}") from exc
        if self.version is not None and u.version != self.version:
            raise ValueError(
                f"Expected UUID version {self.version}, got version {u.version}"
            )
        return u

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        if not isinstance(value, uuid.UUID):
            value = uuid.UUID(str(value))
        return str(value)

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, uuid.UUID):
            return value
        return uuid.UUID(str(value))

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def to_internal_value(self, data: object) -> object:
        if data is None:
            return None
        return uuid.UUID(str(data))

    def form_field_type(self) -> str:
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        return {
            "pattern": r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
        }


# 10. JSONField — structured JSON with JSONB storage


@dataclass(slots=True)
class JSONField(CustomField):
    """JSON/JSONB field for storing structured data."""

    def db_type(self) -> str:
        return "jsonb"

    def validate(self, value: object) -> object:
        # A value is the JSON value it is: a str is a JSON string, never JSON
        # text to be parsed — "123" parsed would be stored as the number 123
        # and read back as an int. (Text a person typed into a form is parsed
        # by the form, which knows it is looking at a document.) And only a
        # JSON value is taken: a Decimal, datetime, UUID, enum member, tuple
        # or bytes would be written as its text or as an array and read back
        # as a str or a list — a different value — so it is refused.
        require_json_value(value, "JSONField")
        return value

    def to_db_value(self, value: object) -> object:
        # The bind writer: a value with no JSON form — NaN, bytes, a key that
        # is not a str — is refused by name here, before PostgreSQL sees it.
        if value is None:
            return None
        return json_dumps_bind(value).decode()

    def from_db_value(self, value: object) -> object:
        # The driver decodes json/jsonb to the Python value itself; a str here
        # is a JSON string value, not text to parse.
        return value

    def to_representation(self, value: object) -> object:
        return value

    def to_internal_value(self, data: object) -> object:
        return data

    def form_field_type(self) -> str:
        return "textarea"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"rows": "6", "class": "json-editor"}


# 11. ChoiceField — constrained to specific values


@dataclass(slots=True)
class ChoiceField(CustomField):
    """Field constrained to a fixed set of allowed values."""

    choices: frozenset[str] = frozenset()

    def db_type(self) -> str:
        if not self.choices:
            return "varchar(255)"
        max_len = max(len(c) for c in self.choices)
        return f"varchar({max(max_len, 1)})"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        s = _require_text(value, "ChoiceField")
        if self.choices and s not in self.choices:
            raise ValueError(
                f"Invalid choice: {s!r}. "
                f"Must be one of: {', '.join(sorted(self.choices))}"
            )
        return s

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return str(value)

    def form_field_type(self) -> str:
        return "select"

    def form_widget_attrs(self) -> dict[str, str]:
        return {}


# 12. EncryptedField — at-rest encryption


def _derive_fernet_key(secret: str) -> bytes:
    """Derive a 32-byte Fernet-compatible key from an arbitrary secret string.

    Uses SHA-256 to produce exactly 32 bytes, then base64url-encodes
    for Fernet compatibility. Note: this is a simple hash derivation,
    not HKDF. The security relies on SECRET_KEY having sufficient entropy.
    """
    raw = sha256_bytes(secret.encode("utf-8"))
    return base64.urlsafe_b64encode(raw)


@dataclass(slots=True)
class EncryptedField(CustomField):
    """At-rest encrypted text field.

    Uses Fernet symmetric encryption derived from the application SECRET_KEY.
    The column holds the ciphertext and nothing else; an instance attribute
    holds the clear value, because the ORM write path encrypts on the way to
    the column and the hydration path decrypts on the way back. Reading
    ``obj.secret`` therefore gives the plaintext and needs no extra step.

    ``to_representation`` returns masked output ("****") so a serializer cannot
    put the clear value in an API response by accident.

    **Key rotation.** The keys are a ring: the current one (``SECRET_KEY``)
    and the previous ones (``SECRET_KEY_FALLBACKS``, newest first). Every
    write encrypts under the current key; a read decrypts under whichever key
    of the ring made the token. Rotating ``SECRET_KEY`` is therefore: move
    the old key into ``SECRET_KEY_FALLBACKS``, set the new one, deploy — every
    stored value still reads — then :func:`reencrypt_stored` each model (or
    let saves rewrite rows over time), and drop the old key from the
    fallbacks once ``hyper doctor`` (``security/encrypted_columns``) no longer
    finds a value under it. An explicit ``_secret_key`` (with
    ``_fallback_secret_keys``) replaces the settings for this field.
    """

    _secret_key: str | None = field(default=None, repr=False)
    _fallback_secret_keys: tuple[str, ...] = field(default=(), repr=False)

    def secrets(self) -> tuple[str, ...]:
        """The key ring: the current secret first, then the previous ones."""
        if self._secret_key is not None:
            return (self._secret_key, *self._fallback_secret_keys)
        key: str = get_setting("SECRET_KEY")  # type: ignore[assignment]
        if not key:
            raise ValueError(
                "EncryptedField requires SECRET_KEY in settings or "
                "an explicit _secret_key parameter"
            )
        fallbacks: list[str] = get_setting("SECRET_KEY_FALLBACKS")  # type: ignore[assignment]
        return (key, *fallbacks)

    def _ring(self) -> list[_Fernet]:
        if _Fernet is None:
            raise RuntimeError(
                "EncryptedField requires 'cryptography' package: uv add cryptography"
            )
        return [_Fernet(_derive_fernet_key(s)) for s in self.secrets()]

    def key_index(self, token: str) -> int | None:
        """Which key of the ring made ``token``: 0 is the current key, 1 the
        newest fallback, …; None when no configured key decrypts it."""
        data = token.encode("ascii")
        for index, fernet in enumerate(self._ring()):
            try:
                fernet.decrypt(data)
            except InvalidToken:
                continue
            return index
        return None

    def reencrypted(self, token: str) -> str | None:
        """``token`` under the current key, or None when it already is.

        Raises :class:`cryptography.fernet.InvalidToken` when no key of the
        ring decrypts it.
        """
        ring = self._ring()
        data = token.encode("ascii")
        try:
            ring[0].decrypt(data)
        except InvalidToken:
            return MultiFernet(ring).rotate(data).decode("ascii")
        return None

    def db_type(self) -> str:
        return "text"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_OPAQUE_LOOKUPS

    def stored_form_note(self) -> str:
        return (
            "a Fernet token, which carries a random IV and a timestamp, so the "
            "same plaintext encrypts to a different token every time and no "
            "comparison against the column can find a row by its clear value; "
            "a column that has to be searched needs a deterministic keyed "
            "digest of the value stored beside the ciphertext, and the search "
            "goes to that column"
        )

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        # Always the current key: every write moves a value onto it.
        return self._ring()[0].encrypt(str(value).encode("utf-8")).decode("ascii")

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        # Any key of the ring: a value written before a rotation still reads.
        return (
            MultiFernet(self._ring())
            .decrypt(str(value).encode("ascii"))
            .decode("utf-8")
        )

    def validate(self, value: object) -> object:
        if value is None:
            return value
        return _require_text(value, "EncryptedField")

    def to_representation(self, value: object) -> object:
        # Never expose encrypted values in API output
        if value is None:
            return None
        return "****"

    def form_field_type(self) -> str:
        return "password"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"autocomplete": "off"}


def encrypted_columns(model: type) -> dict[str, EncryptedField]:
    """``model``'s columns declared with :class:`EncryptedField`, by name."""
    return {
        name: custom
        for name, custom in model._meta.custom_field_columns.items()
        if isinstance(custom, EncryptedField)
    }


async def reencrypt_stored(model: type, *, db: Database, batch_size: int = 500) -> int:
    """Rewrite every stored value of ``model``'s encrypted columns that is not
    under the current key onto it; returns how many values it rewrote.

    The step after a ``SECRET_KEY`` rotation (see :class:`EncryptedField`):
    once it has run for every model, no value needs a fallback key. Pages
    through the table by primary key; each value is swapped only when the
    column still holds the token that was read, so a concurrent write is
    never overwritten. A value no configured key decrypts raises
    ``InvalidToken``, naming the row.
    """
    columns = encrypted_columns(model)
    if not columns:
        return 0
    if batch_size < 1:
        raise ValueError(f"batch_size must be >= 1, got {batch_size!r}")
    meta = model._meta
    if meta.is_composite_pk:
        raise ValueError(
            f"reencrypt_stored pages by one primary key; {model.__name__} has a "
            f"composite key"
        )
    table, pk = qi(meta.table), qi(meta.pk_field)
    rewritten = 0
    for name, custom in columns.items():
        column = qi(name)
        first = (
            f"SELECT {pk}, {column} FROM {table} "  # noqa: S608 — identifiers quoted from the model
            f"WHERE {column} IS NOT NULL ORDER BY {pk} LIMIT $1"
        )
        following = (
            f"SELECT {pk}, {column} FROM {table} "  # noqa: S608 — identifiers quoted from the model
            f"WHERE {column} IS NOT NULL AND {pk} > $2 ORDER BY {pk} LIMIT $1"
        )
        rows = await db.query_tuples(first, batch_size)
        while rows:
            for key, token in rows:
                try:
                    fresh = custom.reencrypted(str(token))
                except InvalidToken as exc:
                    raise InvalidToken(
                        f"{model.__name__}.{name} of row {key!r} decrypts under "
                        f"no configured key (SECRET_KEY, SECRET_KEY_FALLBACKS)"
                    ) from exc
                if fresh is None:
                    continue
                rewritten += await db.execute(
                    f"UPDATE {table} SET {column} = $1 "  # noqa: S608 — identifiers quoted from the model
                    f"WHERE {pk} = $2 AND {column} = $3",
                    fresh,
                    key,
                    token,
                )
            rows = await db.query_tuples(following, batch_size, rows[-1][0])
    return rewritten


# 13. DurationField — time intervals

# Interval parsing regex: PostgreSQL interval output format
_INTERVAL_RE = immortal(
    re.compile(
        r"^(?:([+-]?\d+)\s+days?\s*)?"
        r"(?:([+-]?)(\d{1,2}):(\d{2}):(\d{2})(?:\.(\d+))?)?\s*\Z"
    )
)


@dataclass(slots=True)
class DurationField(CustomField):
    """Time duration/interval field, stored as PostgreSQL interval."""

    def db_type(self) -> str:
        return "interval"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def validate(self, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, timedelta):
            return value
        # A bool is not a number of seconds (True would be one second), and
        # anything that is not a number or text — a time of day, a date — is
        # not a duration at all; str() would parse "12:30:00" as twelve and a
        # half hours.
        if isinstance(value, bool):
            raise ValueError("DurationField takes a duration, not a bool")
        if isinstance(value, (int, float)):
            return timedelta(seconds=value)
        s = _require_text(value, "DurationField").strip()
        td = _parse_interval(s)
        if td is None:
            raise ValueError(
                f"Invalid duration: {s!r}. "
                "Expected timedelta, seconds number, or 'N days HH:MM:SS' format"
            )
        return td

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, timedelta):
            # timedelta stores (days, seconds, microseconds) where
            # 0 <= seconds < 86400 and 0 <= microseconds < 1_000_000; for
            # negative durations `days` is negative while seconds/microseconds
            # are non-negative offsets within that day. Collapse to a single
            # signed magnitude (in microseconds, so sub-second precision is
            # preserved) and emit that magnitude with a consistent sign on
            # every field — PostgreSQL signs each interval field independently,
            # so the sign must appear on the HH:MM:SS part too, not only days.
            total_us = (
                value.days * 86400 + value.seconds
            ) * 1_000_000 + value.microseconds
            sign = "-" if total_us < 0 else ""
            abs_seconds, microseconds = divmod(abs(total_us), 1_000_000)
            days, day_remainder = divmod(abs_seconds, 86400)
            hours, remainder = divmod(day_remainder, 3600)
            minutes, seconds = divmod(remainder, 60)
            # Hours are 0..23 here and minutes and seconds 0..59: the shared
            # table, and zfill for the microseconds — never a format spec, which
            # every writing thread would look up on int (hyperdjango.padded).
            clock = f"{TWO_DIGITS[hours]}:{TWO_DIGITS[minutes]}:{TWO_DIGITS[seconds]}"
            if microseconds:
                time_str = f"{sign}{clock}.{str(microseconds).zfill(6)}"
            else:
                time_str = f"{sign}{clock}"
            if days:
                return f"{sign}{days} days {time_str}"
            return time_str
        return str(value)

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, timedelta):
            return value
        s = str(value).strip()
        td = _parse_interval(s)
        if td is not None:
            return td
        return value

    def to_representation(self, value: object) -> object:
        # The exact interval text the column is written with, which validate
        # parses back: total_seconds() is a float, and a float cannot hold a
        # long duration to the microsecond.
        if value is None:
            return None
        if isinstance(value, timedelta):
            return self.to_db_value(value)
        return value

    def to_internal_value(self, data: object) -> object:
        if data is None:
            return None
        if isinstance(data, (int, float)):
            return timedelta(seconds=data)
        return data

    def form_field_type(self) -> str:
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"placeholder": "1 day 02:30:00"}


def _parse_interval(s: str) -> timedelta | None:
    """Parse a PostgreSQL interval string to timedelta."""
    m = _INTERVAL_RE.match(s)
    if not m:
        return None
    days = int(m.group(1)) if m.group(1) else 0
    # PostgreSQL signs each interval field independently. The leading sign on
    # the HH:MM:SS component applies to the whole time part; days carries its
    # own sign via group 1.
    time_sign = -1 if m.group(2) == "-" else 1
    hours = int(m.group(3)) if m.group(3) else 0
    minutes = int(m.group(4)) if m.group(4) else 0
    seconds = int(m.group(5)) if m.group(5) else 0
    microseconds = 0
    if m.group(6):
        frac = m.group(6).ljust(6, "0")[:6]
        microseconds = int(frac)
    return timedelta(days=days) + time_sign * timedelta(
        hours=hours,
        minutes=minutes,
        seconds=seconds,
        microseconds=microseconds,
    )


# 14. PercentField — 0-100 or 0.0-1.0


@dataclass(slots=True)
class PercentField(CustomField):
    """Percentage value, stored as numeric.

    If store_as_fraction is True, stores 0.0-1.0 (e.g., 0.75 for 75%).
    If False (default), stores 0-100 (e.g., 75 for 75%).
    """

    store_as_fraction: bool = False

    def db_type(self) -> str:
        if self.store_as_fraction:
            return "numeric(5,4)"
        return "numeric(5,2)"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_SCALAR_LOOKUPS

    def validate(self, value: object) -> object:
        if value is None:
            return value
        try:
            d = Decimal(str(value))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Invalid percentage value: {value!r}") from exc
        if not d.is_finite():
            raise ValueError(f"Percentage must be finite, got {d}")
        # More places than the column keeps would be rounded by PostgreSQL on
        # the way in — a different value stored with no error. Refused, as
        # MoneyField refuses it.
        places = 4 if self.store_as_fraction else 2
        if -d.as_tuple().exponent > places:
            raise ValueError(
                f"Percentage {d} has more than the {places} decimal places the "
                f"column keeps; quantize it deliberately"
            )
        if self.store_as_fraction:
            if not (Decimal(0) <= d <= Decimal(1)):
                raise ValueError(
                    f"Fraction percentage must be between 0.0 and 1.0, got {d}"
                )
        else:
            if not (Decimal(0) <= d <= Decimal(100)):
                raise ValueError(f"Percentage must be between 0 and 100, got {d}")
        return d

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        return str(Decimal(str(value)))

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        return Decimal(str(value))

    def to_representation(self, value: object) -> object:
        # The exact decimal text, as MoneyField serves its amount: a float
        # would drop the scale (50.00 → 50.0) and, past fifteen digits, the value.
        if value is None:
            return None
        return str(Decimal(str(value)))

    def to_internal_value(self, data: object) -> object:
        if data is None:
            return None
        return Decimal(str(data))

    def form_field_type(self) -> str:
        return "number"

    def form_widget_attrs(self) -> dict[str, str]:
        if self.store_as_fraction:
            return {"min": "0", "max": "1", "step": "0.01"}
        return {"min": "0", "max": "100", "step": "0.01"}


# 15. HistogramField — an exponential-bucket histogram (hyperdjango.sketch)

#: The longest base64 text of a histogram encoding: 4 characters per 3 bytes.
_HISTOGRAM_B64_MAX = 4 * ((MAX_ENCODED_BYTES + 2) // 3)


@dataclass(slots=True)
class HistogramField(CustomField):
    """An :class:`~hyperdjango.sketch.ExpHistogram` of one spec, in ``bytea``.

    The column holds :meth:`ExpHistogram.encode` — canonical, so two rows hold
    equal bytes exactly when they hold equal histograms — and reads back
    through :meth:`ExpHistogram.decode` under this field's spec, which refuses
    bytes encoded under any other. The API form is that encoding in standard
    base64 text. A histogram of another spec is refused on the way in.
    """

    spec: SketchSpec

    def db_type(self) -> str:
        return "bytea"

    def supported_lookups(self) -> frozenset[str] | None:
        return STORED_OPAQUE_LOOKUPS

    def stored_form_note(self) -> str:
        return (
            "the histogram's binary encoding; a question about its counts or "
            "quantiles is answered by decoding it, not by comparing the column"
        )

    def validate(self, value: object) -> object:
        if value is None:
            return None
        if type(value) is not ExpHistogram:
            raise TypeError(
                f"HistogramField({self.spec.name}) takes an ExpHistogram; got "
                f"{type(value).__name__}"
            )
        if value.spec != self.spec:
            raise ValueError(
                f"HistogramField({self.spec.name}) refuses a histogram of spec "
                f"{value.spec.name!r}"
            )
        return value

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        if type(value) is not ExpHistogram:
            raise TypeError(
                f"HistogramField({self.spec.name}) stores an ExpHistogram; got "
                f"{type(value).__name__}"
            )
        return value.encode()

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        if type(value) is not bytes:
            raise TypeError(
                f"HistogramField({self.spec.name}) reads a bytea column; got "
                f"{type(value).__name__}"
            )
        return ExpHistogram.decode(self.spec, value)

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        if type(value) is not ExpHistogram:
            raise TypeError(
                f"HistogramField({self.spec.name}) serves an ExpHistogram; got "
                f"{type(value).__name__}"
            )
        return base64.b64encode(value.encode()).decode("ascii")

    def to_internal_value(self, data: object) -> object:
        if data is None:
            return None
        if type(data) is not str:
            raise TypeError(
                f"HistogramField({self.spec.name}) takes base64 text; got "
                f"{type(data).__name__}"
            )
        if len(data) > _HISTOGRAM_B64_MAX:
            raise SketchDecodeError(
                f"oversized: {len(data)} characters is past the "
                f"{_HISTOGRAM_B64_MAX}-character ceiling of a histogram"
            )
        try:
            raw = base64.b64decode(data.encode("ascii"), validate=True)
        except (UnicodeEncodeError, binascii.Error) as exc:
            raise SketchDecodeError(f"not base64 text: {exc}") from exc
        return ExpHistogram.decode(self.spec, raw)

    def form_field_type(self) -> str:
        return "hidden"


# ---------------------------------------------------------------------------
# __all__
# ---------------------------------------------------------------------------

__all__ = [
    # Base
    "CustomField",
    # Registry
    "register_field",
    "get_custom_field",
    "unregister_field",
    # Factory
    "create_field",
    # Integration
    "get_column_type",
    "convert_to_db",
    "convert_from_db",
    "apply_to_db",
    "apply_from_db",
    # Lookup policy
    "UnsupportedLookupError",
    "check_lookup_supported",
    "lookup_value_to_db",
    "WHOLE_VALUE_LOOKUPS",
    "COLLECTION_LOOKUPS",
    "STORED_SCALAR_LOOKUPS",
    "STORED_OPAQUE_LOOKUPS",
    # Built-in fields
    "MoneyField",
    "CurrencyField",
    "ColorField",
    "EmailField",
    "URLField",
    "SlugField",
    "PhoneField",
    "IPAddressField",
    "CIDRField",
    "UUIDField",
    "JSONField",
    "ChoiceField",
    "EncryptedField",
    "encrypted_columns",
    "reencrypt_stored",
    "DurationField",
    "PercentField",
    "HistogramField",
    # Utilities
]
