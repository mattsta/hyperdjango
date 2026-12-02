# Custom Fields -- Domain-Specific Model Fields

Framework for creating domain-specific field types that integrate with Model, ModelSerializer, Form, and Admin. Each `CustomField` defines its own PostgreSQL type mapping, Python/DB conversion, validation, serialization, and form widget rendering.

```python
from hyperdjango import Model, Field
from hyperdjango.fields import create_field, MoneyField, ColorField, SlugField
from decimal import Decimal


class Product(Model):
    class Meta:
        table = "products"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    price: Decimal = create_field(MoneyField(currency="USD"))
    color: str = create_field(ColorField())
    slug: str = create_field(SlugField(max_length=100))
```

---

## CustomField Base Class

All custom fields inherit from `CustomField`. Subclasses must be `@dataclass(slots=True)`.

```python
from dataclasses import dataclass
from hyperdjango.fields import CustomField


@dataclass(slots=True)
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
```

### API Methods

| Method                     | Description                                                                |
| -------------------------- | -------------------------------------------------------------------------- |
| `db_type()`                | Return the PostgreSQL column type (e.g. `"varchar(7)"`, `"numeric(10,2)"`) |
| `to_db_value(value)`       | Convert Python value to database-storable value                            |
| `from_db_value(value)`     | Convert database value back to Python object                               |
| `validate(value)`          | Validate and clean the value; raise `ValueError` on failure                |
| `to_representation(value)` | Convert to JSON-serializable form for API responses                        |
| `to_internal_value(data)`  | Convert from JSON input to Python object                                   |
| `form_field_type()`        | Return HTML form field type (`"text"`, `"number"`, `"select"`, etc.)       |
| `form_widget_attrs()`      | Return HTML widget attributes dict                                         |
| `supported_lookups()`      | Lookup names this column can answer; `None` (the default) = no restriction |
| `stored_form_note()`       | One sentence on what the column holds, shown when a lookup is refused      |

---

## `create_field()` -- Attaching Custom Fields to Models

`create_field()` creates a standard `Field()` with a `CustomField` instance attached. Model metaclass, ModelSerializer, and Form discover it via `field_info.custom_field`.

```python
from hyperdjango import Model, Field
from hyperdjango.fields import create_field, EmailField, PhoneField


class Contact(Model):
    class Meta:
        table = "contacts"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    email: str = create_field(EmailField(max_length=254))
    phone: str = create_field(PhoneField())
```

You can pass any standard `Field()` keyword arguments through `create_field()`:

```python
# Optional field with a default
website: str = create_field(URLField(), default="", required=False)
```

---

## Where the Translation Runs

A custom field is the single translator between the Python value an attribute
holds and the value its column stores. Every ORM path that crosses that
boundary goes through the field, and goes through it exactly once — which is
load-bearing rather than tidy, because `EncryptedField.to_db_value()` is not
idempotent and a second application would store a ciphertext of a ciphertext
that no read can undo.

| Direction        | Path                                                                                                               | Applies           |
| ---------------- | ------------------------------------------------------------------------------------------------------------------ | ----------------- |
| Python -> column | `save()` (INSERT and UPDATE), `bulk_create()`, `bulk_update()`, `QuerySet.update()`, `update_or_create()` defaults | `to_db_value()`   |
| Python -> column | primary-key parameters in `save()`'s WHERE, `refresh_from_db()`, `delete()`                                        | `to_db_value()`   |
| Python -> column | a value compared against the column in `filter()`, `exclude()`, `get()`, `Q(...)`                                  | `to_db_value()`   |
| column -> Python | `all()`, `first()`, `get()`, `only()`/`defer()`, `refresh_from_db()`, `UPDATE ... RETURNING` write-back            | `from_db_value()` |

`validate()` runs immediately before `to_db_value()` on every outbound
crossing, because `to_db_value()` is written against the clean form
`validate()` returns. Nothing validates on the way back in: a stored value was
validated on the way out, and its stored form is frequently one `validate()`
would refuse — a Fernet token is not the plaintext the field accepts.

### What is deliberately NOT translated

`values()` and `values_list()` return **raw column values**. They are the path
that deliberately returns rows rather than objects — for an export, an
aggregate, a diff against the table — so an `EncryptedField` column yields its
ciphertext and a `UUIDField` column its textual form. Hydrate through
`all()`/`first()`/`only()` when the Python form is wanted.

