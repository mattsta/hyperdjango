"""Suite-local e2e entrypoint: port registry, seed credentials, and a re-export
of the generic HTTP/WebSocket primitives now living in ``hyperdjango.testkit``.

The reusable machinery (``AppRunner``, ``Session``, ``E2EResponse``, ``http_*``,
``sse_post``, ``build_multipart``) is framework surface and lives in
``hyperdjango.testkit.e2e``; new tests should import it from there. This module
keeps what is genuinely suite-local — the ``TEST_PORTS`` registry and the seed
credential constants — and re-exports the testkit primitives so the existing
``from e2e_helper import ...`` call sites keep working unchanged.

Usage:
    from e2e_helper import AppRunner, TEST_PORTS, http_get

    with AppRunner("services.rest_api.app:app", port=TEST_PORTS["rest_api"]) as r:
        status, headers, body = http_get(r.url("/health"))
"""

import os

from hyperdjango.services_registry import (
    SERVICES,
)
from hyperdjango.services_registry import (
    app_path as service_app,
)
from hyperdjango.services_registry import (
    seed_path as service_seed,
)
from hyperdjango.testkit.dbsetup import (
    HyperSetupError,
    hyper_setup,
)
from hyperdjango.testkit.e2e import (
    AppRunner,
    E2EResponse,
    ForeignServerError,
    Session,
    WSClient,
    _http_request,
    _stream_pipe,
    build_multipart,
    http_delete,
    http_get,
    http_patch,
    http_post,
    http_put,
    reclaim_port,
    sse_post,
    test_port_offset,
    verify_ready_body,
)
from hyperdjango.testkit.reads import field

__all__ = [
    "ADMIN_PASSWORD",
    "SERVICES",
    "SEED_PASSWORD",
    "TEST_PORTS",
    "AppRunner",
    "E2EResponse",
    "ForeignServerError",
    "verify_ready_body",
    "HyperSetupError",
    "Session",
    "WSClient",
    "_http_request",
    "reclaim_port",
    "_stream_pipe",
    "build_multipart",
    "detail",
    "is_unified",
    "service_app",
    "service_seed",
    "http_delete",
    "http_get",
    "http_patch",
    "http_post",
    "http_put",
    "hyper_setup",
    "sse_post",
    "test_port_offset",
]

# ── Service app + seed paths ─────────────────────────────────────────────────
# App and seed import paths are NOT redeclared here. They live in
# ``hyperdjango.services_registry``, the single source of truth shared with the
# ``hyper service`` CLI verb, and are re-exported so tests can write:
#
#     from e2e_helper import AppRunner, TEST_PORTS, hyper_setup, service_app
#
#     hyper_setup(service_app("bookstore_api"),
#                 seed=service_seed("bookstore_api"))
#     with AppRunner(service_app("bookstore_api"),
#                    port=TEST_PORTS["bookstore_api"]) as runner:
#         ...
#
# Provisioning goes through ``hyper_setup`` — never a hand-rolled
# ``subprocess.run([... "hyper", "setup" ...], timeout=N)``. The helper derives
# its ceiling from the budget the runner gives the file and retries a starved
# attempt, which is what keeps a full-suite result trustworthy on first read.
#
# A test that hardcodes "services.x.app:app" still works, but the registry is
# where a path change should be made.

# ── Port allocation ──────────────────────────────────────────────────────────
# Central registry of TEST ports — a suite-local concern, deliberately NOT in
# the shared registry: a test port has to survive parallel suite execution,
# while a service's default port only has to be pleasant to type. The two
# ranges are disjoint by construction (tests 18100-19999, `hyper service run`
# 8600-8699) so a developer serving a service never collides with a test run;
# ``scripts/test_services_registry.py`` enforces that.
#
# Usage: from e2e_helper import TEST_PORTS
#        AppRunner(..., port=TEST_PORTS["rest_api"])

# HTTP client timeout for e2e service clients.
#
# A service client's default (5s) answers "is the server reachable" for a
# PRODUCTION caller on a machine with cores to spare. An e2e runner is not
# that: CI reports "3 usable core(s) -> workers=24", and two e2e files each
# holding a 24-thread server on three cores means a perfectly healthy request
# can take longer than five seconds to be scheduled, answered and returned.
# One such request then fails a whole file, on one runner, while five others
# pass the identical code — which is a statement about the runner, not the
# server. This is deliberately generous: it bounds "the server never answered"
# and asserts nothing about latency, so a longer ceiling can only ever wait
# longer for a thing that should happen. Latency claims belong in the
# benchmarks, which measure on a quiet machine for exactly this reason.
E2E_CLIENT_TIMEOUT = 30.0

