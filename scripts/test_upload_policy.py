"""An upload is held to a declared policy, and a stored upload is served by it.

# hyper-test: unit

What was wrong
--------------
Every application decided for itself what of an upload to trust. forms_demo
and hyperticket each carried an extension allowlist, a size check and a
``split("/")[-1]`` name cleaner. forms_demo stored the part's declared
Content-Type and served it back, and so had hyperticket until it hand-built a
type table: a ``notes.txt`` part declared ``text/html`` came back as a page
on the application's origin and ran in the session of whoever opened it. An
extension check cannot stop that — the extension was fine, the stored type
was the attacker's — and a ``photo.png`` that is really a script passed both.
``forms.FileField(allowed_extensions=, max_size=)`` could express neither the
stored type nor a bound by default (``max_size=0`` meant unlimited), and a
cleaned name still carried CR/LF into the Content-Disposition it was served
under.

What the fix is
---------------
``hyperdjango.uploads.UploadPolicy``: the extension → stored type table is the
allowlist, every upload is bounded (per file, per request, in total), the
first bytes must carry the table type's signature where it has one, and only
a raster image may be served inline. ``accept`` returns the cleaned name and
the policy's type; ``forms.FileField(policy=)`` (the policy is required) and
``MultipleFileField(policy=)`` clean to that; ``serve_upload`` serves a stored
upload as its stored type only when the policy issues it, with ``nosniff``, a
sandboxing CSP and ``attachment`` (``inline`` only for an inline-safe image).

What this proves
----------------
Each declaration mistake is refused by name. The stored type is the table's
whatever the part declared; the name loses its directories, control and
bidi characters and leading dots, and a long one keeps its extension. An
unknown extension, an oversize file, a PNG name over HTML bytes and a RIFF
that is not WebP are each refused by reason, a spilled upload is checked from
its file, and a many-file request is refused by count and total before any
file is read. A download of a type the policy does not issue is opaque bytes;
every download carries nosniff and the CSP; only an inline-safe image is
inline; the served name carries no CR/LF; a missing key is the unified 404.
A FileField without a policy is refused; with one it cleans to the accepted
upload; a refusal raised in a handler is the unified 400 with its message.

Measured peak RSS: 154 MB (run JSON peak_rss_mb); every input is
a few bytes, the oversize check a 2 KiB body.
"""

import asyncio
import operator
import tempfile
from pathlib import Path

