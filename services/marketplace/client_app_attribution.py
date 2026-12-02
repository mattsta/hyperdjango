"""Attribution at accept: which of a customer's applications sent a request.

Every accepted request is attributed to one registered, active application
(:class:`~services.marketplace.models.ClientApp`) of the organization that
pays for it, or to none, and the answer is frozen on its snapshot
(``RequestSnapshot.client_app_id``). This module is the part of the client
applications accept runs: the per-organization table and the pure
resolution over it. Registering, renaming, retiring and binding — and every
analytics read of the apps — are :mod:`services.marketplace.client_apps`'s;
the accept path (and so the money path, which reuses accept's helpers)
imports this module and never that one.

Resolution — :func:`resolve_client_app`, pure, one dict lookup per step; the
first that names an active app of the organization wins:

1. **The key's binding.** A key bound to an app is that app, whatever the
   request says; a header naming a different app is ignored and counted
   (``client_app_conflicts_total``).
2. **``X-Client-App: <slug>``** — the slug of a registered app of the
   organization, exactly. A name no app has is never stored (a header can
   name an app, never mint one) and is counted
   (``client_app_unregistered_total``).
3. **The Referer's origin** (``HTTP-Referer``, the OpenRouter spelling, or
   ``Referer``) — parsed strictly to ``https://host[:port]`` and matched
   against a registered app's ``origin``. A title header alone never
   attributes anything: it is free text.
4. Otherwise the request is **unattributed** (``client_app_id`` NULL).

Every header is hostile input: a value past its bound, not printable ASCII,
not an https URL, carrying credentials, a port that does not parse or a host
that is not a hostname attributes nothing — never an error, never stored.

The per-organization table resolution reads (:class:`AppTable`) is built once
per ``(organization, generation)`` into a
:class:`~hyperdjango.buildonce.BuildOnceCache`, frozen and pinned, so accept
pays one shelf lookup and no database round trip. Every client-app verb raises
its ORGANIZATION's generation ``mkt-client-apps:<org>``
(:class:`~hyperdjango.generations.KeyedGenerationWatch`,
:func:`bump_generation`) in its own transaction: after COMMIT this process
adopts it at once; every other process reads the organizations raised since
its last read at most once per :data:`APP_TABLE_RECHECK_SECONDS` per thread,
the bound on how long another process attributes by an old table — and only
the organization that changed is re-read.

Usage:
    attribution = resolve_client_app(await app_table(org_id, db), key_id, header, referer)
    count_attribution(attribution)
"""

import re
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.buildonce import BuildOnceCache
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.digits import ascii_digits
from hyperdjango.generations import KeyedGenerationWatch
from hyperdjango.immortal import immortal, pin_class, pin_constants
from services.marketplace.models import ClientApp, ClientAppState, KeyAppBinding
from services.marketplace.observability import (
    CLIENT_APP_ATTRIBUTION,
    CLIENT_APP_CONFLICTS,
    CLIENT_APP_UNREGISTERED,
    AttributionSource,
)

SLUG_MAX = 64
ORIGIN_MAX = 255
REFERER_MAX = 2048
"""The longest Referer read; a longer one attributes nothing."""

APP_TABLE_CAPACITY = 16_384
"""How many built tables one process keeps: one per organization that sent a
request, per generation the process saw. Past it a table is built and not
kept (correct, one read slower), counted by the cache."""

APP_TABLE_RECHECK_SECONDS = 5.0
"""How often a request thread re-reads the shared generation: the longest
another process's change goes unseen here."""

APPS_GENERATION = "mkt-client-apps"
"""The name of the per-organization client-app generations (a row
``mkt-client-apps:<org>`` each), raised by every client-app verb."""

CLIENT_APP_HEADER = "x-client-app"
REFERER_HEADERS = ("http-referer", "referer")
"""Where a request's origin is read, first found wins: the OpenRouter
spelling, then the browser's."""

HTTPS = "https://"
_HTTPS_LEN = len(HTTPS)
_LABEL = r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?"
_HOST = re.compile(rf"(?:{_LABEL}\.)*{_LABEL}\Z")


# ── Origins ──────────────────────────────────────────────────────────────────


def request_origin(raw: str) -> str | None:
    """The origin (``https://host[:port]``, the default port dropped) of a
    Referer, or ``None`` for one that names none: empty, past
    :data:`REFERER_MAX`, not printable ASCII, not https, carrying
    credentials, a port that does not parse, a host that is not a hostname."""
    if (
        len(raw) > REFERER_MAX
        or not raw.startswith(HTTPS)
        or not raw.isascii()
        or not raw.isprintable()
    ):
        return None
    # The authority is everything up to the first "/", "?" or "#". Parsed
    # here rather than by urllib: its splitter is a process-wide cache every
    # accept thread would queue on, and it forgives what a browser never
    # sends (leading space, scheme case, "\" as "/").
    rest = raw[_HTTPS_LEN:]
    end = len(rest)
    for mark in "/?#":
        at = rest.find(mark)
        if 0 <= at < end:
            end = at
    authority = rest[:end]
    host, colon, port = authority.partition(":")
    host = host.lower()
    if not host or len(host) > ORIGIN_MAX or not _HOST.match(host):
        return None
    if not colon:
        return HTTPS + host
    if not 0 < len(port) <= 5 or not ascii_digits(port):
        return None
    number = int(port)
    if not 0 < number <= 65535:
        return None
    if number == 443:
        return HTTPS + host
    return f"{HTTPS}{host}:{number}"


