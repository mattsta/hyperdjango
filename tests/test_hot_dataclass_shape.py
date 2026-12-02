"""Validation gate: a dataclass on a request path reads no closure cell.

``@dataclass`` compiles ``__init__`` with ``exec`` inside a wrapper function and
hands the generated code the values it needs as that wrapper's ARGUMENTS, so
every default factory, every ``init=False`` default on a slotted class, and —
for a frozen class — ``object.__setattr__`` itself, arrive as CLOSURE CELLS.
A cell is created once with the class and shared by every thread that
constructs one, and reading a shared cell does not parallelise even when the
object inside it is immortal. Pinning cannot reach it; the cell has to go.

``scripts/bench_dataclass_init_shape_scaling.py`` is the measurement. Seven
fields through a generated constructor with five cells: 1.75 M/s at 0.61x
across twenty-four threads, four per cent of this machine's own control. The
same fields through a written constructor: 22.0 M/s at 8.62x. Six fields frozen
and generated: 3.5 M/s at 4.20x; frozen and written against a pinned
``object.__setattr__``: 10.2 M/s at 15.86x.

So the rule: **a class constructed per request declares ``init=False`` and
writes its constructor.** This gate holds the platform to it in two ways.

:data:`PER_REQUEST_DATACLASSES` is the list that must have NO free variables in
``__init__``. Adding a class is one line, and a class that regains a cell —
because someone added a ``default_factory`` field, or dropped the written
constructor — fails by name.

:func:`test_hot_module_dataclasses_are_declared` is the half a list cannot do:
it walks every dataclass in the hot modules and fails on any with cells that is
not in the list above or in :data:`CONSTRUCTED_ONCE`, which carries a reason
per entry. A NEW per-request dataclass with cells therefore fails the moment it
is added, without anyone remembering this file exists.

Reverting a fix fails this: restore the generated ``__init__`` on any listed
class — remove ``init=False`` and its written constructor — and its row fails,
naming the free variables it went back to reading.
"""

import dataclasses
import importlib

import pytest