from hyperdjango import HyperApp
from hyperdjango.forms import FileField, MultipleFileField
from hyperdjango.request import UploadedFile
from hyperdjango.storage import MemoryStorage
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.uploads import (
    OPAQUE_TYPE,
    UploadPolicy,
    UploadRefusal,
    UploadRefused,
    clean_upload_name,
    serve_upload,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8
HTML = b"<script>alert(document.cookie)</script>"

POLICY = UploadPolicy(
    types={
        "txt": "text/plain; charset=utf-8",
        "png": "image/png",
        "webp": "image/webp",
        "pdf": "application/pdf",
    },
    max_file_bytes=1024,
    max_files=3,
    max_total_bytes=1500,
    inline_types={"image/png"},
)


def upload(name: str, data: bytes, declared: str = "text/html") -> UploadedFile:
    return UploadedFile(filename=name, content_type=declared, _data=data)


def refusal(build) -> str:
    try:
        build()
    except (TypeError, ValueError) as exc:
        return str(exc)
    return ""


def reason(policy: UploadPolicy, item: UploadedFile) -> UploadRefusal | None:
    try:
        policy.accept(item)
    except UploadRefused as refused:
        return refused.reason
    return None


def declarations() -> None:
    print("\n── A policy's declaration is checked where it is written ──")
    check(
        "an empty table is refused",
        "at least one" in refusal(lambda: UploadPolicy({}, max_file_bytes=1)),
    )
    check(
        "an extension with a dot is refused",
        "not lowercase"
        in refusal(lambda: UploadPolicy({".txt": "text/plain"}, max_file_bytes=1)),
    )
    check(
        "a type that is not type/subtype is refused",
        "type/subtype"
        in refusal(lambda: UploadPolicy({"txt": "text"}, max_file_bytes=1)),
    )
    check(
        "an unbounded file size is refused",
        "max_file_bytes"
        in refusal(lambda: UploadPolicy({"txt": "text/plain"}, max_file_bytes=0)),
    )
    check(
        "SVG may not be served inline",
        "not inline-safe"
        in refusal(
            lambda: UploadPolicy(
                {"svg": "image/svg+xml"},
                max_file_bytes=1,
                inline_types={"image/svg+xml"},
            )
        ),
    )
    check(
        "an inline type the policy does not issue is refused",
        "not types this policy issues"
        in refusal(
            lambda: UploadPolicy(
                {"txt": "text/plain"}, max_file_bytes=1, inline_types={"image/png"}
            )
        ),
    )
    check(
        "the table is read-only once declared",
        "does not support item assignment"
        in refusal(lambda: operator.setitem(POLICY.types, "html", "text/html")),
    )


def accepting() -> None:
    print("\n── What an upload is accepted as ──")
    accepted = POLICY.accept(upload("notes.txt", HTML, declared="text/html"))
    check(
        "the stored type is the table's, never the declared one",
        accepted.content_type == "text/plain; charset=utf-8",
        accepted.content_type,
    )
    check("the bytes are the upload's", accepted.data == HTML)
    check(
        "a path in the name is dropped, either separator",
        POLICY.accept(upload("../../etc\\x/notes.txt", b"x")).name == "notes.txt",
    )
    check(
        "CR/LF, bidi overrides and leading dots are dropped",
        clean_upload_name(".\r\nevil\u202etxt.png") == "evil" + "txt.png",
        repr(clean_upload_name(".\r\nevil\u202etxt.png")),
    )
    check(
        "the extension is matched without regard to case",
        POLICY.accept(upload("PHOTO.PNG", PNG)).content_type == "image/png",
    )
    long_name = "a" * 5000 + ".txt"
    kept = POLICY.accept(upload(long_name, b"x")).name
    check(
        "a long name is cut with its extension kept",
        len(kept) == 200 and kept.endswith(".txt"),
        f"{len(kept)} {kept[-8:]}",
    )

    print("\n── What is refused, and why ──")
    check(
        "an extension the table lacks is refused as TYPE",
        reason(POLICY, upload("run.exe", b"MZ")) is UploadRefusal.TYPE,
    )
    check(
        "a name with no extension is refused as TYPE",
        reason(POLICY, upload("README", b"x")) is UploadRefusal.TYPE,
    )
    check(
        "a file past max_file_bytes is refused as SIZE",
        reason(POLICY, upload("big.txt", b"x" * 2048)) is UploadRefusal.SIZE,
    )
    check(
        "a .png holding HTML is refused as CONTENT",
        reason(POLICY, upload("photo.png", HTML)) is UploadRefusal.CONTENT,
    )
    check(
        "a RIFF that is not WebP is refused as CONTENT",
        reason(POLICY, upload("a.webp", b"RIFF\x00\x00\x00\x00WAVE"))
        is UploadRefusal.CONTENT,
    )
    check(
        "a real WebP header is accepted",
        reason(POLICY, upload("a.webp", b"RIFF\x00\x00\x00\x00WEBPVP8 ")) is None,
    )
    message = refusal(lambda: POLICY.accept(upload("<b>x</b>.exe", b"MZ")))
    check(
        "a refusal never quotes the client's name",
        "not allowed" in message and "<b>" not in message,
        message,
    )
    with tempfile.TemporaryDirectory() as directory:
        spilled_path = Path(directory) / "spill"
        spilled_path.write_bytes(HTML)
        spilled = UploadedFile(
            filename="photo.png",
            content_type="image/png",
            _path=str(spilled_path),
            _size=len(HTML),
        )
        check(
            "a spilled upload is checked from its file",
            reason(POLICY, spilled) is UploadRefusal.CONTENT,
        )

    print("\n── Many files, one request ──")
    four = [upload(f"{i}.txt", b"x") for i in range(4)]
    try:
        POLICY.accept_all(four)
        got = None
    except UploadRefused as refused:
        got = refused.reason
    check("more than max_files is refused as COUNT", got is UploadRefusal.COUNT)
    heavy = [upload(f"{i}.txt", b"x" * 800) for i in range(2)]
    try:
        POLICY.accept_all(heavy)
        got = None
    except UploadRefused as refused:
        got = refused.reason
    check("more than max_total_bytes is refused as TOTAL", got is UploadRefusal.TOTAL)
    mixed = [upload("a.txt", b"x"), upload("b.exe", b"y")]
    try:
        POLICY.accept_all(mixed)
        got = None
    except UploadRefused as refused:
        got = refused.reason
    check("one refused file refuses them all", got is UploadRefusal.TYPE)


async def serving() -> None:
    print("\n── Serving a stored upload ──")
    storage = MemoryStorage()
    key = await storage.save("notes.txt", HTML)
    response = await serve_upload(
        storage,
        key,
        filename="notes.txt",
        content_type="text/plain; charset=utf-8",
        policy=POLICY,
    )
    headers = {k.lower(): v for k, v in response.headers.items()}
    check("the bytes are served", response.body == HTML)
    check(
        "a type the policy issues is served as itself",
        response.content_type == "text/plain; charset=utf-8",
        response.content_type,
    )
    check(
        "the browser may not sniff another type",
        headers.get("x-content-type-options") == "nosniff",
    )
    check(
        "a sandboxing CSP rides every download",
        "sandbox" in headers.get("content-security-policy", ""),
    )
    check(
        "a text file is a download",
        headers.get("content-disposition", "").startswith("attachment;"),
    )
    response = await serve_upload(
        storage, key, filename="notes.txt", content_type="text/html", policy=POLICY
    )
    check(
        "a stored type the policy does not issue is served as opaque bytes",
        response.content_type == OPAQUE_TYPE,
        response.content_type,
    )
    image_key = await storage.save("p.png", PNG)
    response = await serve_upload(
        storage, image_key, filename="p.png", content_type="image/png", policy=POLICY
    )
    headers = {k.lower(): v for k, v in response.headers.items()}
    check(
        "an inline-safe image the policy marks inline is shown in place",
        headers.get("content-disposition", "").startswith("inline;"),
        headers.get("content-disposition", ""),
    )
    response = await serve_upload(
        storage,
        key,
        filename="a\r\nSet-Cookie: x=1.txt",
        content_type="text/plain; charset=utf-8",
        policy=POLICY,
    )
    disposition = {k.lower(): v for k, v in response.headers.items()}[
        "content-disposition"
    ]
    check(
        "a stored name cannot break the header it is served under",
        "\r" not in disposition and "\n" not in disposition,
        repr(disposition),
    )
    response = await serve_upload(
        storage,
        "never-stored",
        filename="x.txt",
        content_type="text/plain",
        policy=POLICY,
    )
    check(
        "a key the storage does not hold is the unified 404",
        response.status == 404 and b'"detail"' in response.body,
        repr(response.body),
    )


def form_fields() -> None:
    print("\n── Form fields take the policy ──")
    check(
        "a FileField without a policy is refused",
        "policy" in refusal(lambda: FileField(policy=None)),
    )
    field = FileField(policy=POLICY)
    cleaned = field.clean(upload("notes.txt", b"hi"))
    check(
        "a FileField cleans to the accepted upload",
        cleaned.name == "notes.txt" and cleaned.content_type.startswith("text/plain"),
    )
    many = MultipleFileField(policy=POLICY)
    message = refusal(lambda: many.clean([upload(f"{i}.txt", b"x") for i in range(4)]))
    check(
        "a MultipleFileField holds the whole to the policy",
        "At most 3" in message,
        message,
    )


def over_http() -> None:
    print("\n── A refusal in a handler ──")
    app = HyperApp(title="upload-policy", debug=False)

    @app.post("/up")
    async def up(request):
        POLICY.accept(upload("photo.png", HTML))
        return {"ok": True}

    response = TestClient(app).post("/up", json={})
    body = response.json()
    check(
        "is the unified 400 carrying the policy's message",
        response.status == 400 and "not a .png file" in body.get("detail", ""),
        f"{response.status} {body}",
    )


def main() -> int:
    declarations()
    accepting()
    asyncio.run(serving())
    form_fields()
    over_http()
    return finish()


if __name__ == "__main__":
    run_main(main)
