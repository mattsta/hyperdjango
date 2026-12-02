"""
Static file serving, finding, collecting, and manifest storage.

Production-ready static file pipeline inspired by Django's staticfiles,
modernized for HyperApp. Supports:

- **StaticFilesFinder**: Locate files across multiple source directories
- **StaticFilesMiddleware**: Serve with ETag, gzip, Cache-Control, If-Modified-Since
- **ManifestStaticFilesStorage**: Content-hash filenames + staticfiles.json manifest
- **collectstatic**: Collect, hash, compress, generate manifest

Usage:
    from hyperdjango.staticfiles import (
        StaticFilesMiddleware, StaticFilesFinder,
        ManifestStaticFilesStorage, get_static_url,
    )

    # Dev: serve static files with caching headers, under STATIC_URL
    app.use(StaticFilesMiddleware(
        static_dirs=["static", "node_modules"],
    ))

    # Production: collect with hashed filenames
    storage = ManifestStaticFilesStorage(
        static_dirs=["static"],
        static_root="collected_static",
    )
    storage.collectstatic()

    # Template: resolve hashed URL (under STATIC_URL, "/static/" by default)
    url = get_static_url("css/styles.css")  # "/static/css/styles.a1b2c3d4e5f6.css"

The URL prefix is the ``STATIC_URL`` setting, read in one place:
``{{ static() }}`` / ``{{ static_url() }}`` link :func:`static_url_prefix`, and
the middleware (which is also what the application's ``static=`` serves through) serves
:func:`static_path_prefix` (its path) -- so the link a template writes is the
path the server answers, and a CDN ``STATIC_URL`` pulls that same path.
"""

import contextlib
import gzip
import os
import re
import shutil
import sys
import threading
import urllib.parse
import uuid
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from pathlib import Path

# Native Zig static file helpers. Required, like every other native import
# here: there is no Python path for reading a file and hashing it.
from hyperdjango._hyperdjango_native import (
    _file_read_with_hash as _native_read_with_hash,
)

# `email.utils.formatdate(t, usegmt=True)` builds the same RFC 7231 string, but
# it gets there through `time.gmtime`, which holds a process-global mutex in
# libc: measured at 1.20x best thread scaling and 0.43x at twenty-four threads,
# so it takes throughput away as workers are added. Every static response
# stamps a Last-Modified header.
from hyperdjango._hyperdjango_native import _time_format_http
from hyperdjango.boundedmap import BoundedMap, Eviction, LockedBoundedMap
from hyperdjango.cachecontrol import not_modified
from hyperdjango.clock import unix_time
from hyperdjango.conf import DEFAULTS, STATIC_FILE_MAX_AGE, get_setting
from hyperdjango.immortal_compat import immortal, pin_class
from hyperdjango.native import _tls_get, _tls_set
from hyperdjango.native._crypto import md5_hex, md5_hex_truncated

# Membership sets for hot-path checks
_GET_HEAD_METHODS = frozenset({"GET", "HEAD"})
_SUPPORTED_MANIFEST_VERSIONS = frozenset({"1.0", "1.1"})
from typing import ClassVar

from hyperdjango.middleware.ordering import MiddlewareOrder
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.response import Response, guess_content_type
from hyperdjango.security import SecurityEvent, record_security_event
from hyperdjango.threadstate import thread_slot

# ---------------------------------------------------------------------------
# Content types that benefit from gzip compression
# ---------------------------------------------------------------------------

_COMPRESSIBLE_TYPES = frozenset(
    {
        "text/html",
        "text/css",
        "text/javascript",
        "text/plain",
        "text/xml",
        "application/json",
        "application/javascript",
        "application/xml",
        "application/xhtml+xml",
        "image/svg+xml",
        "application/manifest+json",
        "application/wasm",
    }
)

# File extensions for CSS/JS that may contain URL references
_CSS_EXTENSIONS = frozenset({".css"})
_JS_EXTENSIONS = frozenset({".js", ".mjs"})

# Regex patterns for URL references in CSS
_CSS_URL_PATTERN = immortal(
    re.compile(
        r"""url\(\s*(['"]?)(.+?)\1\s*\)""",
        re.IGNORECASE,
    )
)
_CSS_IMPORT_PATTERN = immortal(
    re.compile(
        r"""@import\s+(['"])(.+?)\1""",
        re.IGNORECASE,
    )
)

# Matches regions of CSS where url()/@import must NOT be rewritten:
# block comments, double-quoted strings, single-quoted strings, and CSS
# escape sequences. Avoids corrupting url()/@import tokens that appear inside
# string literals or comments (e.g. content: "url(fake.png)").
_CSS_IGNORED_BLOCK_PATTERN = immortal(
    re.compile(
        r"""(/\*.*?\*/)|("(?:\\.|[^"\\])*")|('(?:\\.|[^'\\])*')|(\\.)""",
        re.DOTALL,
    )
)

# ---------------------------------------------------------------------------
# Static Files Finder
# ---------------------------------------------------------------------------


@dataclass
class StaticFilesFinder:
    """Locate static files across multiple source directories.

    Each directory is searched in order. First match wins.
    Supports optional prefix per directory: ("vendor", "/path/to/vendor/static")
    maps files like "vendor/jquery.js" → /path/to/vendor/static/jquery.js.
    """

    dirs: list[str | tuple[str, str]] = field(default_factory=list)
    _locations: list[tuple[str, str]] = field(default=None, init=False, repr=False)

    def __post_init__(self):
        self._locations = []
        for entry in self.dirs:
            if isinstance(entry, (list, tuple)) and len(entry) == 2:
                prefix, path = entry
                prefix = prefix.strip("/")
            else:
                prefix = ""
                path = str(entry)
            abs_path = str(Path(path).resolve())
            if Path(abs_path).is_dir():
                self._locations.append((prefix, abs_path))

    def find(self, path: str) -> str | None:
        """Find the absolute filesystem path for a static file.

        Returns None if not found.
        """
        path = path.lstrip("/")
        for prefix, root in self._locations:
            if prefix:
                if not path.startswith(prefix + "/"):
                    continue
                rel_path = path[len(prefix) + 1 :]
            else:
                rel_path = path

            # Prevent path traversal
            rel_path = os.path.normpath(rel_path)
            if rel_path.startswith("..") or Path(rel_path).is_absolute():
                continue

            # Deny dotfiles/dotdirs and the manifest — mirror list_all()'s skip
            # so that /static/.env, /static/.git/config, and staticfiles.json are
            # never disclosed even when present on disk under a static root.
            segments = rel_path.replace(os.sep, "/").split("/")
            if any(seg.startswith(".") for seg in segments):
                continue
            if segments[-1] == "staticfiles.json":
                continue

            full = str(Path(root) / rel_path)
            # Ensure resolved path is within root
            try:
                real_full = str(Path(full).resolve())
                real_root = str(Path(root).resolve())
                if (
                    not real_full.startswith(real_root + os.sep)
                    and real_full != real_root
                ):
                    continue
            except OSError, ValueError:
                continue

            if Path(full).is_file():
                return full
        return None

    def list_all(
        self, ignore_patterns: list[str] | None = None
    ) -> list[tuple[str, str]]:
        """List all static files as (relative_path, absolute_path) pairs.

        Deduplicates: first occurrence of a relative path wins.
        """
        seen = set()
        results = []
        ignore = set(ignore_patterns or [])

        for prefix, root in self._locations:
            for dirpath, dirnames, filenames in os.walk(root):
                # Skip hidden directories
                dirnames[:] = [d for d in dirnames if not d.startswith(".")]

                for filename in filenames:
                    if filename.startswith("."):
                        continue
                    if any(filename.endswith(pat.lstrip("*")) for pat in ignore):
                        continue

                    abs_path = str(Path(dirpath) / filename)
                    rel_from_root = os.path.relpath(abs_path, root)

                    rel_path = f"{prefix}/{rel_from_root}" if prefix else rel_from_root

                    # Normalize separators
                    rel_path = rel_path.replace(os.sep, "/")

                    if rel_path not in seen:
                        seen.add(rel_path)
                        results.append((rel_path, abs_path))

        return sorted(results, key=lambda x: x[0])


