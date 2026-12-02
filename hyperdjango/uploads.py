"""Upload policy: what a file upload may be, how it is stored, how it is served.

An uploaded file carries three things a client chose: its name, its declared
``Content-Type`` and its bytes. Each application used to decide for itself
which of them to trust. Two services each carried an extension allowlist, a
size check and a ``split("/")[-1]`` name cleaner; one stored the declared type
and served it back, so a ``notes.txt`` part declared ``text/html`` came back as
a page on the application's own origin and ran its script in the session of
whoever opened it. An extension allowlist cannot prevent that: the extension
was fine, the stored type was the attacker's.

:class:`UploadPolicy` states the whole rule in one declared value:

* ``types`` — the extensions an upload may have and, for each, the type it is
  stored and served as. The type comes from this table, never from the
  client. Where the type has a known file signature (PNG, JPEG, GIF, WebP, BMP,
  PDF, ZIP and the formats built on it, the legacy Office container), the
  upload's first bytes must carry it, so a script named ``photo.png`` is
  refused rather than stored as an image.
* ``max_file_bytes``, ``max_files``, ``max_total_bytes`` — every upload is
  bounded; there is no unlimited default.
* ``inline_types`` — the types served for display in place. Only raster
  images may be (:data:`INLINE_SAFE_TYPES`); everything else is a download.

:meth:`UploadPolicy.accept` checks one upload and returns an
:class:`AcceptedUpload` (the cleaned name and the policy's type);
``forms.FileField(policy=)`` / ``MultipleFileField(policy=)`` apply the same
policy to a form. :func:`serve_upload` answers a download of a stored upload:
the stored type when the policy issues it (else ``application/octet-stream``),
``X-Content-Type-Options: nosniff``, a sandboxing Content-Security-Policy, and
``Content-Disposition: attachment`` — ``inline`` only for an inline-safe image.

Usage:
    DOCUMENTS = UploadPolicy(
        types={"pdf": "application/pdf", "txt": "text/plain; charset=utf-8"},
        max_file_bytes=10 * 1024 * 1024,
    )

    accepted = DOCUMENTS.accept(uploaded)       # UploadRefused → 400
    key = await storage.save(accepted.name, accepted.data)
    ...
    return await serve_upload(storage, key, filename=row.name,
                              content_type=row.content_type, policy=DOCUMENTS)
"""

import re
import unicodedata
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import object_setattr
from hyperdjango.immortal_compat import immortal
from hyperdjango.request import UploadedFile
from hyperdjango.response import (
    Response,
    content_disposition_attachment,
    content_disposition_inline,
)

if TYPE_CHECKING:
    # Named in an annotation only: the storage module reaches the model layer
    # (through the security log), and the model layer imports this module for
    # the policy its file columns hold uploads to.
    from hyperdjango.storage import Storage

#: The type a download is served as when its stored type is not one the policy
#: issues: bytes a browser will neither render nor sniff.
OPAQUE_TYPE = "application/octet-stream"

#: The only types a policy may serve inline. A raster image cannot carry
#: script; SVG, HTML, XML and PDF can, and are always downloads.
INLINE_SAFE_TYPES: frozenset[str] = frozenset(
    {"image/png", "image/jpeg", "image/gif", "image/webp"}
)

#: A download's Content-Security-Policy: nothing it names may load, and a
#: browser that renders it anyway renders it in a unique origin with no script.
UPLOAD_CSP = "default-src 'none'; img-src 'self'; sandbox"

#: Longest stored name, in characters. The extension is kept whole; the stem
#: is cut to fit.
MAX_NAME_LENGTH = 200

#: How much of a client's file name is read: the tail that can hold the kept
#: name, with room for the control characters cleaning drops.
_NAME_SCAN = 4 * MAX_NAME_LENGTH

#: Longest extension a policy may declare.
MAX_EXTENSION_LENGTH = 16

#: Largest single-file bound a policy may declare (4 GiB). A policy is a
#: declared value, so a bound past any real upload is a typo, not a choice.
MAX_POLICY_BYTES = 4 * 1024 * 1024 * 1024

#: Most files one policy may admit in one request.
MAX_POLICY_FILES = 1000

#: Bytes read from the front of an upload to check its signature.
SIGNATURE_BYTES = 16

