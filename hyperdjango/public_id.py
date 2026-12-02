"""
Public ID system — opaque, non-sequential identifiers for API-safe object references.

SECURITY POSITIONING — read before relying on this:
  Public IDs are DEFENSE-IN-DEPTH, NOT an access-control mechanism. They are
  NOT a substitute for an authorization check and DO NOT by themselves prevent
  IDOR/BOLA. IDOR is an *authorization* flaw; the fix is verifying the requester
  is allowed to access the object (ownership / tenancy / object permissions —
  see hyperdjango.guard, mixins.OwnershipMixin, tenancy). An endpoint that looks
  a record up by public_id but skips that check is still vulnerable — an attacker
  who obtains ONE valid public ID (shared link, referrer, prior response) can use
  it, and `encode(pk)` is a reversible base-N transform (a determined attacker who
  observes several IDs can recover the mapping — like Hashids/Sqids, it is
  obfuscation, not encryption). What public IDs DO buy you: no trivial
  ``/users/1,2,3`` sequential enumeration, and no leaking of record counts /
  growth rate. For unguessable references, prefer ``encode_random`` (a stored,
  high-entropy random id), which resists guessing — but STILL gate every access
  on authorization.

Provides arbitrary-base encoding with user-defined alphabets, model mixins for
automatic public ID generation, and serializer integration.

Design:
- Integer PKs remain internal (fast joins, compact indexes)
- Public IDs are opaque strings generated per-model with user-defined alphabets
- Each model defines its own alphabet (a random permutation of a base charset)
- Alphabets are validated once at class creation, bound to the model forever

Usage:
    from hyperdjango.public_id import BaseEncoder, generate_alphabet

    # Step 1: Generate an alphabet (one-time, copy into code)
    print(generate_alphabet("olc32"))   # "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"
    print(generate_alphabet("base62"))  # "tR4kL9xZ..."

    # Step 2: Create encoder with your alphabet
    encoder = BaseEncoder("W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4")
    encoded = encoder.encode(12345)          # "cX9"
    decoded = encoder.decode("cX9")          # 12345
    random_id = encoder.encode_random(8)     # "Xf7RgW3pMc" (10 chars, 40 bits entropy)
    padded = encoder.encode_padded(42, 8)    # "44444443J" (fixed 8 chars)

    # Step 3: Use with models via PublicIDMixin (see mixins section below)
"""

import hmac
import math
import random
import string
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar, Final

from hyperdjango.boundedmap import BoundedMap
from hyperdjango.clock import unix_time
from hyperdjango.conf import SettingNotConfigured, get_setting, secret_key_refusal
from hyperdjango.enums import StrEnum
from hyperdjango.immortal import immortal, pin_constants
from hyperdjango.logging import logger
from hyperdjango.models import _resolve_instance_db
from hyperdjango.mrobind import bind_mro_successor
from hyperdjango.multi_db import get_connections
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.native import base_decode as _native_base_decode
from hyperdjango.native import base_decode_bytes as _native_base_decode_bytes
from hyperdjango.native import base_encode as _native_base_encode
from hyperdjango.native import base_encode_bytes as _native_base_encode_bytes
from hyperdjango.native import random_bytes as _random_bytes
from hyperdjango.native._crypto import (
    hmac_sha256_bytes_truncated,
    hmac_sha256_hex,
    signing_key,
    token_urlsafe,
)
from hyperdjango.threadstate import thread_slot
from hyperdjango.validation.core import Field as _CoreField
from hyperdjango.validation.core.model import owned_store

# ── Base character sets ─────────────────────────────────────────────────────
# These define WHICH characters are safe to use. Users generate random
# permutations of these for their models. Never used directly as alphabets.

# 32 chars: no vowels (can't spell words), no confusables (0/O, 1/l/I)
# From Google Open Location Code charset + case sensitivity
OLC_SAFE_CHARS: Final[str] = "23456789cfghjmpqrvwxCFGHJMPQRVWX"

# 62 chars: full alphanumeric [0-9a-zA-Z]
ALPHANUMERIC_CHARS: Final[str] = (
    string.digits + string.ascii_lowercase + string.ascii_uppercase
)

# Decimal — used internally for base conversion
_DECIMAL: Final[str] = string.digits


class IDMode(StrEnum):
    """External ID representation modes."""

    RAW = "raw"
    ENCODED = "encoded"
    SIGNED = "signed"
    RANDOM = "random"


class IDStrategy(StrEnum):
    """PublicIDMixin generation strategies."""

    RANDOM = "random"
    UUID7 = "uuid7"
    ENCODED_PK = "encoded_pk"


# Frozenset constants for membership checks
_ENCODING_MODES: Final[frozenset[IDMode]] = frozenset({IDMode.ENCODED, IDMode.SIGNED})
_DB_COLUMN_MODES: Final[frozenset[IDMode]] = frozenset({IDMode.RANDOM})
_VALID_STRATEGIES: Final[frozenset[IDStrategy]] = frozenset(
    {IDStrategy.RANDOM, IDStrategy.UUID7, IDStrategy.ENCODED_PK}
)

# Both enums' members are read on the encode path — `encode` reads the mode off
# the config and tests it against up to three members before it reaches the
# cache — and there are seven of them for the life of the process. An enum
# member is an ordinary object, so reading one writes a reference count every
# thread shares, and that read is the whole of what was left in this path's
# scaling number: the same cache hit measures 68.8 M/s with nothing shared,
# 7.2 M/s behind ONE such read, and 2.8 M/s behind the three the dispatch does
# — which is where `encode` itself sat. Pinning the members removes the count
# from the read permanently. The member's value string is pinned with it
# because a caller that compares against the string form reads that instead.
for _member in IDMode:
    immortal(_member)
    immortal(_member.value)
for _strategy in IDStrategy:
    immortal(_strategy)
    immortal(_strategy.value)

# The character sets and the membership frozensets are read while a model's
# manager is being built and, for the frozensets, on every mode decision that
# is not the encode fast path. All are fixed by this module's text.
pin_constants(
    globals(),
    ("ALPHANUMERIC_CHARS", "_ENCODING_MODES", "_DB_COLUMN_MODES", "_VALID_STRATEGIES"),
)

# ── Alphabet generation ────────────────────────────────────────────────────


def generate_alphabet(charset: str = "olc32", *, seed: int | None = None) -> str:
    """Generate a random permutation of a base character set.

    Call this ONCE when setting up a new model. Copy the output string
    into your model's PublicIDConfig. Never call at runtime.

    Args:
        charset: "olc32" (32-char no-confusables) or "base62" (full alphanumeric).
        seed: Optional seed for reproducible output (testing only).

    Returns:
        Randomly permuted alphabet string — paste into your code as a constant.

    Example:
        $ python -c "from hyperdjango.public_id import generate_alphabet; print(generate_alphabet())"
        "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"

        # Then in your model:
        class Article(PublicIDMixin, Model):
            class PublicIDConfig:
                alphabet = "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"
    """
    if charset == "olc32":
        chars = list(OLC_SAFE_CHARS)
    elif charset == "base62":
        chars = list(ALPHANUMERIC_CHARS)
    else:
        raise ValueError(f"Unknown charset: {charset!r}. Use 'olc32' or 'base62'.")

    rng = random.Random(seed)
    rng.shuffle(chars)
    return "".join(chars)