#: ``(module, class name)`` pairs built on a request path. Their ``__init__``
#: must have no free variables at all.
PER_REQUEST_DATACLASSES: tuple[tuple[str, str], ...] = (
    ("hyperdjango.request", "Request"),
    ("hyperdjango.request", "UploadedFiles"),
    ("hyperdjango.response", "Response"),
    ("hyperdjango.response", "CookiePolicy"),
    ("hyperdjango.router", "Route"),
    ("hyperdjango.where", "WhereNode"),
    ("hyperdjango.lookups", "LookupKeyParts"),
    ("hyperdjango.query", "DeferredColumn"),
    ("hyperdjango.query", "DeferredSpec"),
    ("hyperdjango.query", "ColumnNarrowing"),
    ("hyperdjango.query", "JoinedNode"),
    ("hyperdjango.query", "SpannedPK"),
    ("hyperdjango.keyset", "CursorKey"),
    ("hyperdjango.keyset", "CursorPayload"),
    ("hyperdjango.rest", "FileUploadField"),
    ("hyperdjango.rest", "ImageUploadField"),
    ("hyperdjango.signing", "SigningKey"),
    ("hyperdjango.signing", "_KeyRecord"),
    ("hyperdjango.signing", "APIKeyResult"),
    ("hyperdjango.signing", "KeyMaterial"),
    # A service identity's principal, one per authenticated service call.
    ("hyperdjango.auth.service_identity", "ServicePrincipal"),
    ("hyperdjango.tenantref", "TenantRef"),
    # A grant scope, one per scoped permission read.
    ("hyperdjango.tenantref", "TenantKey"),
    # A session write's flash change, as the flash table's columns.
    ("hyperdjango.auth.db_sessions", "FlashColumns"),
    # An emitted event's matchable data fields, as the filter table's columns.
    ("hyperdjango.webhooks", "EventFields"),
    # A tagged enqueue's tags, as the jorb_tag table's columns.
    ("hyperdjango.jobs.tags", "TagColumns"),
    # Every enqueue's retry delays, checked.
    ("hyperdjango.jobs.retry_strategies", "RetryPolicy"),
    ("hyperdjango.telemetry.context", "SpanContext"),
    ("hyperdjango.telemetry.tracing", "NoopSpan"),
    ("hyperdjango.telemetry.tracing", "ActiveTenant"),
    ("hyperdjango.auth.user", "MembershipEntry"),
    ("hyperdjango.auth.user", "OrgSessionState"),
    ("hyperdjango.guard.types", "GuardContext"),
    ("hyperdjango.guard.types", "GuardDenial"),
    ("hyperdjango.guard.types", "GuardRequirement"),
    ("hyperdjango.guard.types", "GuardSpec"),
    ("hyperdjango.standalone_middleware", "MiddlewareTimeline"),
    ("hyperdjango.standalone_middleware", "NativeCorsAnswer"),
    ("hyperdjango.standalone_middleware", "_BytesAccumulator"),
    ("hyperdjango.profiling", "RequestProfile"),
    # Every log record builds the first four; a record carrying an exception
    # builds the fifth. The access log makes that one record per request.
    ("hyperdjango.logging._record", "RecordLevel"),
    ("hyperdjango.logging._record", "RecordFile"),
    ("hyperdjango.logging._record", "RecordThread"),
    ("hyperdjango.logging._record", "RecordProcess"),
    ("hyperdjango.logging._record", "RecordException"),
    # Built once per thread, and read on every record that thread logs.
    ("hyperdjango.logging._threadlog", "ThreadLog"),
    # One per bind()/opt()/patch() — a handler binding a request id binds per
    # request — and one catcher per `with logger.catch():` entry.
    ("hyperdjango.logging._logger", "Logger"),
    ("hyperdjango.logging._logger", "Catcher"),
    # One per buffered row: every metered request and every audit record.
    ("hyperdjango.ledger", "LedgerEntry"),
    # One per metered request, before it is buffered.
    ("hyperdjango.metering", "_PendingEvent"),
    # The organization layer. A principal per key-authenticated request and
    # per current_principal call; a service actor per service-key write; the
    # key middleware's cached records per miss, which a zero cache lifetime
    # makes every request; a subscription snapshot per plan-cache miss.
    ("hyperdjango.orgs.principal", "OrgPrincipal"),
    ("hyperdjango.orgs.principal", "ServiceActor"),
    ("hyperdjango.orgs.api_keys", "_VerifiedKey"),
    ("hyperdjango.orgs.api_keys", "_CreatorAuthority"),
    # The signed-key machinery both key middlewares share: the front entry a
    # fill stores and the answer a miss builds; and the user-owned key's
    # principal and the records its caches hold, one each per miss.
    ("hyperdjango.auth.key_auth", "FrontEntry"),
    ("hyperdjango.auth.key_auth", "Admission"),
    ("hyperdjango.auth.user_api_keys", "UserKeyPrincipal"),
    ("hyperdjango.auth.user_api_keys", "_UserVerifiedKey"),
    ("hyperdjango.auth.user_api_keys", "_OwnerAuthority"),
    ("hyperdjango.orgs.plans", "_SubSnapshot"),
    # One per plan-front fill: the first entitlement check a thread answers
    # for an organization, and the first after every drop.
    ("hyperdjango.orgs.plans", "_PlanFront"),
    # Channels and live queries. A Message per publish and a ModelChange per
    # announced save, on the thread that published; an envelope per inbound
    # NOTIFY; a Channel (or group) per publish on a name nobody holds; the
    # live-query records per WebSocket connection and per watch.
    ("hyperdjango.channels", "Message"),
    ("hyperdjango.channels", "Subscription"),
    ("hyperdjango.channels", "Channel"),
    ("hyperdjango.channels", "ChannelGroup"),
    ("hyperdjango.channels", "_Envelope"),
    ("hyperdjango.realtime", "ModelChange"),
    ("hyperdjango.realtime", "_LiveSubscription"),
    ("hyperdjango.realtime", "_ModelSlot"),
    ("hyperdjango.realtime", "LiveConnection"),
    # Pricing by time. A Window per tiling lookup, the states an accrual read
    # builds, and what WindowedChoice.pick returns: one per offer quoted.
    ("hyperdjango.accrual", "Window"),
    ("hyperdjango.accrual", "InstrumentState"),
    ("hyperdjango.accrual", "ScheduleState"),
    ("hyperdjango.windows", "WindowMatch"),
    ("hyperdjango.windows", "NoWindow"),
    # Pricing: the lines every cost a request asks for builds — a charge per
    # rated dimension, a cost line per charge, and the summary.
    ("hyperdjango.pricing", "Charge"),
    ("hyperdjango.pricing", "CostLine"),
    ("hyperdjango.pricing", "CostSummary"),
    # Units and metrics: a usage report normalised per request, and the
    # granularity a rated row is billed through.
    ("hyperdjango.metrics_catalog", "NormalisedUsage"),
    ("hyperdjango.units", "BoundGranularity"),
)