_EXTENSION_RE = immortal(re.compile(r"[a-z0-9]{1,16}\Z"))
_CONTENT_TYPE_RE = immortal(
    re.compile(
        r"[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,127}"
        r"(; charset=[a-z0-9_-]{1,32})?\Z"
    )
)

#: Content types with a file signature the first bytes must carry. A type not
#: listed here (plain text, CSV) has none to check.
_SIGNATURES: frozendict[str, tuple[bytes, ...]] = frozendict(
    {
        "image/png": (b"\x89PNG\r\n\x1a\n",),
        "image/jpeg": (b"\xff\xd8\xff",),
        "image/gif": (b"GIF87a", b"GIF89a"),
        "image/webp": (b"RIFF",),
        "image/bmp": (b"BM",),
        "application/pdf": (b"%PDF-",),
        "application/zip": (b"PK\x03\x04", b"PK\x05\x06"),
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document": (
            b"PK\x03\x04",
        ),
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet": (
            b"PK\x03\x04",
        ),
        "application/vnd.openxmlformats-officedocument.presentationml.presentation": (
            b"PK\x03\x04",
        ),
        "application/msword": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
        "application/vnd.ms-excel": (b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1",),
    }
)


class UploadRefusal(StrEnum):
    """Why an upload was refused."""

    TYPE = "type"
    CONTENT = "content"
    SIZE = "size"
    COUNT = "count"
    TOTAL = "total"
    UNREADABLE = "unreadable"


class UploadRefused(ValueError):
    """An upload the policy does not admit. Answered as a 400.

    ``reason`` says which rule refused it; the message says it to a person
    and never quotes the client's file name.
    """

    def __init__(self, reason: UploadRefusal, message: str) -> None:
        ValueError.__init__(self, message)
        self.reason = reason


# Its message is written for the uploader and never quotes the file name.
register_exception_status(UploadRefused, 400, safe_detail=True)


@dataclass(frozen=True, slots=True)
class AcceptedUpload:
    """An upload the policy admitted, with what the policy decided about it.

    Attributes:
        name: The cleaned file name: no directory part, no control characters,
            at most :data:`MAX_NAME_LENGTH` characters, extension kept.
        extension: Its extension, lowercase, without the dot.
        content_type: The type the policy stores and serves it as — never the
            client's declared type.
        size: Its size in bytes.
        upload: The upload itself, for its bytes.
    """

    name: str
    extension: str
    content_type: str
    size: int
    upload: UploadedFile

    @property
    def data(self) -> bytes:
        return self.upload.data


def clean_upload_name(filename: str) -> str:
    """A client's file name made safe to store and to put in a header.

    Keeps only the last path segment (either separator), drops control and
    format characters (a CR/LF in a name is a header injection when the name
    is served back; a bidi override disguises the extension a reader sees),
    trims whitespace and leading dots (a hidden file, or a name that is only
    an extension), and cuts the stem so the whole fits in
    :data:`MAX_NAME_LENGTH` characters with the extension intact. An empty
    result is ``""``; the caller decides whether that is refused.
    """
    # A part's filename is as long as the client made it. Only its tail can
    # survive the cut below, so only its tail is scanned.
    base = filename[-_NAME_SCAN:].replace("\\", "/").rsplit("/", 1)[-1]
    kept = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C")
    kept = unicodedata.normalize("NFC", kept).strip().lstrip(".").strip()
    if len(kept) <= MAX_NAME_LENGTH:
        return kept
    stem, dot, extension = kept.rpartition(".")
    if not dot or len(extension) > MAX_EXTENSION_LENGTH:
        return kept[:MAX_NAME_LENGTH]
    return stem[: MAX_NAME_LENGTH - len(extension) - 1] + "." + extension


def upload_extension(name: str) -> str:
    """The lowercase extension of a cleaned name, ``""`` when it has none."""
    stem, dot, extension = name.rpartition(".")
    return extension.lower() if dot and stem else ""


def _head(upload: UploadedFile) -> bytes:
    """The first :data:`SIGNATURE_BYTES` bytes, however the upload is held."""
    if upload.in_memory:
        return upload.data[:SIGNATURE_BYTES]
    path = upload.path
    if path is None:
        raise UploadRefused(
            UploadRefusal.UNREADABLE,
            "A streamed upload cannot be checked; read the body with "
            "request.files() to accept it.",
        )
    with Path(path).open("rb") as handle:
        return handle.read(SIGNATURE_BYTES)