#: The most alphabet BYTES this platform's encoder can represent, and the same
#: number ``base_encode``/``base_decode`` refuse above in
#: ``zig/src/string_ops.zig`` (``MAX_BASE_ALPHABET_BYTES``). The native encoder
#: is byte oriented — the base is the alphabet's BYTE length and a digit is one
#: byte of it — and its decode table reserves ``0xFF`` for "this byte is not in
#: the alphabet", so the largest digit value it can hold is 254. Because
#: ``validate_alphabet`` also refuses a non-ASCII alphabet, a character here is
#: a byte and this ceiling applies to both counts.
MAX_ALPHABET_BYTES: Final[int] = 255


def validate_alphabet(alphabet: str) -> None:
    """Validate an alphabet string. Raises ValueError on any problem.

    Called automatically by BaseEncoder.__init__ and PublicIDMixin.__init_subclass__.

    An alphabet is a model's configuration, declared once on a class, so every
    way it can be wrong is refused HERE — at class definition, while somebody is
    looking at it — rather than by the first request that renders an object.
    That is why non-ASCII is refused rather than accepted and worked around: the
    native encoder counts BYTES, so a two-byte character makes ``BaseEncoder.base``
    (a character count) and the base the encoder actually uses two different
    numbers, and every digit it emits is a fragment of a codepoint.
    """
    if not isinstance(alphabet, str):
        raise TypeError(f"Alphabet must be a string, got {type(alphabet).__name__}")
    if not alphabet.isascii():
        offending = next(ch for ch in alphabet if not ch.isascii())
        raise ValueError(
            f"Alphabet must be ASCII; {offending!r} "
            f"(U+{ord(offending):04X}) occupies {len(offending.encode())} bytes. "
            "The encoder is byte oriented, so a multi-byte character makes the "
            "base a different number than the alphabet's length and every "
            "encoded id undecodable."
        )
    if len(alphabet) < 2:
        raise ValueError(
            f"Alphabet must have at least 2 characters, got {len(alphabet)}"
        )
    if len(alphabet) > MAX_ALPHABET_BYTES:
        raise ValueError(
            f"Alphabet has {len(alphabet)} characters; the maximum is "
            f"{MAX_ALPHABET_BYTES}. The encoder addresses a digit with one byte "
            "and reserves one value to mean 'not in the alphabet'."
        )
    if len(alphabet) != len(set(alphabet)):
        seen: set[str] = set()
        for ch in alphabet:
            if ch in seen:
                raise ValueError(f"Alphabet has duplicate character: {ch!r}")
            seen.add(ch)


# ── BaseEncoder ─────────────────────────────────────────────────────────────


@dataclass(slots=True, init=False)
class BaseEncoder:
    """Arbitrary-base encoder bound to a specific alphabet.

    The encoder is created with an alphabet and validates it once at init.
    All encode/decode operations use this alphabet — it's a sealed unit.

    Bits per character by base size:
        base-32: 5.00 bits/char
        base-62: 5.95 bits/char

    Width reference (characters needed for N bits of entropy):
        base-32:  6 chars → 30 bits (1B values)
                  8 chars → 40 bits (1T values)
                 10 chars → 50 bits
                 13 chars → 65 bits (covers BIGSERIAL max)
        base-62:  6 chars → 35 bits
                  8 chars → 47 bits
                 11 chars → 65 bits (covers BIGSERIAL max)
                 22 chars → 130 bits (UUID-equivalent)
    """

    alphabet: str
    base: int
    _lookup: dict[str, int]

    def __init__(self, alphabet: str) -> None:
        validate_alphabet(alphabet)
        self.alphabet = alphabet
        self.base = len(alphabet)
        self._lookup = {c: i for i, c in enumerate(alphabet)}

    def encode(self, value: int) -> str:
        """Encode a non-negative integer to a string in this alphabet's base.

        Uses native Zig acceleration for the core conversion.

        Args:
            value: Non-negative integer to encode.

        Returns:
            Encoded string. Single character for value 0.

        Only an exact int: a bool would decode as 0 or 1 and an int subclass
        (IntEnum) as a plain int — a different value or type. One identity
        test decides both; this runs per ID on list pages.
        """
        if type(value) is not int:
            raise TypeError(f"encode takes an int, not {type(value).__name__}")
        return _native_base_encode(value, self.alphabet)

    def decode(self, code: str) -> int:
        """Decode a string back to an integer using this alphabet.

        Uses native Zig acceleration for the core conversion.

        Args:
            code: Encoded string (must only contain characters from this alphabet).

        Returns:
            Decoded integer value.
        """
        return _native_base_decode(code, self.alphabet)

    def encode_padded(self, value: int, width: int) -> str:
        """Encode with left-padding to a fixed width.

        Useful for consistent-length IDs (e.g., always 8 characters).

        Args:
            value: Non-negative integer to encode.
            width: Minimum output length. Padded with alphabet[0] on the left.

        Returns:
            Encoded string of at least `width` characters.
        """
        encoded = self.encode(value)
        if len(encoded) >= width:
            return encoded
        pad_char = self.alphabet[0]
        return pad_char * (width - len(encoded)) + encoded

    def encode_bytes_padded(self, data: bytes, width: int) -> str:
        """Encode bytes with left-padding to a fixed width.

        What :meth:`encode_padded` is for a value already in hand, for a value
        that is bytes — a random identifier, say, which is bytes from the
        moment it is drawn and has no reason to become an integer on the way.

        Args:
            data: Bytes to encode (interpreted as big-endian unsigned integer).
            width: Minimum output length. Padded with alphabet[0] on the left.

        Returns:
            Encoded string of at least `width` characters.
        """
        encoded = _native_base_encode_bytes(data, self.alphabet)
        if len(encoded) >= width:
            return encoded
        pad_char = self.alphabet[0]
        return pad_char * (width - len(encoded)) + encoded

    def encode_random(self, entropy_bytes: int) -> str:
        """Generate a random encoded string with the given entropy.

        The bytes come from the generator the calling thread owns and go
        straight into the converter — neither the operating system's entropy
        path nor a Python integer is on the way.

        Args:
            entropy_bytes: Number of random bytes to use. More bytes = longer string.
                8 bytes → ~40 bits for base-32, ~47 bits for base-62.

        Returns:
            Random encoded string.
        """
        return _native_base_encode_bytes(_random_bytes(entropy_bytes), self.alphabet)

    def encode_bytes(self, data: bytes) -> str:
        """Encode arbitrary bytes to a string.

        The bytes are converted as bytes. Reading them into a Python integer
        first meant ``int.from_bytes`` — a classmethod reached by name on the
        ``int`` type, so a type-dictionary walk and a bound-method allocation
        per call — to build a value the converter immediately took apart again.

        Args:
            data: Bytes to encode (interpreted as big-endian unsigned integer).

        Returns:
            Encoded string.
        """
        return _native_base_encode_bytes(data, self.alphabet)

    def decode_to_bytes(self, code: str, length: int) -> bytes:
        """Decode a string back to bytes of a specific length.

        Args:
            code: Encoded string.
            length: Expected byte length of output.

        Returns:
            Decoded bytes, zero-padded to `length`.

        Raises:
            OverflowError: the value needs more than `length` bytes, which is
                what ``int.to_bytes`` raised for the same case — a truncated
                answer would be a different value.
        """
        raw = _native_base_decode_bytes(code, self.alphabet)
        if len(raw) > length:
            raise OverflowError("int too big to convert")
        return raw.rjust(length, b"\x00")

    def encode_packed(self, values: list[int | bytes], bits_per_value: int) -> str:
        """Encode multiple integers into a single string.

        Each value is allocated `bits_per_value` bits of space in the packed
        representation. Values are packed left-to-right.

        Args:
            values: List of integers or bytes to pack.
            bits_per_value: Bit width allocated per value (e.g., 128, 256).

        Returns:
            Single encoded string representing all values.
        """
        max_val = 1 << bits_per_value
        digits_per_value = len(str(max_val - 1))
        divisor = 10**digits_per_value

        giant = 0
        multiplier = 1
        for v in values:
            if isinstance(v, bytes):
                v = int.from_bytes(v, "big")
            if v >= max_val:
                raise ValueError(f"Value {v} exceeds {bits_per_value}-bit maximum")
            giant += v * multiplier
            multiplier *= divisor

        return self.encode(giant)

    def decode_packed(self, code: str, bits_per_value: int, count: int) -> list[int]:
        """Decode a packed string back to multiple integers.

        Args:
            code: Packed encoded string.
            bits_per_value: Bit width per value (must match what was used to encode).
            count: Number of values to extract.

        Returns:
            List of decoded integers.
        """
        max_val = 1 << bits_per_value
        digits_per_value = len(str(max_val - 1))
        divisor = 10**digits_per_value

        big_int = self.decode(code)
        result: list[int] = []
        for _ in range(count):
            result.append(big_int % divisor)
            big_int //= divisor
        return result

    def max_value_for_width(self, width: int) -> int:
        """Calculate the maximum integer value encodable in `width` characters.

        Useful for understanding the capacity of a given width.
        """
        return self.base**width - 1

    def width_for_bits(self, bits: int) -> int:
        """Calculate minimum characters needed to represent `bits` bits of entropy.

        Args:
            bits: Number of bits of entropy needed.

        Returns:
            Minimum number of characters in this alphabet's base.
        """
        bits_per_char = math.log2(self.base)
        return math.ceil(bits / bits_per_char)

    def __repr__(self) -> str:
        return f"BaseEncoder(base={self.base}, alphabet={self.alphabet!r})"