# ---------------------------------------------------------------------------
# Static Files Middleware (development + production serving)
# ---------------------------------------------------------------------------


def _accepts_gzip(accept_encoding: str) -> bool:
    """Return True if the client accepts gzip per RFC 7231 §5.3.4.

    A plain substring test (``"gzip" in header``) is wrong: it treats
    ``gzip;q=0`` — an *explicit refusal* — as acceptance. Parse each
    ``token;q=value`` pair (token match case-insensitive) and honor
    q-values: gzip is acceptable when it is listed with q>0, or when no
    explicit gzip entry exists but a wildcard ``*`` has q>0.
    """
    if not accept_encoding:
        return False
    gzip_q = None
    star_q = None
    for part in accept_encoding.split(","):
        part = part.strip()
        if not part:
            continue
        token, _, params = part.partition(";")
        token = token.strip().lower()
        q = 1.0
        if params:
            for param in params.split(";"):
                param = param.strip()
                if param[:2].lower() == "q=":
                    try:
                        q = float(param[2:].strip())
                    except ValueError:
                        q = 0.0
                    break
        if token == "gzip":
            gzip_q = q
        elif token == "*":
            star_q = q
    if gzip_q is not None:
        return gzip_q > 0
    if star_q is not None:
        return star_q > 0
    return False


def _parse_byte_range(range_header: str, size: int):
    """Parse a single HTTP byte range against a content length.

    Returns ``(start, end)`` inclusive for a satisfiable range, the string
    ``"invalid"`` for a syntactically-valid-but-unsatisfiable range (→ 416),
    or ``None`` when the header isn't a single-range request we handle (the
    caller then serves the full body). Multi-range requests are declined
    (None) so the whole file is served — always correct, just not optimal.
    """
    if not range_header.startswith("bytes="):
        return None
    spec = range_header[len("bytes=") :].strip()
    if "," in spec or "-" not in spec:
        return None
    start_s, _, end_s = spec.partition("-")
    try:
        if start_s == "":
            # Suffix range: final N bytes.
            n = int(end_s)
            if n <= 0:
                return "invalid"
            start = max(0, size - n)
            end = size - 1
        else:
            start = int(start_s)
            end = int(end_s) if end_s else size - 1
    except ValueError:
        return None
    if size == 0 or start >= size or start > end:
        return "invalid"
    end = min(end, size - 1)
    return (start, end)


def _is_hashed_filename(path: str) -> bool:
    """Check if filename contains a content hash (e.g., styles.a1b2c3d4e5f6.css).

    Requires exactly STATICFILES_HASH_LENGTH hex chars (matching
    ManifestStaticFilesStorage.hash_length — the generation side) to
    minimize false positives on filenames like chart.d3.js. Recognition
    must track generation: if the setting is changed to 8 or 16, hashed
    assets must still be recognized so the ``immutable`` Cache-Control is
    applied.
    """
    hash_len = int(get_setting("STATICFILES_HASH_LENGTH"))
    name = Path(path).name
    parts = name.rsplit(".", 2)
    if len(parts) >= 3:
        potential_hash = parts[-2]
        if len(potential_hash) == hash_len and all(
            c in "0123456789abcdef" for c in potential_hash
        ):
            return True
    return False


#: One cached static file: content, pre-compressed body (or None), content
#: type, etag, and the modification time the bytes were read at.
type _StaticEntry = tuple[bytes, bytes | None, str, str, float]


# ─── The per-thread front ─────────────────────────────────────────────────────
#
# The file cache is one map the whole process shares (its byte budget bounds
# the PROCESS), and a hit on a shared map cannot scale: the hit took the lock
# to mark the entry recently used, and even a lock-free read of a shared map
# takes a reference on the STORED key and on the entry handed back -- both
# evictable, so neither may be pinned (docs/performance-ramp.md rule 14).
# static_file_cache_hit read 12-14 % of the machine's control at 24 threads.
#
# So a process-lifetime server (``StaticFilesMiddleware.pin_process_lifetime``)
# keeps, per thread, a FRONT: a bounded map of that thread's own records
# (``_StaticFront``), reached through a native thread slot. A repeat hit on a
# thread reads its own key, its own record and its own copy of the
# modification time, and hands back its own tuple: nothing another thread
# writes. The bytes are the store's own objects -- a front never copies a
# file, so it adds no bytes to the budget.
#
# One invariant keeps the budget exact and the front honest: **a key is in a
# thread's front only while the shared store holds, under that key, the very
# entry the record was copied from.** A record is made under the store's lock
# from the entry the store holds at that moment; every path that removes or
# replaces an entry -- the budget's eviction (``on_evict``), a stale entry
# dropped, a re-store, ``clear_cache`` -- drops the key from every thread's
# front in the same critical section. The owner drops its own stale record
# without the lock: removing never breaks the invariant.
#
# Recency ("recently used stays"): a hit a front answers does not reach the
# store, so every ``STATIC_FRONT_REFRESH_HITS``-th one takes the lock once and
# marks the store's entry most recently used. A file served only from fronts
# is therefore never the store's coldest while it is being read. A server
# that is not process-lifetime keeps no fronts and marks every hit, exact LRU.