#: The modules the report walks — the ones a request runs through.
HOT_MODULES: tuple[str, ...] = (
    "hyperdjango.request",
    "hyperdjango.response",
    "hyperdjango.router",
    "hyperdjango.where",
    "hyperdjango.lookups",
    "hyperdjango.query",
    "hyperdjango.models",
    "hyperdjango.serializers",
    "hyperdjango.rest",
    "hyperdjango.signing",
    "hyperdjango.tenancy",
    "hyperdjango.tenantref",
    "hyperdjango.expressions",
    "hyperdjango.telemetry.tracing",
    "hyperdjango.telemetry.context",
    "hyperdjango.telemetry.middleware",
    "hyperdjango.auth.user",
    "hyperdjango.guard.types",
    "hyperdjango.guard.decorator",
    "hyperdjango.guard.evaluator",
    "hyperdjango.guard.principals",
    "hyperdjango.guard.requirements",
    "hyperdjango.standalone_middleware",
    "hyperdjango.profiling",
    "hyperdjango.performance",
    "hyperdjango.views",
    "hyperdjango.logging._record",
    "hyperdjango.logging._threadlog",
    "hyperdjango.logging._logger",
    "hyperdjango.orgs.principal",
    "hyperdjango.orgs.resolver",
    "hyperdjango.orgs.guard",
    "hyperdjango.orgs.context",
    "hyperdjango.orgs.api_keys",
    "hyperdjango.auth.key_auth",
    "hyperdjango.auth.user_api_keys",
    "hyperdjango.auth.service_identity",
    "hyperdjango.orgs.plans",
    "hyperdjango.orgs.policy",
    "hyperdjango.channels",
    "hyperdjango.realtime",
    "hyperdjango.pricing",
    "hyperdjango.units",
    "hyperdjango.metrics_catalog",
    "hyperdjango.accrual",
    "hyperdjango.windows",
    "hyperdjango.civil",
)