# ── Conversion utility (standalone) ─────────────────────────────────────────


def base_convert(
    value: int | str | bytes,
    src_alphabet: str = "",
    dst_alphabet: str = "",
) -> str:
    """Convert a value between arbitrary bases.

    This is the standalone functional API — for repeated conversions,
    use BaseEncoder which pre-computes the lookup table.

    Args:
        value: Integer, string (in src_alphabet's base), or bytes.
        src_alphabet: Alphabet of the input string. Not needed if value is int.
        dst_alphabet: Alphabet for the output string.

    Returns:
        String representation of value in dst_alphabet's base.
    """
    dst_base = len(dst_alphabet)

    if isinstance(value, bytes):
        x = int.from_bytes(value, "big")
    elif isinstance(value, int):
        x = value
    else:
        src_base = len(src_alphabet)
        src_lookup = {c: i for i, c in enumerate(src_alphabet)}
        x = 0
        for digit in value:
            idx = src_lookup.get(digit)
            if idx is None:
                raise ValueError(f"Invalid digit '{digit}' not in source alphabet")
            x = x * src_base + idx

    if x == 0:
        return dst_alphabet[0]

    parts: list[str] = []
    while x > 0:
        parts.append(dst_alphabet[x % dst_base])
        x //= dst_base

    parts.reverse()
    return "".join(parts)


# ── PublicIDMixin ───────────────────────────────────────────────────────────


class PublicIDConfig:
    """Configuration for PublicIDMixin. Override in your model class.

    Attributes:
        alphabet: Required. Your model's unique alphabet permutation.
        strategy: "random" (default), "uuid7", or "encoded_pk".
        entropy_bytes: Bytes of randomness for "random" strategy.
        width: Fixed output width (0 = no padding).
    """

    alphabet: str = ""  # REQUIRED — must be set by user
    strategy: IDStrategy = IDStrategy.RANDOM
    entropy_bytes: int = 10  # for "random" strategy
    width: int = 0  # pad to fixed width (0 = variable)


def _needs_public_id(current_value: str | None) -> bool:
    """Check if a public_id value is unset and needs generation."""
    return current_value is None or current_value == ""