def _carries_signature(content_type: str, head: bytes) -> bool:
    signatures = _SIGNATURES.get(content_type.split(";", 1)[0])
    if signatures is None:
        return True
    if not any(head.startswith(sig) for sig in signatures):
        return False
    # Many formats are RIFF containers; WebP names itself at bytes 8-12.
    return content_type != "image/webp" or head[8:12] == b"WEBP"


@dataclass(frozen=True, slots=True, init=False)
class UploadPolicy:
    """What an upload may be: its types, its sizes, how it is served.

    Attributes:
        types: Extension (lowercase, no dot) → the type an upload with it is
            stored and served as. The table is the allowlist.
        max_file_bytes: Largest one file may be.
        max_files: Most files one request may send under one field.
        max_total_bytes: Largest the files of one request may be together.
        inline_types: The served types a browser may display in place; a
            subset of :data:`INLINE_SAFE_TYPES` and of the table's types.
        served_types: Every type the table issues — what a stored type must be
            for a download to be served as it.
    """

    types: frozendict[str, str]
    max_file_bytes: int
    max_files: int
    max_total_bytes: int
    inline_types: frozenset[str]
    served_types: frozenset[str]

    def __init__(
        self,
        types: Mapping[str, str],
        *,
        max_file_bytes: int,
        max_files: int = 1,
        max_total_bytes: int | None = None,
        inline_types: Iterable[str] = (),
    ) -> None:
        """Check the declaration once, where it is written.

        Raises:
            ValueError: An empty table, an extension or type that is not one
                word of the allowed characters, a bound outside its range, or
                an inline type that is not an inline-safe image this policy
                issues — each named.
        """
        table = dict(types)
        if not table:
            raise ValueError("an UploadPolicy needs at least one extension")
        for extension, content_type in table.items():
            if not _EXTENSION_RE.match(extension):
                raise ValueError(
                    f"UploadPolicy extension {extension[:32]!r} is not lowercase "
                    f"letters and digits (at most {MAX_EXTENSION_LENGTH}, no dot)"
                )
            if not _CONTENT_TYPE_RE.match(content_type):
                raise ValueError(
                    f"UploadPolicy type {content_type[:80]!r} for {extension!r} is "
                    f"not a lowercase type/subtype with at most a charset parameter"
                )
        if not 1 <= max_file_bytes <= MAX_POLICY_BYTES:
            raise ValueError(
                f"UploadPolicy max_file_bytes must be between 1 and "
                f"{MAX_POLICY_BYTES}, got {max_file_bytes}"
            )
        if not 1 <= max_files <= MAX_POLICY_FILES:
            raise ValueError(
                f"UploadPolicy max_files must be between 1 and {MAX_POLICY_FILES}, "
                f"got {max_files}"
            )
        total = (
            max_file_bytes * max_files if max_total_bytes is None else max_total_bytes
        )
        if not max_file_bytes <= total <= MAX_POLICY_BYTES * MAX_POLICY_FILES:
            raise ValueError(
                f"UploadPolicy max_total_bytes must be at least max_file_bytes "
                f"({max_file_bytes}), got {total}"
            )
        served = frozenset(table.values())
        inline = frozenset(inline_types)
        unsafe = sorted(inline - INLINE_SAFE_TYPES)
        if unsafe:
            raise ValueError(
                f"UploadPolicy inline_types {unsafe} are not inline-safe: only "
                f"{sorted(INLINE_SAFE_TYPES)} may be displayed in place"
            )
        unissued = sorted(inline - served)
        if unissued:
            raise ValueError(
                f"UploadPolicy inline_types {unissued} are not types this policy issues"
            )
        # Frozen: the constructor is where the declared value is checked and
        # fixed, and the table is read-only from here on.
        object_setattr(self, "types", frozendict(table))
        object_setattr(self, "max_file_bytes", max_file_bytes)
        object_setattr(self, "max_files", max_files)
        object_setattr(self, "max_total_bytes", total)
        object_setattr(self, "inline_types", inline)
        object_setattr(self, "served_types", served)

    @property
    def extensions(self) -> frozenset[str]:
        """The extensions an upload may have."""
        return frozenset(self.types)

    def accept(self, upload: UploadedFile) -> AcceptedUpload:
        """Admit one upload, or refuse it by rule.

        The name is cleaned, its extension must be in the table, the size in
        bounds, and the first bytes must carry the table type's signature
        where it has one. The client's declared type is not read.

        Raises:
            UploadRefused: The rule that refused it (``reason``).
        """
        name = clean_upload_name(upload.filename)
        extension = upload_extension(name)
        content_type = self.types.get(extension)
        if content_type is None:
            raise UploadRefused(
                UploadRefusal.TYPE,
                "File type not allowed. Allowed: " + ", ".join(sorted(self.types)),
            )
        size = upload.size
        if size > self.max_file_bytes:
            raise UploadRefused(
                UploadRefusal.SIZE,
                f"File is larger than {self.max_file_bytes} bytes",
            )
        if not _carries_signature(content_type, _head(upload)):
            raise UploadRefused(
                UploadRefusal.CONTENT,
                f"File content is not a .{extension} file",
            )
        return AcceptedUpload(
            name=name,
            extension=extension,
            content_type=content_type,
            size=size,
            upload=upload,
        )

    def accept_all(self, uploads: Sequence[UploadedFile]) -> list[AcceptedUpload]:
        """Admit every upload of one request, or refuse the whole request.

        The count and the total are checked before any file is read.

        Raises:
            UploadRefused: Too many files, too many bytes together, or the
                first file refused by :meth:`accept`.
        """
        if len(uploads) > self.max_files:
            raise UploadRefused(
                UploadRefusal.COUNT,
                f"At most {self.max_files} files, got {len(uploads)}",
            )
        total = sum(upload.size for upload in uploads)
        if total > self.max_total_bytes:
            raise UploadRefused(
                UploadRefusal.TOTAL,
                f"Files are larger than {self.max_total_bytes} bytes together",
            )
        return [self.accept(upload) for upload in uploads]

    def served_type(self, stored_type: str) -> str:
        """The type a stored upload is served as: its stored type when this
        policy issues it, else :data:`OPAQUE_TYPE`. A row written before the
        policy, or edited by hand, cannot make a download render."""
        return stored_type if stored_type in self.served_types else OPAQUE_TYPE

    def type_for_name(self, name: str) -> str:
        """The type this policy issues for a stored name's extension, else
        :data:`OPAQUE_TYPE` — for a file stored without its type (a model
        ``FileField`` column holds only the storage name)."""
        return self.types.get(upload_extension(clean_upload_name(name)), OPAQUE_TYPE)

    def download_response(
        self, data: bytes, *, filename: str, content_type: str
    ) -> Response:
        """The response for a stored upload's bytes, served by this policy."""
        served = self.served_type(content_type)
        name = clean_upload_name(filename) or "download"
        disposition = (
            content_disposition_inline(name)
            if served in self.inline_types
            else content_disposition_attachment(name)
        )
        return Response(
            body=data,
            content_type=served,
            headers={
                "Content-Disposition": disposition,
                "X-Content-Type-Options": "nosniff",
                "Content-Security-Policy": UPLOAD_CSP,
            },
        )