#: Dataclasses in those modules whose constructors may keep their cells,
#: because they are constructed ONCE and the cell is read once per process.
#: Each entry carries the reason. A class here that starts being constructed
#: per request has to move up to PER_REQUEST_DATACLASSES, which is a decision
#: someone makes rather than a default they inherit.
CONSTRUCTED_ONCE: dict[tuple[str, str], str] = {
    ("hyperdjango.signing", "SecretFamily"): (
        "two module-level constants (API_KEY_SECRETS, SESSION_SECRETS) built "
        "at import; key derivation reads them at configuration, never per request"
    ),
    ("hyperdjango.signing", "DerivedSigningKeys"): (
        "one per signed-token model or link purpose, built when its class is "
        "created or the purpose registered; a request reads the engine built "
        "from it, never the description"
    ),
    ("hyperdjango.signing", "TokenEngineSpec"): (
        "one per signed-token model or link purpose, built when its class is "
        "created or the purpose registered; a request reads its pinned slot"
    ),
    ("hyperdjango.tenancy", "TenantSource"): (
        "one per tenant kind, registered at import (tenancy, orgs.lifecycle) "
        "or application start; only for_each_tenant reads it, never a request"
    ),
    ("hyperdjango.tenancy", "TenantSweep"): (
        "one per for_each_tenant call — background work (a scheduled job, a "
        "task) that for_each_tenant refuses inside a request's tenant context"
    ),
    ("hyperdjango.rest", "_ThrottleBackendHealth"): (
        "one module-level immortal (`_THROTTLE_BACKEND_HEALTH`) built at import; "
        "a request reads its `failing` flag and never constructs one"
    ),
    ("hyperdjango.router", "AppPathConverter"): (
        "one per application-converter position of a route, built when the "
        "route is registered and pinned by the trie; a request CALLS it, "
        "never constructs one"
    ),
    ("hyperdjango.models", "TableMeta"): (
        "one per model class, built by ModelMeta while the class statement "
        "runs; thirteen cells read once per model at import"
    ),
    ("hyperdjango.models", "Index"): (
        "declared in a model's Meta.indexes, built at class creation"
    ),
    ("hyperdjango.models", "_TableOptions"): (
        "one per proxy, single-table or concrete model class, built by "
        "ModelMeta while the class statement runs and handed to "
        "_build_table_meta; never built on a request"
    ),
    ("hyperdjango.models", "DatabaseDefault"): (
        "declared on a model field, built at class creation"
    ),
    ("hyperdjango.models", "ModelDdl"): (
        "one per DDL statement, built by model_ddl() when hyper setup, "
        "create_table_for_model or a DDL dump runs; never on a request"
    ),
    ("hyperdjango.models", "WriteTemplateCacheStats"): (
        "built only by write_template_cache_stats(), which a report or a "
        "ceiling check calls on demand; the write path deliberately keeps no "
        "counter of its own, because a counter on save()'s memo-hit path "
        "would be a shared write on the path the pinning exists to take "
        "shared writes off"
    ),
    ("hyperdjango.query", "CompiledCacheStats"): (
        "built only by compiled_cache_stats(), which a report or a ceiling "
        "check calls on demand; the compile path deliberately keeps no "
        "counter of its own, because a counter on the hit path would be a "
        "shared write on the path the pinning exists to take shared writes off"
    ),
    ("hyperdjango.query", "ResultPlan"): (
        "one per (model, result shape, SQL), built under the plan lock the "
        "first time a cached query of that shape runs; a hit reads the stored "
        "plan and never constructs one"
    ),
    ("hyperdjango.rest", "NestedRouter"): (
        "one per nested route registration, at startup"
    ),
    ("hyperdjango.tenancy", "TenantVerifier"): (
        "one per tenant resolver, declared when the application installs "
        "TenantMiddleware; a request reads its fields and never builds one"
    ),
    ("hyperdjango.tenancy", "TenantResolver"): (
        "the resolver base; its subclasses are built once, at install"
    ),
    ("hyperdjango.tenancy", "HeaderTenantResolver"): (
        "one per TenantMiddleware, built at install; a request awaits its "
        "resolve() and never constructs one"
    ),
    ("hyperdjango.tenancy", "UrlTenantResolver"): (
        "one per TenantMiddleware, built at install"
    ),
    ("hyperdjango.tenancy", "SubdomainTenantResolver"): (
        "one per TenantMiddleware, built at install"
    ),
    ("hyperdjango.tenancy", "UserTenantResolver"): (
        "one per TenantMiddleware, built at install"
    ),
    ("hyperdjango.telemetry.tracing", "Tracer"): (
        "one per application, built at startup and reused for every span"
    ),
    ("hyperdjango.telemetry.middleware", "TelemetryMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.telemetry.middleware", "_DrainWorker"): (
        "one per telemetry middleware, started once"
    ),
    ("hyperdjango.auth.user", "IpRangeConfig"): (
        "parsed from a stored permission rule, not from a request"
    ),
    ("hyperdjango.auth.user", "FieldMatchConfig"): (
        "parsed from a stored permission rule, not from a request"
    ),
    ("hyperdjango.standalone_middleware", "CORSMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.standalone_middleware", "CSRFMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.standalone_middleware", "CompressionMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.standalone_middleware", "SecurityHeadersMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.standalone_middleware", "VersionMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.standalone_middleware", "VersionRouterMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.profiling", "ProfileStore"): (
        "one per process, the ring buffer profiles are appended to"
    ),
    ("hyperdjango.performance", "PerformanceMiddleware"): (
        "one per application, installed at startup"
    ),
    ("hyperdjango.performance", "_LooseBucket"): (
        "one per request id in the legacy loose-query table, which only the "
        "tests that synthesize queries outside a request window populate"
    ),
    ("hyperdjango.orgs.principal", "SystemActor"): (
        "built by code the deployment runs — a billing adapter, the operator "
        "CLI, a provisioning job — never from a request"
    ),
    ("hyperdjango.orgs.resolver", "OrgResolver"): (
        "one per install_organizations, handed to TenantMiddleware; a request "
        "calls it and never builds one"
    ),
    ("hyperdjango.orgs.policy", "OrgPolicy"): (
        "one per install_organizations (plus the with_* copies made while the "
        "application is configured); a request reads its fields"
    ),
    ("hyperdjango.orgs.plans", "Plan"): (
        "declared when the application registers its plans; a request reads "
        "one out of the registry"
    ),
    ("hyperdjango.orgs.plans", "Limit"): ("declared inside a Plan at registration"),
    ("hyperdjango.orgs.plans", "PlanRegistry"): (
        "one per application, built while it is configured"
    ),
    ("hyperdjango.channels", "ChannelLayer"): (
        "the layer base; a layer is built once per application and a "
        "publish reaches its methods, never its constructor"
    ),
    ("hyperdjango.channels", "InMemoryChannelLayer"): (
        "one per application, built at startup"
    ),
    ("hyperdjango.channels", "PgChannelLayer"): (
        "one per application and database, built at startup"
    ),
    ("hyperdjango.listen", "ListenerStats"): (
        "built only by listener_stats(), which a health report or a test "
        "calls on demand"
    ),
    ("hyperdjango.realtime", "_DefaultWsAuth"): (
        "one module-level instance built at import; a handshake reads it"
    ),
    # Pricing by time: the configuration a price list or rate card declares
    # (tilings, instruments, schedules, spans, exceptions, windows, choices) is
    # built when it is declared or loaded, and the reports (forecast, posted
    # totals) once per report call, a bounded walk no request path makes.
    ("hyperdjango.pricing", "Price"): "declared in a rate card",
    ("hyperdjango.pricing", "Tier"): "declared in a rate card",
    ("hyperdjango.pricing", "RateCardEntry"): "declared in a rate card",
    ("hyperdjango.pricing", "RateCard"): (
        "declared, or built once per stored card and kept (BuildOnceCache)"
    ),
    ("hyperdjango.pricing", "PriceList"): (
        "declared, or built once per stored card and kept (BuildOnceCache)"
    ),
    (
        "hyperdjango.units",
        "Dimension",
    ): "registered once, at import or by an application",
    ("hyperdjango.units", "Unit"): "registered once, at import or by an application",
    ("hyperdjango.units", "Granularity"): "declared on a price in a rate card",
    ("hyperdjango.metrics_catalog", "MetricAdapter"): (
        "registered once, at import or by an application"
    ),
    ("hyperdjango.metrics_catalog", "WholeCountBounds"): (
        "built by whole_count_bounds() once per holder at import, and again "
        "only when the catalog publishes a new table (a metric registered); "
        "a request reads its pinned maxima, never constructs one"
    ),
    ("hyperdjango.accrual", "Tiling"): "declared in a price list",
    ("hyperdjango.accrual", "CalendarMonth"): "declared in a price list",
    ("hyperdjango.accrual", "IsoWeek"): "declared in a price list",
    ("hyperdjango.accrual", "SemiMonthly"): "declared in a price list",
    ("hyperdjango.accrual", "FixedDays"): "declared in a price list",
    ("hyperdjango.accrual", "Instrument"): "declared in a price list",
    ("hyperdjango.accrual", "Schedule"): "declared in a price list",
    ("hyperdjango.accrual", "ForecastSegment"): (
        "one per boundary of a Schedule.forecast report"
    ),
    ("hyperdjango.accrual", "Forecast"): "one per Schedule.forecast report",
    ("hyperdjango.accrual", "PostedLine"): (
        "one per instrument of a Schedule.posted_total report"
    ),
    ("hyperdjango.accrual", "PostedTotal"): "one per Schedule.posted_total report",
    ("hyperdjango.windows", "WeeklySpan"): (
        "declared in a window, built when the window is authored or loaded"
    ),
    ("hyperdjango.windows", "DaySpan"): "declared in a window's exception",
    ("hyperdjango.windows", "WindowException"): "declared in a window",
    ("hyperdjango.windows", "WeeklyWindow"): (
        "built when a window is authored or loaded, with its construction proofs"
    ),
    ("hyperdjango.windows", "WindowChoice"): "declared in a WindowedChoice",
    ("hyperdjango.windows", "WindowedChoice"): (
        "built when a rate card's windows are loaded, with its disjointness proof"
    ),
}


