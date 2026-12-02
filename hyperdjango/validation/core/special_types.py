"""
Special types for dhi - Pydantic v2 compatible.

Provides UUID, Path, Base64, Json, ByteSize, and other specialized
validation types matching Pydantic's type system.

Example:
    from dhi import BaseModel, UUID4, FilePath, Json, Base64Str

    class Document(BaseModel):
        id: UUID4
        path: FilePath
        metadata: Json
        encoded: Base64Str
"""

import base64
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any

from hyperdjango.appload import BadImportPath, load_object
from hyperdjango.native import fast_json_loads
from hyperdjango.units import ByteSizeError, format_byte_size, parse_byte_size
from hyperdjango.validation.core.validator import ValidationError

# ============================================================
# UUID Validators
# ============================================================


@dataclass(slots=True)
class _UUIDVersionValidator:
    """Validates UUID version."""

    version: int

    def validate(self, value: Any, field_name: str = "value") -> uuid.UUID:
        if isinstance(value, str):
            try:
                value = uuid.UUID(value)
            except ValueError:
                raise ValidationError(field_name, f"Invalid UUID string: {value!r}")
        if not isinstance(value, uuid.UUID):
            raise ValidationError(
                field_name, f"Expected UUID, got {type(value).__name__}"
            )
        if value.version != self.version:
            raise ValidationError(
                field_name,
                f"Expected UUID version {self.version}, got version {value.version}",
            )
        return value


class _UUIDValidator:
    """Validates any UUID (no version constraint)."""

    def __repr__(self) -> str:
        return "UUIDValidator()"

    def validate(self, value: Any, field_name: str = "value") -> uuid.UUID:
        if isinstance(value, str):
            try:
                value = uuid.UUID(value)
            except ValueError:
                raise ValidationError(field_name, f"Invalid UUID string: {value!r}")
        if not isinstance(value, uuid.UUID):
            raise ValidationError(
                field_name, f"Expected UUID, got {type(value).__name__}"
            )
        return value


# ============================================================
# Path Validators
# ============================================================


class _FilePathValidator:
    """Validates that a path points to an existing file."""

    def __repr__(self) -> str:
        return "FilePathValidator()"

    def validate(self, value: Any, field_name: str = "value") -> Path:
        if isinstance(value, str):
            value = Path(value)
        if not isinstance(value, Path):
            raise ValidationError(
                field_name, f"Expected path, got {type(value).__name__}"
            )
        if not value.exists():
            raise ValidationError(field_name, f"Path does not exist: {value}")
        if not value.is_file():
            raise ValidationError(field_name, f"Path is not a file: {value}")
        return value


class _DirectoryPathValidator:
    """Validates that a path points to an existing directory."""

    def __repr__(self) -> str:
        return "DirectoryPathValidator()"

    def validate(self, value: Any, field_name: str = "value") -> Path:
        if isinstance(value, str):
            value = Path(value)
        if not isinstance(value, Path):
            raise ValidationError(
                field_name, f"Expected path, got {type(value).__name__}"
            )
        if not value.exists():
            raise ValidationError(field_name, f"Path does not exist: {value}")
        if not value.is_dir():
            raise ValidationError(field_name, f"Path is not a directory: {value}")
        return value


class _NewPathValidator:
    """Validates that a path does NOT already exist (for new file/dir creation)."""

    def __repr__(self) -> str:
        return "NewPathValidator()"

    def validate(self, value: Any, field_name: str = "value") -> Path:
        if isinstance(value, str):
            value = Path(value)
        if not isinstance(value, Path):
            raise ValidationError(
                field_name, f"Expected path, got {type(value).__name__}"
            )
        if value.exists():
            raise ValidationError(field_name, f"Path already exists: {value}")
        # Parent directory should exist
        if not value.parent.exists():
            raise ValidationError(
                field_name, f"Parent directory does not exist: {value.parent}"
            )
        return value


# ============================================================
# Base64 Validators
# ============================================================


class _Base64BytesValidator:
    """Validates and decodes base64-encoded bytes."""

    def __repr__(self) -> str:
        return "Base64BytesValidator()"

    def validate(self, value: Any, field_name: str = "value") -> bytes:
        if isinstance(value, bytes):
            data = value
        elif isinstance(value, str):
            data = value.encode("ascii")
        else:
            raise ValidationError(
                field_name, f"Expected str or bytes, got {type(value).__name__}"
            )
        try:
            return base64.b64decode(data, validate=True)
        except Exception:
            raise ValidationError(field_name, "Invalid base64 encoding")


class _Base64StrValidator:
    """Validates and decodes base64-encoded string."""

    def __repr__(self) -> str:
        return "Base64StrValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            decoded = base64.b64decode(value.encode("ascii"), validate=True)
            return decoded.decode("utf-8")
        except Exception:
            raise ValidationError(field_name, "Invalid base64 encoding")


