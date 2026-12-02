"""Every file part of a multipart body is kept; a single-file reader refuses a repeat by name.

# hyper-test: unit

Run: uv run hyper-test multipart_repeated_files

What was wrong
--------------
``Request._parse_multipart`` stored each file part as ``files[name] = …``, so a
name sent more than once — which is exactly what ``<input type=file multiple>``
sends, one part per file — kept only the LAST file. The others were dropped
without a word (and a disk-spilled one lost its only reference, reclaimed by
the collector). ``DATA_UPLOAD_MAX_NUMBER_FILES`` counted the names left in that
mapping, so a hundred files under one name passed a cap of one. Text fields
already kept every value under a name and refused a repeated scalar by name
(``body.split_form_fields``); files followed no rule at all.

What this proves
----------------
``request.files()`` is an ``UploadedFiles``: ``getlist(name)`` holds every
file sent under the name, in order, on the native parser path (the FFI), the
zero-copy path (parts the native server pre-parsed) and the disk-spill path
alike; ``get(name)`` / ``files[name]`` is the one file a single-file field
sent and refuses two by name with the unified 400; the file cap counts files.
``Form.from_request`` applies the same rule: a ``MultipleFileField`` takes
every file (each held to its upload policy's types and size, the whole to
the policy's ``max_files``), a ``FileField`` takes one and two are that
field's error, never one of them kept.

Measured peak RSS: the file finishes before the runner's sampler takes a
sample; every body is a few hundred bytes (the spilled ones a few KiB).
"""

from __future__ import annotations

import asyncio

from hyperdjango.exceptions import HTTPException
from hyperdjango.forms import FileField, Form, MultipleFileField
from hyperdjango.request import Request, UploadedFiles
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.uploads import UploadPolicy

BOUNDARY = "RepeatedFilesBoundary"

#: A PNG signature: the avatar field's policy checks it.
PNG_BYTES = b"\x89PNG\r\n\x1a\n"

# (field name, filename or None for a text part, content)
PARTS: tuple[tuple[str, str | None, bytes], ...] = (
    ("docs", "a.txt", b"first"),
    ("title", None, b"notes"),
    ("docs", "b.txt", b"second"),
    ("avatar", "me.png", PNG_BYTES),
    ("docs", "c.txt", b"third"),
)


def _body(parts: tuple[tuple[str, str | None, bytes], ...]) -> bytes:
    chunks: list[bytes] = []
    for name, filename, content in parts:
        chunks.append(f"--{BOUNDARY}\r\n".encode())
        disposition = f'form-data; name="{name}"'
        if filename is not None:
            disposition += f'; filename="{filename}"'
        chunks.append(f"Content-Disposition: {disposition}\r\n".encode())
        if filename is not None:
            chunks.append(b"Content-Type: text/plain\r\n")
        chunks.append(b"\r\n" + content + b"\r\n")
    chunks.append(f"--{BOUNDARY}--\r\n".encode())
    return b"".join(chunks)


def _request(parts: tuple[tuple[str, str | None, bytes], ...]) -> Request:
    return Request(
        method="POST",
        path="/upload",
        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
        body=_body(parts),
    )


def _preparsed(parts: tuple[tuple[str, str | None, bytes], ...]) -> Request:
    """The request as the native server hands it over: parts already parsed."""
    request = Request(
        method="POST",
        path="/upload",
        headers={"content-type": f"multipart/form-data; boundary={BOUNDARY}"},
        body=b"",
    )
    request._multipart_parts = [
        (name, filename, "text/plain" if filename else "", content)
        for name, filename, content in parts
    ]
    return request


def _refusal(read) -> HTTPException | None:
    try:
        read()
    except HTTPException as exc:
        return exc
    return None


