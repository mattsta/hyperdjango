"""A REST upload field admits what its UploadPolicy admits, and nothing else.

# hyper-test: unit

What was wrong
--------------
``rest.FileUploadField`` / ``ImageUploadField`` were a third hand-rolled upload
validator beside ``UploadPolicy`` and ``forms.FileField``: an extension set of
their own that included ``svg`` as an IMAGE (an SVG is XML that runs script
when served inline from the application's origin), a signature table of their
own (``<svg``/``<?xml`` counted as an image header), and no stored type at all.
The file path read ``data.name`` and ``data.read()`` — attributes the
platform's ``UploadedFile`` does not have — so a real multipart part always
looked nameless and was refused, while bare bytes skipped the extension check
entirely and ``verify_magic_bytes=False`` skipped the signature.

What the fix is
---------------
Both fields take a required ``policy=UploadPolicy`` and validate the multipart
part through ``UploadPolicy.accept``; the value is the policy's
``AcceptedUpload`` (cleaned name, the policy's type). The one signature table
is the policy's. ``ImageUploadField`` refuses at declaration a policy that
issues anything but an inline-safe raster type, so SVG can only be taken on a
``FileUploadField`` policy, which serves it as a download. Bare bytes carry no
name for a policy to type, and are refused.

What this proves
----------------
A field without a policy is refused; an image field over a policy issuing SVG
or PDF is refused by name. A real ``UploadedFile`` is admitted with the
policy's type whatever the client declared; an unknown extension, an oversize
file, a PNG name over script bytes, and an SVG to an image field are each
refused as the policy refuses them; bare bytes are refused; ``required`` holds
for a missing part and for an empty file input. Through a Serializer the
validated value is the ``AcceptedUpload`` and a refusal lands under the field's
name. A policy that takes SVG as an attachment admits it and serves it as a
download, never inline.

Measured peak RSS: well under 200 MB; every input is a few bytes, the
oversize check a 2 KiB body.
"""

from hyperdjango.request import UploadedFile
from hyperdjango.rest import FileUploadField, ImageUploadField, ValidationError
from hyperdjango.serializers import Serializer
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.uploads import AcceptedUpload, UploadPolicy

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
SCRIPT = b"<script>alert(document.cookie)</script>"
SVG = b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>'

IMAGES = UploadPolicy(
    types={"png": "image/png", "jpg": "image/jpeg"},
    max_file_bytes=1024,
    inline_types={"image/png"},
)
DOCUMENTS = UploadPolicy(
    types={"pdf": "application/pdf", "txt": "text/plain; charset=utf-8"},
    max_file_bytes=1024,
)
WITH_SVG = UploadPolicy(
    types={"svg": "image/svg+xml", "png": "image/png"},
    max_file_bytes=1024,
    inline_types={"image/png"},
)


def part(name: str, data: bytes, declared: str = "text/html") -> UploadedFile:
    return UploadedFile(filename=name, content_type=declared, _data=data)


def refusal(field: FileUploadField, value: object) -> str:
    try:
        field.to_internal_value(value)
    except ValidationError as exc:
        return str(exc)
    return ""


def declarations() -> None:
    print("\n── Declaring a field ──")
    try:
        FileUploadField(policy=None)
        refused = ""
    except TypeError as exc:
        refused = str(exc)
    check("a file field without a policy is refused", "UploadPolicy" in refused)
    for policy, named in ((WITH_SVG, "image/svg+xml"), (DOCUMENTS, "application/pdf")):
        try:
            ImageUploadField(policy=policy)
            refused = ""
        except ValueError as exc:
            refused = str(exc)
        check(
            f"an image field over a policy issuing {named} is refused by name",
            named in refused and "FileUploadField" in refused,
            refused,
        )
    check(
        "an image field over a raster-only policy is declared",
        ImageUploadField(policy=IMAGES).policy is IMAGES,
    )


def accepting() -> None:
    print("\n── Accepting a multipart part ──")
    image = ImageUploadField(policy=IMAGES)
    accepted = image.to_internal_value(part("../../me.PNG", PNG))
    check(
        "a real UploadedFile is admitted as the policy's AcceptedUpload",
        isinstance(accepted, AcceptedUpload),
        repr(accepted),
    )
    check(
        "its type is the policy's, not the client's declared text/html",
        accepted.content_type == "image/png",
        accepted.content_type,
    )
    check("its name is cleaned", accepted.name == "me.PNG", accepted.name)
    check(
        "the representation is the stored name",
        image.to_representation(accepted) == "me.PNG"
        and image.to_representation("uploads/me.png") == "uploads/me.png"
        and image.to_representation(None) is None,
    )
    check(
        "a PNG name over script bytes is refused",
        "not a .png file" in refusal(image, part("photo.png", SCRIPT)),
    )
    check(
        "an SVG sent to an image field is refused by type",
        "File type not allowed" in refusal(image, part("logo.svg", SVG)),
    )
    check(
        "an oversize image is refused by size",
        "larger than 1024 bytes"
        in refusal(image, part("big.png", PNG + b"\x00" * 2048)),
    )
    docs = FileUploadField(policy=DOCUMENTS)
    check(
        "an extension outside the table is refused",
        "File type not allowed" in refusal(docs, part("run.exe", b"MZ")),
    )
    check(
        "bare bytes carry no name and are refused",
        "Expected an uploaded file part" in refusal(docs, b"%PDF-1.7"),
    )
    check(
        "a required field refuses a missing part",
        "No file uploaded" in refusal(docs, None),
    )
    check(
        "a required field refuses an empty file input",
        "No file uploaded" in refusal(docs, part("", b"")),
    )
    optional = FileUploadField(policy=DOCUMENTS, required=False)
    check(
        "an optional field leaves a missing part as None",
        optional.to_internal_value(None) is None
        and optional.to_internal_value(part("", b"")) is None,
    )


def attachments() -> None:
    print("\n── SVG as an attachment ──")
    field = FileUploadField(policy=WITH_SVG)
    accepted = field.to_internal_value(part("logo.svg", SVG, "image/png"))
    check(
        "a policy that takes SVG admits it as image/svg+xml",
        accepted.content_type == "image/svg+xml",
        accepted.content_type,
    )
    response = WITH_SVG.download_response(
        accepted.data, filename=accepted.name, content_type=accepted.content_type
    )
    check(
        "and serves it as a download, never inline",
        response.headers["Content-Disposition"].startswith("attachment"),
        response.headers["Content-Disposition"],
    )


class AvatarSerializer(Serializer):
    title: str
    avatar: AcceptedUpload = ImageUploadField(policy=IMAGES)


def through_a_serializer() -> None:
    print("\n── Through a Serializer ──")
    good = AvatarSerializer(input_data={"title": "me", "avatar": part("me.png", PNG)})
    check("a valid part validates", good.is_valid(), str(good.errors))
    value = good.validated_data["avatar"]
    check(
        "the validated value is the AcceptedUpload with the policy's type",
        isinstance(value, AcceptedUpload) and value.content_type == "image/png",
        repr(value),
    )
    bad = AvatarSerializer(input_data={"title": "me", "avatar": part("x.png", SCRIPT)})
    check(
        "a disguised script is an error under the field's name",
        not bad.is_valid() and "not a .png file" in str(bad.errors.get("avatar", "")),
        str(bad.errors),
    )


def main() -> int:
    declarations()
    accepting()
    attachments()
    through_a_serializer()
    return finish()


if __name__ == "__main__":
    run_main(main)