# ── Resolution ───────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class AppTable:
    """One organization's active applications as resolution reads them:
    by slug, by origin, by the key bound to each, and each one's slug by id.
    Built once per generation, frozen and pinned (:func:`app_table`)."""

    org_id: int
    by_slug: dict[str, int]
    by_origin: dict[str, int]
    by_key: dict[int, int]
    slugs: dict[int, str]


@dataclass(frozen=True, slots=True)
class Attribution:
    """What attributed a request: the app (``None``: unattributed), the
    source, whether a header named another app than the key's binding, and
    whether a header named no registered app."""

    app_id: int | None
    source: AttributionSource
    conflict: bool = False
    unregistered: bool = False


_UNATTRIBUTED = immortal(Attribution(None, AttributionSource.NONE))


def resolve_client_app(
    table: AppTable, key_id: int | None, header: str, referer: str
) -> Attribution:
    """The app a request is attributed to — the module docstring's
    precedence: the key's binding, the ``X-Client-App`` slug, the Referer's
    origin, else none. Pure; every input is hostile and none raises."""
    named = table.by_slug.get(header) if 0 < len(header) <= SLUG_MAX else None
    unregistered = bool(header) and named is None
    if key_id is not None:
        bound = table.by_key.get(key_id)
        if bound is not None:
            return Attribution(
                bound,
                AttributionSource.BINDING,
                conflict=named is not None and named != bound,
                unregistered=unregistered,
            )
    if named is not None:
        return Attribution(named, AttributionSource.HEADER)
    if referer:
        origin = request_origin(referer)
        found = None if origin is None else table.by_origin.get(origin)
        if found is not None:
            return Attribution(
                found, AttributionSource.REFERER, unregistered=unregistered
            )
    if unregistered:
        return Attribution(None, AttributionSource.NONE, unregistered=True)
    return _UNATTRIBUTED


def count_attribution(attribution: Attribution) -> None:
    """Count one accepted request's attribution (bounded labels only)."""
    CLIENT_APP_ATTRIBUTION.inc_tuple((attribution.source.value,))
    if attribution.conflict:
        CLIENT_APP_CONFLICTS.inc()
    if attribution.unregistered:
        CLIENT_APP_UNREGISTERED.inc()


# ── The per-organization table ───────────────────────────────────────────────


APPS_WATCH = KeyedGenerationWatch(
    APPS_GENERATION, recheck_seconds=APP_TABLE_RECHECK_SECONDS
)
"""This process's view of each organization's client-app generation."""

_TABLES: BuildOnceCache[tuple[int, int], AppTable] = immortal(
    BuildOnceCache("marketplace.client_apps", APP_TABLE_CAPACITY)
)


async def bump_generation(org_id: int, db: Database) -> None:
    """Raise ``org_id``'s generation in the caller's transaction (every
    client-app verb does); adopted after COMMIT (a verb that rolls back
    announces nothing). Only that organization's table is re-read."""
    await APPS_WATCH.raise_in(db, org_id)


async def build_app_table(
    org_id: int, db: Database, at: datetime | None = None
) -> AppTable:
    """``org_id``'s active apps and the bindings in force at ``at`` (now)
    to them, read from ``db`` — two reads."""
    apps = (
        await ClientApp.objects.using(db)
        .filter(org_id=org_id, state=ClientAppState.ACTIVE)
        .order_by("id")
        .all()
    )
    by_slug = {app.slug: app.id for app in apps}
    by_origin = {app.origin: app.id for app in apps if app.origin}
    by_key: dict[int, int] = {}
    if apps:
        bindings = (
            await KeyAppBinding.objects.using(db)
            .filter(app_id__in=[app.id for app in apps])
            .current(at if at is not None else utc_now())
            .all()
        )
        by_key = {binding.key_id: binding.app_id for binding in bindings}
    return AppTable(
        org_id, by_slug, by_origin, by_key, {app.id: app.slug for app in apps}
    )


async def app_table(org_id: int, db: Database) -> AppTable:
    """``org_id``'s table as of the newest generation this thread knows —
    built on first use per generation, then one pinned shelf lookup."""
    generation = await APPS_WATCH.current(db, org_id)
    shelf = _TABLES.on(db)
    key = (org_id, generation)
    found = shelf.get(key)
    if found is not None:
        return found
    return shelf.put(key, await build_app_table(org_id, db))


for _cls in (AppTable, Attribution):
    pin_class(_cls)
# Read by every accept thread's resolution.
pin_constants(
    globals(),
    ("_HOST", "HTTPS", "_HTTPS_LEN", "SLUG_MAX", "REFERER_MAX", "ORIGIN_MAX"),
)