class _Base64UrlBytesValidator:
    """Validates and decodes URL-safe base64-encoded bytes."""

    def __repr__(self) -> str:
        return "Base64UrlBytesValidator()"

    def validate(self, value: Any, field_name: str = "value") -> bytes:
        if isinstance(value, bytes):
            data = value
        elif isinstance(value, str):
            data = value.encode("ascii")
        else:
            raise ValidationError(
                field_name, f"Expected str or bytes, got {type(value).__name__}"
            )
        try:
            # Add padding if needed
            padding = 4 - len(data) % 4
            if padding != 4:
                data += (
                    b"=" * padding
                    if isinstance(data, bytes)
                    else ("=" * padding).encode()
                )
            return base64.urlsafe_b64decode(data)
        except Exception:
            raise ValidationError(field_name, "Invalid URL-safe base64 encoding")


class _Base64UrlStrValidator:
    """Validates and decodes URL-safe base64-encoded string."""

    def __repr__(self) -> str:
        return "Base64UrlStrValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            # Add padding if needed
            padding = 4 - len(value) % 4
            if padding != 4:
                value += "=" * padding
            decoded = base64.urlsafe_b64decode(value.encode("ascii"))
            return decoded.decode("utf-8")
        except Exception:
            raise ValidationError(field_name, "Invalid URL-safe base64 encoding")


# ============================================================
# Json Validator
# ============================================================


class _JsonValidator:
    """Validates that a string is valid JSON and parses it."""

    def __repr__(self) -> str:
        return "JsonValidator()"

    def validate(self, value: Any, field_name: str = "value") -> Any:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            return fast_json_loads(value)
        except ValueError as e:
            raise ValidationError(field_name, f"Invalid JSON: {e}")


# ============================================================
# ImportString Validator
# ============================================================


class _ImportStringValidator:
    """Validates that a string names an importable object and imports it, by
    the platform's one object-path loader (:func:`hyperdjango.appload.
    load_object`: ``module.attribute``, ``module:attribute`` or a module)."""

    def __repr__(self) -> str:
        return "ImportStringValidator()"

    def validate(self, value: Any, field_name: str = "value") -> Any:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            return load_object(value)
        except (ImportError, AttributeError, BadImportPath) as e:
            raise ValidationError(field_name, f"Cannot import '{value}': {e}")


# ============================================================
# ByteSize
# ============================================================


class ByteSize(int):
    """Represents a size in bytes with human-readable parsing.

    Parses through :func:`hyperdjango.units.parse_byte_size`, the platform's
    one byte-size grammar: ``'2.5 MB'`` is 2,500,000 and ``'1GiB'`` is
    1,073,741,824 (SI prefixes decimal, IEC binary, any case); trailing text,
    an unknown unit and a fraction of a byte are refused, never truncated.
    """

    def __new__(cls, value: Any) -> ByteSize:
        if isinstance(value, int) and not isinstance(value, bool):
            return super().__new__(cls, value)
        if isinstance(value, float) and value.is_integer():
            return super().__new__(cls, int(value))
        if isinstance(value, str):
            try:
                return super().__new__(cls, parse_byte_size(value))
            except ByteSizeError as exc:
                raise ValidationError("value", str(exc)) from None
        raise ValidationError(
            "value",
            f"Expected a whole number of bytes or a size string, got {value!r}"[:120],
        )

    def human_readable(self, decimal: bool = False) -> str:
        """The size for a person (:func:`hyperdjango.units.format_byte_size`):
        IEC binary units by default, SI decimal with ``decimal=True``."""
        return format_byte_size(int(self), binary=not decimal)


# ============================================================
# Public Type Aliases
# ============================================================

# UUID types
UUID1 = Annotated[uuid.UUID, _UUIDVersionValidator(1)]
UUID3 = Annotated[uuid.UUID, _UUIDVersionValidator(3)]
UUID4 = Annotated[uuid.UUID, _UUIDVersionValidator(4)]
UUID5 = Annotated[uuid.UUID, _UUIDVersionValidator(5)]

# Path types
FilePath = Annotated[Path, _FilePathValidator()]
DirectoryPath = Annotated[Path, _DirectoryPathValidator()]
NewPath = Annotated[Path, _NewPathValidator()]

# Base64 types
Base64Bytes = Annotated[bytes, _Base64BytesValidator()]
Base64Str = Annotated[str, _Base64StrValidator()]
Base64UrlBytes = Annotated[bytes, _Base64UrlBytesValidator()]
Base64UrlStr = Annotated[str, _Base64UrlStrValidator()]

# Json type
Json = Annotated[str, _JsonValidator()]

# ImportString type
ImportString = Annotated[str, _ImportStringValidator()]

__all__ = [
    # UUID
    "UUID1",
    "UUID3",
    "UUID4",
    "UUID5",
    # Path
    "FilePath",
    "DirectoryPath",
    "NewPath",
    # Base64
    "Base64Bytes",
    "Base64Str",
    "Base64UrlBytes",
    "Base64UrlStr",
    # Others
    "Json",
    "ImportString",
    "ByteSize",
    # Secret (re-exported)
    "SecretStr",
    "SecretBytes",
]