#: Largest file :data:`IMAGE_UPLOAD_POLICY` admits (10 MiB). A model
#: ``ImageField`` that takes larger images names a policy of its own.
IMAGE_MAX_BYTES = 10 * 1024 * 1024

#: The policy a model ``ImageField`` holds an upload to unless it names its
#: own: the raster types a browser may display in place, each checked by its
#: signature, served inline.
IMAGE_UPLOAD_POLICY = UploadPolicy(
    types={
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
    },
    max_file_bytes=IMAGE_MAX_BYTES,
    inline_types=INLINE_SAFE_TYPES,
)


async def serve_upload(
    storage: Storage,
    key: str,
    *,
    filename: str,
    content_type: str,
    policy: UploadPolicy,
) -> Response:
    """Serve the upload stored under ``key`` as ``policy`` serves it.

    ``filename`` and ``content_type`` are what was recorded when the upload was
    accepted. A key the storage does not hold is the unified 404.
    """
    try:
        data = await storage.open(key)
    except FileNotFoundError:
        return Response.error(404, "File not found")
    return policy.download_response(data, filename=filename, content_type=content_type)


__all__ = [
    "IMAGE_MAX_BYTES",
    "IMAGE_UPLOAD_POLICY",
    "INLINE_SAFE_TYPES",
    "OPAQUE_TYPE",
    "AcceptedUpload",
    "UploadPolicy",
    "UploadRefusal",
    "UploadRefused",
    "clean_upload_name",
    "serve_upload",
    "upload_extension",
]
