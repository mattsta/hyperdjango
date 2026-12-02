"""
Network types for dhi - Pydantic v2 compatible.

Provides URL, email, IP address, and DSN validation types
matching Pydantic's network type system.

Example:
    from dhi import BaseModel, EmailStr, HttpUrl, IPvAnyAddress

    class Server(BaseModel):
        url: HttpUrl
        admin_email: EmailStr
        ip: IPvAnyAddress
"""

import ipaddress
import re
from typing import Annotated, Any

from hyperdjango._hyperdjango_native import (
    validate_email as _native_validate_email,
)
from hyperdjango.emailaddr import is_valid_email
from hyperdjango.validation.core.validator import ValidationError

# ============================================================
# Internal Validator Classes (used as Annotated metadata)
# ============================================================


class _EmailValidator:
    """Validates email format.

    The rule itself lives in :mod:`hyperdjango.emailaddr`, which is the one
    authority for it. This type used to carry its own copy of the anchored
    regex and then not call it: the check was the native scalar pre-filter
    alone, which tests length, a single "@" and a dot, and no character class
    at all — so a trailing newline, a NUL, a tab, a DEL and a C0 control all
    passed, into a type every model uses.

    The native call stays in front as a cheap reject for the common garbage;
    the shared rule decides.
    """

    def __repr__(self) -> str:
        return "EmailValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        if not _native_validate_email(value) or not is_valid_email(value):
            raise ValidationError(field_name, f"Invalid email address: {value!r}")
        return value


class _NameEmailValidator:
    """Validates 'Display Name <email>' format."""

    # `\Z`, not `$`: `$` also matches immediately before a trailing newline, so
    # a `$`-anchored form accepts "Name <a@b.co>\n" and passes the newline on to
    # whatever builds the header.
    _NAME_EMAIL_REGEX = re.compile(r"^(.+?)\s*<([^>]+)>\Z")

    def __repr__(self) -> str:
        return "NameEmailValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        # Try "Name <email>" format
        match = self._NAME_EMAIL_REGEX.match(value)
        if match:
            email = match.group(2)
            _EmailValidator().validate(email, field_name)
            return value
        # Try plain email format
        _EmailValidator().validate(value, field_name)
        return value


class _UrlValidator:
    """Validates URL format with optional scheme/length constraints."""

    def __init__(
        self,
        allowed_schemes: list[str] | None = None,
        max_length: int | None = None,
        host_required: bool = True,
        default_scheme: str | None = None,
    ):
        self.allowed_schemes = allowed_schemes
        self.max_length = max_length
        self.host_required = host_required
        self.default_scheme = default_scheme
        # Build regex for URL validation
        self._url_regex = re.compile(
            r"^(?:([a-zA-Z][a-zA-Z0-9+.-]*):)?"  # scheme
            r"(?://)?"  # authority indicator
            r"([^/?#]*)"  # authority (host:port)
            r"([^?#]*)"  # path
            r"(?:\?([^#]*))?"  # query
            # ``\Z``, never ``$``: ``$`` also matches before a trailing
            # newline, so "https://host/p\n" would validate here and then be
            # written into a redirect or a link as two lines.
            r"(?:#(.*))?\Z"  # fragment
        )

    def __repr__(self) -> str:
        return f"UrlValidator(allowed_schemes={self.allowed_schemes})"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )

        if self.max_length and len(value) > self.max_length:
            raise ValidationError(
                field_name, f"URL length {len(value)} exceeds maximum {self.max_length}"
            )

        match = self._url_regex.match(value)
        if not match:
            raise ValidationError(field_name, f"Invalid URL: {value!r}")

        scheme = match.group(1)
        authority = match.group(2)

        # Validate scheme
        if self.allowed_schemes:
            if not scheme:
                if self.default_scheme:
                    scheme = self.default_scheme
                else:
                    raise ValidationError(
                        field_name,
                        f"URL must have a scheme from: {self.allowed_schemes}",
                    )
            if scheme.lower() not in [s.lower() for s in self.allowed_schemes]:
                raise ValidationError(
                    field_name,
                    f"URL scheme '{scheme}' not in allowed schemes: {self.allowed_schemes}",
                )

        # Validate host
        if self.host_required and not authority:
            raise ValidationError(field_name, f"URL must have a host: {value!r}")

        return value


class _IPAddressValidator:
    """Validates IPv4 or IPv6 address."""

    def __repr__(self) -> str:
        return "IPAddressValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            ipaddress.ip_address(value)
        except ValueError:
            raise ValidationError(field_name, f"Invalid IP address: {value!r}")
        return value


class _IPInterfaceValidator:
    """Validates IPv4 or IPv6 interface (address/prefix)."""

    def __repr__(self) -> str:
        return "IPInterfaceValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            ipaddress.ip_interface(value)
        except ValueError:
            raise ValidationError(field_name, f"Invalid IP interface: {value!r}")
        return value


class _IPNetworkValidator:
    """Validates IPv4 or IPv6 network (CIDR notation)."""

    def __repr__(self) -> str:
        return "IPNetworkValidator()"

    def validate(self, value: Any, field_name: str = "value") -> str:
        if not isinstance(value, str):
            raise ValidationError(
                field_name, f"Expected str, got {type(value).__name__}"
            )
        try:
            ipaddress.ip_network(value, strict=False)
        except ValueError:
            raise ValidationError(field_name, f"Invalid IP network: {value!r}")
        return value


# ============================================================
# Public Type Aliases - Pydantic v2 compatible
# ============================================================

# Email types
EmailStr = Annotated[str, _EmailValidator()]
NameEmail = Annotated[str, _NameEmailValidator()]

# URL types
AnyUrl = Annotated[str, _UrlValidator(allowed_schemes=None, host_required=False)]
AnyHttpUrl = Annotated[
    str, _UrlValidator(allowed_schemes=["http", "https"], host_required=True)
]
HttpUrl = Annotated[
    str,
    _UrlValidator(
        allowed_schemes=["http", "https"], max_length=2083, host_required=True
    ),
]
FileUrl = Annotated[str, _UrlValidator(allowed_schemes=["file"], host_required=False)]
FtpUrl = Annotated[str, _UrlValidator(allowed_schemes=["ftp"], host_required=True)]
WebsocketUrl = Annotated[
    str,
    _UrlValidator(allowed_schemes=["ws", "wss"], max_length=2083, host_required=True),
]
AnyWebsocketUrl = Annotated[
    str, _UrlValidator(allowed_schemes=["ws", "wss"], host_required=True)
]

# DSN types (Database connection strings)
PostgresDsn = Annotated[
    str,
    _UrlValidator(
        # The schemes the platform's one locator parser (zig/src/dsn.zig)
        # reads. A `postgresql+<driver>` scheme names a third-party driver's
        # dialect; no DSN the platform connects with carries one.
        allowed_schemes=["postgres", "postgresql"],
        host_required=True,
    ),
]
# IP Address types
IPvAnyAddress = Annotated[str, _IPAddressValidator()]
IPvAnyInterface = Annotated[str, _IPInterfaceValidator()]
IPvAnyNetwork = Annotated[str, _IPNetworkValidator()]

__all__ = [
    # Email
    "EmailStr",
    "NameEmail",
    # URLs
    "AnyUrl",
    "AnyHttpUrl",
    "HttpUrl",
    "FileUrl",
    "FtpUrl",
    "WebsocketUrl",
    "AnyWebsocketUrl",
    # DSNs
    "PostgresDsn",
    # IP
    "IPvAnyAddress",
    "IPvAnyInterface",
    "IPvAnyNetwork",
]