def _resolve(module_name: str, class_name: str) -> type:
    module = importlib.import_module(module_name)
    # dynamic-attr: the pair under test IS a module name and a class name read
    # from data — that is what makes adding a class one line.
    return getattr(module, class_name)


@pytest.mark.parametrize(("module_name", "class_name"), PER_REQUEST_DATACLASSES)
def test_constructor_reads_no_cell(module_name: str, class_name: str) -> None:
    cls = _resolve(module_name, class_name)
    freevars = cls.__init__.__code__.co_freevars
    assert freevars == (), (
        f"{module_name}.{class_name}.__init__ reads {len(freevars)} closure "
        f"cell(s) per construction: {', '.join(freevars)}. This class is built "
        f"on a request path, and a shared cell does not parallelise even when "
        f"what it holds is immortal. Declare the dataclass with init=False and "
        f"write the constructor out with the same signature — see "
        f"hyperdjango/response.py, and the numbers in "
        f"scripts/bench_dataclass_init_shape_scaling.py."
    )


@pytest.mark.parametrize(("module_name", "class_name"), PER_REQUEST_DATACLASSES)
def test_written_setattr_guard_reads_no_cell(module_name: str, class_name: str) -> None:
    """A class that replaced ``frozen`` with its own guard pays for it too.

    The dataclass-GENERATED ``__setattr__`` of a frozen class is not in scope:
    it runs only when something tries to mutate an instance, which raises, and
    a raise is not a request path. A HAND-WRITTEN guard is a different thing —
    it runs on every assignment the class makes — so if one exists here it is
    held to the same rule as the constructor.

    The two are told apart by where the code came from: ``@dataclass`` compiles
    its methods with ``exec``, so theirs report a synthetic filename, while a
    method written in the class body reports the module's own file.
    """
    cls = _resolve(module_name, class_name)
    own_setattr = cls.__dict__.get("__setattr__")
    if own_setattr is None or not hasattr(own_setattr, "__code__"):
        pytest.skip(f"{class_name} has no __setattr__ of its own")
    module = importlib.import_module(module_name)
    if own_setattr.__code__.co_filename != module.__file__:
        pytest.skip(f"{class_name}.__setattr__ is the dataclass-generated one")
    freevars = own_setattr.__code__.co_freevars
    assert freevars == (), (
        f"{module_name}.{class_name}.__setattr__ reads the closure cells "
        f"{', '.join(freevars)} on every assignment. A guard that replaces "
        f"frozen has to read no cell, or it has moved the cost rather than "
        f"removed it."
    )