#: ``{id(server): BoundedMap[path, _StaticFront]}`` for this thread. Only a
#: pinned server has fronts, and a pinned server never dies, so its id is
#: never reused.
_STATIC_FRONT_SLOT: int = thread_slot("staticfiles.cache_front")

#: Records one thread's front holds for one server; past it the record made
#: first gives way and its next hit reads the shared store again.
STATIC_FRONT_MAX_ENTRIES = 1024

#: Front hits per record between two recency marks on the shared store.
STATIC_FRONT_REFRESH_HITS = 64


@dataclass(slots=True, init=False)
class _StaticFront:
    """One cached file as one thread's front holds it.

    ``entry`` is the thread's own tuple over the store's own objects, with
    ``mtime`` -- the thread's own float, compared on every hit -- in place of
    the store's. ``left`` counts the hits until the next recency mark;
    ``shared`` is the store's entry the record was copied from, so the mark
    lands only while the store still holds it. The ``__init__`` is written
    out: a generated one reads a shared closure cell per defaulted field.
    """

    entry: _StaticEntry
    mtime: float
    left: int
    shared: _StaticEntry

    def __init__(self, shared: _StaticEntry) -> None:
        content, gzipped, content_type, etag, mtime = shared
        # A new float: the store's is an object every thread's copy would share.
        own_mtime = mtime + 0.0
        self.entry = (content, gzipped, content_type, etag, own_mtime)
        self.mtime = own_mtime
        self.left = STATIC_FRONT_REFRESH_HITS
        self.shared = shared


pin_class(_StaticFront)