def _check_files(label: str, files: UploadedFiles) -> None:
    docs = files.getlist("docs")
    check(
        f"{label}: every file under a repeated name is kept, in order",
        [(u.filename, u.data) for u in docs]
        == [("a.txt", b"first"), ("b.txt", b"second"), ("c.txt", b"third")],
        repr(docs),
    )
    avatar = files.get("avatar")
    check(
        f"{label}: a name sent once is its one file",
        avatar is not None and avatar.data == PNG_BYTES and files["avatar"] is avatar,
        repr(avatar),
    )
    exc = _refusal(lambda: files.get("docs"))
    check(
        f"{label}: asking for one file where three were sent is refused by name",
        exc is not None
        and exc.status_code == 400
        and exc.errors == {"docs": ["Expected one file, got 3"]},
        repr(exc and (exc.status_code, exc.detail, exc.errors)),
    )
    check(
        f"{label}: files[name] refuses the same way",
        _refusal(lambda: files["docs"]) is not None,
    )
    check(
        f"{label}: a name never sent is no file",
        files.get("missing") is None and files.getlist("missing") == [],
    )
    check(
        f"{label}: every file is counted",
        len(files.all()) == 4 and set(files) == {"docs", "avatar"},
        repr([u.filename for u in files.all()]),
    )


async def _paths() -> None:
    request = _request(PARTS)
    _check_files("native parser", await request.files())
    form = await request.form()
    check("the text part is a form field", form == {"title": ["notes"]}, repr(form))

    _check_files("pre-parsed parts", await _preparsed(PARTS).files())

    with override_setting("FILE_UPLOAD_MAX_MEMORY_SIZE", 1):
        spilled = await _request(PARTS).files()
        on_disk = [u.in_memory is False for u in spilled.all()]
        check("every file spilled to disk", all(on_disk), repr(on_disk))
        _check_files("disk spill", spilled)
        for upload in spilled.all():
            upload.cleanup()

    with override_setting("DATA_UPLOAD_MAX_NUMBER_FILES", 3):
        exc = None
        try:
            await _request(PARTS).files()
        except HTTPException as caught:
            exc = caught
        check(
            "the file cap counts files, not the names they were sent under",
            exc is not None and exc.status_code == 400 and "(4)" in str(exc.detail),
            repr(exc and exc.detail),
        )


TEXT = UploadPolicy(types={"txt": "text/plain"}, max_file_bytes=1024, max_files=3)
AVATAR = UploadPolicy(types={"png": "image/png"}, max_file_bytes=1024)


class UploadForm(Form):
    docs = MultipleFileField(policy=TEXT)
    avatar = FileField(required=False, policy=AVATAR)


async def _forms() -> None:
    form = await UploadForm.from_request(_request(PARTS))
    check(
        "the form with one avatar and three docs is valid",
        form.is_valid(),
        repr(form.errors),
    )
    check(
        "a MultipleFileField takes every file, in order",
        [u.name for u in form.cleaned_data["docs"]] == ["a.txt", "b.txt", "c.txt"],
        repr(form.cleaned_data.get("docs")),
    )
    check(
        "a FileField takes its one file",
        form.cleaned_data["avatar"].data == PNG_BYTES,
        repr(form.cleaned_data.get("avatar")),
    )

    twice = (*PARTS, ("avatar", "other.png", PNG_BYTES + b"2"))
    form = await UploadForm.from_request(_request(twice))
    check(
        "two files for a FileField are that field's error, neither kept",
        not form.is_valid()
        and form.errors.get("avatar") == ["Expected one file, got 2"]
        and "avatar" not in form.cleaned_data,
        repr(form.errors),
    )

    many = (*PARTS, ("docs", "d.txt", b"fourth"))
    form = await UploadForm.from_request(_request(many))
    check(
        "a MultipleFileField holds the whole to max_files",
        not form.is_valid() and form.errors.get("docs") == ["At most 3 files, got 4"],
        repr(form.errors),
    )

    wrong = (("docs", "a.txt", b"x"), ("docs", "b.exe", b"y"))
    form = await UploadForm.from_request(_request(wrong))
    check(
        "a MultipleFileField holds each file to its extensions",
        not form.is_valid() and "docs" in form.errors,
        repr(form.errors),
    )


def main() -> int:
    asyncio.run(_paths())
    asyncio.run(_forms())
    return finish()


if __name__ == "__main__":
    run_main(main)