_TEST_PORT_BASES = {
    # Service e2e tests
    "hyperai": 18100,
    "hyperai_workflow": 18110,
    "rest_api": 18200,
    "rest_api_workflow": 18210,
    "hypernews": 18300,
    "hypernews_workflow": 18310,
    "full_stack": 18400,
    "voting_system": 18410,
    "security_rest": 18500,
    "security_hypernews": 18510,
    "security_hyperai": 18520,
    "load_rest": 18600,
    "load_hypernews": 18610,
    "load_hello": 18620,
    "performance": 18710,
    "websocket_chat": 18800,
    "websocket_stress": 18810,
    "websocket_shared_loops": 18811,
    "websocket_rfc_hardening": 18812,
    "websocket_protocol_fuzz": 18813,
    "unicode_trace": 18815,
    "http_reactor_scaling_reactor": 18816,
    "http_reactor_scaling_threaded": 18817,
    "native_load_shed": 18818,
    "runtime_files_supervised": 18819,
    "runtime_files_launched": 18821,
    "apprunner_readers": 18822,
    "worker_start_plain": 18823,
    "worker_start_db": 18824,
    "worker_start_off": 18825,
    "semantic_search": 18820,
    "openapi": 18900,
    "task_queue": 18910,
    "multi_tenant": 18920,
    "deployment": 18930,
    "hello": 18940,
    "pyjobby": 18945,
    "jobs_web": 18946,
    "jobs_ws": 18947,
    "benchmark_app": 18950,
    "content_hub": 18960,
    "forms_demo": 18970,
    "graceful_shutdown": 18980,
    "sse_shutdown_drain": 18985,
    "shutdown_idle_and_websockets": 18986,
    "reactor_shutdown_rearm": 18987,
    "channel_removal_closes_websockets": 18988,
    "channel_handler_full_queue_disconnect": 18989,
    "hypernews_forums": 18990,
    "hypernews_social": 19000,
    "hypernews_p2": 19010,
    "hypernews_p3": 19020,
    "cookie_security_hn": 19030,
    "cookie_security_ai": 19040,
    "hyperticket": 19050,
    "hyperticket_app": 19060,
    "load_orm": 19070,
    "ws_fuzz": 19080,
    "notes_api": 19090,
    "bookstore_api": 19100,
    "blog_platform": 19110,
    "cms_lite": 19120,
    "metering_api": 19130,
    "content_length": 19140,
    "native_protocol_fuzz": 19160,
    "native_db_route": 19170,
    "hypersecret": 19180,
    "hypermanager": 19190,
    "hypersecret_live": 19200,
    "hypersecret_live_manager": 19210,
    "hypersecret_live_mtls": 19220,
    "hypermanager_mtls": 19230,
    "live_config": 19240,
    "live_config_manager": 19250,
    "live_config_secret": 19260,
    "ws_upgrade_gate": 19270,
    "ws_route_registry": 19280,
    "ws_admission_capacity": 19290,
    "ws_native_routing": 19300,
    "security_integration_v3_ws": 19310,
    "orgs_api_keys": 19320,
    "orgs_guarded": 19330,
    "orgs_routes": 19340,
    "org_saas": 19350,
    "hyperpager": 18850,
    "hyperpager_schedules": 18851,
    "hyperpager_replica_a": 18852,
    "hyperpager_replica_b": 18853,
    "hyperpager_ingest": 18854,
    "hyperpager_incidents": 18855,
    "hyperpager_escalation": 18856,
    "hyperpager_paging": 18857,
    "hyperpager_links": 18858,
    "hyperpager_tenancy": 18859,
    "hyperpager_storm": 18860,
    "hyperpager_rules": 18861,
    "hyperpager_webhooks": 18862,
    "hyperpager_webhooks_receiver": 18863,
    "changefeed_receiver": 18864,
    "changefeed_closed": 18867,
    "outcalls_receiver": 18870,
    "outcalls_closed": 18871,
    "sns_receiver": 18876,
    "hyperpager_runbooks": 18872,
    "hyperpager_runbooks_receiver": 18873,
    "hyperpager_alertmanager": 18874,
    "hyperpager_mapping": 18875,
    "hyperpager_sns": 18877,
    "hyperpager_sns_receiver": 18878,
    "hyperpager_heartbeats": 18879,
    "hyperpager_maintenance": 18880,
    "hyperpager_grouping": 18881,
    "hyperpager_chat": 18882,
    "hyperpager_chat_receiver": 18883,
    "hyperpager_ticketing": 18884,
    "hyperpager_ticketing_helpdesk": 18885,
    "hyperpager_observability": 18886,
    "hyperpager_status": 18887,
    "hyperpager_dashboard": 18888,
    "hyperpager_a11y": 18889,
    "hyperpager_entitlements": 18898,
    "trace_carry_receiver": 18890,
    "hyperpager_loop": 18868,
    "hyperpager_loop_receiver": 18869,
    "hyperpager_changefeed": 18865,
    "hyperpager_changefeed_manager": 18866,
    "marketplace": 19805,
    "marketplace_batch": 19807,
    "marketplace_quotas": 19803,
    "marketplace_promos": 19809,
    "marketplace_webhooks": 19815,
    # The local receiver the marketplace webhooks e2e registers as an endpoint.
    "marketplace_webhooks_receiver": 19817,
    "marketplace_settlement": 19813,
    "marketplace_metrics": 19811,
    # The loopback URL the settlement e2e registers endpoints at: only the
    # outbox rows are read, so nothing listens there.
    "marketplace_settlement_hook": 19819,
    # The provider and customer portal's pages, and the architecture's ten
    # fixtures kept as one named e2e file.
    "marketplace_portal": 19821,
    "marketplace_fixtures": 19823,
    # The loopback URL the batch e2e registers an endpoint at so its race can
    # count the settled announcement: only the outbox rows are read.
    "marketplace_batch_hook": 19825,
    # The loopback URL the portal e2e registers its webhook endpoint at: only
    # the outbox rows are read, so nothing listens there.
    "marketplace_portal_hook": 19827,
    # Prices in any unit: characters, seconds of audio, request time, content
    # and reasoning tokens apart.
    "marketplace_units": 19829,
    # Client applications and the router's attempt timings (performance
    # analytics capture).
    "marketplace_analytics": 19833,
    # The analytics rollup job over facts and ledger lines, and the prices
    # read from its sums.
    "marketplace_rollups": 19835,
    # The operator's and the provider's safety verbs and screens: access
    # rules and quota grants ended, listing review, window exceptions, the
    # contract screen, discounted routing, a router-reported cancel.
    "marketplace_operations": 19837,
    # The analytics surfaces read from the rollups: the customer's API and
    # portal, the public leaderboard, the provider's and the operator's view.
    "marketplace_analytics_views": 19843,
    # Provider attributes (regions, deployment policies, the attribute
    # registry) and customer routing policies.
    "marketplace_routing": 19847,
    # Route explain (prospective, on accept, past), disclosure, the fallback
    # verb and the declaration re-check at rating.
    "marketplace_route_explain": 19849,
    # Spot prices: a provider's policy and pushed asks, the ask frozen at
    # accept and rated from the snapshot, a batch frozen at submission.
    "marketplace_spot": 19855,
    # The reference data-plane gateway (/v1/chat/completions) against a fake
    # OpenAI-compatible provider (scripts/_fake_provider.py) on its own port,
    # and a loopback port nothing listens on (a deployment that refuses the
    # connection) — its own registry entry, so no other test serves on it.
    "marketplace_gateway": 19851,
    "marketplace_gateway_upstream": 19853,
    "marketplace_gateway_refused": 19861,
    # A native stream the client abandons, its pull parked in a reference
    # cycle with the collector off: the chunk loop's close() must still run
    # the generator's finally.
    "native_stream_close": 19857,
    # A streaming response a middleware replaces (or raises past) on the
    # native server: the dropped stream's release runs, exactly once.
    "dropped_stream_release": 19867,
    # A compressed streaming response the native server never finishes (the
    # client leaves mid-stream): the compressor releases the body it wraps.
    "body_wrapper_release": 19868,
    # Bids (per-unit and per-request, headers, spend ceilings, the budget,
    # capped billing) and spot price locks.
    "marketplace_bids": 19863,
    # Spot schedule and formula policies over HTTP, price subscriptions, the
    # public spot page, the operator's spot view and suspension, the demand
    # grain's numbers.
    "marketplace_spot_market": 19865,
    # The order book's ask side over HTTP: public, member, provider and
    # operator views, a reservation and a paused listing reaching the book.
    "marketplace_book": 19869,
    # The order book's resting bids over HTTP: placed, refused, listed,
    # crossed (announced to a webhook endpoint), cancelled; banded depth.
    "marketplace_book_bids": 19866,
    # Federation: the marketplace importing its own feed over HTTP (its
    # identity, its signed ads, the offers they become).
    "marketplace_irx_import": 19864,
    # Federation forwarding: two marketplace routers (origin and consumer)
    # over one database and a fake provider behind the origin.
    "marketplace_irx_forward_origin": 19872,
    "marketplace_irx_forward_consumer": 19874,
    "marketplace_irx_forward_upstream": 19876,
    # Federation across separate databases: three marketplace routers (A, B,
    # C) and the fake provider their seeds point at.
    "irx_router_a": 19871,
    "irx_router_b": 19873,
    "irx_router_c": 19875,
    "irx_upstream": 19877,
    # Federation across separate databases: attributes and spot through a transit.
    "irx_attr_a": 19882,
    "irx_attr_b": 19884,
    "irx_attr_c": 19886,
    "irx_attr_upstream": 19888,
    # Federation across separate databases: money (idempotency, credit,
    # reconciliation) and keys/deadlines/hostile peers.
    "irx_money_a": 19902,
    "irx_money_b": 19904,
    "irx_money_upstream": 19906,
    "irx_keys_a": 19908,
    "irx_keys_b": 19912,
    "irx_keys_c": 19914,
    "irx_keys_upstream": 19916,
    # Synthetic probes (PA1-10): the marketplace and its fake provider.
    "marketplace_probes": 19922,
    "marketplace_probes_upstream": 19924,
    "e2e_helper_headers": 19360,
    "csrf_first_visit": 19370,
    "tenant_streaming": 19380,
    "native_error_contract": 19390,
    "orgs_path_prefix": 19400,
    "form_field_cap": 19420,
    # A native server started without the settings bridge, reading a malformed
    # WebSocket admission cap straight from the environment.
    "ws_max_connections_strict": 19422,
    # The Django management commands that start the native server, each booted
    # from Django settings and read back through the native config snapshot.
    "django_runziserver_boot": 19424,
    "django_poolui_boot": 19426,
    "orgs_key_principal": 19430,
    "connection_lifecycle_reactor": 19440,
    "connection_lifecycle_threaded": 19450,
    # The same fixture with an idle timeout no test outlives, so a FIN there
    # can only be the Connection: close path.
    "connection_lifecycle_long_idle_reactor": 19442,
    "connection_lifecycle_long_idle_threaded": 19452,
    "hyperticket_features": 19460,
    "hyperticket_api": 19461,
    # Files that used to name their port as a bare literal. A literal is
    # invisible to HYPER_TEST_PORT_OFFSET, so two checkouts running at once
    # bound the same number and one of them failed to start — and three of
    # those literals were already another file's reserved port, which only
    # scheduling had been keeping apart.
    "large_body_wire": 19470,
    "http_conformance": 19480,
    "native_asgi_parity": 19490,
    "native_response_contract": 19500,
    "native_status_phrases": 19502,
    "native_header_count_cap": 19504,
    "native_config_bridge": 19510,
    "native_config_bridge_alt": 19520,
    "native_security_headers": 19530,
    "native_startup_db": 19540,
    "prevalidation_native_on": 19550,
    "prevalidation_native_off": 19560,
    "route_registry_live": 19570,
    "route_registry_stress": 19580,
    "server_lifecycle": 19590,
    "server_lifecycle_alt": 19600,
    "server_lifecycle_wildcard": 19610,
    "ws_r14": 19620,
    "admin_dynamic_hooks": 19630,
    "admin_m2m_widget": 19640,
    "orgs_no_switch": 19650,
    # The peer address the native server records at accept, read per request.
    "native_peer_address_reactor": 19604,
    "native_peer_address_threaded": 19606,
    # The visual-rendering suite boots five services of its own. It used to read
    # the five service keys directly, so each of those ports had two files
    # behind it: under the parallel runner the second file to start found the
    # port already answering its readiness probe and sent every request to the
    # first file's server, against the database that file had just re-seeded.
    "visual_full_stack": 19660,
    "visual_forms_demo": 19670,
    "visual_hypernews": 19680,
    "visual_content_hub": 19690,
    "visual_notes_api": 19700,
    "native_telemetry_gate_off": 19710,
    "native_telemetry_gate_on": 19720,
    "native_dead_surface": 19730,
    "cors_preflight": 19740,
    "cors_preflight_bare": 19750,
    "db_route_cors": 19760,
    "db_route_cors_wildcard": 19770,
    "db_route_cors_bare": 19780,
    "db_route_pool": 19800,
    "db_route_error_contract": 19810,
    "db_route_stream_failure": 19820,
    "db_route_using": 19830,
    "db_route_using_bad_alias": 19840,
    "db_safety": 19950,
    "db_round3": 19960,
    "db_round3_latin1": 19970,
    # Types a database numbers for itself, through a native auto-CRUD route.
    "enum_registry": 19980,
    # Every renderer of the system and network types, through a native auto-CRUD route.
    "render_arms": 19990,
    # Floats and json/jsonb, _db_query_json against a native auto-CRUD route.
    "json_agree": 19985,
    # hyperticket's escaped upload fragment and JSONB activity detail.
    "service_hardening": 19994,
    "native_bounds_server": 19850,
    "native_bounds_websocket": 19860,
    "native_bounds_pool_handle": 19870,
    "native_bounds_db_cache_key": 19880,
    "native_entry_bounds": 19890,
    "route_epoch_slot_recycling": 19895,
    # Held requests all homed on one reactor shard must still reach every worker.
    "reactor_shard_placement": 19898,
    # A body streamed past MAX_BODY_SIZE below the minimum rate is refused.
    "streamed_body_min_rate": 19899,
    # The fast body dispatch's keyword arguments, keyed by pinned names.
    "native_dict_keys": 19897,
    # tests/test_standalone servers. These four files launched their fixture
    # app by hand on numbers of their own, outside this registry and outside
    # AppRunner: nothing reclaimed the port and nothing checked WHO answered
    # the readiness poll, so an orphan from an earlier run served a whole
    # suite against a dropped database (its connection-free routes passed, its
    # database route hung until the client timed out).
    "native_server": 19900,
    "native_server_review": 19910,
    "native_concurrency_stress": 19920,
    "pipelining_threaded": 19930,
    "pipelining_reactor": 19940,
    # Benchmarks (not parallel with tests, but reserved)
    "bench_db_route_dispatch": 19790,
    "bench_hello": 18700,
    "bench_benchmark_app": 18740,
    "bench_rest": 18720,
    "bench_hypernews": 18730,
    "bench_hypernews_wrk": 18750,
    # Harness ownership of a reserved port (C13/C14 detector)
    "port_ownership": 19410,
    # A native server booted on a static tree, to prove a nested asset path
    # reaches the file the route names.
    "static_route_nested": 19412,
    # A served app whose wall clock follows the test's shifted_wall_clock.
    "served_clock_follows": 18780,
    # A query string, form body and WebSocket query that are not UTF-8, refused
    # on the wire rather than read as Latin-1.
    "url_decode_utf8": 19414,
    # The round-trip DB family: every corpus value read back through the
    # native auto-CRUD routes, and the key a path names bound to its column.
    "roundtrip_db": 19416,
    # Typed path parameters: a segment that does not read as its converter is
    # the unmatched-path 404 on the native HTTP server, the native WebSocket
    # gate and the fast routes, exactly as under ASGI.
    "typed_path_params": 19418,
    # A request body declared by a typed parameter, pre-validated natively for
    # JSON and read as fields for a form post on the same route.
    "body_model_declaration": 19428,
    # A query string declared by a typed parameter (QueryParams), read and
    # refused the same way on the native server as under ASGI.
    "typed_query_params": 19444,
    # semantic_search against a loopback embeddings provider: the service, and
    # the fake provider it calls through the platform's outbound client.
    "semantic_search_embeddings": 19445,
    "semantic_search_provider": 19446,
    # The user an upgrade guard admitted a WebSocket as, handed to the handler.
    "ws_upgrade_principal": 19436,
    # A body with nested models and lists of them, refused natively and by
    # Python: the two errors maps must be the same.
    "prevalidation_nested_on": 19434,
    "prevalidation_nested_off": 19438,
    # A nested runner stopped by a signal, its timeout or its memory ceiling
    # stops the servers its file started in sessions of their own: one started
    # by the file directly, one by a helper process the file started.
    "runner_tree_stop_direct": 19150,
    "runner_tree_stop_indirect": 19152,
    # A nested REST route whose parent parameter walks the same trie node as
    # the parent's own detail route, served natively.
    "rest_nested_router_live": 19859,
    # A database-backed app run natively in-process, twice: each stop leaves
    # no pool behind and no default database changed.
    "native_run_db_lifecycle": 19997,
    # Throwaway PostgreSQL clusters the TLS / Unix-socket / passfile / service /
    # multi-host connect test starts and stops itself: a TLS primary, a hot
    # standby streaming from it, and a second primary that is read-only by
    # default.
    "pg_tls_primary": 19481,
    "pg_tls_standby": 19482,
    "pg_tls_readonly": 19483,
    # The throwaway TLS cluster the query-cancellation test starts and stops
    # itself (cancel over clear-text TCP, TLS and its Unix socket).
    "pg_cancel_primary": 19484,
    # The throwaway GSSAPI cluster and the MIT Kerberos KDC (UDP and TCP on
    # the same number) the GSSAPI connect test starts and stops itself.
    "pg_gss": 19485,
    "krb5_kdc": 19486,
    # The HyperPager failure drills: two replicas, the receiver their channel
    # plugin and webhooks post to, and the throwaway primary and standby the
    # drills restart, kill and promote.
    "hyperpager_drills_a": 18891,
    "hyperpager_drills_b": 18892,
    "hyperpager_drills_receiver": 18893,
    "pg_hpdrill_primary": 19487,
    "pg_hpdrill_standby": 19488,
    # The receiver the relay channel's own test sends to.
    "http_relay_channel_receiver": 18894,
    # The HyperPager scale soak: two replicas, the receiver their channel
    # plugin posts to, and the throwaway primary they share.
    "hyperpager_soak_a": 18895,
    "hyperpager_soak_b": 18896,
    "hyperpager_soak_receiver": 18897,
    "pg_hpsoak_primary": 19489,
    # The throwaway primary and standby the unlogged-sequence test promotes:
    # a table created after the base backup must take inserts afterwards.
    "pg_unlogged_primary": 19491,
    "pg_unlogged_standby": 19492,
}