class PublicIDMixin:
    """Model mixin that adds an opaque public_id field.

    Subclasses MUST define a PublicIDConfig inner class with at least
    an `alphabet` attribute. The alphabet is validated at class creation
    time — if it's invalid, you get an immediate error at import.

    The mixin:
    - Declares a `public_id` field (str, unique, indexed, max_length=64)
    - Overrides save() to auto-generate public_id on first insert
    - Provides get_by_public_id() and filter_by_public_ids() class methods
    - For 'encoded_pk' strategy, public_id is set after INSERT (needs PK)

    Usage:
        from hyperdjango.public_id import PublicIDMixin, generate_alphabet
        from hyperdjango.models import Model, Field

        class Article(PublicIDMixin, Model):
            class Meta:
                table = "articles"

            class PublicIDConfig:
                alphabet = "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"  # from generate_alphabet()
                strategy = IDStrategy.RANDOM
                entropy_bytes = 8

            id: int = Field(primary_key=True, auto=True)
            title: str = Field()

        # On create, public_id is auto-generated:
        article = Article(title="Hello")
        await article.save()
        article.public_id  # "Xf7RgW3pMc"

        # Lookup by public_id:
        article = await Article.get_by_public_id("Xf7RgW3pMc")
    """

    # Class-level attributes set by __init_subclass__
    _public_id_encoder: BaseEncoder
    _public_id_strategy: IDStrategy
    _public_id_entropy_bytes: int
    _public_id_width: int
    #: The ``save`` that follows this mixin on a concrete model's MRO, resolved
    #: once per model class. A mixin cannot name its base — which ``save``
    #: follows it is decided by the class it was composed into, and another
    #: mixin that also wraps ``save`` may sit between this one and ``Model`` —
    #: and a zero-argument ``super()`` here would load a shared closure cell on
    #: every write instead.
    _public_id_base_save: Callable[..., object]

    # The public_id field — declared here so ModelMeta picks it up from
    # abstract parent field inheritance. Concrete models inherit this field.
    public_id: str | None = _CoreField(
        default=None,
        unique=True,
        index=True,
    )

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        bind_mro_successor(cls, PublicIDMixin, "save", "_public_id_base_save")

        # Look for PublicIDConfig on this class (not inherited)
        config = cls.__dict__.get("PublicIDConfig")
        if config is None:
            # Check if a parent already configured it — skip re-validation
            if "_public_id_encoder" in cls.__dict__ or any(
                # every class object carries a ``__dict__`` mappingproxy — direct access is total
                "_public_id_encoder" in b.__dict__
                for b in cls.__mro__[1:]
            ):
                return
            # Abstract mixin usage or intermediate class — defer
            return

        # Extract config values — access class attributes directly
        # (PublicIDConfig is a user-defined inner class with known attributes)
        alphabet: str = config.__dict__.get("alphabet", "")
        raw_strategy = config.__dict__.get("strategy", IDStrategy.RANDOM)
        strategy: IDStrategy = IDStrategy(raw_strategy)
        entropy_bytes: int = config.__dict__.get("entropy_bytes", 10)
        width: int = config.__dict__.get("width", 0)

        # Validate strategy
        if strategy not in _VALID_STRATEGIES:
            raise ValueError(
                f"Invalid PublicIDConfig.strategy: {strategy!r}. "
                f"Must be 'random', 'uuid7', or 'encoded_pk'."
            )

        # For uuid7, alphabet is optional (not used for generation)
        if strategy != IDStrategy.UUID7:
            if not alphabet:
                raise ValueError(
                    f"PublicIDConfig.alphabet is required for strategy '{strategy}'. "
                    f"Generate one with: from hyperdjango.public_id import generate_alphabet; "
                    f"print(generate_alphabet())"
                )
            validate_alphabet(alphabet)
            cls._public_id_encoder = BaseEncoder(alphabet)
        else:
            # uuid7 doesn't need an encoder, but we set a dummy for consistency
            # If alphabet is provided, we can still encode the UUID bytes
            if alphabet:
                validate_alphabet(alphabet)
                cls._public_id_encoder = BaseEncoder(alphabet)
            else:
                cls._public_id_encoder = None  # type: ignore[assignment]

        cls._public_id_strategy = strategy
        cls._public_id_entropy_bytes = entropy_bytes
        cls._public_id_width = width

    async def save(self, db=None, *, update_fields=None, _using=None):
        """Save with automatic public_id generation on first insert.

        For 'random' and 'uuid7' strategies: public_id is set before INSERT.
        For 'encoded_pk' strategy: public_id is set after INSERT (needs PK),
        then a follow-up UPDATE writes the public_id to the row.

        ``_using`` mirrors the base ``Model.save`` signature so a QuerySet that
        constructs-then-saves (``create``/``get_or_create``/``update_or_create``
        forward ``_using=self._using``) keeps its bound connection; dropping it
        here made ``get_or_create`` raise on any public-id model. It is forwarded
        to the base ``save`` and honored by the encoded_pk follow-up UPDATE so
        both writes land on the same connection.
        """
        is_new = not self._loaded_from_db  # type: ignore[attr-defined]
        # The public id is this mixin's own column, minted by the mixin — not
        # an assignment a caller made, so a model that refuses a caller's
        # assignments still gets one.
        store = owned_store(type(self))

        if is_new and _needs_public_id(self.public_id):
            if self._public_id_strategy != IDStrategy.ENCODED_PK:
                store(self, "public_id", self.generate_public_id())

        # The base save this model composed, resolved at class creation rather
        # than reached through a zero-argument ``super()`` — see
        # ``_public_id_base_save``. It is the same implementation super() found,
        # including when another mixin's save sits between this one and Model.
        result = await type(self)._public_id_base_save(
            self, db=db, update_fields=update_fields, _using=_using
        )

        # For encoded_pk: generate after INSERT (now we have the PK)
        if is_new and self._public_id_strategy == IDStrategy.ENCODED_PK:
            if _needs_public_id(self.public_id):
                store(self, "public_id", self.generate_public_id())
                if db is None:
                    if _using is not None:
                        db = (
                            get_connections()[_using]
                            if isinstance(_using, str)
                            else _using
                        )
                    else:
                        # Resolve the same write connection the base ``save``
                        # used for the INSERT (Meta.database / router), so the
                        # follow-up public_id UPDATE lands on the row we just
                        # inserted — not the global default, where it would be a
                        # silent no-op leaving public_id NULL for a routed model.
                        db = _resolve_instance_db(type(self), for_write=True)
                meta = self._meta  # type: ignore[attr-defined]
                pk_vals = self.pk_values  # type: ignore[attr-defined]
                where = meta.pk_where_clause(start_param=2)
                await db.execute(
                    f"UPDATE {meta.table} SET public_id = $1 WHERE {where}",
                    self.public_id,
                    *pk_vals,
                )

        return result

    def generate_public_id(self) -> str:
        """Generate a public ID based on this model's strategy.

        Called automatically during save() if public_id is not set.
        Can also be called manually.
        """
        strategy = self._public_id_strategy
        encoder = self._public_id_encoder
        width = self._public_id_width

        if strategy == IDStrategy.UUID7:
            # uuid7 gives time-ordered UUIDs (better index locality than uuid4).
            return str(uuid.uuid7())

        if strategy == IDStrategy.RANDOM:
            # Bytes from the generator this thread owns, straight into the
            # converter: no syscall on the entropy and no Python integer in the
            # middle. The identifier is as unguessable as it was.
            raw = _random_bytes(self._public_id_entropy_bytes)
            if width > 0:
                return encoder.encode_bytes_padded(raw, width)
            return encoder.encode_bytes(raw)

        if strategy == IDStrategy.ENCODED_PK:
            # Encode the integer primary key
            pk = self.pk  # type: ignore[attr-defined]
            if pk is None:
                raise ValueError(
                    "Cannot generate encoded_pk public_id before save "
                    "(PK not assigned yet). Use 'random' strategy or "
                    "set public_id after save."
                )
            if width > 0:
                return encoder.encode_padded(pk, width)
            return encoder.encode(pk)

        raise ValueError(f"Unknown strategy: {strategy!r}")

    @classmethod
    async def get_by_public_id(cls, public_id: str, db=None):
        """Look up a model instance by its public_id.

        Args:
            public_id: The opaque public identifier string.
            db: Optional database connection (uses default if None).

        Returns:
            Model instance.

        Raises:
            DoesNotExist: If no matching record found.
        """
        if db is None:
            db = _resolve_instance_db(cls, for_write=False)

        meta = cls._meta  # type: ignore[attr-defined]
        cols = ", ".join(meta.column_names)
        sql = f"SELECT {cols} FROM {meta.table} WHERE public_id = $1"
        row = await db.query_one(sql, public_id)
        if row is None:
            raise cls.DoesNotExist(  # type: ignore[attr-defined]
                f"{cls.__name__} with public_id={public_id!r} does not exist"
            )
        return cls.from_record(row)  # type: ignore[attr-defined]

    @classmethod
    async def filter_by_public_ids(cls, public_ids: list[str], db=None) -> list[object]:
        """Look up multiple model instances by their public_ids.

        Args:
            public_ids: List of public identifier strings.
            db: Optional database connection.

        Returns:
            List of model instances (order not guaranteed).
        """
        if not public_ids:
            return []

        if db is None:
            db = _resolve_instance_db(cls, for_write=False)

        meta = cls._meta  # type: ignore[attr-defined]
        cols = ", ".join(meta.column_names)
        placeholders = ", ".join(f"${i + 1}" for i in range(len(public_ids)))
        sql = f"SELECT {cols} FROM {meta.table} WHERE public_id IN ({placeholders})"
        rows = await db.query(sql, *public_ids)
        return [cls.from_record(row) for row in rows]  # type: ignore[attr-defined]

    @classmethod
    def decode_public_id(cls, public_id: str) -> int:
        """Decode a public_id back to its integer value.

        Only meaningful for 'encoded_pk' and 'random' strategies.
        For 'uuid7', raises ValueError.
        """
        if (
            cls._public_id_strategy == IDStrategy.UUID7
            and cls._public_id_encoder is None
        ):
            raise ValueError("Cannot decode uuid7 public_id — it's not base-encoded")
        return cls._public_id_encoder.decode(public_id)