def test_hot_module_dataclasses_are_declared() -> None:
    """Every dataclass with cells in a hot module is accounted for.

    This is what makes the list above maintainable: a new per-request dataclass
    that reads cells fails HERE, by name, without anyone remembering to add it
    anywhere first. The two ways to pass are to write the constructor, or to
    say in CONSTRUCTED_ONCE why the cell is read once per process.
    """
    declared = set(PER_REQUEST_DATACLASSES)
    undeclared: list[str] = []
    for module_name in HOT_MODULES:
        module = importlib.import_module(module_name)
        for attribute, obj in sorted(vars(module).items()):
            if not isinstance(obj, type) or not dataclasses.is_dataclass(obj):
                continue
            if obj.__module__ != module_name or obj.__name__ != attribute:
                continue
            freevars = obj.__init__.__code__.co_freevars
            if not freevars:
                continue
            key = (module_name, attribute)
            if key in declared or key in CONSTRUCTED_ONCE:
                continue
            undeclared.append(
                f"{module_name}.{attribute} reads {len(freevars)} cell(s): "
                f"{', '.join(freevars)}"
            )
    assert not undeclared, (
        "These dataclasses in the request-path modules read closure cells on "
        "every construction and are declared nowhere:\n  "
        + "\n  ".join(undeclared)
        + "\n\nIf a request builds one, write its constructor (init=False plus "
        "the same signature). If it is built once at startup, add it to "
        "CONSTRUCTED_ONCE with the reason."
    )


def test_the_allowlist_entries_still_exist() -> None:
    """An allowlist entry for a class that no longer exists hides nothing.

    It also quietly stops being a decision anyone reviews, so it is removed
    rather than left to rot.
    """
    stale: list[str] = []
    for module_name, class_name in CONSTRUCTED_ONCE:
        module = importlib.import_module(module_name)
        if not hasattr(module, class_name):
            stale.append(f"{module_name}.{class_name}")
    assert not stale, (
        "CONSTRUCTED_ONCE names classes that no longer exist: "
        + ", ".join(stale)
        + ". Remove the entries."
    )


def test_every_allowlist_entry_has_a_reason() -> None:
    """A blank reason is an allowlist that explains nothing."""
    blank = [f"{m}.{c}" for (m, c), reason in CONSTRUCTED_ONCE.items() if not reason]
    assert not blank, "These CONSTRUCTED_ONCE entries carry no reason: " + ", ".join(
        blank
    )


def test_the_lists_are_not_empty() -> None:
    """A gate over empty lists passes without asserting anything."""
    assert PER_REQUEST_DATACLASSES
    assert HOT_MODULES
