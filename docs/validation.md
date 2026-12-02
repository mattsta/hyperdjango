# Validation

Native Zig model validation -- 4.3x faster than Python dataclasses. SIMD-accelerated field validation, batch processing at 51M values/sec, and a complete Pydantic v2-compatible API.

HyperDjango's validation engine is self-contained in `hyperdjango.validation.core` (4,350 lines). It uses the compiled Zig native extension for hot-path validation (integer range, string length, email format) and falls back to pure Python for complex constraint types. The native extension is always required.

## Model Validation

Models validate automatically on creation. All type annotations and `Field()` constraints are checked in a single pass:

```python
from hyperdjango import Model, Field
from hyperdjango.validation.core import EmailStr


class User(Model):
    class Meta:
        table = "users"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(max_length=100)
    email: EmailStr = Field(unique=True)
    age: int = Field(ge=0, le=150, default=0)


# Validates on creation
user = User(name="Alice", email="alice@example.com", age=30)  # OK

# Raises ValidationError with all failures
user = User(name="A" * 200, email="bad", age=-1)
# ValidationError: Validation failed:
#   name: String length 200 exceeds maximum 100
#   email: Invalid email address: 'bad'
#   age: Value -1 must be >= 0
```

### Validation Flow

When a model instance is created, validation proceeds in this order:

1. **Type checking**: each value is checked against its annotated type (`str`, `int`, `float`, `bool`, `Optional[T]`, etc.)
2. **Before-validators**: `@field_validator(mode='before')` functions run on raw input
3. **Type coercion**: values are coerced to the target type if `strict=False` (default)
4. **Constraint validation**: `Field()` constraints are applied (`ge`, `le`, `max_length`, `pattern`, etc.)
5. **After-validators**: `@field_validator(mode='after')` functions run on validated values
6. **Model validators**: `@model_validator(mode='after')` runs on the complete model instance

Steps 2-4 are handled by `compile_model_specs` + `init_model_full` in Zig -- a single FFI call that validates all fields at once (1.6M models/sec).

### Native Acceleration Pipeline

The native validation uses two Zig functions:

- **`compile_model_specs(field_specs)`**: Pre-compiles field constraint specifications into an optimized internal representation. Called once per model class at import time.
- **`init_model_full(compiled_specs, field_values)`**: Validates all field values against compiled specs in a single FFI call. Called on every model instantiation.

Additional native functions:

| Function              | Signature                                    | Description                             |
| --------------------- | -------------------------------------------- | --------------------------------------- |
| `validate_field`      | `validate_field(spec, value) -> bool`        | Validate a single field value           |
| `dump_model_compiled` | `dump_model_compiled(specs, values) -> dict` | Serialize model to dict                 |
| `dump_model_to_json`  | `dump_model_to_json(specs, values) -> str`   | Serialize model directly to JSON string |
| `json_loads_model`    | `json_loads_model(specs, json_str) -> dict`  | Parse JSON and validate in one pass     |

## Field Types and Constraints

### Core Field Types