An `F()` expression passed to `update()` is also untranslated:
`update(score=F("score") + 1)` compiles into the SET clause as SQL, so it reads
and writes the stored form directly and never becomes a bound parameter. The
same holds for an `F()` or a subquery on the right-hand side of a filter.

### What a filter may ask a column

A WHERE clause compares the STORED form, so `filter()`, `exclude()`, `get()`
and `Q(...)` translate a value into it — once, at the point the condition is
written, so the compiled-SQL cache binds the same form on a hit as on a miss.

Only a **whole-value lookup** is translated: `exact`, `gt`, `gte`, `lt`, `lte`,
`in` and `range` take the same kind of thing the attribute holds (`in` and
`range` translate each member, and `None` members stay `None`). Everything else
takes something that is not a field value — a pattern over the stored text
(`contains`, `startswith`, `regex`), a case-folded comparison (`iexact`), or no
value at all (`isnull`) — and passes through untouched, which is what compares
it against what the column actually holds.

A field also declares which lookups its column can answer, and one it cannot is
refused with `UnsupportedLookupError` (a `ValueError`) at the filter that wrote
it, rather than returning an empty result set that reads like an empty table:

| Field                                                                                     | Answers                                                    |
| ----------------------------------------------------------------------------------------- | ---------------------------------------------------------- |
| `MoneyField`, `PercentField`, `DurationField`, `UUIDField`, `IPAddressField`, `CIDRField` | `exact`, `gt`, `gte`, `lt`, `lte`, `in`, `range`, `isnull` |
| `EncryptedField`, `HistogramField`                                                        | `isnull` only                                              |
| every other field, and every field you write                                              | everything (`supported_lookups()` returns `None`)          |

`EncryptedField` is the strict case for a reason: the column holds a Fernet
token carrying a random IV, so the same plaintext encrypts to a different token
every time and no comparison against the column can find a row by its clear
value. A column that has to be searched needs a deterministic keyed digest
stored beside the ciphertext, and the search goes to that column.

Because translation runs `validate()` first, a filter value the field would
refuse to store raises there too: `filter(contact="not an address")` is an
error, not an empty page.

A relation-spanning key (`filter(author__contact=...)`) names a column of the
model at the far end of the hop and is not translated — filter that model
directly, or compare against the stored form yourself.

---

## Built-in Fields

### 1. MoneyField

Stores money as `NUMERIC(max_digits, decimal_places)` and exposes it as `Decimal` in Python. The value is written and read unchanged: the native driver decodes `NUMERIC` straight to `Decimal` and sends `Decimal` parameters in their exact textual form, so nothing scales, truncates or rounds on the way through.

There are no minor units ("cents") anywhere in this field, and no integer money. A price is whatever decimal the product charges — `19.99`, a token price of `0.0000003` per token (0.30 per million), a picodollar rate of `0.000000000001` — and `NUMERIC` stores all of them exactly.

```python
from hyperdjango.fields import create_field, MoneyField
from decimal import Decimal

price: Decimal = create_field(MoneyField(currency="USD"))

# Python:      Decimal("0.0000003")
# Database:    0.000000300000000000 in numeric(38, 18)
# API output:  {"amount": "3E-7", "currency": "USD"}
# API input:   {"amount": "0.0000003"} or "0.0000003"
# Form widget: <input type="number" step="0.000000000000000001" min="0">
```

| Parameter        | Default | Description                                                            |
| ---------------- | ------- | ---------------------------------------------------------------------- |
| `currency`       | `"USD"` | ISO 4217 code from the currency authority (unknown codes are refused)  |
| `max_digits`     | `38`    | Total digits in the NUMERIC column                                     |
| `decimal_places` | `18`    | Digits after the point                                                 |
| `allow_negative` | `False` | Permit negative amounts (credits, refunds, adjustments)                |

