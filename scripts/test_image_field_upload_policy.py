"""A model file column holds its uploads to an UploadPolicy; an ImageField's is the image policy.

What was wrong. ``save_uploaded_file`` kept an upload rule of its own for an
``ImageField``: the stored name's extension had to be in the field's
``allowed_extensions`` tuple, and nothing else was asked. The bytes were never
looked at, so a script named ``photo.png`` was stored in an image column —
the column a page shows in place — and there was no size bound at all. The
platform's upload authority, ``UploadPolicy``, already decides exactly this
(extension table, size bounds, the type's file signature) for forms, REST
fields and services; the model column was the one place that did not use it.

What the fix is. ``ImageField`` carries an ``UploadPolicy`` — by default
``IMAGE_UPLOAD_POLICY``: PNG, JPEG, GIF, WebP, each signature-checked, at most
10 MiB — and refuses at declaration a policy that issues a type a browser may
not display in place. ``FileField(policy=...)`` carries one optionally.
``save_uploaded_file`` holds the upload to the column's policy
(``UploadPolicy.accept``) before anything is stored.

What this proves. A real PNG is stored and the column set. Markup named
``.png`` is refused for its content, ``.svg`` for its type, and a file past
the policy's size for its size — each an ``UploadRefused`` (a ValueError)
with nothing stored and the column left as it was. A ``FileField`` with a PDF
policy refuses a file that is not a PDF and stores one that is; a
``FileField`` without a policy stores what it is given. An ``ImageField``
declared with a policy issuing ``image/svg+xml`` is refused, naming it.

Run: uv run hyper-test image_field_upload_policy
"""

# hyper-test: unit

import asyncio

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    FileField,
    ImageField,
    Model,
    save_uploaded_file,
)
from hyperdjango.storage import MemoryStorage
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.uploads import (
    IMAGE_UPLOAD_POLICY,
    UploadPolicy,
    UploadRefusal,
    UploadRefused,
)

STORAGE = MemoryStorage()
PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
PDF = b"%PDF-1.7\n" + b"\x00" * 8
SMALL_PNGS = UploadPolicy(types={"png": "image/png"}, max_file_bytes=64)
PDFS = UploadPolicy(types={"pdf": "application/pdf"}, max_file_bytes=1024)


class IfpItem(TimestampMixin, Model):
    class Meta:
        table = "ifp_items"
        file_storage = STORAGE

    id: int = Field(primary_key=True, auto=True)
    photo: str = ImageField(upload_to="photos/")
    small: str = ImageField(upload_to="small/", policy=SMALL_PNGS)
    manual: str = FileField(upload_to="manuals/", policy=PDFS)
    anything: str = FileField(upload_to="any/")


async def _stored() -> list[str]:
    stored: list[str] = []
    for folder in ("photos", "small", "manuals", "any"):
        _dirs, files = await STORAGE.listdir(folder)
        stored.extend(f"{folder}/{name}" for name in files)
    return sorted(stored)


async def _refused(
    column: str, content: bytes, name: str, reason: UploadRefusal
) -> None:
    item = IfpItem(id=1)
    before = await _stored()
    try:
        await save_uploaded_file(item, column, content, name, STORAGE)
        got: UploadRefusal | None = None
    except UploadRefused as exc:
        got = exc.reason
    after = await _stored()
    # dynamic-attr: the column under test is named by the case
    value = getattr(item, column)
    check(
        f"{column} <- {name}: refused for its {reason.value}, nothing stored",
        got is reason and before == after and value == "",
        f"reason={got!r} stored {before} -> {after} column={value!r}",
    )


async def run() -> None:
    check(
        "an ImageField holds uploads to the image policy by default",
        IfpItem.__dict__["photo"].upload_policy is IMAGE_UPLOAD_POLICY,
    )
    item = IfpItem(id=1)
    path = await save_uploaded_file(item, "photo", PNG, "pic.png", STORAGE)
    check(
        "a real PNG is stored and the column set",
        item.photo == path and await STORAGE.open(path) == PNG,
        f"{path!r}",
    )
    await _refused(
        "photo", b"<svg onload=alert(1)>....", "evil.png", UploadRefusal.CONTENT
    )
    await _refused("photo", b"<svg/>", "x.svg", UploadRefusal.TYPE)
    await _refused("small", PNG + b"\x00" * 64, "big.png", UploadRefusal.SIZE)
    await _refused("manual", PNG, "manual.pdf", UploadRefusal.CONTENT)
    kept = IfpItem(id=2)
    pdf_path = await save_uploaded_file(kept, "manual", PDF, "m.pdf", STORAGE)
    check("a PDF policy stores a PDF", kept.manual == pdf_path, f"{pdf_path!r}")
    free_path = await save_uploaded_file(kept, "anything", b"x", "notes.bin", STORAGE)
    check(
        "a FileField without a policy stores what it is given",
        kept.anything == free_path,
        f"{free_path!r}",
    )
    svg_policy = UploadPolicy(types={"svg": "image/svg+xml"}, max_file_bytes=1024)
    try:
        ImageField(policy=svg_policy)
        refused = ""
    except ValueError as exc:
        refused = str(exc)
    check(
        "an ImageField issuing image/svg+xml is refused at declaration",
        "image/svg+xml" in refused,
        refused or "accepted",
    )


def main() -> bool:
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