| Python Type                                                   | Validation Rule                                                                                                            | Default Coercion                                                           |
| ------------------------------------------------------------- | -------------------------------------------------------------------------------------------------------------------------- | -------------------------------------------------------------------------- |
| `str`                                                         | Must be string (or coerced from other types)                                                                               | `str(value)`                                                               |
| `int`                                                         | Must be integer                                                                                                            | `int(value)` for numeric strings                                           |
| `float`                                                       | Must be float or int                                                                                                       | `float(value)`                                                             |
| `bool`                                                        | Must be boolean                                                                                                            | Truthy/falsy coercion                                                      |
| `bytes`                                                       | Must be bytes                                                                                                              | str → its UTF-8 encoding                                                   |
| `datetime`                                                    | Must be datetime                                                                                                           | str → `datetime.fromisoformat`                                             |
| `date`                                                        | Must be a date (a datetime is refused)                                                                                     | str → `date.fromisoformat`                                                 |
| `time`                                                        | Must be time                                                                                                               | str → `time.fromisoformat`                                                 |
| `timedelta`                                                   | Must be timedelta                                                                                                          | str → ISO 8601 duration; int/float → seconds                               |
| `Decimal`                                                     | Must be Decimal                                                                                                            | int → `Decimal(int)`; str → `Decimal(str)`; float → `Decimal(repr(float))` |
| `UUID`                                                        | Must be UUID                                                                                                               | str → `UUID(str)`                                                          |
| `IPv4Address` / `IPv6Address` / `IPv4Network` / `IPv6Network` | Must be that class                                                                                                         | str → the class's constructor                                              |
| `tuple`                                                       | Must be tuple                                                                                                              | list → `tuple(list)`                                                       |
| `Optional[T]`                                                 | `None` is allowed, otherwise validates as `T`                                                                              | (none)                                                                     |
| `list[T]`                                                     | Must be list; each element validated and coerced as `T`                                                                    | element by `T`'s own rule                                                  |
| `set[T]` / `frozenset[T]`                                     | Must be a set, frozenset, list or tuple (a set's JSON form is an array); each element as `T`                               | built as the declared set type                                             |
| `tuple[T, ...]` / `tuple[A, B]`                               | Must be tuple or list; each element (or each position) as its type                                                         | list → tuple                                                               |
| `dict`                                                        | Must be dict                                                                                                               | (none)                                                                     |
| `dict[K, V]`                                                  | Must be dict; for `K` in int/float/bool/Decimal/UUID each str key is read back as `K` (bool keys: `"true"`/`"false"` only) | each value validated and coerced as `V`                                    |

An element is read by the same rule its type has as a field, recursively:
`list[Status]` holds members (`["zz"]` is refused as `Item 0: Invalid Status
value: 'zz'`), `dict[str, Decimal]` holds Decimals, `list[list[Level]]` reads
to the bottom, `list[Status | None]` lets None through. The Python validator,
the native construction path, the batch validator and `json_loads_model` call
the same container coercer, so they give the same value or the same error;
and an ORM row reads a JSONB container of such elements back through it (and
writes it as its JSON form), so a hydrated `dict[str, Status]` holds members.

#### The lax rule for typed scalars

For `Decimal`, `datetime`, `date`, `time`, `timedelta`, `UUID`, the four
`ipaddress` classes, `tuple`, `bytes` and `dict` the rule is the same, and it
lives in one table (`hyperdjango/validation/core/coercion.py`) that both the
Python validator and the native construction path call: an instance of the
declared type passes unchanged, the inputs listed above are coerced, and **any
other input raises `ValidationError`** naming the field and the type. A
`datetime` field does not take a number (no implicit epoch), a `date` field does
not take a datetime (it would drop the time), a `bool` is never a number. With
`strict=True` only the exact type passes.

These are the inputs the model's own JSON form produces, so
`Model.model_validate_json(m.model_dump_json())` and
`Model.model_validate(m.model_dump(mode="json"))` give back the values that
went in.

A field that carries a custom field (`create_field(MoneyField(...))`,
`DurationField`, `UUIDField`, ...) keeps that field's own `validate` as its
coercion: the custom field states what it accepts, and no built-in rule runs
ahead of it.

### String Constraints

```python
name: str = Field(
    min_length=1,  # Minimum character count
    max_length=100,  # Maximum character count
    pattern=r"^[a-zA-Z]+$",  # Regex pattern (must match)
    strip_whitespace=True,  # Strip leading/trailing whitespace before validation
    to_lower=True,  # Convert to lowercase after validation
    to_upper=True,  # Convert to uppercase after validation
)
```

String length validation uses `validate_string_length()` from the Zig extension, which processes the string in a single pass.

### Numeric Constraints

```python
age: int = Field(
    gt=0,  # Greater than (exclusive)
    ge=0,  # Greater than or equal (inclusive)
    lt=200,  # Less than (exclusive)
    le=150,  # Less than or equal (inclusive)
    multiple_of=5,  # Must be divisible by this value
)

price: float = Field(ge=0.0, le=999999.99)

amount: Decimal = Field(
    max_digits=10,  # Maximum total digits
    decimal_places=2,  # Maximum decimal places
    ge=Decimal("0.01"),
)
```

Integer range validation uses `validate_int_range()` from the Zig extension -- a single comparison instruction.

### Collection Constraints

```python
tags: list[str] = Field(
    min_length=1,  # Minimum number of items
    max_length=10,  # Maximum number of items
    unique_items=True,  # No duplicate items allowed
)
```

### Field() Full Signature

```python
def Field(
    default=_MISSING,
    *,
    # Default value
    default_factory=None,       # Callable to generate default

    # Aliases
    alias=None,                 # Alias for validation AND serialization
    validation_alias=None,      # Alias used only during validation
    serialization_alias=None,   # Alias used only during serialization

    # Documentation
    title=None,                 # Human-readable title (for JSON schema)
    description=None,           # Human-readable description
    examples=None,              # Example values (for JSON schema)

    # Numeric constraints
    gt=None,                    # Greater than
    ge=None,                    # Greater than or equal
    lt=None,                    # Less than
    le=None,                    # Less than or equal
    multiple_of=None,           # Must be multiple of

    # String/collection constraints
    min_length=None,            # Minimum length
    max_length=None,            # Maximum length
    pattern=None,               # Regex pattern for strings

    # String transforms
    strip_whitespace=None,      # Strip whitespace
    to_lower=None,              # Convert to lowercase
    to_upper=None,              # Convert to uppercase

    # String content
    allow_control_chars=None,   # Admit C0 controls other than NUL (see below)

    # Decimal constraints
    max_digits=None,            # Maximum total digits
    decimal_places=None,        # Maximum decimal places

    # Float constraints
    allow_inf_nan=None,         # Allow infinity and NaN

    # Collection constraints
    unique_items=None,          # Require unique items in lists

    # Type behavior
    strict=None,                # Disable type coercion
    frozen=None,                # Immutable after creation
    validate_default=None,      # Validate default value

    # Serialization control
    exclude=None,               # Exclude from serialization
    include=None,               # Include in serialization
    discriminator=None,         # Tagged union field name
    json_schema_extra=None,     # Extra JSON schema properties
    repr=True,                  # Include in __repr__

    # Dataclass compatibility
    init=None,                  # Include in __init__
    init_var=None,              # Init-only variable
    kw_only=None,               # Keyword-only argument

    # Database metadata (HyperDjango-specific)
    primary_key=False,          # Primary key column
    auto=False,                 # Auto-increment
    unique=False,               # Unique constraint
    index=False,                # Create database index
    foreign_key=None,           # Model class for FK (e.g., User)
    related_name=None,          # Reverse relation name

    # File metadata (HyperDjango-specific)
    upload_to=None,             # Upload directory path
    file_field_type=None,       # "file" or "image"
    upload_policy=None,         # UploadPolicy an upload to the column is held to
) -> FieldInfo
```

### Control characters in `str` fields

Every `str` field refuses, by default, the C0 control characters other than
TAB, LF and CR (U+0000–U+0008, U+000B, U+000C, U+000E–U+001F) and any lone
surrogate, naming the character: `String contains control character U+0000`.
NUL cannot be stored in PostgreSQL text at all — it used to pass validation
and fail at the database as a 500. The other controls are invisible, forge
log lines and terminal output, and are illegal in XML 1.0 (feeds, sitemaps).
A lone surrogate has no UTF-8 encoding, so no column and no JSON writer can
hold it. TAB, LF and CR are ordinary text in any multi-line input, and DEL
(U+007F) and the C1 range are left alone — they are encodable, storable and
round-trip exactly.

A field that must hold control characters opts out with
`Field(allow_control_chars=True)`; it still refuses NUL and lone surrogates,
which no text column can hold under any declaration. The native validator and
the Python validator make the same decision (the native one scans the value's
UTF-8 bytes sixteen at a time).

### FieldInfo Properties

The `FieldInfo` dataclass stores all field metadata:

| Property             | Type    | Description                                  |
| -------------------- | ------- | -------------------------------------------- |
| `is_required`        | `bool`  | `True` if no default and no default_factory  |
| `get_default()`      | method  | Returns default value (calls factory if set) |
| `default`            | `Any`   | Default value or `_MISSING` sentinel         |
| `annotation`         | `Any`   | Type annotation for the field                |
| All constraint attrs | various | Mirror of `Field()` parameters               |

## Special Types

### Network Types

```python
from hyperdjango.validation.core import EmailStr, HttpUrl, AnyUrl, AnyHttpUrl, NameEmail


class Contact(BaseModel):
    email: EmailStr  # RFC 5322 email validation
    website: HttpUrl  # https:// URL validation
    any_url: AnyUrl  # Any scheme URL
    http_url: AnyHttpUrl  # http:// or https://
    display: NameEmail  # "Display Name <email>" format
```

**EmailStr** validation uses the native Zig SIMD validator when compiled (63ns per email). The validator checks:

- Valid local part (RFC 5322 character set)
- `@` separator present
- Valid domain with at least one dot
- Domain labels follow DNS rules

### Constrained Type Factories

Create reusable constrained types with `con*` functions:

```python
from hyperdjango.validation.core import (
    conint,
    confloat,
    constr,
    conlist,
    conset,
    condate,
    condecimal,
    conbytes,
    confrozenset,
)

# Constrained integer
Score = conint(ge=0, le=100)
EvenNumber = conint(multiple_of=2)

# Constrained float
Percentage = confloat(ge=0.0, le=100.0)

# Constrained string
Username = constr(min_length=3, max_length=20, pattern=r"^[a-zA-Z0-9_]+$")
Slug = constr(pattern=r"^[a-z0-9-]+$", to_lower=True)

# Constrained list
Tags = conlist(str, min_length=1, max_length=10)


# Use in models
class GameScore(BaseModel):
    player: Username
    score: Score
    tags: Tags
```

### Strict Types

Disable type coercion -- values must be the exact type:

```python
from hyperdjango.validation.core import (
    StrictInt,
    StrictFloat,
    StrictStr,
    StrictBool,
    StrictBytes,
)


class Config(BaseModel):
    count: StrictInt  # "42" will NOT be coerced to 42
    ratio: StrictFloat  # 42 will NOT be coerced to 42.0
    name: StrictStr  # 42 will NOT be coerced to "42"
    flag: StrictBool  # 1 will NOT be coerced to True
```

### Numeric Sign Types

```python
from hyperdjango.validation.core import (
    PositiveInt,  # > 0
    NegativeInt,  # < 0
    NonNegativeInt,  # >= 0
    NonPositiveInt,  # <= 0
    PositiveFloat,  # > 0.0
    NegativeFloat,  # < 0.0
    NonNegativeFloat,  # >= 0.0
    NonPositiveFloat,  # <= 0.0
    FiniteFloat,  # No inf or NaN
)
```

### Constraint Classes

For use with `Annotated` types directly:

```python
from typing import Annotated
from hyperdjango.validation.core import (
    Gt,
    Ge,
    Lt,
    Le,  # Numeric bounds
    MinLength,
    MaxLength,  # Length bounds
    Pattern,  # Regex pattern
    MultipleOf,  # Divisibility
    Strict,  # No coercion
    StripWhitespace,  # Whitespace handling
    ToLower,
    ToUpper,  # Case transforms
    MaxDigits,
    DecimalPlaces,  # Decimal precision
    AllowInfNan,  # Float special values
    UniqueItems,  # Collection uniqueness
    StringConstraints,  # Combined string constraints
)

# Compose constraints with Annotated
Percentage = Annotated[float, Ge(ge=0), Le(le=100)]
ShortString = Annotated[str, MaxLength(max_length=50), StripWhitespace()]
```

## Custom Validators

### Field Validators

Apply custom validation logic to specific fields:

```python
from hyperdjango.validation.core import BaseModel, field_validator


class User(BaseModel):
    name: str
    email: str
    password: str

    @field_validator("name")
    @classmethod
    def name_must_be_alpha(cls, v: str) -> str:
        if not v.replace(" ", "").isalpha():
            raise ValueError("Name must contain only letters")
        return v.title()  # Transform: capitalize each word

    @field_validator("email")
    @classmethod
    def email_must_be_lowercase(cls, v: str) -> str:
        return v.lower()

    @field_validator("password", mode="before")
    @classmethod
    def password_strength(cls, v: str) -> str:
        if len(v) < 8:
            raise ValueError("Password must be at least 8 characters")
        if not any(c.isdigit() for c in v):
            raise ValueError("Password must contain a digit")
        return v
```

**`mode="before"`**: runs before type coercion and constraint validation. Receives raw input.

**`mode="after"`** (default): runs after type coercion and constraints. Receives validated value.

### Model Validators

Validate relationships between multiple fields:

```python
from hyperdjango.validation.core import BaseModel, model_validator


class DateRange(BaseModel):
    start_date: date
    end_date: date

    @model_validator(mode="after")
    def end_after_start(self) -> "DateRange":
        if self.end_date <= self.start_date:
            raise ValueError("end_date must be after start_date")
        return self


class PasswordForm(BaseModel):
    password: str
    confirm_password: str

    @model_validator(mode="after")
    def passwords_match(self) -> "PasswordForm":
        if self.password != self.confirm_password:
            raise ValueError("Passwords do not match")
        return self
```

### Computed Fields

Properties included in serialization output:

```python
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core.functional_validators import computed_field


class User(BaseModel):
    first_name: str
    last_name: str

    @computed_field
    @property
    def full_name(self) -> str:
        return f"{self.first_name} {self.last_name}"


user = User(first_name="Alice", last_name="Smith")
user.model_dump()
# {"first_name": "Alice", "last_name": "Smith", "full_name": "Alice Smith"}
```

### Private Attributes

Attributes excluded from validation and serialization:

```python
from hyperdjango.validation.core import BaseModel, PrivateAttr


class User(BaseModel):
    name: str
    _login_count: int = PrivateAttr(default=0)
    _internal_id: str = PrivateAttr(default_factory=lambda: str(uuid4()))


user = User(name="Alice")
user._login_count = 5  # Accessible but not in model_dump()
```

## Error Handling

### ValidationError

Raised for a single field validation failure:

```python
from hyperdjango.validation.core import ValidationError

try:
    user = User(name="", email="bad", age=-1)
except ValidationError as e:
    print(e.field)  # "name"
    print(e.message)  # "String length 0 is below minimum 1"
```

### ValidationErrors

Raised when multiple fields fail validation (collects all errors, not just the first):

```python
from hyperdjango.validation.core import ValidationErrors

try:
    user = User(name="A" * 200, email="bad", age=-1)
except ValidationErrors as e:
    for error in e.errors:
        print(f"{error.field}: {error.message}")
    # name: String length 200 exceeds maximum 100
    # email: Invalid email address: 'bad'
    # age: Value -1 must be >= 0
```

## BaseModel API

The `BaseModel` class provides the full Pydantic v2-compatible API:

```python
from hyperdjango.validation.core import BaseModel, ConfigDict


class User(BaseModel):
    model_config = ConfigDict(frozen=True, str_strip_whitespace=True)

    name: str
    age: int
```

### Class Methods

| Method                   | Signature                                                                         | Description                                          |
| ------------------------ | --------------------------------------------------------------------------------- | ---------------------------------------------------- |
| `model_validate`         | `cls.model_validate(data: dict) -> Self`                                          | Validate a dict and return model instance            |
| `model_validate_json`    | `cls.model_validate_json(json_str: str) -> Self`                                  | Parse JSON string and validate                       |
| `model_validate_strings` | `cls.model_validate_strings(data: dict) -> Self`                                  | Validate a dict of strings with type coercion        |
| `model_construct`        | `cls.model_construct(**kwargs) -> Self`                                           | Create without validation (unsafe, for trusted data) |
| `model_json_schema`      | `cls.model_json_schema(*, by_alias=True, ref_template="#/$defs/{model}") -> dict` | Export a JSON Schema document                        |

### Instance Methods

| Method            | Signature                                                                                                                              | Description                             |
| ----------------- | -------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------- |
| `model_dump`      | `self.model_dump(exclude=None, include=None, by_alias=False, exclude_unset=False, exclude_defaults=False, exclude_none=False) -> dict` | Serialize to dict                       |
| `model_dump_json` | `self.model_dump_json(*, indent=None, **kwargs) -> str`                                                                                | Serialize to a JSON string              |
| `model_copy`      | `self.model_copy(update=None) -> Self`                                                                                                 | Create copy with optional field updates |
| `model_post_init` | `self.model_post_init(context) -> None`                                                                                                | Hook called after `__init__`            |

#### What `model_dump_json` emits

The output is **compact** — no space after `,` or `:` — matching every other
JSON surface in the framework. Pass `indent=N` to ask for anything else.

A **non-finite float** renders as the bare `NaN` / `Infinity` / `-Infinity`
token — what `json.dumps` writes by default, and what `model_validate_json`,
`json.loads` and the platform's own parser read back as the float that went in.
Every JSON writer in the platform spells it this way, so the value survives its
round trip with its type: `null` would delete it and a quoted `"NaN"` would
come back a str. `model_dump(mode="json")` keeps the float for the same reason.
A reader outside Python that follows RFC 8259 strictly (`JSON.parse`) refuses
these tokens; a model that must feed such a reader declares the field
`Field(allow_inf_nan=False)` so the value is refused on the way in rather than
changed on the way out.

Every other value is written in the form its field's lax rule reads back as the
same value, identically by `model_dump_json`, `model_dump_json(indent=...)` and
`model_dump(mode="json")`:

| Value                                  | JSON form                                                                                                                                                                                                                        | Example                                       |
| -------------------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------- |
| `Decimal`                              | `str(value)` — exact, keeps exponent and sign                                                                                                                                                                                    | `"1.10"`, `"-0"`, `"1E+30"`, `"NaN"`          |
| `datetime` / `date` / `time`           | `isoformat()`                                                                                                                                                                                                                    | `"2024-02-29T12:30:45.000001+05:30"`          |
| `timedelta`                            | ISO 8601 duration, exact to the microsecond: days, then only the non-zero hours/minutes/seconds, fraction without trailing zeros; zero is `PT0S`; a negative value is `-` plus the duration of its magnitude; no years or months | `"P1DT0.000001S"`, `"PT0S"`, `"-PT23H59M59S"` |
| `UUID`, `ipaddress` address or network | `str(value)`                                                                                                                                                                                                                     | `"192.0.2.0/24"`                              |
| `tuple`                                | a list                                                                                                                                                                                                                           | `[1,"a"]`                                     |
| `bytes`                                | the UTF-8 text                                                                                                                                                                                                                   | `"é"`                                         |

**Bytes that are not UTF-8 have no JSON form and are refused** — both writers
raise `ValueError("<field>: bytes that are not UTF-8 have no JSON form")`
(outermost field first for a nested model). They are never replaced and never
written raw: a replaced byte would read back as different bytes, and a raw one
makes the document invalid JSON.

With no arguments, a model whose fields the native compiler fully covers writes
its JSON in Zig, straight from the instance rather than through an intermediate
dict: **4.1x-14.3x** the Python path (`scripts/bench_model_dump_json.py`). The
two paths are byte-identical, so nothing about a document depends on which one
ran. A class stays on the Python path when it declares a `@computed_field`, a
`Field(exclude=True)`, or a field the native compiler did not cover, and an
instance does when it is holding `extra` values. Each of those is something the
compiled field specs do not describe, and the writer knows only the specs — so
it would omit a computed field and, worse, emit an excluded one.

### Class Attributes

| Attribute               | Type                           | Description                    |
| ----------------------- | ------------------------------ | ------------------------------ |
| `model_fields`          | `dict[str, FieldInfo]`         | Map of field name to FieldInfo |
| `model_computed_fields` | `dict[str, ComputedFieldInfo]` | Computed field definitions     |
| `model_config`          | `ConfigDict`                   | Model configuration            |

## JSON Schema

Models export and import JSON Schema, so a validating model and a published
schema document are two views of the same contract.

### Exporting: `model_json_schema()`

```python
from typing import Annotated

from hyperdjango.validation.core import BaseModel, Field


class Address(BaseModel):
    street: Annotated[str, Field(min_length=1, max_length=40)]
    zip_code: str


class Account(BaseModel):
    name: Annotated[str, Field(min_length=2, max_length=20)]
    tags: Annotated[list[str], Field(min_length=1, max_length=3)]
    address: Address
    nickname: str | None = None


Account.model_json_schema()
# {
#   "title": "Account",
#   "type": "object",
#   "properties": {
#     "name":     {"type": "string", "minLength": 2, "maxLength": 20},
#     "tags":     {"type": "array", "items": {"type": "string"},
#                  "minItems": 1, "maxItems": 3},
#     "address":  {"$ref": "#/$defs/Address"},
#     "nickname": {"anyOf": [{"type": "string"}, {"type": "null"}],
#                  "default": null}
#   },
#   "required": ["name", "tags", "address"],
#   "$defs": {"Address": {...}}
# }
```

What the generator emits:

| Annotation                                                          | Schema                                              |
| ------------------------------------------------------------------- | --------------------------------------------------- |
| Nested `BaseModel`                                                  | `{"$ref": ...}` with the definition in `$defs`      |
| `list[T]` / `Sequence[T]`                                           | `{"type": "array", "items": ...}`                   |
| `set[T]` / `frozenset[T]`                                           | array with `"uniqueItems": true`                    |
| `tuple[A, B]`                                                       | `prefixItems` with `minItems`/`maxItems`            |
| `tuple[T, ...]`                                                     | array with a single `items` schema                  |
| `dict[str, V]` / `Mapping[str, V]`                                  | `{"type": "object", "additionalProperties": ...}`   |
| `T \| None`, unions                                                 | `{"anyOf": [...]}` with `{"type": "null"}` for None |
| `Enum` subclass, `Literal[...]`                                     | `{"enum": [...]}`, typed when members agree         |
| `datetime`, `date`, `time`, `timedelta`, `UUID`, `Decimal`, `bytes` | `"string"` with the matching `format`               |

Two keyword arguments tune the output:

- `by_alias` (default `True`) keys properties and the `required` list by
  `FieldInfo.alias` where one is set.
- `ref_template` (default `"#/$defs/{model}"`) formats reference targets — pass
  `"#/components/schemas/{model}"` to emit OpenAPI-style references.

Recursive and mutually recursive models terminate: the definition slot is
reserved before recursing, and a model that ends up referencing itself returns
the `{"$ref": ..., "$defs": {...}}` root shape. Defaults appear in the schema
only when they are JSON values, so a `default_factory` never leaks a callable
into the document.

### Importing: `from_json_schema()`

`from_json_schema(doc, *, name=None)` is the inverse: it builds a real
`BaseModel` subclass from a schema document, with the compiled field specs and
the native construction path the metaclass gives every other model.

```python
from hyperdjango.validation.core import from_json_schema

Order = from_json_schema(
    {
        "title": "Order",
        "type": "object",
        "properties": {
            "id": {"type": "integer", "minimum": 1},
            "sku": {"type": "string", "pattern": "^[A-Z]{3}-[0-9]+$"},
            "status": {"type": "string", "enum": ["open", "shipped"]},
            "note": {"type": ["string", "null"]},
        },
        "required": ["id", "sku", "status"],
    }
)

Order(id=1, sku="ABC-9", status="open")  # ok
Order(id=0, sku="ABC-9", status="open")  # ValidationErrors: minimum
Order(id=1, sku="abc", status="open")  # ValidationErrors: pattern
Order(id=1, sku="ABC-9", status="void")  # ValidationErrors: enum
```

Mapping of schema keywords onto `Field()` arguments:

| Keyword                            | `Field()` argument          |
| ---------------------------------- | --------------------------- |
| `minimum` / `exclusiveMinimum`     | `ge` / `gt`                 |
| `maximum` / `exclusiveMaximum`     | `le` / `lt`                 |
| `multipleOf`                       | `multiple_of`               |
| `minLength` / `maxLength` (string) | `min_length` / `max_length` |
| `minItems` / `maxItems` (array)    | `min_length` / `max_length` |
| `uniqueItems`                      | `unique_items`              |
| `pattern`                          | `pattern`                   |
| `title` / `description`            | `title` / `description`     |

Structure it understands: `properties` + `required`, `type: array` with
`items`, an inline `type: object` (built as its own sub-model), and local
`$ref` into `$defs`, `definitions` or `components.schemas` — including
JSON-pointer `~0`/`~1` escapes and recursive or mutually recursive references.
All three nullable spellings collapse to `T | None`: `type: ["T", "null"]`,
`anyOf: [T, {"type": "null"}]`, and OpenAPI 3.0's `nullable: true`.

Constraints become declarative `Field()` arguments wherever possible, because
those compile into the native validator. `enum` and `const` are the exception —
they are enforced by a callable validator, which takes the class off the
ultra-fast construction path, so they cost more than the rest.

A `$ref` that points outside the document is refused with `ValueError` rather
than fetched, as is a reference that does not resolve locally and a document
that does not describe an object.

## The native construction path

A model class is constructed natively — one call into Zig that fills every
field — only when **every** field compiles to a native spec. One field that
cannot demotes the whole class to the hybrid path, where the native half runs
and the rest is a Python loop. That all-or-nothing rule is why a single
unsupported field type is worth more than its share of attention.

What compiles:

| Field shape                                                                                                                                | Native                                                                                                                                                                                                                               |
| ------------------------------------------------------------------------------------------------------------------------------------------ | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------ |
| `int` / `float` / `str` / `bool` / `bytes`                                                                                                 | yes                                                                                                                                                                                                                                  |
| `dict` / `dict[str, V]`                                                                                                                    | yes, a dict check, when no bound or length is declared                                                                                                                                                                               |
| `datetime` / `date` / `time` / `timedelta` / `Decimal` / `UUID` / the `ipaddress` classes / `tuple` / `dict[K, V]` with a coerced key type | yes, when no bound, length, pattern or decimal limit is declared and the field is not strict: an exact instance of the class passes with one pointer compare, anything else goes through the same coercer the Python validator calls |
| an `Enum` subclass                                                                                                                         | yes, coerced natively                                                                                                                                                                                                                |
| a nested `BaseModel`, `list[Model]`, a union of models                                                                                     | yes                                                                                                                                                                                                                                  |
| `list[T]` / `set[T]` / `frozenset[T]` for `T` in `str`, `int`, `float`, `bool`                                                             | yes, container and items                                                                                                                                                                                                             |
| a bare `list` / `set` / `frozenset`                                                                                                        | yes, container only                                                                                                                                                                                                                  |
| `T \| None` for any of the above                                                                                                           | yes                                                                                                                                                                                                                                  |
| a `default_factory`, or a `list`/`dict`/`set` literal default                                                                              | yes, produced per instance                                                                                                                                                                                                           |

What keeps a field — and so its class — on the Python path: a `pattern`, a
`max_digits`/`decimal_places` bound, `unique_items`, `strict=True`, a custom
validator attached to the annotation, a collection item type not in the table
above (a `Decimal`, an `Enum`, a union), and a numeric bound declared on
something that cannot be compared to a number.

Collection length is element count. `min_length`/`max_length` on a `list[str]`
bound how many strings it holds, not how long they are — the same reading
`model_json_schema` writes as `minItems`/`maxItems` and `from_json_schema`
reads back, so a schema round trip does not change what the model enforces.

`scripts/survey_model_eligibility.py` reports, per application, how many model
classes reach the path and which field holds each of the rest off it.

## SIMD Batch Validation

Validate millions of records per second using SIMD (Single Instruction, Multiple Data) operations in the Zig layer. Batch validators process 4 values simultaneously using `@Vector(4, i64)`:

### Batch Integer Validation

```python
from hyperdjango._hyperdjango_native import validate_batch_int

# Validate 10,000 integers against range [0, 1000]
values = list(range(10000))
results = validate_batch_int(values, min_val=0, max_val=1000)
# Returns list of booleans, True for valid
# Speed: 51.5M ints/sec
```

### Batch String Validation

```python
from hyperdjango._hyperdjango_native import validate_batch_string

names = ["Alice", "Bob", "A" * 200, ""]
results = validate_batch_string(names, min_len=1, max_len=100)
# [True, True, False, False]
```

### Batch Email Validation

```python
from hyperdjango._hyperdjango_native import validate_batch_email

emails = ["alice@example.com", "bad", "bob@test.org"]
results = validate_batch_email(emails)
# [True, False, True]
```

### Batch Model Validation

Validate entire model dictionaries in batch:

```python
from hyperdjango._hyperdjango_native import validate_batch_model

specs = compile_model_specs(User)  # Pre-compile once
users = [
    {"name": "Alice", "age": 30, "email": "alice@example.com"},
    {"name": "", "age": -1, "email": "bad"},
    {"name": "Bob", "age": 25, "email": "bob@test.org"},
]
results = validate_batch_model(specs, users)
# [True, False, True]
# Speed: 13.1M models/sec (8.2x faster than individual validation)
```

### Pattern Matching

SIMD pattern matching processes 16 bytes per cycle using `@Vector(16, u8)`:

```python
# Character class validation patterns:
# \d+       — digits only
# \w+       — word characters (alphanumeric + underscore)
# [a-zA-Z]+ — letters only
# [a-z0-9-]+ — slug characters

# Used internally by Field(pattern=...) when the pattern matches
# a known character class. Complex regex falls back to Python re module.
```

## Performance Benchmarks

### Per-Operation Throughput

| Operation                            | Speed            | Latency |
| ------------------------------------ | ---------------- | ------- |
| Model creation (`init_model_full`)   | 1.6M models/sec  | 0.6 us  |
| Field validation (`validate_field`)  | 6.7M fields/sec  | 149 ns  |
| Model dump (`dump_model_compiled`)   | 2.4M dumps/sec   | 416 ns  |
| Model to JSON (`dump_model_to_json`) | 4.2M models/sec  | 238 ns  |
| JSON to model (`json_loads_model`)   | 1.67M models/sec | 0.6 us  |
| Email validation (SIMD)              | 16M emails/sec   | 63 ns   |

### Batch Throughput

| Operation                               | Speed            |
| --------------------------------------- | ---------------- |
| Batch int validation (SIMD 4-wide)      | 51.5M ints/sec   |
| Batch user validation (dict specs)      | 17.6M users/sec  |
| Batch model validation (compiled specs) | 13.1M models/sec |

### Comparison

| Framework            | Model creation | vs HyperDjango |
| -------------------- | -------------- | -------------- |
| HyperDjango (native) | 1.6M/sec       | baseline       |
| Python dataclasses   | ~370K/sec      | 4.3x slower    |
| Pydantic v2          | ~300K/sec      | 5.3x slower    |
| attrs                | ~400K/sec      | 4.0x slower    |

### Native vs Python Serialization

| Path                                 | Speed     | Speedup  |
| ------------------------------------ | --------- | -------- |
| `model_dump()` + `json.dumps()`      | 2.4M/sec  | baseline |
| `dump_model_to_json()` (native)      | 4.2M/sec  | 1.84x    |
| `json.loads()` + `init_model_full()` | 830K/sec  | baseline |
| `json_loads_model()` (native)        | 1.67M/sec | 2.05x    |

## Form Data Validation with model_validate_strings()

HTML form data arrives as `dict[str, str]` — every value is a string. `model_validate_strings()` coerces string values to the target types declared in the schema (`str` to `int`, `str` to `float`, `str` to `bool`, etc.) before running constraint validation. This eliminates manual `int(request.form["age"])` casting throughout route handlers.

### The validate_form Pattern

The recommended pattern for form-handling routes (used across HyperNews):

```python
from hyperdjango.validation.core import BaseModel, Field, ValidationErrors


class SubmitPostSchema(BaseModel):
    title: str = Field(default="", max_length=300)
    url: str = Field(default="")
    text: str = Field(default="")


async def validate_form(request, schema_cls: type):
    """Parse form data and validate against a BaseModel schema.

    Flattens multi-value form data (dict[str, list[str]]) to single values,
    then uses model_validate_strings() for automatic type coercion
    (str->int, str->bool, etc.) with Zig-accelerated validation.
    """
    raw = await request.form()
    flat: dict[str, str] = {}
    for key, val in raw.items():
        if key == "_csrf_token":
            continue
        if isinstance(val, list):
            flat[key] = val[0] if val else ""
        else:
            flat[key] = val
    return schema_cls.model_validate_strings(flat)
```

Usage in route handlers:

```python
@app.post("/submit")
async def submit_post(request):
    try:
        data = await validate_form(request, SubmitPostSchema)
    except ValidationErrors as e:
        return Response.html(render_form(errors=e.errors), status=400)

    # data.title, data.url, data.text are validated and typed
    await create_post(data.title, data.url, data.text)
    return Response.redirect("/")
```

### Field Defaults with = Field(default=...)

When using `BaseModel` for form schemas (not database models), use `= Field(default=...)` to make fields optional with defaults. The metaclass handles the `Field()` descriptor correctly — fields with defaults do not need to be provided:

```python
class PollVoteSchema(BaseModel):
    poll_id: int = Field(default=0)  # str "42" -> int 42
    option_id: int = Field(default=0)  # str "7" -> int 7


class ProfileSettingsSchema(BaseModel):
    bio: str = Field(default="", max_length=500)
    website: str = Field(default="")
    show_email: bool = Field(default=False)  # str "true" -> bool True
```

### Type Coercion Rules

`model_validate_strings()` applies these coercions from string input:

| Target Type | Input String                   | Result                |
| ----------- | ------------------------------ | --------------------- |
| `int`       | `"42"`                         | `42`                  |
| `float`     | `"3.14"`                       | `3.14`                |
| `bool`      | `"true"`, `"1"`, `"yes"`       | `True`                |
| `bool`      | `"false"`, `"0"`, `"no"`, `""` | `False`               |
| `dict[...]` | `'{"a": 1}'`                   | `{"a": 1}` (its JSON object; other text is refused by the field, `""` is the default) |
| `str`       | `"hello"`                      | `"hello"` (no change) |
