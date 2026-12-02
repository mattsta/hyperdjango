"""Validation gate: the tables named here are immortal after their module imports.

On the free-threaded interpreter this platform targets, reading a module-level
table whose value is an ordinary object costs a reference count every thread
contends for. ``scripts/bench_per_thread_primitives_scaling.py`` measures the
two shapes side by side: a module-level name whose value is IMMORTAL is read at
about 190 M ops/sec and speeds up 5.66x across twenty-four threads, while the
identical read of an ordinary object runs at 3.5 M ops/sec and *loses*
throughput as threads are added — 0.12x. Every Python-dominated per-request
path in the scaling ledger sits under that number.

``hyperdjango.immortal.immortal`` takes that cost off a read permanently, for
one call at import. This gate is the half that a benchmark cannot do: it holds
the platform to having actually made the call. A table that was pinned and then
stopped being pinned — because a module was rewritten, a registry was rebuilt
lazily, or a constructor moved — regresses a measured scaling result in a way
nothing else here would notice, because the code stays correct.

**Adding a table is one line** in :data:`PROCESS_LIFETIME_TABLES`: the module
to import and the attribute that must be immortal after it. Put a table here
the moment a per-request path starts reading it.

What this does NOT assert is that every pinned object is on the list — a pin is
allowed to be local to a module that knows its own lifetimes. The list is the
set the PLATFORM depends on, and the cost of adding a line is the reason it can
be trusted.

Reverting the fix fails this: drop the ``immortal(...)`` wrapper from any listed
table and the row for it fails, naming the module and the attribute.
"""

import importlib

import pytest

from hyperdjango.immortal import is_immortal

