# File Uploads

HyperDjango supports three upload modes that the framework selects automatically
based on file size. All modes use the same API — handlers don't need to know
which mode is active.

## Three Upload Modes

### Mode 1: Memory (default for small files)

Files smaller than `FILE_UPLOAD_MAX_MEMORY_SIZE` (default 2.5 MB) are buffered
in memory. This is the fastest path — zero disk I/O.

```python
@app.post("/upload")
async def upload(request):
    files = await request.files()
    photo = files["photo"]
    photo.data  # bytes — in memory
    photo.size  # int
    photo.in_memory  # True
```

### Mode 2: Disk Spill (for medium/large files)

Files larger than the memory threshold are written to a temporary file during
multipart parsing. `.data` reads from disk lazily. `.path` gives the temp file
path for zero-copy operations.

```python
@app.post("/upload-large")
async def upload_large(request):
    files = await request.files()
    video = files["video"]
    video.in_memory  # False
    video.path  # "/tmp/hyper_upload_abc123" — temp file
    video.size  # int — known without reading

    # Stream from disk in chunks (bounded memory)
    async for chunk in video.chunks():
        await process(chunk)
```

### Mode 3: Pass-Through Streaming (for proxying to S3/CDN)

For multi-GB uploads proxied to external services, the body is never buffered
at all. Bytes flow directly from the TCP socket to your handler in chunks.

```python
@app.post("/proxy-to-s3")
async def proxy_to_s3(request):
    async for chunk in request.stream():
        await s3_client.upload_part(chunk)
```

This mode activates automatically when `Content-Length` exceeds `MAX_BODY_SIZE`
(default 10 MB). The Zig server reads chunks from the TCP socket on demand —
bounded memory regardless of upload size.

## UploadedFile API

Instances are returned by `request.files()` — not user-instantiated.

```python
class UploadedFile:
    filename: str  # Original filename from Content-Disposition
    content_type: str  # MIME type from Content-Type header

    @property
    def data(self) -> bytes:
        """Full file content. Reads from disk if spilled."""

    @property
    def size(self) -> int:
        """File size in bytes."""

    @property
    def path(self) -> str | None:
        """Temp file path (disk mode), or None."""

    @property
    def in_memory(self) -> bool:
        """True if file data is in RAM."""

    async def chunks(self, chunk_size: int = 0) -> AsyncIterator[bytes]:
        """Stream file content in chunks. Works for all modes."""
```

## Upload policy

What an upload may be is declared once, as an `UploadPolicy`
(`hyperdjango.uploads`), and the same value validates it and serves it back:

```python
from hyperdjango.uploads import UploadPolicy, serve_upload

ATTACHMENTS = UploadPolicy(
    types={  # the allowlist AND the stored type
        "pdf": "application/pdf",
        "png": "image/png",
        "txt": "text/plain; charset=utf-8",
    },
    max_file_bytes=10 * 1024 * 1024,  # required; no unlimited default
    max_files=5,  # per request, per field
    max_total_bytes=20 * 1024 * 1024,  # default max_file_bytes * max_files
    inline_types={"image/png"},  # raster images only
)

accepted = ATTACHMENTS.accept(uploaded)  # UploadRefused → the unified 400
key = await storage.save(accepted.name, accepted.data)
row = Attachment(name=accepted.name, content_type=accepted.content_type, key=key)

# the download
return await serve_upload(
    storage,
    row.key,
    filename=row.name,
    content_type=row.content_type,
    policy=ATTACHMENTS,
)
```

- **The type is the table's, never the client's.** A `notes.txt` part declared
  `text/html` is stored as `text/plain`. Where the type has a file signature
  (PNG, JPEG, GIF, WebP, BMP, PDF, ZIP and the Office formats), the first bytes must
  carry it, so a script named `photo.png` is refused.
- **The name is cleaned**: no directories, no control or bidi characters, no
  leading dots, at most 200 characters with the extension kept
  (`clean_upload_name`). A refusal never quotes the client's name.
- **Serving**: the stored type only when the policy issues it (a row written
  any other way is `application/octet-stream`), `X-Content-Type-Options:
  nosniff`, a sandboxing `Content-Security-Policy`, and `Content-Disposition:
  attachment` — `inline` only for a type in `inline_types`, which may only be
  PNG, JPEG, GIF or WebP. A key the storage does not hold is the unified 404.
- A file stored without its type (a model `FileField` column holds only the
  storage name) is served with `policy.type_for_name(name)`.
- `forms.FileField(policy=)` / `MultipleFileField(policy=)` apply the same
  policy to a form and clean to `AcceptedUpload` (see `docs/forms-guide.md`);
  `rest.FileUploadField(policy=)` / `ImageUploadField(policy=)` apply it to a
  serializer (see `docs/rest.md`). An image field takes only a policy that
  issues raster images; SVG is taken, if at all, as a download.

## request.stream()

For pass-through proxying without multipart parsing:

```python
async def stream(self, chunk_size: int = 0) -> AsyncIterator[bytes]:
    """Stream raw body bytes directly from the TCP socket."""
```

When the body exceeds `MAX_BODY_SIZE`, chunks are pulled from the Zig server's
TCP socket reader via FFI — true streaming with bounded memory. For small bodies
or TestClient, falls back to yielding the buffered body in chunks.

## Settings

| Setting                       | Type | Default | Description                                                            |
| ----------------------------- | ---- | ------- | ---------------------------------------------------------------------- |
| `MAX_BODY_SIZE`               | int  | 10 MB   | Threshold: bodies smaller are buffered in memory, larger use streaming |
| `FILE_UPLOAD_MAX_MEMORY_SIZE` | int  | 2.5 MB  | Per-file threshold: smaller in memory, larger spill to disk            |
| `FILE_UPLOAD_MAX_SIZE`        | int  | none    | Per-file max size during parsing (`none` = no limit; 0 refused)        |
| `FILE_UPLOAD_TEMP_DIR`        | str  | `""`    | Temp directory for spilled files (empty = system default)              |
| `STREAM_BODY_CHUNK_SIZE`      | int  | 256 KB  | Chunk size for `request.stream()` and `UploadedFile.chunks()`          |
| `REQUEST_BODY_MIN_RATE`       | int  | 1024 B/s | A body streamed past `MAX_BODY_SIZE` below this rate (after the grace) is refused with 408; 0 = no floor |
| `REQUEST_BODY_MIN_RATE_GRACE_MS` | int | 5000 ms | Grace before `REQUEST_BODY_MIN_RATE` applies |

## Architecture

```
Small body (< MAX_BODY_SIZE):
  Zig reads full body → PyBytes → request.body → parse multipart → UploadedFile(memory)

Large body (>= MAX_BODY_SIZE):
  Zig stores socket + Content-Length in thread-local
  Python handler calls request.stream() → Zig reads chunk from socket → yields to Python
  OR: multipart parts with files > FILE_UPLOAD_MAX_MEMORY_SIZE spill to temp files
```

The streaming path uses the same Zig worker thread for both the socket read and
the Python handler — no cross-thread coordination, no GIL (Python 3.15t
free-threaded).