@dataclass
class StaticFilesMiddleware:
    """Serve static files with proper caching headers.

    Features:
    - ETag (MD5 of content) with If-None-Match → 304
    - If-Modified-Since → 304 based on file mtime
    - Cache-Control headers (configurable max_age)
    - Gzip compression for compressible content types
    - Immutable caching for content-hashed filenames
    - Content-type auto-detection
    - Path traversal prevention

    Usage:
        app.use(StaticFilesMiddleware(
            static_dirs=["static"],
            max_age=STATIC_FILE_MAX_AGE,  # 1 hour for dev
            gzip_min_size=1024,    # Compress files > 1KB
        ))

        # Production with manifest:
        app.use(StaticFilesMiddleware(
            static_root="collected_static",
            max_age=STATIC_FILE_IMMUTABLE_MAX_AGE,  # 1 year for hashed files
            immutable=True,
        ))

    The URL prefix is ``STATIC_URL``'s path (:func:`static_path_prefix`), the one
    the template helpers link with. ``prefix=`` names another one for this
    middleware alone (a second static mount); the template helpers keep
    linking ``STATIC_URL``.
    """

    middleware_order: ClassVar[MiddlewareOrder] = MiddlewareOrder(
        reason=(
            "No requirement: a static file is served from the path alone. "
            "Register it outermost so a static asset skips the rest of the "
            "stack."
        )
    )

    # Source directories for finding files (dev mode)
    static_dirs: list[str | tuple[str, str]] = field(default_factory=list)
    # Collected static root (production mode)
    static_root: str | None = None
    # URL path to intercept: None is STATIC_URL's (static_path_prefix())
    prefix: str | None = None
    # Cache-Control max-age in seconds
    max_age: int = STATIC_FILE_MAX_AGE
    # Add immutable directive for content-hashed files
    immutable: bool = False
    # Minimum size for gzip compression (0 = disable)
    gzip_min_size: int = 1024
    # Enable in-memory file cache for repeated serves
    use_cache: bool = True
    # Maximum cache size in bytes (0 = unlimited)
    max_cache_bytes: int = 256 * 1024 * 1024  # 256MB default

    # Internal state
    _finder: StaticFilesFinder | None = field(default=None, init=False, repr=False)
    # (content, gzipped, content type, etag, mtime) by cleaned path, within
    # max_cache_bytes. Shared by every serving thread: the budget bounds the
    # PROCESS's memory, which per-thread copies would multiply. LRU by read: a
    # hit on the store is marked recently used, and a process-lifetime server
    # answers a thread's repeat hits from that thread's front and marks the
    # store once per STATIC_FRONT_REFRESH_HITS of them (see _StaticFront). A
    # BoundedMap held under _cache_lock, the one writer, rather than a
    # LockedBoundedMap: the store's hit is lock-bound, and the extra frame a
    # LockedBoundedMap.get adds measured -23 % on one thread and -9 % on
    # twenty-four, so its lookup and reorder are two C calls inline under the
    # lock. Built in __post_init__ from max_cache_bytes; told each key its
    # budget evicts, which it drops from every front.
    _file_cache: BoundedMap[str, _StaticEntry] = field(
        default=None, init=False, repr=False
    )
    _cache_lock: threading.Lock = field(
        default_factory=threading.Lock, init=False, repr=False
    )
    # Every thread's front for this server, so a removal under _cache_lock
    # reaches them all (appended under it, once per thread). Empty unless the
    # server is process-lifetime (pin_process_lifetime turns fronts on).
    _fronts: list[BoundedMap[str, _StaticFront]] = field(
        default_factory=list, init=False, repr=False
    )
    _fronted: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        # 0 means no budget: a bound past any memory, so the total is still
        # kept and an operator reading it sees what the cache holds.
        self._file_cache = BoundedMap(
            max_bytes=self.max_cache_bytes if self.max_cache_bytes > 0 else sys.maxsize,
            eviction=Eviction.LRU,
            on_evict=self._drop_from_fronts,
        )
        # Wire settings: STATIC_URL, STATIC_ROOT, STATIC_MAX_AGE_SECONDS, STATICFILES_DIRS
        self.prefix = (
            static_path_prefix() if self.prefix is None else _path_of(self.prefix)
        )

        setting_root = get_setting("STATIC_ROOT")
        if self.static_root is None and setting_root:
            self.static_root = setting_root

        setting_max_age = get_setting("STATIC_MAX_AGE_SECONDS")
        if (
            self.max_age == STATIC_FILE_MAX_AGE
            and setting_max_age != STATIC_FILE_MAX_AGE
        ):
            self.max_age = setting_max_age

        setting_dirs = get_setting("STATICFILES_DIRS")
        if not self.static_dirs and setting_dirs:
            self.static_dirs = list(setting_dirs)

        # Wire gzip_min_size from settings if still at default
        setting_gzip = get_setting("STATICFILES_GZIP_MIN_SIZE")
        if self.gzip_min_size == 1024 and setting_gzip != 1024:
            self.gzip_min_size = int(setting_gzip)

        # Set up finder from static_dirs or static_root
        dirs = list(self.static_dirs)
        if self.static_root and Path(self.static_root).is_dir():
            dirs.append(self.static_root)
        if dirs:
            self._finder = StaticFilesFinder(dirs=dirs)
            # Share the finder for dev-mode versioned URL resolution
            set_dev_finder(self._finder)

    async def __call__(self, request, call_next):
        """Middleware entry point."""
        response = self.respond(request)
        if response is not None:
            return response
        return await call_next(request)

    def respond(self, request) -> Response | None:
        """The file ``request`` names under this server's prefix, or None.

        A GET or HEAD whose path is the prefix plus a file under one of the
        directories is answered (``304`` when the client's copy is current);
        anything else is None and left to whoever is next -- the rest of the
        chain, or ``HyperApp(static=)``'s route-miss fallback, which serves
        through this same method.
        """
        path = request.path
        # Only intercept requests matching our prefix, and only GET/HEAD.
        if not path.startswith(self.prefix) or request.method not in _GET_HEAD_METHODS:
            return None
        # Strip prefix to get relative file path
        rel_path = path[len(self.prefix) :]
        if not rel_path:
            return None
        return self._serve_file(rel_path, request)

    def _serve_file(self, rel_path: str, request) -> Response | None:
        """Serve a static file with caching headers."""
        # Percent-decode for defense in depth (e.g., %2e%2e → ..)
        rel_path = urllib.parse.unquote(rel_path)

        # Prevent path traversal
        clean = os.path.normpath(rel_path)
        if clean.startswith("..") or Path(clean).is_absolute():
            # The refusal was already correct and already silent. A request
            # that walks out of the static root is not a typo — it is someone
            # probing — and it left no record at all, so a scan showed up in
            # the access log (when one was installed) as a run of ordinary
            # 404s. The path is not echoed into the detail: it is attacker-
            # chosen and log_from_request already records it as its own field.
            record_security_event(
                SecurityEvent.PATH_TRAVERSAL_ATTEMPT,
                request,
                detail="static file request escaped the static root",
            )
            return None

        # Resolve on disk first (cheap: path join + is_file). We need the path
        # to stat-validate any cache hit against the file's current mtime.
        abs_path = None
        if self._finder:
            abs_path = self._finder.find(clean)
        if abs_path is None:
            return None

        # Current on-disk mtime — used both to validate cache entries and for
        # conditional (If-Modified-Since) responses.
        try:
            current_mtime = Path(abs_path).stat().st_mtime
        except OSError:
            current_mtime = unix_time()

        # Check the file cache, but only trust it if the file hasn't changed.
        # Without this, an edited file is served stale until restart — and
        # get_static_url_versioned's ?v=<hash> cache-busts straight into the
        # SAME stale bytes because the middleware never re-reads them.
        if self.use_cache:
            cached = self._cached_file(clean, current_mtime)
            if cached is not None:
                content, gzipped, content_type, etag, mtime = cached
                return self._build_response(
                    request,
                    content,
                    gzipped,
                    content_type,
                    etag,
                    mtime,
                    clean,
                )

        # Read file + compute hash in one native pass
        try:
            content, full_hash = _native_read_with_hash(abs_path)
            etag = full_hash[:12]
        except OSError, PermissionError:
            return None

        # Content type — the same guess-plus-charset Response.file() uses, so
        # a text asset carries its charset whichever of the two answers for it.
        content_type = guess_content_type(abs_path)

        mtime = current_mtime

        # Pre-compress for compressible types when caching (compress once, serve many)
        # When not caching, compression happens in _build_response on-demand
        gzipped = None
        if self.use_cache and self.gzip_min_size and len(content) >= self.gzip_min_size:
            base_type = content_type.split(";")[0].strip()
            if base_type in _COMPRESSIBLE_TYPES:
                gzipped = gzip.compress(content, compresslevel=6)

        # Cache for future requests (thread-safe LRU with eviction)
        if self.use_cache:
            self._store_file(clean, content, gzipped, content_type, etag, mtime)

        return self._build_response(
            request, content, gzipped, content_type, etag, mtime, clean
        )

    def pin_process_lifetime(self) -> None:
        """Declare this server the process's own: pin it, its store, its lock,
        its front registry and its finder, and turn on per-thread fronts.

        Called by the application for the static server it serves through
        (``HyperApp(static=)`` and a ``StaticFilesMiddleware`` in its chain).
        Fronts are only for a server that lives as long as the process: each
        thread's slot then refers to it for the life of the thread, keyed by
        its id, which a server that is never collected never hands on.
        """
        pin_class(StaticFilesMiddleware)
        immortal(self)
        immortal(self._file_cache)
        immortal(self._cache_lock)
        immortal(self._fronts)
        if self._finder is not None:
            immortal(self._finder)
        self._fronted = True

    def _cached_file(self, clean: str, current_mtime: float) -> _StaticEntry | None:
        """The cached entry for ``clean`` if it was read at ``current_mtime``.

        A hit this thread has served before is answered from its front (see
        ``_StaticFront``); one it has not is answered by the shared store,
        marked most recently used and copied into its front. An entry read at
        another modification time is dropped -- from the store and from every
        front -- so the caller re-reads the file.
        """
        if self._fronted:
            fronts = _tls_get(_STATIC_FRONT_SLOT)
            if fronts is not None:
                front = fronts.get(id(self))
                if front is not None:
                    record = front.get(clean)
                    if record is not None:
                        if record.mtime == current_mtime:
                            left = record.left - 1
                            if left:
                                record.left = left
                                return record.entry
                            record.left = STATIC_FRONT_REFRESH_HITS
                            self._mark_used(clean, record.shared)
                            return record.entry
                        # Read at another modification time: this thread's
                        # record goes now, the store's entry and every other
                        # front's below.
                        front.pop(clean, None)
        cache = self._file_cache
        with self._cache_lock:
            cached = cache.get(clean)
            if cached is not None:
                if cached[4] == current_mtime:
                    # The LRU read, inlined: see _file_cache for the measurement.
                    # bounded-map: LRU reorder under _cache_lock, the one writer
                    cache.move_to_end(clean)
                    if self._fronted:
                        self._fill_front(clean, cached)
                else:
                    # Stale: dropped, and the caller re-reads the file.
                    cache.pop(clean)
                    self._drop_from_fronts(clean)
                    cached = None
        return cached

    def _mark_used(self, clean: str, shared: _StaticEntry) -> None:
        """Mark the store's entry for ``clean`` most recently used, for hits a
        front answered -- while the store still holds that very entry."""
        cache = self._file_cache
        with self._cache_lock:
            if cache.get(clean) is shared:
                # bounded-map: LRU reorder under _cache_lock, the one writer
                cache.move_to_end(clean)

    def _fill_front(self, clean: str, shared: _StaticEntry) -> None:
        """Copy the store's entry into this thread's front. Caller holds
        ``_cache_lock`` and has just read ``shared`` from the store."""
        fronts: dict[int, BoundedMap[str, _StaticFront]] | None = _tls_get(
            _STATIC_FRONT_SLOT
        )
        if fronts is None:
            fronts = {}
            _tls_set(_STATIC_FRONT_SLOT, fronts)
        key = id(self)
        front = fronts.get(key)
        if front is None:
            front = BoundedMap(STATIC_FRONT_MAX_ENTRIES)
            fronts[key] = front
            self._fronts.append(front)
        front[clean] = _StaticFront(shared)

    def _drop_from_fronts(self, clean: str) -> None:
        """Drop ``clean`` from every thread's front. Caller holds
        ``_cache_lock`` (the store's ``on_evict`` runs inside a store)."""
        for front in self._fronts:
            front.pop(clean, None)

    def _store_file(
        self,
        clean: str,
        content: bytes,
        gzipped: bytes | None,
        content_type: str,
        etag: str,
        mtime: float,
    ) -> None:
        """Keep a file's bytes for later serves, evicting the least recently
        used entries until the byte budget holds them.

        A single file bigger than the whole budget is not kept (the map
        refuses it): evicting every other entry to hold one oversized file
        would thrash the cache. It is served directly.
        """
        entry_size = len(content) + (len(gzipped) if gzipped else 0)
        with self._cache_lock:
            # A re-store replaces the entry the fronts copied (and an
            # oversized one removes it): the key leaves them first. What the
            # budget evicts to make room leaves them through on_evict.
            self._drop_from_fronts(clean)
            self._file_cache.put(
                clean, (content, gzipped, content_type, etag, mtime), entry_size
            )

    def _build_response(
        self,
        request,
        content: bytes,
        gzipped: bytes | None,
        content_type: str,
        etag: str,
        mtime: float,
        path: str,
    ) -> Response:
        """Build response with caching headers, conditional responses, and compression."""
        quoted_etag = f'"{etag}"'

        # If-None-Match → 304 (the one reader: a list, weak tags, `*`)
        if not_modified(request.headers, quoted_etag):
            return Response(
                body=b"",
                status=304,
                headers={
                    "etag": quoted_etag,
                    "cache-control": self._cache_control(path),
                    "x-content-type-options": "nosniff",
                },
            )

        # Check If-Modified-Since → 304
        if_modified_since = request.headers.get("if-modified-since", "")
        if if_modified_since:
            try:
                ims_dt = parsedate_to_datetime(if_modified_since)
                if mtime <= ims_dt.timestamp():
                    return Response(
                        body=b"",
                        status=304,
                        headers={
                            "etag": quoted_etag,
                            "cache-control": self._cache_control(path),
                            "x-content-type-options": "nosniff",
                        },
                    )
            except ValueError, TypeError:
                pass

        # Build headers
        headers = {
            "content-type": content_type,
            "etag": quoted_etag,
            "cache-control": self._cache_control(path),
            "content-length": str(len(content)),
            "vary": "Accept-Encoding",
            # Advertise byte-range support so clients (video/audio players,
            # resumable downloaders) know they may issue Range requests.
            "accept-ranges": "bytes",
            # MIME-sniffing hardening: stop browsers from re-interpreting a
            # generic/octet-stream asset as executable HTML/JS. Inherited by the
            # 206 range branch below (range_headers = dict(headers)).
            "x-content-type-options": "nosniff",
        }

        # Last-Modified. `mtime // 1` floors rather than truncating toward
        # zero, matching what gmtime does with the fractional second — the two
        # only differ before the epoch, but "only differ on inputs we do not
        # expect" is how a header quietly goes off by a second.
        with contextlib.suppress(ValueError, OSError, OverflowError):
            headers["last-modified"] = _time_format_http(
                int(mtime // 1) * 1_000_000_000
            )

        # Byte-Range handling (single range only). Ranges apply to the identity
        # representation, so a satisfiable Range short-circuits compression and
        # returns 206 with a slice; an unsatisfiable one returns 416.
        range_header = request.headers.get("range", "")
        # If-Range (RFC 7233 §3.2): when a client resumes a download it may send
        # `If-Range: <validator>` alongside `Range:`. If the validator still
        # matches the current representation, honor the Range (206); if the
        # representation CHANGED, the Range must be IGNORED and the full 200 body
        # returned (never a 206 slice of the new file). Only a strong comparison
        # is valid for If-Range, so weak etags (W/"...") never match.
        if range_header and request.headers.get("if-range", ""):
            if_range = request.headers.get("if-range", "").strip()
            if if_range.startswith('"'):
                # Entity-tag validator — strong comparison against current ETag.
                range_applicable = if_range == quoted_etag
            elif if_range.startswith("W/"):
                # Weak validator is not usable with If-Range → ignore Range.
                range_applicable = False
            else:
                # HTTP-date validator — compare against Last-Modified (1s res).
                try:
                    ir_dt = parsedate_to_datetime(if_range)
                    # bounded: both sides are seconds — one from this file's own
                    # stat, one from a datetime the RFC 5322 parser produced,
                    # which cannot hold a year outside datetime's own range
                    range_applicable = int(mtime) == int(ir_dt.timestamp())
                except ValueError, TypeError:
                    range_applicable = False
            if not range_applicable:
                # Representation changed — drop the Range, serve full 200 below.
                range_header = ""
        if range_header:
            parsed = _parse_byte_range(range_header, len(content))
            if parsed == "invalid":
                # The unified error body, the same one ``Response.file`` answers
                # an unsatisfiable Range with: the size to re-ask with is in
                # Content-Range, and the refusal is readable by a client that
                # parses `detail` out of every failure.
                return Response.error(
                    416,
                    "Range Not Satisfiable",
                    headers={
                        "content-range": f"bytes */{len(content)}",
                        "accept-ranges": "bytes",
                        "etag": quoted_etag,
                        "cache-control": self._cache_control(path),
                        "x-content-type-options": "nosniff",
                    },
                )
            if parsed is not None:
                start, end = parsed
                # bounded: _parse_byte_range answered "invalid" for a start at
                # or past the content length and clamped the end to it, so this
                # slice is inside the file however large the Range header asked
                slice_body = content[start : end + 1]
                range_headers = dict(headers)
                range_headers["content-length"] = str(len(slice_body))
                range_headers["content-range"] = f"bytes {start}-{end}/{len(content)}"
                if request.method == "HEAD":
                    slice_body = b""
                return Response(body=slice_body, status=206, headers=range_headers)

        # Serve compressed content if client accepts gzip
        body = content
        accept_encoding = request.headers.get("accept-encoding", "")
        if _accepts_gzip(accept_encoding):
            if gzipped is not None:
                # Use pre-compressed version (from cache)
                body = gzipped
                headers["content-encoding"] = "gzip"
                headers["content-length"] = str(len(body))
            elif self.gzip_min_size and len(content) >= self.gzip_min_size:
                # Compress on-demand (use_cache=False path)
                base_type = content_type.split(";")[0].strip()
                if base_type in _COMPRESSIBLE_TYPES:
                    body = gzip.compress(content, compresslevel=6)
                    headers["content-encoding"] = "gzip"
                    headers["content-length"] = str(len(body))

        # HEAD request: return headers only
        if request.method == "HEAD":
            body = b""

        return Response(body=body, status=200, headers=headers)

    def _cache_control(self, path: str) -> str:
        """Generate Cache-Control header value."""
        parts = [f"max-age={self.max_age}", "public"]
        # Content-hashed filenames are immutable
        if self.immutable or _is_hashed_filename(path):
            parts.append("immutable")
        return ", ".join(parts)

    def clear_cache(self):
        """Clear the in-memory file cache, and every thread's front of it."""
        with self._cache_lock:
            self._file_cache.clear()
            for front in self._fronts:
                front.clear()


# ---------------------------------------------------------------------------
# Manifest Static Files Storage
# ---------------------------------------------------------------------------


@dataclass
class ManifestStaticFilesStorage:
    """Collect static files with content-hash filenames and a JSON manifest.

    Generates filenames like `css/styles.a1b2c3d4e5f6.css` where the hash
    is the first 12 hex chars of the MD5 digest. Writes a `staticfiles.json`
    manifest mapping original names to hashed names.

    CSS files are post-processed to rewrite url() references to their
    hashed equivalents.

    Usage:
        storage = ManifestStaticFilesStorage(
            static_dirs=["static", "node_modules/bootstrap/dist"],
            static_root="collected_static",
        )

        # Collect all files
        result = storage.collectstatic()
        print(f"Collected {result['copied']} files")

        # Look up hashed URL
        url = storage.url("css/styles.css")
        # → "css/styles.a1b2c3d4e5f6.css"
    """

    static_dirs: list[str | tuple[str, str]] = field(default_factory=list)
    static_root: str = "staticfiles"
    manifest_name: str = "staticfiles.json"
    hash_length: int = 12
    max_post_process_passes: int = 5

    # Internal state
    _finder: StaticFilesFinder | None = field(default=None, init=False, repr=False)
    _manifest: dict[str, str] = field(default_factory=dict, init=False, repr=False)
    _manifest_loaded: bool = field(default=False, init=False, repr=False)

    def __post_init__(self):
        self._finder = StaticFilesFinder(dirs=self.static_dirs)
        # Wire settings if fields are at defaults
        setting_hash_len = get_setting("STATICFILES_HASH_LENGTH")
        if self.hash_length == 12 and setting_hash_len != 12:
            self.hash_length = int(setting_hash_len)
        setting_passes = get_setting("STATICFILES_MAX_POST_PROCESS_PASSES")
        if self.max_post_process_passes == 5 and setting_passes != 5:
            self.max_post_process_passes = int(setting_passes)

    def collectstatic(
        self, clear: bool = False, dry_run: bool = False
    ) -> dict[str, int | list[str]]:
        """Collect all static files into static_root with hashed filenames.

        Returns dict with stats: {copied, skipped, post_processed, errors}.
        """
        root = str(Path(self.static_root).resolve())

        if clear and not dry_run and Path(root).exists():
            shutil.rmtree(root)

        if not dry_run:
            Path(root).mkdir(parents=True, exist_ok=True)

        # Find all source files
        all_files = self._finder.list_all()

        stats = {"copied": 0, "skipped": 0, "post_processed": 0, "errors": []}
        hashed_files = {}

        # Phase 1: Copy and hash all non-CSS/JS files
        adjustable = []
        for rel_path, abs_path in all_files:
            ext = Path(rel_path).suffix.lower()
            if ext in _CSS_EXTENSIONS or ext in _JS_EXTENSIONS:
                adjustable.append((rel_path, abs_path))
            else:
                try:
                    content = Path(abs_path).read_bytes()
                    hashed_name = self._hashed_name(rel_path, content)
                    if not dry_run:
                        self._save_file(root, hashed_name, content)
                        self._save_file(root, rel_path, content)
                    hashed_files[rel_path] = hashed_name
                    stats["copied"] += 1
                # blind-except: collectstatic records a per-file failure in stats and continues collecting the remaining files rather than aborting.
                except Exception as e:
                    stats["errors"].append(f"{rel_path}: {e}")

        # Phase 2: Process CSS/JS files (may reference other files)
        # Multiple passes to resolve transitive references
        for pass_num in range(self.max_post_process_passes):
            changed = False
            for rel_path, abs_path in adjustable:
                try:
                    content = Path(abs_path).read_bytes()

                    ext = Path(rel_path).suffix.lower()
                    if ext in _CSS_EXTENSIONS:
                        # Only CSS is rewritten. Decode strictly — a non-UTF-8
                        # stylesheet (e.g. legacy latin-1) must NOT be mangled by
                        # errors="replace" (that would corrupt bytes into U+FFFD
                        # and change the file). If it isn't valid UTF-8 we can't
                        # safely rewrite url() refs, so copy the bytes verbatim.
                        try:
                            text = content.decode("utf-8")
                        except UnicodeDecodeError:
                            new_content = content
                        else:
                            text = self._rewrite_css_urls(text, rel_path, hashed_files)
                            new_content = text.encode("utf-8")
                    else:
                        # JS and other adjustable assets are copied byte-for-byte.
                        new_content = content

                    new_hashed = self._hashed_name(rel_path, new_content)

                    old_hashed = hashed_files.get(rel_path)
                    if old_hashed != new_hashed:
                        changed = True

                    hashed_files[rel_path] = new_hashed
                    if not dry_run:
                        self._save_file(root, new_hashed, new_content)
                        self._save_file(root, rel_path, new_content)

                    if pass_num == 0:
                        stats["copied"] += 1
                # blind-except: collectstatic records a per-file post-processing failure in stats and continues with the remaining assets.
                except Exception as e:
                    stats["errors"].append(f"{rel_path}: {e}")

            stats["post_processed"] += 1
            if not changed:
                break

        # Phase 3: Write manifest
        self._manifest = hashed_files
        self._manifest_loaded = True
        if not dry_run:
            self._save_manifest(root)

        return stats

    def _hashed_name(self, rel_path: str, content: bytes) -> str:
        """Generate a hashed filename: name.hash.ext."""
        digest = md5_hex_truncated(content, self.hash_length)
        p = Path(rel_path)
        return str(p.with_name(f"{p.stem}.{digest}{p.suffix}"))

    def _save_file(self, root: str, rel_path: str, content: bytes):
        """Save a file to the static root atomically (write temp, then rename).

        collectstatic makes several passes and re-writes the same destinations;
        a plain open("wb") leaves a truncated/partial file visible if the
        process is interrupted mid-write. Writing to a unique temp file in the
        same directory and atomically renaming means readers only ever see the
        complete previous or complete new file.
        """
        dest = Path(root) / rel_path
        dest.parent.mkdir(parents=True, exist_ok=True)
        tmp = dest.parent / f".{dest.name}.tmp.{os.getpid()}.{uuid.uuid4().hex}"
        try:
            with tmp.open("wb") as f:
                f.write(content)
            tmp.replace(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    @staticmethod
    def get_ignored_blocks(content: str) -> list[tuple[int, int]]:
        """Return (start, end) spans of CSS regions that must not be rewritten.

        Covers block comments, double/single-quoted string literals, and CSS
        escape sequences. url()/@import tokens inside these regions are part of
        string data or comments and must be left verbatim.
        """
        return [m.span() for m in _CSS_IGNORED_BLOCK_PATTERN.finditer(content)]

    @staticmethod
    def is_in_ignored_block(pos: int, blocks: list[tuple[int, int]]) -> bool:
        """Return True if pos falls inside any ignored (start, end) span."""
        for start, end in blocks:
            if start <= pos < end:
                return True
            if start > pos:
                # Spans are sorted ascending; no later span can contain pos.
                break
        return False

    def _rewrite_css_urls(
        self, css_text: str, css_path: str, hashed_files: dict[str, str]
    ) -> str:
        """Rewrite url() and @import references in CSS to hashed filenames.

        url()/@import tokens inside string literals or comments are skipped so
        that e.g. content: "url(fake.png)" is left verbatim.
        """
        css_dir = str(Path(css_path).parent)
        ignored_blocks = self.get_ignored_blocks(css_text)

        def replace_url(match):
            if self.is_in_ignored_block(match.start(), ignored_blocks):
                return match.group(0)
            quote = match.group(1)
            url = match.group(2)
            resolved = self._resolve_css_url(url, css_dir, hashed_files)
            if resolved != url:
                return f"url({quote}{resolved}{quote})"
            return match.group(0)

        def replace_import(match):
            if self.is_in_ignored_block(match.start(), ignored_blocks):
                return match.group(0)
            quote = match.group(1)
            url = match.group(2)
            resolved = self._resolve_css_url(url, css_dir, hashed_files)
            if resolved != url:
                return f"@import {quote}{resolved}{quote}"
            return match.group(0)

        css_text = _CSS_URL_PATTERN.sub(replace_url, css_text)
        css_text = _CSS_IMPORT_PATTERN.sub(replace_import, css_text)
        return css_text

    @staticmethod
    def _resolve_css_url(url: str, css_dir: str, hashed_files: dict[str, str]) -> str:
        """Resolve a CSS url() to its hashed equivalent."""
        # Skip absolute URLs, data URIs, protocol-relative, fragments
        if url.startswith(("http://", "https://", "//", "data:", "#")):
            return url

        # Strip query string and fragment for lookup
        clean_url = url.split("?")[0].split("#")[0]

        # Resolve relative to CSS file's directory
        if not clean_url.startswith("/"):
            resolved = os.path.normpath(str(Path(css_dir) / clean_url))
        else:
            resolved = clean_url.lstrip("/")

        # Normalize separators
        resolved = resolved.replace(os.sep, "/")

        # Look up in hashed files
        hashed = hashed_files.get(resolved)
        if hashed is None:
            return url

        # Reconstruct relative path from CSS dir to hashed file
        if not url.startswith("/"):
            try:
                hashed_rel = os.path.relpath(hashed, css_dir).replace(os.sep, "/")
            except ValueError:
                hashed_rel = hashed
        else:
            hashed_rel = "/" + hashed

        # Re-append query string and/or fragment
        suffix = ""
        qs_idx = url.find("?")
        hash_idx = url.find("#")
        if qs_idx != -1:
            suffix = url[qs_idx:]
        elif hash_idx != -1:
            suffix = url[hash_idx:]

        return hashed_rel + suffix

    def _save_manifest(self, root: str):
        """Write staticfiles.json manifest."""
        sorted_paths = dict(sorted(self._manifest.items()))

        # Compute manifest-level hash
        pairs_json = fast_json_dumps(list(sorted_paths.items()))
        if isinstance(pairs_json, bytes):
            pairs_json = pairs_json.decode("utf-8")
        manifest_hash = md5_hex_truncated(pairs_json.encode("utf-8"), self.hash_length)

        manifest = {
            "version": "1.1",
            "paths": sorted_paths,
            "hash": manifest_hash,
        }

        manifest_path = Path(root) / self.manifest_name
        manifest_json = fast_json_dumps(manifest)
        if isinstance(manifest_json, bytes):
            manifest_json = manifest_json.decode("utf-8")

        with manifest_path.open("w", encoding="utf-8") as f:
            f.write(manifest_json)

    def load_manifest(self) -> dict[str, str]:
        """Load the manifest from disk."""
        if self._manifest_loaded:
            return self._manifest

        manifest_path = Path(self.static_root).resolve() / self.manifest_name
        if not manifest_path.exists():
            self._manifest = {}
            self._manifest_loaded = True
            return self._manifest

        with manifest_path.open(encoding="utf-8") as f:
            raw = f.read()

        data = fast_json_loads(raw)
        version = data.get("version", "1.0")
        if version not in _SUPPORTED_MANIFEST_VERSIONS:
            raise ValueError(f"Unsupported manifest version: {version}")

        self._manifest = data.get("paths", {})
        self._manifest_loaded = True
        return self._manifest

    def url(self, name: str) -> str:
        """Look up the hashed filename for a static file.

        Returns the hashed name if found in manifest, otherwise the original name.
        """
        manifest = self.load_manifest()
        return manifest.get(name, name)

    def stored_name(self, name: str, strict: bool = True) -> str:
        """Look up hashed name. Raises ValueError if strict and not found."""
        manifest = self.load_manifest()
        hashed = manifest.get(name)
        if hashed is None and strict:
            raise ValueError(f"Missing staticfiles manifest entry for '{name}'")
        return hashed or name


# ---------------------------------------------------------------------------
# Global manifest instance + template helper
# ---------------------------------------------------------------------------

_manifest_storage: ManifestStaticFilesStorage | None = None


def get_manifest_storage() -> ManifestStaticFilesStorage | None:
    """Get the global manifest storage instance."""
    return _manifest_storage


def set_manifest_storage(storage: ManifestStaticFilesStorage):
    """Set the global manifest storage instance."""
    global _manifest_storage
    _manifest_storage = storage


def _as_prefix(prefix: str) -> str:
    """``prefix`` as a link prefix ending in one slash.

    A path gets one leading slash; an absolute or scheme-relative URL (a CDN,
    ``https://cdn.example.com/static/``) is kept as written.
    """
    parts = urllib.parse.urlsplit(prefix)
    if parts.scheme or parts.netloc:
        return prefix.rstrip("/") + "/"
    stripped = prefix.strip("/")
    return f"/{stripped}/" if stripped else "/"


def _path_of(prefix: str) -> str:
    """The path a link prefix is served under (a CDN URL's path part)."""
    return _as_prefix(urllib.parse.urlsplit(prefix).path or "/")


def static_url_prefix() -> str:
    """The prefix static files are linked with: the ``STATIC_URL`` setting.

    ``"/static/"`` by default; a path gets one leading and one trailing slash,
    a CDN URL (``https://cdn.example.com/static/``) is kept. The one source:
    ``get_static_url`` / ``get_static_url_versioned`` (``{{ static() }}`` and
    ``{{ static_url() }}``) link it, and :func:`static_path_prefix` -- what
    ``StaticFilesMiddleware`` serves (``static=`` included)
    -- is its path, so a template's link is a path the server answers (a CDN
    pulling from this origin asks for the same path).
    """
    return _as_prefix(get_setting("STATIC_URL"))


def static_path_prefix() -> str:
    """The URL path static files are served under: :func:`static_url_prefix`'s
    path (``STATIC_URL``'s path when it names a CDN)."""
    return _path_of(static_url_prefix())


def static_route_pattern(prefix: str | None = None) -> str:
    """The route a static server's prefix is registered as on the native
    server (which answers an unrouted path itself, without entering Python):
    everything under ``prefix``, :func:`static_path_prefix` when None."""
    return f"{static_path_prefix() if prefix is None else prefix}{{filepath:path}}"


def get_static_url(name: str, prefix: str | None = None) -> str:
    """Resolve a static file name to its URL (with hash if manifest loaded).

    This is the function behind {% static 'path' %} in templates. The prefix
    is ``STATIC_URL`` (:func:`static_url_prefix`) unless one is passed.

    Usage:
        url = get_static_url("css/styles.css")
        # → "/static/css/styles.a1b2c3d4e5f6.css" (production with manifest)
        # → "/static/css/styles.css" (dev without manifest)
    """
    storage = _manifest_storage
    resolved = storage.url(name) if storage is not None else name

    base = static_url_prefix() if prefix is None else _as_prefix(prefix)
    return f"{base}{resolved}"


# ---------------------------------------------------------------------------
# Dev-mode versioned URL helper (appends ?v=<content_hash>)
# ---------------------------------------------------------------------------

_dev_finder: StaticFilesFinder | None = None
# Absolute path to (short content hash, mtime it was read at), FIFO-bounded so
# a dev server over many static files cannot grow it without limit. Shared:
# reads take no lock, stores take the map's. Built at import with the setting's
# default bound; the configured STATICFILES_DEV_HASH_CACHE_MAX is read on first
# use, when settings are certain to be configured.
_dev_hash_cache: LockedBoundedMap[str, tuple[str, float]] = LockedBoundedMap(
    DEFAULTS["STATICFILES_DEV_HASH_CACHE_MAX"], eviction=Eviction.FIFO
)
_DEV_HASH_CACHE_MAX: int = 0  # lazy-initialized on first use


def get_dev_finder() -> StaticFilesFinder | None:
    """Get the global dev-mode file finder."""
    return _dev_finder


def set_dev_finder(finder: StaticFilesFinder) -> None:
    """Set the global dev-mode file finder (called by StaticFilesMiddleware)."""
    global _dev_finder
    _dev_finder = finder


def get_static_url_versioned(name: str, prefix: str | None = None) -> str:
    """Resolve a static file URL with cache-busting version parameter.

    This is the function behind ``{{ static_url('path') }}`` in templates.

    In production (manifest loaded): delegates to ``get_static_url()``
    which returns content-hash filenames (already cache-safe).

    In dev mode (no manifest): appends ``?v=<content_hash[:12]>`` to the
    URL, computed from the file's actual content with mtime-based cache
    invalidation to avoid re-hashing on every render.

    Usage::

        url = get_static_url_versioned("css/styles.css")
        # Production: "/static/css/styles.a1b2c3d4e5f6.css"
        # Dev mode:   "/static/css/styles.css?v=a1b2c3d4e5f6"
    """
    # Production: manifest available — use hashed filenames
    storage = _manifest_storage
    if storage is not None:
        return get_static_url(name, prefix)

    # Dev mode: compute ?v=hash from file content
    base = static_url_prefix() if prefix is None else _as_prefix(prefix)
    base_url = f"{base}{name}"

    if not get_setting("STATIC_DEV_VERSION_QUERY"):
        return base_url

    finder = _dev_finder
    if finder is None:
        return base_url

    abs_path = finder.find(name)
    if abs_path is None:
        return base_url

    # Mtime-based cache: only re-hash when file changes
    try:
        mtime = Path(abs_path).stat().st_mtime
    except OSError:
        return base_url

    cached = _dev_hash_cache.get(abs_path)
    if cached is not None and cached[1] == mtime:
        return f"{base_url}?v={cached[0]}"

    # Compute content hash
    try:
        content, full_hash = _native_read_with_hash(abs_path)
    # blind-except: if the native read+hash path fails for any reason, fall back to the pure-Python read+hash below, which is identical.
    except Exception:
        # Fallback: read and hash in Python
        try:
            content = Path(abs_path).read_bytes()
            full_hash = md5_hex(content)
        except OSError:
            return base_url

    short_hash = full_hash[:12]

    global _DEV_HASH_CACHE_MAX
    if _DEV_HASH_CACHE_MAX == 0:
        # Two first callers may both read the setting; both write the same
        # bound, and set_capacity is idempotent.
        _DEV_HASH_CACHE_MAX = int(get_setting("STATICFILES_DEV_HASH_CACHE_MAX"))
        _dev_hash_cache.set_capacity(_DEV_HASH_CACHE_MAX)
    _dev_hash_cache.put(abs_path, (short_hash, mtime))

    return f"{base_url}?v={short_hash}"
