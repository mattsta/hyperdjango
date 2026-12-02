"""The platform's per-request modules, each of which must have a registered
thread-scaling workload.

One list, read by scripts/test_scaling_registry.py (every module here has a
workload) and by the request-path source gates (tests/test_no_lru_cache_on_
request_paths.py, tests/test_no_stdlib_time_formatting_on_request_paths.py,
tests/test_shared_tables_str_keyed.py, scripts/test_two_digit_format_gate.py).
It imports nothing, so a gate that needs only the list runs with no native
extension built (CI's lint job).
"""

#: Every module on the platform's per-request path that must have at least one
#: registered scaling workload. This list is the enforcement: a hot path added
#: to the platform and not measured at width fails here.
REQUIRED_MODULES: tuple[str, ...] = (
    "hyperdjango/app.py",
    # Pricing by time: a quote picks a weekly window per offer, a router asks
    # when that answer next changes, and a recurring price reads the billing
    # window containing an instant — all through civil time's pinned zones and
    # shared transition tables.
    "hyperdjango/accrual.py",
    "hyperdjango/windows.py",
    "hyperdjango/civil.py",
    # Costing: every quote costs its declared usage against a price list
    # (rate, summarize_cost), and the marketplace reads that list from a
    # process-lifetime BuildOnceCache every request thread shares.
    "hyperdjango/pricing.py",
    "hyperdjango/currency.py",
    "hyperdjango/buildonce.py",
    # Units: a metric-bound rate converts and rounds every rated quantity, and
    # a usage report is normalised into canonical quantities per request.
    "hyperdjango/units.py",
    "hyperdjango/metrics_catalog.py",
    # Performance analytics: a router records every measured duration into
    # its cell's exponential histogram once per delta, and the rollup job
    # merges minute histograms into hours and days.
    "hyperdjango/sketch.py",
    # The session bridge and what it authenticates as. Every request carrying a
    # session cookie builds one mapping from the store's decoded payload and
    # reads identity off it, every application write goes back through the same
    # mapping, and a request that touches an account row builds a ``User``.
    "hyperdjango/auth/sessions.py",
    "hyperdjango/auth/user.py",
    # The signed-key middlewares' shared machinery, and the one that makes a
    # user-owned key the request's identity: every key-authenticated request
    # reads its front, and on a miss its maps and its owner's authority.
    "hyperdjango/auth/key_auth.py",
    "hyperdjango/auth/user_api_keys.py",
    # Every error response is an exception object first. The constructor chain
    # is short and it runs on the path a client sees when something has already
    # gone wrong, which is the worst place to have queued threads.
    "hyperdjango/exceptions.py",
    # The default cache backend. Nothing in the platform requires a cache, so
    # this is not on every request — but where a deployment has one and has not
    # configured a database backend, every hit it serves goes through this one
    # in-process object from every worker thread, which is the shape a curve
    # here watches.
    "hyperdjango/cache.py",
    "hyperdjango/conf.py",
    # Every query a request makes goes through one Database method, and the
    # driver behind it encodes every parameter that query carries. The encoder
    # is where a shared touch costs most, because it runs per VALUE rather than
    # per request.
    "hyperdjango/database.py",
    # The two lifetime primitives. Not per-request paths themselves — they are
    # the substrate the per-request paths are being rebuilt on, so a change
    # that made either of them stop scaling would take every path above it down
    # with it, silently, and this is the line that stops that.
    "hyperdjango/immortal.py",
    "hyperdjango/threadstate.py",
    # AccessLogMiddleware emits one record per request, so emission is a
    # per-request path in any served process, and get_current_timeline() is
    # read once per instrumented middleware span and once more after the
    # response. Both keep per-(thread, subject) state that nothing else on
    # this list keeps, which is the property a curve here is watching.
    "hyperdjango/logging/_handler.py",
    # The middleware in front of that emission: it reads five fields off the
    # request, sets a context variable around the rest of the chain, and reads
    # the status off what came back — once per request, before anything has
    # been emitted at all.
    "hyperdjango/logging/access.py",
    "hyperdjango/standalone_middleware.py",
    # Hydration. `Model.from_record` builds one instance per ROW of every
    # result set, which makes it the most-executed per-request function in the
    # ORM and the one whose cost is multiplied by the size of an answer rather
    # than paid once for it.
    "hyperdjango/models.py",
    # The validation base owns every attribute WRITE onto a model or a schema,
    # and a write is a per-request path twice over: an annotated result set
    # stores one alias per annotation per row, and an UPDATE ... RETURNING one
    # value per column it read back.
    "hyperdjango/validation/core/model.py",
    # The queryset mixins. A soft-deleted, versioned or tenant-scoped model
    # compiles every query it runs through their hooks.
    "hyperdjango/mixins.py",
    "hyperdjango/native/__init__.py",
    "hyperdjango/native/_crypto.py",
    "hyperdjango/public_id.py",
    # Rule-based rate limiting: every rate-limited request under tiered rules
    # asks the one compiled rule index which rule governs its path.
    "hyperdjango/ratelimit.py",
    # LiveQuery delivery. Every saved row of a watched model is one publish,
    # from whichever worker thread saved it, and it has to find the few
    # subscriptions it matches among every client's.
    "hyperdjango/realtime.py",
    # Usage metering. A metered route records one event per request into the
    # engine's one write-behind buffer, after the active-state checks that
    # refuse a deactivated meter or account.
    "hyperdjango/metering.py",
    "hyperdjango/ledger.py",
    # Presentation of dates and durations: every timestamp a list page shows
    # goes through a relative-time helper or a date filter once per rendered
    # value, and the seconds of a timedelta and the text of a strftime spec
    # through the helpers that replaced ``total_seconds()`` and ``strftime``
    # on request paths.
    "hyperdjango/humanize.py",
    "hyperdjango/formats.py",
    "hyperdjango/timedeltas.py",
    "hyperdjango/timeformat.py",
    "hyperdjango/query.py",
    "hyperdjango/sqlident.py",
    # The job engine's per-job paths: every enqueue builds its row and its
    # statement in the client, and every claimed job is claimed, run and
    # finished through the worker's statements, its result bound as jsonb.
    "hyperdjango/jobs/client.py",
    "hyperdjango/jobs/pj.py",
    "hyperdjango/jobs/dxe.py",
    # The static-files middleware: one instance for the process, and every
    # static hit builds its headers and negotiates its encoding through it.
    "hyperdjango/staticfiles.py",
    "hyperdjango/query_cache.py",
    "hyperdjango/request.py",
    "hyperdjango/response.py",
    # Class-based dispatch. Between the router and a handler body sits the
    # callable `as_view()` returned, and every REST request in the platform
    # runs through one — a ViewSet action map, a GenericAPIView method name, or
    # the plain class-based view both inherit from.
    "hyperdjango/rest.py",
    "hyperdjango/router.py",
    "hyperdjango/serializers.py",
    "hyperdjango/signing.py",
    "hyperdjango/templating.py",
    "hyperdjango/views.py",
    # The two ambient request-scoped reads. Each is a module-level ContextVar
    # a request-path function loads by name with no object of its own to reach
    # the answer through: the tenant a scoped query filters by, and the span a
    # traced request is inside. The variable is correct — the state belongs to
    # the request — so what a curve here watches is the cost of reaching it.
    "hyperdjango/tenancy.py",
    "hyperdjango/tenantref.py",
    "hyperdjango/telemetry/context.py",
    # Metric writes. A request bumps several module-level metrics — the HTTP
    # counter vector and duration histogram, a cache operation counter per
    # hit, the DB query counter — each one write on a metric every worker
    # shares, through the Python facade into the native registry.
    "hyperdjango/telemetry/metrics.py",
    "zig/src/metrics_py.zig",
    # The organization layer, where an application installs it: the tenant
    # resolver every request runs, the guard requirements an organization route
    # declares, the principal a handler reads, the API-key middleware a machine
    # caller goes through, the plan read behind an entitlement, and the TTL
    # cache the last two answer from.
    "hyperdjango/orgs/resolver.py",
    "hyperdjango/orgs/guard.py",
    "hyperdjango/orgs/context.py",
    "hyperdjango/orgs/principal.py",
    "hyperdjango/orgs/api_keys.py",
    "hyperdjango/orgs/plans.py",
    "hyperdjango/orgs/policy.py",
    "hyperdjango/ttlcache.py",
    # The guard framework every guarded route runs: the handler @guard returns,
    # the spec it evaluates, the evaluator, the principal type check and the
    # compiled built-in requirements.
    "hyperdjango/guard/decorator.py",
    "hyperdjango/guard/types.py",
    "hyperdjango/guard/evaluator.py",
    "hyperdjango/guard/principals.py",
    "hyperdjango/guard/requirements.py",
    "hyperdjango/where.py",
    # The native JSON writer's per-VALUE attribute questions: `isoformat` for a
    # datetime, `_value_` for an enum member, `model_dump` for a model, `key`
    # for a ZoneInfo zone. They run once per value of every response body, so
    # the name each is asked with is on the widest path the writer has.
    "zig/src/json_writer.zig",
    # HyperPager's on-call lookup: every page, escalation step and API read
    # asks who is on call, answered from the thread's held definition at the
    # version it read.
    "services/hyperpager/lookup.py",
    "services/hyperpager/oncall.py",
    # HyperPager's routing rules: every ingested event, opened incident and
    # paged person is decided by the thread's compiled rule programs.
    "services/hyperpager/rules/evaluate.py",
)