# ── ID Modes ──────────────────────────────────────────────────────────────

_ID_MODES: Final[frozenset[IDMode]] = frozenset(
    {IDMode.RAW, IDMode.ENCODED, IDMode.SIGNED, IDMode.RANDOM}
)


@dataclass(slots=True)
class KeySlot:
    """HMAC key with optional PK offset and custom epoch for signed ID mode.

    - offset: added to PK before encoding, subtracted after decoding.
    - epoch: custom Unix timestamp used as base for time-window calculations.
      Timestamps in time-windowed IDs are stored relative to this epoch,
      making them compact and harder to reverse-engineer.

    A model declares no KeySlot of its own: its keys are derived from the
    ``PUBLIC_ID_SECRETS`` / ``SECRET_KEY`` settings (see :func:`derive_id_key`).
    A KeySlot built by hand is for a tool or a test that owns its key.

    ``key_bytes`` is the key as the HMAC helpers take it, encoded and pinned
    once here rather than on every signature.

    Usage:
        KeySlot(key, offset=50_000, epoch=1704240000)
        # epoch = Jan 3, 2024 00:00 UTC
        # PK=1 → encode(50001) → sign → "Kx7mP3q.a3f8c2d1"
    """

    key: str
    offset: int = 0
    epoch: int = 0  # Custom epoch as Unix timestamp (0 = standard Unix epoch)
    key_bytes: bytes = field(default=b"", init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        self.key_bytes = signing_key(self.key)


def _normalize_hmac_keys(keys: list[str | KeySlot]) -> list[KeySlot]:
    """Convert a list of strings or KeySlots to a list of KeySlots."""
    result: list[KeySlot] = []
    for item in keys:
        if isinstance(item, KeySlot):
            result.append(item)
        elif isinstance(item, str):
            result.append(KeySlot(key=item, offset=0))
        else:
            raise ValueError(
                f"hmac_keys items must be str or KeySlot, got {type(item).__name__}"
            )
    return result


# ── Keys from settings ─────────────────────────────────────────────────────
#
# A signed id's HMAC key is what makes it unforgeable, so it is a SECRET, and a
# secret committed in a model's source is one every reader of the repository
# holds: they can mint a valid id for any row of that model. So a model names
# no key. Its keys are derived from the deployment's secrets — PUBLIC_ID_SECRETS,
# newest first, else SECRET_KEY — and from the model's table, so one secret
# never signs two models' ids alike and rotating a secret is a settings change:
# prepend the new one, and ids signed under the old one keep decoding for as
# long as it stays in the list.

#: The label the derivation binds every key to, so a key derived here can
#: never equal one derived from the same secret for any other purpose.
_DERIVATION_LABEL: Final[str] = "hyperdjango.public_id.v1"

# The per-process secret a DEBUG process with no configured secret signs
# with, minted once. Ids signed with it do not survive a restart — which is
# the honest behaviour for a development server nobody gave a secret.
_ephemeral_secret: str | None = None
_SECRET_LOCK: Final[threading.Lock] = threading.Lock()
# Orders the one-time derivation of a manager's slots. Separate from the
# secret lock, which the derivation takes inside it.
_DERIVE_LOCK: Final[threading.Lock] = threading.Lock()


def derive_id_key(secret: str, table_name: str) -> str:
    """The HMAC key a model's signed ids use under ``secret``.

    HMAC-SHA256 of the table under the secret — an HKDF extract with the table
    as the context — through the platform's one HMAC helper. Hex, so it is a
    key string like any other.
    """
    return hmac_sha256_hex(
        signing_key(secret), f"{_DERIVATION_LABEL}:{table_name}".encode()
    )


def public_id_secrets() -> list[str]:
    """The secrets signed-id keys derive from, newest first.

    ``PUBLIC_ID_SECRETS`` when set, else ``SECRET_KEY``. Outside DEBUG every
    secret must be a usable signing key (the platform's one rule,
    :func:`~hyperdjango.conf.secret_key_refusal`), and having none is refused
    by name: a production process never signs ids with a key nobody chose.
    A DEBUG process with none signs with a per-process secret and says so.
    """
    global _ephemeral_secret
    configured = [s for s in get_setting("PUBLIC_ID_SECRETS") if s]
    if not configured:
        secret_key = get_setting("SECRET_KEY")
        if secret_key:
            configured = [secret_key]
    debug = bool(get_setting("DEBUG"))
    if configured:
        if not debug:
            for position, secret in enumerate(configured):
                refusal = secret_key_refusal(secret)
                if refusal is not None:
                    source = (
                        f"PUBLIC_ID_SECRETS[{position}]"
                        if get_setting("PUBLIC_ID_SECRETS")
                        else "SECRET_KEY"
                    )
                    raise SettingNotConfigured(
                        f"{source} is {refusal}; signed public ids derive "
                        f"their keys from it and refuse to sign with a weak one."
                    )
        return configured
    if not debug:
        raise SettingNotConfigured(
            "Signed public ids (IDMixin, IDMode.SIGNED) need a secret: set "
            "SECRET_KEY, or PUBLIC_ID_SECRETS (newest first) to rotate. "
            "Refusing to sign ids with a key nobody configured."
        )
    with _SECRET_LOCK:
        if _ephemeral_secret is None:
            _ephemeral_secret = immortal(token_urlsafe(32))
            logger.warning(
                "Signed public ids are using a per-process secret: set "
                "SECRET_KEY or PUBLIC_ID_SECRETS so ids survive a restart."
            )
        return [_ephemeral_secret]


@dataclass(slots=True)
class IDConfig:
    """Configuration for a model's external ID representation.

    Modes:
      raw     — integer PK exposed directly (internal APIs only)
      encoded — bijection encoding (reversible, no HMAC)
      signed  — bijection + HMAC signature (unforgeable, anti-enumeration)
      random  — random opaque string stored in extra DB column
    """

    mode: IDMode = IDMode.SIGNED
    alphabet: str = ""  # Required for encoded/signed modes
    hmac_keys: list[KeySlot] = field(
        default_factory=list
    )  # For signed mode, newest first; accepts str or KeySlot

    def __post_init__(self) -> None:
        # Auto-normalize string keys to KeySlot for convenience.
        # IDConfig is a non-frozen slots dataclass — direct assignment is correct.
        if self.hmac_keys and isinstance(self.hmac_keys[0], str):
            self.hmac_keys = _normalize_hmac_keys(self.hmac_keys)

    signature_bytes: int = 8  # HMAC truncation (8 bytes = 16 hex chars)
    include_user: bool = False  # Per-user signing
    separator: str = "."  # Between encoded value and signature
    table_name: str = ""  # Auto-set from model, used in HMAC input
    # Encoded mode: added to every pk. Signed mode with derived keys: the
    # offset every derived slot carries (an explicit KeySlot carries its own).
    offset: int = 0
    # Signed mode with derived keys: the time-window epoch every derived slot
    # carries.
    epoch: int = 0
    # Signed mode: the HMAC keys come from the settings (PUBLIC_ID_SECRETS,
    # else SECRET_KEY), one per secret, derived for this table on first use.
    # What a model gets when it declares no hmac_keys.
    derive_keys: bool = False
    # For random mode only:
    entropy_bytes: int = 10
    strategy: IDStrategy = IDStrategy.RANDOM


#: The slot holding the calling thread's encode caches, one entry per
#: IDManager it has encoded with. One slot for the module, not one per
#: manager: the native array is 64 entries wide and a program may have a
#: manager per model, so the per-manager split lives inside the thread's own
#: dict rather than in the array.
_ENCODE_CACHE_SLOT: Final[int] = thread_slot("public_id.encode_caches")

#: How many managers one thread keeps caches for. Reached only by a program
#: that builds managers past the one-per-model shape (a test suite, mostly);
#: the oldest is dropped, which costs that manager its memoization on that
#: thread and nothing else.
_MAX_MANAGERS_PER_THREAD: Final[int] = 64

# Manager identity for the per-thread tables. `id()` is not usable: a manager
# that is collected frees its address for the next one, and a thread holding
# the old entry would then serve one manager's ids from another's cache. The
# counter is taken under a lock because construction is not a hot path and a
# duplicate key here would be exactly that confusion.
_CACHE_KEY_LOCK: Final[threading.Lock] = threading.Lock()
_next_cache_key: int = 0


def _pin_slots(slots: list[KeySlot]) -> None:
    """Pin a manager's key slots and what the signing path reads off them."""
    for key_slot in slots:
        immortal(key_slot)
        immortal(key_slot.key)
        immortal(key_slot.key_bytes)
        immortal(key_slot.offset)


def _allocate_cache_key() -> int:
    """Return an identity for one IDManager's per-thread caches."""
    global _next_cache_key
    with _CACHE_KEY_LOCK:
        key = _next_cache_key
        _next_cache_key = key + 1
    return key


@dataclass(slots=True)
class IDManager:
    """Encode, decode, sign, and verify external IDs for a model.

    Thread-safe: the config is effectively immutable and the memoization cache
    is owned by the calling thread, so no two threads touch one another's
    entries and nothing on the encode path is shared or locked.

    Performance: `encode(pk)` for SIGNED mode without user_id or time window
    is memoized per thread. HMAC-SHA256 is ~0.7μs per call and profile data
    showed 37 encode calls per request on list endpoints — the cache makes
    repeated encodes of the same pk O(1) dict lookups.

    The cache lives in a native thread slot (`hyperdjango.threadstate`), not on
    this object: a process-wide `OrderedDict` needs a lock to survive
    free-threaded eviction, and that lock — taken on the HIT as well as the
    miss — measured the encode going BACKWARDS with thread count, 2.6 M/s on
    one thread to 1.0 M/s on twenty-four. Memory is bounded by
    (live threads) × (managers a thread encodes with, at most
    ``_MAX_MANAGERS_PER_THREAD``) × ``_encode_cache_max`` entries.
    """

    config: IDConfig
    _encoder: BaseEncoder | None = field(default=None, repr=False)
    _encode_cache_max: int = field(default=4096, repr=False)
    #: This manager's key into each thread's table of caches. Assigned once at
    #: construction and never reused, so one manager's ids can never be served
    #: out of another's cache.
    _cache_key: int = field(default_factory=_allocate_cache_key, repr=False)

    def __post_init__(self) -> None:
        if self.config.mode in _ENCODING_MODES:
            if not self.config.alphabet:
                raise ValueError(
                    f"IDConfig.alphabet is required for mode '{self.config.mode}'. "
                    f"Generate one with: from hyperdjango.public_id import generate_alphabet; "
                    f"print(generate_alphabet())"
                )
            # BaseEncoder validates: min length, no duplicates, string type.
            # IDManager is a non-frozen slots dataclass — direct assignment is correct.
            self._encoder = BaseEncoder(self.config.alphabet)
            immortal(self._encoder)
            immortal(self.config.alphabet)
        # A manager belongs to a model and lives as long as the program does,
        # so everything `encode` reaches through it is pinned here: the config
        # object itself (read on every call before anything else), the key
        # records and the list holding them, and this manager's key into each
        # thread's table of caches — an integer large enough to be an ordinary
        # object once a program has built a few hundred managers, and read on
        # every cache lookup. The set this pins is bounded by the number of
        # IDManagers the process constructs, which is one per model with public
        # ids; a program that builds them in a loop pins a handful of small
        # objects per manager and never frees them, which is the bargain
        # everywhere in this platform that pins.
        immortal(self)
        immortal(self.config)
        immortal(self.config.hmac_keys)
        immortal(self._cache_key)
        immortal(self.config.separator)
        immortal(self.config.table_name)
        _pin_slots(self.config.hmac_keys)

    def _signing_slots(self) -> list[KeySlot]:
        """The key slots, newest first — derived from the settings on first use
        when the model declared none.

        Read on an encode MISS and on every decode, never on the memoized hit.
        The derived list is built whole and published with one reference store,
        so a racing reader sees no list or the complete one, never a partial
        rotation.
        """
        slots = self.config.hmac_keys
        if slots:
            return slots
        if not self.config.derive_keys:
            raise ValueError("No HMAC keys configured for signed mode")
        with _DERIVE_LOCK:
            slots = self.config.hmac_keys
            if slots:
                return slots
            table = self.config.table_name
            derived = [
                KeySlot(
                    key=derive_id_key(secret, table),
                    offset=self.config.offset,
                    epoch=self.config.epoch,
                )
                for secret in public_id_secrets()
            ]
            _pin_slots(derived)
            self.config.hmac_keys = immortal(derived)
            return derived

    def _thread_cache(self) -> BoundedMap[int, str]:
        """The calling thread's encode cache for this manager, created on demand.

        The thread's table of caches lives in a native thread slot, so the only
        shared thing on the path is the slot index — a small int. Every dict
        from here down belongs to one thread and is never handed to another.
        """
        tables: BoundedMap[int, BoundedMap[int, str]] | None = _tls_get(
            _ENCODE_CACHE_SLOT
        )
        if tables is None:
            tables = BoundedMap(_MAX_MANAGERS_PER_THREAD)
            _tls_set(_ENCODE_CACHE_SLOT, tables)
        cache = tables.get(self._cache_key)
        if cache is None:
            # Both maps hold themselves to their bounds (FIFO): the oldest
            # manager's table, then the oldest pk.
            cache = BoundedMap(self._encode_cache_max)
            tables[self._cache_key] = cache
        return cache

    def thread_encode_cache(self) -> BoundedMap[int, str]:
        """This thread's memoized encodes for this manager. Live, not a copy.

        For diagnosis and for tests that want to see what a thread cached;
        clearing it is legal and costs the next encode of each pk one HMAC.
        Another thread's entries are not reachable from here, by design.
        """
        return self._thread_cache()

    def encode(
        self,
        pk: int,
        *,
        user_id: int | str | None = None,
        valid_after: datetime | None = None,
        valid_until: datetime | None = None,
    ) -> str:
        """Convert internal PK to external ID string.

        For signed mode: applies KeySlot offset from newest key (index 0).
        For encoded mode: applies IDConfig.offset.

        Time-windowed IDs (signed mode only):
            valid_after: earliest datetime this ID is valid (None = no start limit)
            valid_until: latest datetime this ID is valid (None = no end limit)
            Produces 3-part ID: {encoded_pk}.{time_window}.{hmac}

        Fast path: when user_id, valid_after, and valid_until are all None
        (the common case on list/detail pages), the result is a pure function
        of pk and is memoized in the calling thread's own cache.
        """
        # A primary key is an int. A bool, a float or a Decimal would encode
        # as the int it equals and decode as that int — a different value of
        # a different type — so it is refused. One exact type check.
        if type(pk) is not int:
            raise TypeError(
                f"IDManager.encode takes an int pk, not {type(pk).__name__}"
            )
        mode = self.config.mode
        if mode == IDMode.RAW:
            return str(pk)
        if mode == IDMode.ENCODED:
            return self._encoder.encode(pk + self.config.offset)
        if mode == IDMode.SIGNED:
            # Fast path: memoized SIGNED encode for the common case.
            # User-specific or time-windowed IDs skip the cache.
            is_common_case = (
                user_id is None and valid_after is None and valid_until is None
            )
            cache: BoundedMap[int, str] | None = None
            if is_common_case:
                # The thread's table is reached inline rather than through
                # `self._thread_cache()`: taking a method off `self` builds a
                # bound method, and building one writes the manager's own
                # reference count — which every thread shares, because an
                # application has one manager per model. That single write was
                # the last thing keeping this path off the machine's control
                # curve (3.8 M/s shared against 9.1 M/s with a manager per
                # thread, on eight threads). The two branches that have to
                # build something delegate to the method, which is where the
                # bound on the table's size lives.
                tables: BoundedMap[int, BoundedMap[int, str]] | None = _tls_get(
                    _ENCODE_CACHE_SLOT
                )
                if tables is None:
                    cache = self._thread_cache()
                else:
                    cache = tables.get(self._cache_key)
                    if cache is None:
                        cache = self._thread_cache()
                    else:
                        cached = cache.get(pk)
                        if cached is not None:
                            return cached

            slot = self._signing_slots()[0]
            offset_pk = pk + slot.offset
            encoded = self._encoder.encode(offset_pk)

            # Build time window segment (empty string if no window)
            window = self._encode_time_window(slot, valid_after, valid_until)

            # HMAC covers encoded PK + time window
            hmac_input = (
                encoded if not window else f"{encoded}{self.config.separator}{window}"
            )
            signature = self._sign(hmac_input, user_id=user_id)

            if window:
                result_windowed = (
                    f"{encoded}{self.config.separator}{window}"
                    f"{self.config.separator}{signature}"
                )
                return result_windowed
            result = f"{encoded}{self.config.separator}{signature}"
            # Populate this thread's cache for future encode(pk) calls. The
            # map evicts its oldest entry past the bound. No lock: the map
            # belongs to the calling thread and no other thread can reach it.
            if cache is not None:
                cache[pk] = result
            return result
        raise ValueError(
            "IDManager.encode() not applicable for 'random' mode — use the stored public_id"
        )

    def _encode_time_window(
        self,
        slot: KeySlot,
        valid_after: datetime | None,
        valid_until: datetime | None,
    ) -> str:
        """Encode a time window as compact '{start}-{end}' string relative to slot epoch.

        Returns empty string if no time window specified.
        Uses "0" for open-ended sides.
        """
        if valid_after is None and valid_until is None:
            return ""

        epoch = slot.epoch
        if valid_after is not None:
            ts = int(valid_after.timestamp()) - epoch
            start_enc = self._encoder.encode(max(0, ts))
        else:
            start_enc = "0"

        if valid_until is not None:
            ts = int(valid_until.timestamp()) - epoch
            end_enc = self._encoder.encode(max(0, ts))
        else:
            end_enc = "0"

        return f"{start_enc}-{end_enc}"

    def decode(self, external_id: str, *, user_id: int | str | None = None) -> int:
        """Convert external ID back to internal PK. Raises ValueError if invalid.

        For signed mode: subtracts the matching KeySlot's offset.
        For encoded mode: subtracts IDConfig.offset.
        """
        mode = self.config.mode
        if mode == IDMode.RAW:
            return int(external_id)
        if mode == IDMode.ENCODED:
            return self._encoder.decode(external_id) - self.config.offset
        if mode == IDMode.SIGNED:
            return self._decode_signed(external_id, user_id=user_id)
        raise ValueError(
            "IDManager.decode() not applicable for 'random' mode — query by public_id directly"
        )

    def verify(self, external_id: str, *, user_id: int | str | None = None) -> bool:
        """Check if external ID has a valid signature (signed mode only)."""
        if self.config.mode != IDMode.SIGNED:
            return True  # Non-signed modes don't need verification
        try:
            self._decode_signed(external_id, user_id=user_id)
            return True
        except ValueError:
            return False

    def _decode_signed(
        self, external_id: str, *, user_id: int | str | None = None
    ) -> int:
        """Decode and verify a signed external ID. Try each key in rotation.

        Handles two formats:
          2-part: {encoded_pk}.{hmac}           — no time window
          3-part: {encoded_pk}.{window}.{hmac}  — with time window
        """
        sep = self.config.separator
        parts = external_id.split(sep)

        if len(parts) == 2:
            # No time window: {encoded_pk}.{hmac}
            encoded_pk_part = parts[0]
            window_part = ""
            signature_part = parts[1]
            hmac_input = encoded_pk_part
        elif len(parts) == 3:
            # Time window: {encoded_pk}.{window}.{hmac}
            encoded_pk_part = parts[0]
            window_part = parts[1]
            signature_part = parts[2]
            hmac_input = f"{encoded_pk_part}{sep}{window_part}"
        else:
            raise ValueError("Invalid signed ID: unexpected format")

        if not encoded_pk_part or not signature_part:
            raise ValueError("Invalid signed ID: empty parts")

        # Try each KeySlot in rotation order
        for slot in self._signing_slots():
            expected = self._compute_hmac(slot.key_bytes, hmac_input, user_id=user_id)
            if hmac.compare_digest(expected, signature_part):
                # Signature valid — check time window if present
                if window_part:
                    self._validate_time_window(slot, window_part)
                # Decode PK and subtract offset
                raw_pk = self._encoder.decode(encoded_pk_part)
                return raw_pk - slot.offset

        raise ValueError("Invalid signed ID: signature verification failed")

    def _validate_time_window(self, slot: KeySlot, window_part: str) -> None:
        """Validate that the current time is within the encoded time window.

        Raises ValueError if outside the window.
        """
        if "-" not in window_part:
            raise ValueError("Invalid time window format")

        dash_pos = window_part.index("-")
        start_enc = window_part[:dash_pos]
        end_enc = window_part[dash_pos + 1 :]

        now = int(unix_time())
        epoch = slot.epoch

        # Decode start timestamp (relative to epoch)
        if start_enc != "0":
            start_offset = self._encoder.decode(start_enc)
            start_ts = start_offset + epoch
            if now < start_ts:
                raise ValueError("ID not yet valid")

        # Decode end timestamp (relative to epoch)
        if end_enc != "0":
            end_offset = self._encoder.decode(end_enc)
            end_ts = end_offset + epoch
            if now > end_ts:
                raise ValueError("ID has expired")

    def _sign(self, encoded_value: str, *, user_id: int | str | None = None) -> str:
        """Compute HMAC signature for an encoded value. Always uses newest key (index 0)."""
        return self._compute_hmac(
            self._signing_slots()[0].key_bytes, encoded_value, user_id=user_id
        )

    def _compute_hmac(
        self, key: bytes, encoded_value: str, *, user_id: int | str | None = None
    ) -> str:
        """Compute truncated HMAC-SHA256 hex digest.

        Routes through the central `hmac_sha256_bytes_truncated` helper in
        `hyperdjango.native._crypto` which uses `hmac.digest()` fast path
        (OpenSSL HMAC + hardware SHA-NI/NEON). Single source of truth for
        all HMAC-SHA256 across the platform.
        """
        # Build HMAC message: "table_name:encoded_value" or "table_name:encoded_value:user_id"
        message = f"{self.config.table_name}:{encoded_value}"
        if self.config.include_user:
            if user_id is None:
                raise ValueError("user_id required for per-user signed IDs")
            message = f"{message}:{user_id}"

        # Truncate bytes first, then hex — avoids encoding 32 bytes when we
        # only need `signature_bytes` (default 8 = 16 hex chars).
        digest_bytes = hmac_sha256_bytes_truncated(
            key,
            message.encode("utf-8"),
            self.config.signature_bytes,
        )
        return digest_bytes.hex()

    def generate_random(self) -> str:
        """Generate a random public_id (for 'random' mode only)."""
        if self.config.strategy == IDStrategy.UUID7:
            return str(uuid.uuid7())
        return self._encoder.encode_random(self.config.entropy_bytes)


class IDMixin:
    """Model mixin for automatic external ID management.

    Usage:
        class Post(IDMixin, Model):
            class IDConfig:
                mode = IDMode.SIGNED
                alphabet = "W9gx3PJhF7Xc5MrQfp2vRV8mGCwq6j4"
                offset = 3000          # optional: added to every pk
                table_name = "posts"   # auto-detected from Meta.table if empty

    A signed model names no key. Its HMAC keys are derived, on first use, from
    ``PUBLIC_ID_SECRETS`` (newest first; rotation keeps every listed secret
    decoding) or else ``SECRET_KEY``, per table — see :func:`public_id_secrets`.
    A key written into a model is a key everyone who reads the source holds,
    and ``scripts/test_public_id_keys_from_settings.py`` refuses one anywhere
    in ``hyperdjango/`` or ``services/``. ``hmac_keys`` remains for code that
    owns its key outright (a test, a tool).
    """

    # Class-level IDManager, set by __init_subclass__
    _id_manager: ClassVar[IDManager]

    def __init_subclass__(cls, **kwargs) -> None:
        super().__init_subclass__(**kwargs)
        # Look for IDConfig inner class — access cls.__dict__ directly
        # (not inherited) to avoid re-processing parent configs
        id_config_cls = cls.__dict__.get("IDConfig")
        if id_config_cls is None:
            return

        # Build IDConfig from inner class attributes
        # We access __dict__ on the inner class because it's a user-defined
        # namespace class (not a dataclass), so direct attribute access is
        # the correct pattern for reading class-level declarations.
        config_dict = id_config_cls.__dict__
        declared_keys = _normalize_hmac_keys(list(config_dict.get("hmac_keys", [])))
        mode = IDMode(config_dict.get("mode", IDMode.SIGNED))
        config = IDConfig(
            mode=mode,
            alphabet=config_dict.get("alphabet", ""),
            hmac_keys=declared_keys,
            signature_bytes=config_dict.get("signature_bytes", 8),
            include_user=config_dict.get("include_user", False),
            separator=config_dict.get("separator", "."),
            table_name=config_dict.get("table_name", ""),
            offset=config_dict.get("offset", 0),
            epoch=config_dict.get("epoch", 0),
            derive_keys=mode == IDMode.SIGNED and not declared_keys,
            entropy_bytes=config_dict.get("entropy_bytes", 10),
            strategy=IDStrategy(config_dict.get("strategy", IDStrategy.RANDOM)),
        )

        # Auto-detect table_name from Meta if not set
        if not config.table_name:
            meta = cls.__dict__.get("Meta")
            if meta and "table" in meta.__dict__:
                config.table_name = meta.__dict__["table"]
            else:
                config.table_name = cls.__name__.lower()

        # Validate
        if config.mode not in _ID_MODES:
            raise ValueError(f"Invalid ID mode: {config.mode}")
        if config.mode in _ENCODING_MODES and not config.alphabet:
            raise ValueError(f"Alphabet required for '{config.mode}' mode")

        cls._id_manager = IDManager(config=config)

    def get_external_id(self, *, user_id: int | str | None = None) -> str:
        """Get the external representation of this object's ID."""
        return self._id_manager.encode(self.id, user_id=user_id)

    @classmethod
    def encode_external_id(cls, pk: int, *, user_id: int | str | None = None) -> str:
        """The external representation of ``pk`` — for a key read without its
        row (a foreign key column, an aggregate), where there is no instance
        to call :meth:`get_external_id` on."""
        return cls._id_manager.encode(pk, user_id=user_id)

    @classmethod
    def decode_external_id(
        cls, external_id: str, *, user_id: int | str | None = None
    ) -> int:
        """Decode an external ID to internal PK."""
        return cls._id_manager.decode(external_id, user_id=user_id)

    @classmethod
    def verify_external_id(
        cls, external_id: str, *, user_id: int | str | None = None
    ) -> bool:
        """Verify an external ID is valid."""
        return cls._id_manager.verify(external_id, user_id=user_id)