#: ``(module, attribute)`` pairs that must be immortal once the module has
#: imported. One line per table.
PROCESS_LIFETIME_TABLES: tuple[tuple[str, str], ...] = (
    # The thread-slot and thread-flag name authorities. Allocated at import by
    # every module that keeps per-thread state, then read for the life of the
    # process and never rebuilt.
    ("hyperdjango.threadstate", "_SLOTS"),
    ("hyperdjango.threadstate", "_FLAGS"),
    # The settings tables. ``get_setting`` is called several times on every
    # request — the router's APPEND_SLASH, the cache key's CACHE_KEY_PREFIX and
    # CACHE_VERSION, the session store's SESSION_SAVE_EVERY_REQUEST — so each of
    # these is read several times per request too: the tier above all four
    # sources, the sentinel every tier compares against, the one not-yet-scanned
    # sentinel and its class, the defaults table, and the two tables the
    # auto-generated-secret warning names. The two published override snapshots
    # are pinned by the functions that publish them, which is a lifetime this
    # list cannot express; ``scripts/test_settings_immortal.py`` holds those,
    # and the values inside every one of these tables.
    ("hyperdjango.conf", "_FORCED_OVERRIDES"),
    ("hyperdjango.conf", "_SETTING_MISSING"),
    ("hyperdjango.conf", "_UNPOPULATED_OVERRIDES"),
    ("hyperdjango.conf", "_UnpopulatedOverrides"),
    ("hyperdjango.conf", "DEFAULTS"),
    ("hyperdjango.conf", "AUTO_RANDOM_SECRET_SETTINGS"),
    ("hyperdjango.conf", "_warned_auto_secrets"),
    # The middleware timeline's request-scoped channel. Not a table — one
    # ContextVar — but the same property, and by a wide margin the largest
    # single pin measured so far: get_current_timeline() loads this name on
    # every call, and pinning it alone took that read from 6.7 M/s to 65 M/s
    # across eight threads.
    ("hyperdjango.standalone_middleware", "_current_timeline"),
    # Every other module-level ContextVar the platform reads per request. Each
    # is reached by an AMBIENT function — no argument, no object of its own —
    # so the read is a load of the module-level name, and an unpinned name is a
    # reference count every serving thread contends for. A ContextVar is
    # process-lifetime by construction: built once at import, never rebuilt.
    # scripts/test_contextvar_pinned.py walks these modules for variables this
    # list has not been told about; this list is what a reader sees.
    ("hyperdjango.tenantref", "_current_tenant"),
    ("hyperdjango.telemetry.context", "_current_span"),
    ("hyperdjango.telemetry.tracing", "_active_tenant"),
    ("hyperdjango.database", "_tx_context"),
    ("hyperdjango.database", "_execute_wrapper_context"),
    ("hyperdjango.i18n", "_active_language"),
    ("hyperdjango.logging._core", "log_context"),
    ("hyperdjango.performance", "_perf_queries"),
    ("hyperdjango.performance", "_perf_in_request"),
    ("hyperdjango.profiling", "_current_profile"),
    ("hyperdjango.orgs.admin", "_page_roles"),
    ("hyperdjango.orgs.session", "_forced_active_org"),
    # The logging core and its level table. ``Logger._log`` reaches the Core
    # singleton on every call and then reads four tables off it, and a handler
    # reads the builtin levels whenever it colorizes; with an access log
    # installed that is a per-request path in any served process. Built once at
    # import and never replaced. ``scripts/test_logging_pinned_for_scaling.py``
    # holds the tables INSIDE the Core, which this list cannot name, and the
    # bound on the handlers it holds.
    ("hyperdjango.logging._core", "_core"),
    ("hyperdjango.logging._core", "BUILTIN_LEVELS"),
    # The router's module-level names. ``Router.resolve`` runs at least once
    # per request and loads ``_router_resolve`` by name to call the trie — an
    # extension function object, which unlike a Python function is not
    # deferred-refcounted — while every APPEND_SLASH redirect in the process
    # returns the one sentinel record. The two class tables are read once per
    # registration rather than per resolve, and are here because they are the
    # module's declaration of what lives for the process. The PER-ROUTER
    # tables — ``_route_map``, the native handle, every ``Route`` in it, and
    # the two class tables on ``Route`` — are lifetimes this list's one
    # module-attribute lookup cannot express; ``scripts/test_router_pinned.py``
    # holds those.
    ("hyperdjango.router", "_router_resolve"),
    ("hyperdjango.router", "_APPEND_SLASH_REDIRECT"),
    # Everything building or serving a response reads. The CRLF translation
    # table sits behind every header value, the cookie sanitiser's unsafe set
    # and SameSite enum behind every Set-Cookie, the text-type set behind every
    # charset decision, the Allow ordering behind every 405, the
    # unsatisfiable-Range sentinel behind every ranged download, the default
    # challenge behind every 401, and the two thresholds behind every file
    # served. The two CLASSES are here for a different reason: a class read by
    # name is free, but ``Response.json`` builds a bound method holding the
    # class as ``__self__``, and a reference stored in an object is a real one —
    # so an unpinned Response was an incref and a decref on every response that
    # all twenty-four threads contended for.
    ("hyperdjango.response", "_HEADER_CTL_TABLE"),
    ("hyperdjango.response", "_COOKIE_UNSAFE"),
    ("hyperdjango.response", "_COOKIE_SAMESITE"),
    ("hyperdjango.response", "_TEXT_CONTENT_TYPES"),
    ("hyperdjango.response", "DEFAULT_AUTH_CHALLENGE"),
    ("hyperdjango.response", "_ALLOW_ORDER"),
    ("hyperdjango.response", "_RANGE_UNSATISFIABLE"),
    ("hyperdjango.response", "_FILE_STREAM_THRESHOLD"),
    ("hyperdjango.response", "_FILE_CHUNK"),
    ("hyperdjango.response", "Response"),
    ("hyperdjango.response", "CookiePolicy"),
    # The compiled-SQL caches and what the compile path reaches them through.
    # Every ORM call that reaches PostgreSQL builds a structural key, reads one
    # of these two dicts with it and — on a hit, which is every call after the
    # first for a given query shape — is handed back the SQL template. The
    # native WHERE fingerprint is loaded on the way to that key, and an
    # extension function is not deferred-refcounted the way a Python one is, so
    # that load is a reference count of its own. The TEMPLATES those caches
    # hold are pinned as they are stored, within a ceiling this list's one
    # module-attribute lookup cannot express;
    # ``scripts/test_compiled_sql_cache_pinned.py`` holds the ceiling. The
    # per-model ``_meta`` and the tables on it are a lifetime this list cannot
    # express either; ``scripts/test_model_meta_pinned.py`` holds those.
    ("hyperdjango.query", "_compiled_sql_cache"),
    ("hyperdjango.query", "_compiled_count_cache"),
    ("hyperdjango.query", "_compiled_cache_lock"),
    ("hyperdjango.query", "_native_where_hash"),
    # The native bindings every hot-read idiom loads by name per call. Pinned
    # once where they are bound, for every consumer; a consumer pinning its
    # own copy is the shape this list replaces.
    ("hyperdjango.native", "_tls_get"),
    ("hyperdjango.native", "_tls_set"),
    ("hyperdjango.native", "_tls_flag_enter"),
    ("hyperdjango.native", "_tls_flag_exit"),
    ("hyperdjango.native", "_immortalize"),
    ("hyperdjango.native", "fast_json_dumps"),
    ("hyperdjango.native", "fast_json_loads"),
    ("hyperdjango.native", "html_escape"),
    ("hyperdjango.native", "parse_cookies"),
    ("hyperdjango.native", "build_mode"),
    # The native UTC clock, which its consumers bind straight off the
    # extension. TimestampMixin reads it on every save of every model, and an
    # extension function is an ordinary object unless something pins it.
    ("hyperdjango._hyperdjango_native", "_time_utc_datetime"),
    # The interpreter builtins every native dispatch calls around its eager
    # Task, bound once in the coroutine driver: builtin functions are ordinary
    # objects, and a load of one per request is a count every worker shares.
    ("hyperdjango.native._coro", "_get_ident"),
    ("hyperdjango.native._coro", "_set_running_loop"),
    ("hyperdjango.native._coro", "_swap_current_task"),
)


@pytest.mark.parametrize(("module_name", "attribute"), PROCESS_LIFETIME_TABLES)
def test_table_is_immortal(module_name: str, attribute: str) -> None:
    module = importlib.import_module(module_name)
    # dynamic-attr: the pair under test IS a module name and an attribute name
    # read from data, which is what makes adding a table one line. There is no
    # static spelling of "every entry in this list".
    table = getattr(module, attribute)
    assert is_immortal(table), (
        f"{module_name}.{attribute} is not immortal. It is read on a "
        f"per-request path, so every read of it is a reference count all "
        f"twenty-four threads contend for. Wrap its construction in "
        f"hyperdjango.immortal.immortal(), or take it off "
        f"PROCESS_LIFETIME_TABLES if it is no longer process-lifetime."
    )


def test_the_list_is_not_empty() -> None:
    """A gate over an empty list passes without asserting anything."""
    assert PROCESS_LIFETIME_TABLES, (
        "PROCESS_LIFETIME_TABLES is empty, so this file asserts nothing. "
        "Every table a per-request path reads belongs in it."
    )


def test_an_ordinary_object_is_not_immortal() -> None:
    """The reader distinguishes; it does not answer True for everything.

    Without this, a broken ``is_immortal`` that always answered True would make
    every row above pass while asserting nothing at all.
    """
    assert is_immortal({"ordinary": 1}) is False