**Why `NUMERIC(38, 18)` by default.** 18 decimal places hold sub-picodollar unit prices exactly — a picodollar is `1e-12`, and the extra six orders of magnitude absorb per-token and per-byte rates derived by division. The remaining 20 integer digits hold any realistic aggregate total. Nothing in the field assumes two decimal places; two-place presentation is a display concern and lives in [`round_for_display`](pricing.md#display-rounding).

Validation:

- Non-finite values (`NaN`, `Infinity`) are rejected.
- Negative values are rejected unless `allow_negative=True`. A catalog price column keeps the non-negative default; a ledger that records credits and refunds as negative lines opts in.
- A value carrying **more** decimal places than the field's scale is **rejected, not rounded** — silently rounding money is how precision is lost. Quantize deliberately, or widen the field.
- A value whose magnitude exceeds the field's integer digits is rejected.

For rating usage into charges, tiered prices and a charge ledger built on this field, see [Pricing](pricing.md).

### 1b. CurrencyField

An ISO 4217 currency code, stored as `TEXT` — the column a plain `str` field has, so declaring it changes what may be written, not the schema. Every value is resolved by the [currency authority](pricing.md#currencies) on construction and on every write, so a row can only name a currency the platform prices in: `"usd"` or `"XAU"` is refused by name, never stored. The charge ledger's `currency` column is one.

```python
from hyperdjango.fields import CurrencyField, create_field

currency: str = create_field(CurrencyField(), default="USD")
```

### 2. ColorField

CSS hex color in `#RRGGBB` format. Stored as `varchar(7)`, auto-lowercased.

```python
color: str = create_field(ColorField())
# Validates: "#ff5733" (valid), "red" (invalid)
# Form widget: <input type="color">
```

### 3. EmailField

Validated email address with domain normalization (lowercase domain part).

```python
email: str = create_field(EmailField(max_length=254))
# Normalizes: "User@EXAMPLE.COM" -> "User@example.com"
# Form widget: <input type="email" maxlength="254">
```

### 4. URLField

URL with scheme validation. Default allowed schemes: `http`, `https`.

```python
website: str = create_field(
    URLField(max_length=2048, allowed_schemes=frozenset({"http", "https"}))
)
# Validates: scheme present, host present, scheme in allowlist
# Form widget: <input type="url" maxlength="2048">
```

### 5. SlugField

URL-safe slug (lowercase alphanumeric with hyphens). Slugs are made by the
platform's one slug rule, `hyperdjango.slugs.slugify`.

```python
from hyperdjango.fields import create_field, SlugField
from hyperdjango.slugs import SlugError, slugify

slug: str = create_field(SlugField(max_length=100))
# Validates: "my-product" (valid), "My Product" (invalid)
# Form widget: <input type="text" pattern="[a-z0-9]+(?:-[a-z0-9]+)*">

slugify("My Product Name!")  # "my-product-name"
slugify("Café Society", transliterate=True)  # "cafe-society"
slugify("Very Long Title Here", max_length=10, truncate=True)  # "very-long"
slugify("аcme")  # SlugError: a Cyrillic "а" is refused, never deleted
```

`slugify(text, *, max_length=50, transliterate=False, truncate=False)`
lowercases and folds every run of ASCII punctuation or whitespace to one hyphen.
It never deletes a letter: a non-ASCII letter or digit, a control or an
invisible (format) character is refused with `SlugError` naming it — deleting
it turned `аcme` into `cme`, which is how a look-alike squats a name.
`transliterate=True` first decomposes the text (NFKD) and drops the accents,
so `Café` is `cafe`, and treats non-ASCII punctuation and spaces (`—`, `’`) as
separators; a letter with no ASCII base (Cyrillic, CJK) is still refused, and
a caller deriving a slug from free text falls back to a name of its own. An
over-long result is refused, or with `truncate=True` cut at the last word that
fits. An empty result is refused. `orgs.normalize_slug` is this rule (no
transliteration, at most 63 characters), and the admin's `prepopulated_fields`
script asks the server for each slug (`GET <admin>/<model>/slugify/`).

### 6. PhoneField

E.164 international phone number. Auto-strips spaces, dashes, parentheses, and dots before validation.

```python
phone: str = create_field(PhoneField())
# Input: "+1 (415) 555-1234" -> stored as "+14155551234"
# Form widget: <input type="tel" pattern="\+[1-9]\d{1,14}">
```

### 7. IPAddressField

IPv4/IPv6 address stored as PostgreSQL `inet` type.

```python
ip: str = create_field(IPAddressField(protocol="both"))  # "ipv4", "ipv6", or "both"
# Validates: "192.168.1.1" (valid IPv4), "::1" (valid IPv6)
```

### 8. CIDRField

CIDR network range stored as PostgreSQL `cidr` type.

```python
network: str = create_field(CIDRField())
# Validates: "192.168.0.0/24", "2001:db8::/32"
```

### 9. UUIDField

UUID stored as PostgreSQL `uuid` type. Optional version constraint.

```python
import uuid

token: uuid.UUID = create_field(UUIDField(version=4))  # UUIDv4 only
any_uuid: uuid.UUID = create_field(UUIDField())  # any version
```

### 10. JSONField

Structured JSON data stored as PostgreSQL `jsonb`. It holds exactly JSON's own
values — `None`, `bool`, `int`, `float`, `str`, `list` and `dict` with `str`
keys — and every one reads back as itself. A `str` is a JSON **string**, not
JSON text: `"123"` is stored as the string `"123"`, never parsed into the
number 123. Anything JSON has no type for (a `Decimal`, `datetime`, `UUID`, enum
member, tuple, bytes, a non-str key) is refused with a `ValueError` naming it,
because it would be written as text and read back as a different value; `NaN`
and the infinities are refused by the database writer. Numbers follow jsonb's
value space (see TYPE_SUPPORT.md, "Numbers inside jsonb").

The admin's JSON editor parses the text a person types into the document it
spells before it reaches the field.

```python
metadata: dict = create_field(JSONField())
# Input: {"key": "value"} (dict) — a str is stored as a JSON string
# Form widget: <textarea rows="6" class="json-editor">
```

### 11. ChoiceField

Constrained to a fixed set of allowed string values.

```python
status: str = create_field(ChoiceField(choices=("draft", "published", "archived")))
# DB type: varchar(9) (auto-sized to longest choice)
# Form widget: <select>
```

### 12. EncryptedField

At-rest encryption using Fernet symmetric encryption derived from `SECRET_KEY`. API responses are masked with `"****"` to prevent accidental exposure.

**Requires**: `cryptography` package (`uv add cryptography`). If `cryptography` is not installed, EncryptedField can still be imported and instantiated, but any attempt to encrypt (store) or decrypt (read) a value raises `RuntimeError` with the message: `"EncryptedField requires 'cryptography' package: uv add cryptography"`. All other 13 built-in fields work without this dependency.

**Encryption details**: The encryption key is derived from `SECRET_KEY` using SHA-256 (NOT HKDF). The 32-byte SHA-256 digest is base64url-encoded to produce a Fernet-compatible key. Security relies on `SECRET_KEY` having sufficient entropy. If `SECRET_KEY` is empty or not set, a `ValueError` is raised at encrypt/decrypt time.

**Masked output**: The `to_representation()` method always returns `"****"` for non-None values. This prevents accidental exposure of encrypted data in API responses, admin views, and serializers. To access the actual decrypted value, use `from_db_value()` directly.

```python
ssn: str = create_field(EncryptedField())
# Python: "123-45-6789"
# Database: encrypted ciphertext (Fernet token)
# API output: "****"
# Form widget: <input type="password" autocomplete="off">
```

Pass `_secret_key="..."` (and `_fallback_secret_keys=(...)`) to use an explicit key ring instead of the settings.

**Rotating `SECRET_KEY`.** The keys are a ring: `SECRET_KEY` and the previous keys in `SECRET_KEY_FALLBACKS` (newest first). Every write encrypts under `SECRET_KEY`; every read decrypts under whichever key of the ring made the value. Changing `SECRET_KEY` alone makes every stored value unreadable (each read raises `InvalidToken` — for a webhook endpoint, every list and every delivery). To rotate:

1. Move the old key into `SECRET_KEY_FALLBACKS`, set the new `SECRET_KEY`, deploy. Everything still reads; new writes use the new key.
2. Run `await reencrypt_stored(Model, db=db)` for each model with an encrypted column (`hyperdjango.fields`). It pages by primary key and swaps each value not under the current key, compare-and-set on the old token so a concurrent write is never overwritten; it returns how many it rewrote (0 on a second run).
3. When `hyper doctor` reports `security/encrypted_columns` PASS (it WARNs while a sampled value is still under a fallback, and FAILs when no configured key decrypts one), drop the old key from `SECRET_KEY_FALLBACKS`.

`field.key_index(token)` says which key of the ring made a stored token (0 the current key, 1.. a fallback, None none); `field.reencrypted(token)` returns it under the current key, or None when it already is.

- **Related settings:** `SECRET_KEY` (the current key) and `SECRET_KEY_FALLBACKS` (previous keys still accepted for reads).

### 13. DurationField

Time duration stored as PostgreSQL `interval` type. Accepts `timedelta`, seconds (int/float), or interval strings.

Negative timedeltas are handled correctly: `to_db_value()` decomposes the timedelta using `total_seconds()` and formats negative durations with a leading `-` sign (e.g., `timedelta(hours=-2)` becomes `"-02:00:00"`). The `to_representation()` method returns `total_seconds()` as a float, which is negative for negative durations.

```python
from datetime import timedelta

duration: timedelta = create_field(DurationField())
# Input: timedelta(hours=2, minutes=30), 9000 (seconds), "1 day 02:30:00"
# API output: total seconds (float)
# Negative: timedelta(hours=-1) -> API output: -3600.0
```

### 14. PercentField

Percentage value stored as `numeric`. Supports two storage modes.

```python
from decimal import Decimal

# Store as 0-100 (default)
discount: Decimal = create_field(PercentField())
# Validates: 0 <= value <= 100

# Store as fraction 0.0-1.0
rate: Decimal = create_field(PercentField(store_as_fraction=True))
# Validates: 0.0 <= value <= 1.0
```

### 15. HistogramField

An exponential-bucket histogram (`hyperdjango.sketch.ExpHistogram`) of one
spec, stored as its canonical versioned encoding in `bytea`, served as that
encoding in base64 text. Reading a row decodes it under the field's spec, and
bytes encoded under another spec — or not a histogram at all — are refused
by name. See [sketch.md](sketch.md).

```python
from hyperdjango.sketch import LATENCY_US, ExpHistogram

h_ttft: ExpHistogram = create_field(HistogramField(spec=LATENCY_US))
```

---

## DB Type Mapping Table

| Field            | PostgreSQL Type                  |
| ---------------- | -------------------------------- |
| `MoneyField`     | `numeric(38, 18)`                |
| `CurrencyField`  | `text`                           |
| `ColorField`     | `varchar(7)`                     |
| `EmailField`     | `varchar(254)`                   |
| `URLField`       | `varchar(2048)`                  |
| `SlugField`      | `varchar(50)`                    |
| `PhoneField`     | `varchar(20)`                    |
| `IPAddressField` | `inet`                           |
| `CIDRField`      | `cidr`                           |
| `UUIDField`      | `uuid`                           |
| `JSONField`      | `jsonb`                          |
| `ChoiceField`    | `varchar(N)` (auto-sized)        |
| `EncryptedField` | `text`                           |
| `DurationField`  | `interval`                       |
| `PercentField`   | `numeric(5,2)` or `numeric(5,4)` |
| `HistogramField` | `bytea`                          |

---

## Field Registry

Register custom fields globally so other subsystems can discover them by Python type.

```python
from hyperdjango.fields import register_field, get_custom_field, unregister_field

register_field(Temperature, TemperatureField(unit="celsius"))

field = get_custom_field(Temperature)  # TemperatureField instance or None

unregister_field(Temperature)  # returns True if it existed
```

The registry is thread-safe: all operations (`register_field`, `get_custom_field`, `unregister_field`) acquire a `threading.Lock` before accessing the internal dictionary. Safe for use under Python 3.15t free-threading.

### A registration is the annotated type's default field

A field registered for a Python type applies to every model column annotated
with that type, whether the column carries a `Field()`, carries nothing at all,
or is declared some other way:

```python
register_field(timedelta, SecondsField())  # BIGINT, whole seconds


class Lease(TimestampMixin, Model):
    class Meta:
        table = "leases"

    id: int = Field(primary_key=True, auto=True)
    ttl: timedelta = Field()  # BIGINT, translated
    idle: timedelta  # BIGINT, translated
    grace: timedelta = create_field(DurationField())  # interval — explicit wins
```

An explicitly attached `create_field(...)` field always wins over a
registration for the same type. The column's SQL type and the translation of
its values come from one resolution, so a registered field cannot end up
translating a column whose type was chosen as though it were absent.

**The registration must happen before the model class is defined.** Resolution
runs once, at class creation, onto `Model._meta.custom_field_columns` — so a
model created while a registration stood keeps it if the registration is later
removed, and a model created afterwards does not. That is the right way round:
a registration taking effect later would change what a column stores without
changing the column already created for it.

One thing a registration does not do: an explicitly attached field also becomes
the model's **construction** check, so `Lease(grace="nonsense")` is refused at
construction with the field's own message. A registered default is not part of
the compiled validator; its `validate()` runs on the way to the column instead,
where `to_db_value()` is applied. Attach the field with `create_field()` when
the rule should be enforced the moment the object is built.

---

## Integration with ModelSerializer

When a model field has a `CustomField` attached, `ModelSerializer` automatically uses its `to_representation()` and `to_internal_value()` methods for serialization/deserialization.

```python
from hyperdjango.serializers import ModelSerializer


class ProductSerializer(ModelSerializer):
    class Meta:
        model = Product
        fields = ["id", "name", "price", "color"]


# Serializing:
data = ProductSerializer(product).data
# {"id": 1, "name": "Widget", "price": {"amount": "19.99", "currency": "USD"}, "color": "#ff5733"}

# Deserializing:
serializer = ProductSerializer(
    data={"name": "Widget", "price": {"amount": "19.99"}, "color": "#ff5733"}
)
serializer.is_valid()
```

---

## Integration with Forms

Forms discover the `CustomField` and use its `form_field_type()` and `form_widget_attrs()` for rendering.

```python
from hyperdjango.forms import ModelForm


class ProductForm(ModelForm):
    class Meta:
        model = Product
        fields = ["name", "price", "color"]


# Renders:
# name: <input type="text" maxlength="200">
# price: <input type="number" step="0.01" min="0">
# color: <input type="color">
```

---

## Integration with Admin

HyperAdmin auto-detects custom fields and renders appropriate widgets in the add/change forms. `ChoiceField` renders as a `<select>`, `ColorField` as a color picker, `JSONField` as a textarea with the `json-editor` class, and so on.

---

## Integration Helpers

Low-level functions for framework internals:

```python
from hyperdjango.fields import get_column_type, convert_to_db, convert_from_db

# Get the PostgreSQL type for migration generation
col_type = get_column_type(field_info)  # "bigint", "varchar(7)", etc.

# Convert Python -> DB (validates first, then converts)
db_value = convert_to_db(field_info, Decimal("19.99"))  # 1999

# Convert DB -> Python
py_value = convert_from_db(field_info, 1999)  # Decimal("19.99")
```

---

## Creating Your Own Custom Field

Step-by-step tutorial for building a custom field:

```python
from dataclasses import dataclass
from hyperdjango.fields import CustomField, create_field
from hyperdjango import Model, Field


@dataclass(slots=True)
class LatLngField(CustomField):
    """Geographic coordinate stored as PostgreSQL point type."""

    def db_type(self) -> str:
        return "point"

    def validate(self, value: object) -> object:
        if value is None:
            return value
        if isinstance(value, (list, tuple)) and len(value) == 2:
            lat, lng = float(value[0]), float(value[1])
            if not (-90 <= lat <= 90):
                raise ValueError(f"Latitude must be -90..90, got {lat}")
            if not (-180 <= lng <= 180):
                raise ValueError(f"Longitude must be -180..180, got {lng}")
            return (lat, lng)
        raise ValueError(f"Expected (lat, lng) tuple, got {value!r}")

    def to_db_value(self, value: object) -> object:
        if value is None:
            return None
        lat, lng = value
        return f"({lat},{lng})"

    def from_db_value(self, value: object) -> object:
        if value is None:
            return None
        # PostgreSQL returns point as "(lat,lng)" string
        s = str(value).strip("()")
        parts = s.split(",")
        return (float(parts[0]), float(parts[1]))

    def to_representation(self, value: object) -> object:
        if value is None:
            return None
        return {"lat": value[0], "lng": value[1]}

    def to_internal_value(self, data: object) -> object:
        if isinstance(data, dict):
            return (float(data["lat"]), float(data["lng"]))
        return data

    def form_field_type(self) -> str:
        return "text"

    def form_widget_attrs(self) -> dict[str, str]:
        return {"placeholder": "37.7749, -122.4194"}


# Use it
class Location(Model):
    class Meta:
        table = "locations"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field()
    coordinates: tuple = create_field(LatLngField())
```

---

## See Also

- [formats.md](formats.md) -- Locale-aware number/currency formatting (complements `MoneyField` and `PercentField`)
- [tasks.md](tasks.md) -- Background tasks (for async field processing like encryption or validation)