# Every reserved port, shifted by HYPER_TEST_PORT_OFFSET. Two checkouts that
# name different offsets stop colliding on the same numbers; with no offset set
# this is the registry above, unchanged.
TEST_PORTS = {
    name: port + test_port_offset() for name, port in _TEST_PORT_BASES.items()
}

# Seed password for E2E tests — matches HYPER_SEED_PASSWORD set by test_runner.py.
# All seed files use seed_password() which resolves this env var.
# env-boundary: suite-local seed credential, not a framework configuration read.
SEED_PASSWORD = os.environ.get("HYPER_SEED_PASSWORD", "test-seed-password")

# Admin panel password (hyper_users) — matches HYPER_ADMIN_PASSWORD set by test_runner.py.
# ensure_admin_user() resolves this via get_setting("ADMIN_PASSWORD") and
# create_user validates it: it may not contain the username "admin".
# env-boundary: suite-local seed credential, not a framework configuration read.
ADMIN_PASSWORD = os.environ.get("HYPER_ADMIN_PASSWORD", "test-panel-password")


# ── Strict reads of the unified error body ───────────────────────────────────
# Every service answers an error with the unified ``{"detail", "status",
# "errors"}`` body. These read it strictly (``hyperdjango.testkit.reads``): at
# the status asked for, a body missing ``status`` or ``detail`` raises naming
# the field instead of reading as "not unified" or as an empty detail. Response
# fields in e2e files are read through ``E2EResponse.expect``/``.field`` and
# ``hyperdjango.testkit.reads``; the gate ``tests/test_e2e_reads_are_strict.py``
# refuses ``.get(`` on a parsed response body.


def is_unified(r: E2EResponse, status: int) -> bool:
    """Whether ``r`` is the unified error body at ``status``: the status on
    the wire, the same status in the body and a non-empty ``detail``. At that
    status the body MUST be the unified shape — a body missing either field
    raises naming it, rather than reading as "not unified"."""
    if r.status != status:
        return False
    body = r.object()
    return field(body, "status", int) == status and field(body, "detail", str) != ""


def detail(r: E2EResponse) -> str:
    """The unified error body's ``detail``, required."""
    return r.field("detail", str)
