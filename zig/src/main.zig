// HyperDjango Native Extension
// Zig-native HTTP server, SIMD validation, PostgreSQL driver — all in one .so
//
// Vendored from: turboAPI (server, router, db), dhi (validation), pg.zig (Postgres)
// Adapted for hyperdjango with module name _hyperdjango_native

const std = @import("std");

/// Standard-library options, read from the root module.
///
/// `signal_stack_size = null`: by default std gives every thread it spawns a
/// 256 KiB alternate signal stack held in a threadlocal. In a shared library a
/// threadlocal is part of the module's TLS block, and the C library allocates
/// that whole block for EVERY thread that touches the module -- each Python
/// thread too, not only the ones std spawns. The stack is there for std's
/// segfault handler, which only an executable's start code installs; in a
/// Python extension SIGSEGV belongs to CPython's faulthandler. So it cost
/// 256 KiB per thread for nothing, and under a data rlimit (Linux counts the
/// block against RLIMIT_DATA) it was the allocation that failed first, killing
/// the process at thread start. scripts/test_native_tls_size.py holds the
/// module's TLS block under a ceiling.
pub const std_options: std.Options = .{ .signal_stack_size = null };

pub const py = @import("py.zig");
const c = py.c;
const response = @import("response.zig");
const server = @import("server.zig");
pub const router = @import("router.zig");
const db = @import("db.zig");
/// Found by the pg driver at compile time (pg/blocking.zig): what its waits
/// release while they wait — this thread's Python thread state.
pub const pg_blocking_host = db.pg_blocking_host;
const json_parser = @import("json_parser.zig");
const json_writer = @import("json_writer.zig");
const router_bridge = @import("router_bridge.zig");
const hashring = @import("hashring.zig");
const log_helpers = @import("log_helpers.zig");
const time_ops = @import("time_ops.zig");
const string_ops = @import("string_ops.zig");
const csprng = @import("csprng.zig");
const ws = @import("websocket_server.zig");
const multipart = @import("multipart.zig");
const validator = @import("validator");
const model_validator = @import("model_validator.zig");
const batch_validator = @import("batch_validator.zig");
const file_watcher = @import("file_watcher.zig");
const profiler = @import("profiler.zig");
const template_engine = @import("template_engine.zig");
const static_helpers = @import("static_helpers.zig");
const guard_eval = @import("guard_eval.zig");
const where_compiler = @import("where_compiler.zig");
const metrics_py = @import("metrics_py.zig");
const h3 = @import("h3.zig");
const sat = @import("sat.zig");
const test_locks = @import("test_locks.zig");
const test_lock_hold = @import("test_lock_hold.zig");
const test_metric_publish = @import("test_metric_publish.zig");
const lifetime = @import("lifetime.zig");
const pynames = @import("names.zig");
const threadstate = @import("threadstate.zig");
const watermark = @import("watermark.zig");

// The CPU and OS this extension was compiled for, exported into the artifact
// (build_target.zig): referenced here so the export is in every build.
comptime {
    _ = @import("build_target.zig");
}

// ── Method table ────────────────────────────────────────────────────────────

fn hello(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return py.newString("hyperdjango-native is alive! (Zig HTTP + pg.zig + SIMD validation)");
}

// bounded: the module's method table, written out in full at compile time; its length is the
// number of entries below it.
var methods = [_]py.PyMethodDef{
    // Smoke test
    .{ .ml_name = "hello", .ml_meth = @ptrCast(&hello), .ml_flags = c.METH_NOARGS, .ml_doc = "Smoke test" },

    // ResponseView functions
    .{ .ml_name = "_rv_new", .ml_meth = @ptrCast(&response.response_new), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_rv_set_header", .ml_meth = @ptrCast(&response.response_set_header), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_rv_get_header", .ml_meth = @ptrCast(&response.response_get_header), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_rv_set_body", .ml_meth = @ptrCast(&response.response_set_body), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_rv_set_body_bytes", .ml_meth = @ptrCast(&response.response_set_body_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_rv_json", .ml_meth = @ptrCast(&response.response_json), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_rv_text", .ml_meth = @ptrCast(&response.response_text), .ml_flags = c.METH_VARARGS, .ml_doc = null },

    // Server functions
    .{ .ml_name = "_server_new", .ml_meth = @ptrCast(&server.server_new), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_add_route", .ml_meth = @ptrCast(&server.server_add_route), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_add_route_typed", .ml_meth = @ptrCast(&server.server_add_route_typed), .ml_flags = c.METH_VARARGS, .ml_doc = "Enhanced route with Zig-native param type coercion" },
    .{ .ml_name = "_server_add_route_fast", .ml_meth = @ptrCast(&server.server_add_route_fast), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_add_route_async_fast", .ml_meth = @ptrCast(&server.server_add_route_async_fast), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_set_route_schema", .ml_meth = @ptrCast(&server.server_set_route_schema), .ml_flags = c.METH_VARARGS, .ml_doc = "Attach a request-body schema to an already-registered route, checked in Zig before the GIL" },
    .{ .ml_name = "_server_add_native_route", .ml_meth = @ptrCast(&server.server_add_native_route), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_add_static_route", .ml_meth = @ptrCast(&server.server_add_static_route), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_add_file_route", .ml_meth = @ptrCast(&server.server_add_file_route), .ml_flags = c.METH_VARARGS, .ml_doc = "Serve file from disk as static route" },
    .{ .ml_name = "_server_run", .ml_meth = @ptrCast(&server.server_run), .ml_flags = c.METH_NOARGS, .ml_doc = null },
    .{ .ml_name = "_server_pool_stats", .ml_meth = @ptrCast(&server.server_pool_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Worker pool state: requested_threads/started_threads/reactor_shards/running" },
    .{ .ml_name = "_server_reactor_shard_stats", .ml_meth = @ptrCast(&server.server_reactor_shard_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Per reactor shard: workers, workers_reached, placed, dispatched, queued" },
    .{ .ml_name = "_server_route_registry_stats", .ml_meth = @ptrCast(&server.server_route_registry_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Route registry sizes + pending retirements" },
    .{ .ml_name = "_status_reason", .ml_meth = @ptrCast(&server.status_reason), .ml_flags = c.METH_VARARGS, .ml_doc = "The reason phrase the native server writes for a status" },
    .{ .ml_name = "_native_config_snapshot", .ml_meth = @ptrCast(&server.native_config_snapshot), .ml_flags = c.METH_NOARGS, .ml_doc = "The configuration the native layer holds (resolved=0 before a server starts)" },
    .{ .ml_name = "_server_shutdown", .ml_meth = @ptrCast(&server.server_shutdown), .ml_flags = c.METH_NOARGS, .ml_doc = null },
    .{ .ml_name = "_read_body_chunk", .ml_meth = @ptrCast(&server.read_body_chunk), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_configure_security_headers", .ml_meth = @ptrCast(&server.server_configure_security_headers), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_server_configure_db_route_cors", .ml_meth = @ptrCast(&server.server_configure_db_route_cors), .ml_flags = c.METH_VARARGS, .ml_doc = "Publish one origin's rendered CORS answer for native auto-CRUD routes" },
    .{ .ml_name = "_server_enable_response_cache", .ml_meth = @ptrCast(&server.server_enable_response_cache), .ml_flags = c.METH_NOARGS, .ml_doc = null },
    .{ .ml_name = "_server_set_django_handler", .ml_meth = @ptrCast(&server.server_set_django_handler), .ml_flags = c.METH_VARARGS, .ml_doc = "Register Django WSGI handler as catch-all" },
    .{ .ml_name = "_server_set_worker_start", .ml_meth = @ptrCast(&server.server_set_worker_start), .ml_flags = c.METH_VARARGS, .ml_doc = "Register a callable each worker thread runs once before taking work" },
    .{ .ml_name = "_server_set_shutdown_begin", .ml_meth = @ptrCast(&server.server_set_shutdown_begin), .ml_flags = c.METH_VARARGS, .ml_doc = "Register a callable the server runs once on shutdown, before it drains in-flight requests" },

    // DB functions (pg.zig native PostgreSQL)
    .{ .ml_name = "_db_configure", .ml_meth = @ptrCast(&db.db_configure), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_dsn_parse", .ml_meth = @ptrCast(&db.db_dsn_parse), .ml_flags = c.METH_VARARGS, .ml_doc = "What the native driver reads a connection URL to mean (hosts, TLS, selection, service/passfile); ValueError naming a refused parameter" },
    .{ .ml_name = "_dsn_parameters", .ml_meth = @ptrCast(&db.db_dsn_parameters), .ml_flags = c.METH_NOARGS, .ml_doc = "Every connection parameter the native URL parser honours" },
    .{ .ml_name = "_tls_version", .ml_meth = @ptrCast(&db.db_tls_version), .ml_flags = c.METH_NOARGS, .ml_doc = "The OpenSSL version the driver's TLS is linked against" },
    .{ .ml_name = "_db_add_route", .ml_meth = @ptrCast(&db.db_add_route), .ml_flags = c.METH_VARARGS, .ml_doc = null },
    .{ .ml_name = "_db_query", .ml_meth = @ptrCast(&db.db_query), .ml_flags = c.METH_VARARGS, .ml_doc = "Execute SQL query, return list of tuples" },
    .{ .ml_name = "_db_query_dicts", .ml_meth = @ptrCast(&db.db_query_dicts), .ml_flags = c.METH_VARARGS, .ml_doc = "Execute SQL query, return list of dicts (native dict building)" },
    .{ .ml_name = "_db_register_query", .ml_meth = @ptrCast(&db.db_register_query), .ml_flags = c.METH_VARARGS, .ml_doc = "Register SQL for a lock-free query handle (returns int)" },
    .{ .ml_name = "_db_query_json", .ml_meth = @ptrCast(&db.db_query_json), .ml_flags = c.METH_VARARGS, .ml_doc = "Execute SQL query, return JSON bytes (zero Python overhead)" },
    .{ .ml_name = "_db_execute", .ml_meth = @ptrCast(&db.db_execute), .ml_flags = c.METH_VARARGS, .ml_doc = "Execute SQL statement, return rowcount" },
    .{ .ml_name = "_db_exec_many", .ml_meth = @ptrCast(&db.db_exec_many), .ml_flags = c.METH_VARARGS, .ml_doc = "Batch execute: one SQL, many param sets" },
    .{ .ml_name = "_db_get_last_columns", .ml_meth = @ptrCast(&db.db_get_last_columns), .ml_flags = c.METH_NOARGS, .ml_doc = "Get column names from last _db_query" },

    // Transaction support — pinned connections for atomic() blocks
    .{ .ml_name = "_db_conn_acquire", .ml_meth = @ptrCast(&db.db_conn_acquire), .ml_flags = c.METH_VARARGS, .ml_doc = "Acquire pinned connection from pool, return handle" },
    .{ .ml_name = "_db_conn_release", .ml_meth = @ptrCast(&db.db_conn_release), .ml_flags = c.METH_VARARGS, .ml_doc = "Release pinned connection" },
    .{ .ml_name = "_db_conn_execute", .ml_meth = @ptrCast(&db.db_conn_execute), .ml_flags = c.METH_VARARGS, .ml_doc = "Execute on pinned connection" },
    .{ .ml_name = "_db_set_active_handle", .ml_meth = @ptrCast(&db.db_set_active_handle), .ml_flags = c.METH_VARARGS, .ml_doc = "Set active pool handle for Zig server" },
    .{ .ml_name = "_db_close_pool", .ml_meth = @ptrCast(&db.db_close_pool), .ml_flags = c.METH_VARARGS, .ml_doc = "Close a specific pool by handle" },
    .{ .ml_name = "_db_release_thread_conn", .ml_meth = @ptrCast(&db.db_release_thread_conn), .ml_flags = c.METH_VARARGS, .ml_doc = "Release thread-owned connection back to pool" },
    .{ .ml_name = "_db_mark_per_op_thread", .ml_meth = @ptrCast(&db.db_mark_per_op_thread), .ml_flags = c.METH_NOARGS, .ml_doc = "Mark this thread as per-op: it acquires and releases a pool connection per op and never pins one (every thread the platform starts)" },
    .{ .ml_name = "_db_thread_holds_conn", .ml_meth = @ptrCast(&db.db_thread_holds_conn), .ml_flags = c.METH_VARARGS, .ml_doc = "Whether every statement this thread sends on the pool lands on one connection (it owns, or now claims, a slot); False on a per-op thread or when every slot is taken" },
    .{ .ml_name = "_db_clear_stmt_cache", .ml_meth = @ptrCast(&db.db_clear_stmt_cache), .ml_flags = c.METH_NOARGS, .ml_doc = "Clear prepared statement and column caches after DDL" },
    .{ .ml_name = "_db_stmt_cache_stats", .ml_meth = @ptrCast(&db.db_stmt_cache_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Get prepared statement cache stats: {hits, misses, evictions, entries, max_entries}" },
    .{ .ml_name = "_db_reset_stmt_cache_stats", .ml_meth = @ptrCast(&db.db_reset_stmt_cache_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Reset prepared statement cache stats counters" },
    .{ .ml_name = "_db_copy_to", .ml_meth = @ptrCast(&db.db_copy_to), .ml_flags = c.METH_VARARGS, .ml_doc = "COPY TO STDOUT — returns list of row strings" },
    .{ .ml_name = "_db_copy_from", .ml_meth = @ptrCast(&db.db_copy_from), .ml_flags = c.METH_VARARGS, .ml_doc = "COPY FROM STDIN — accepts list of row strings, returns count" },
    .{ .ml_name = "_db_listen", .ml_meth = @ptrCast(&db.db_listen), .ml_flags = c.METH_VARARGS, .ml_doc = "LISTEN on channel — spawns background thread, calls callback(channel, payload)" },
    .{ .ml_name = "_db_unlisten", .ml_meth = @ptrCast(&db.db_unlisten), .ml_flags = c.METH_VARARGS, .ml_doc = "UNLISTEN a channel on the database's listener; True if it was listened" },
    .{ .ml_name = "_db_listener_stats", .ml_meth = @ptrCast(&db.db_listener_stats), .ml_flags = c.METH_VARARGS, .ml_doc = "(wanted, on_wire, listens_sent, unlistens_sent, unanswered, disagreeing, missing, connected) for a database's listener, or None" },
    .{ .ml_name = "_db_register_hstore", .ml_meth = @ptrCast(&db.db_register_hstore), .ml_flags = c.METH_VARARGS, .ml_doc = "Query pg_type for hstore OID and register for native dict conversion" },
    .{ .ml_name = "_db_register_vector", .ml_meth = @ptrCast(&db.db_register_vector), .ml_flags = c.METH_VARARGS, .ml_doc = "Query pg_type for pgvector OID and register for native SIMD vector decoding" },
    .{ .ml_name = "_db_register_extension_types", .ml_meth = @ptrCast(&db.db_register_extension_types), .ml_flags = c.METH_VARARGS, .ml_doc = "Resolve the pgvector and hstore type OIDs in one catalogue read and register both on the pool" },
    .{ .ml_name = "_db_register_jsonb_type", .ml_meth = @ptrCast(&db.db_register_jsonb_type), .ml_flags = c.METH_VARARGS, .ml_doc = "Register the class whose instances bind as typed jsonb documents (once, from hyperdjango.database)" },
    .{ .ml_name = "_db_register_enum", .ml_meth = @ptrCast(&db.db_register_enum), .ml_flags = c.METH_VARARGS, .ml_doc = "Register custom enum type: (pool_handle, type_name) -> OID" },
    .{ .ml_name = "_db_list_enums", .ml_meth = @ptrCast(&db.db_list_enums), .ml_flags = c.METH_VARARGS, .ml_doc = "Discover all enum types: (pool_handle) -> {name: [labels]}" },
    .{ .ml_name = "_db_pipeline", .ml_meth = @ptrCast(&db.db_pipeline), .ml_flags = c.METH_VARARGS, .ml_doc = "Execute N queries in single pipeline: (pool_handle, [sql1, sql2, ...]) -> [results1, results2, ...]" },
    .{ .ml_name = "_db_result_formats", .ml_meth = @ptrCast(&db.db_result_formats), .ml_flags = c.METH_VARARGS, .ml_doc = "Result format code per type OID: (oids) -> [0|1, ...] (0=text, 1=binary)" },
    .{ .ml_name = "_db_set_tcp_keepalive", .ml_meth = @ptrCast(&db.db_set_tcp_keepalive), .ml_flags = c.METH_VARARGS, .ml_doc = "Set the TCP keepalive every later database socket carries: (enabled, idle_s, interval_s, count, user_timeout_ms)" },
    .{ .ml_name = "_db_tcp_keepalive", .ml_meth = @ptrCast(&db.db_tcp_keepalive), .ml_flags = c.METH_NOARGS, .ml_doc = "The TCP keepalive the next database connect applies" },
    .{ .ml_name = "_db_pool_stats", .ml_meth = @ptrCast(&db.db_pool_stats), .ml_flags = c.METH_VARARGS, .ml_doc = "Get pool stats: (pool_handle) -> {total, available, in_use, ...}" },
    .{ .ml_name = "_db_warmup_statements", .ml_meth = @ptrCast(&db.db_warmup_statements), .ml_flags = c.METH_VARARGS, .ml_doc = "Pre-parse SQL statements to prime cache: (pool_handle, [sql]) -> count" },

    // H3 geospatial primitives (the mattsta/h3 fork, v4, compiled in).
    // Minimal recall surface; every wrapper raises ValueError / returns None on
    // H3Error and guards the uint64->int64 BIGINT boundary (never a fabricated
    // cell). See zig/src/h3.zig and hyperdjango/geo.py.
    .{ .ml_name = "_h3_lat_lng_to_cell", .ml_meth = @ptrCast(&h3.h3_lat_lng_to_cell), .ml_flags = c.METH_VARARGS, .ml_doc = "H3 cell for a lat/lng (degrees) at res: (lat_deg, lng_deg, res) -> int" },
    .{ .ml_name = "_h3_grid_disk", .ml_meth = @ptrCast(&h3.h3_grid_disk), .ml_flags = c.METH_VARARGS, .ml_doc = "All cells within grid distance k: (origin_cell, k) -> list[int]" },
    .{ .ml_name = "_h3_grid_disk_distances", .ml_meth = @ptrCast(&h3.h3_grid_disk_distances), .ml_flags = c.METH_VARARGS, .ml_doc = "Cells within k paired with ring distance: (origin_cell, k) -> list[(cell, dist)]" },
    .{ .ml_name = "_h3_grid_distance", .ml_meth = @ptrCast(&h3.h3_grid_distance), .ml_flags = c.METH_VARARGS, .ml_doc = "Grid distance between two cells: (a, b) -> int | None" },
    .{ .ml_name = "_h3_cell_to_parent", .ml_meth = @ptrCast(&h3.h3_cell_to_parent), .ml_flags = c.METH_VARARGS, .ml_doc = "Coarser parent cell (shard key): (cell, parent_res) -> int" },
    .{ .ml_name = "_h3_get_resolution", .ml_meth = @ptrCast(&h3.h3_get_resolution), .ml_flags = c.METH_VARARGS, .ml_doc = "Resolution (0..15) of a cell: (cell) -> int" },
    .{ .ml_name = "_h3_edge_to_vertexes", .ml_meth = @ptrCast(&h3.h3_edge_to_vertexes), .ml_flags = c.METH_VARARGS, .ml_doc = "Start and end vertexes of a directed edge: (edge) -> (int, int)" },
    .{ .ml_name = "_h3_gosper_boundary_edges", .ml_meth = @ptrCast(&h3.h3_gosper_boundary_edges), .ml_flags = c.METH_VARARGS, .ml_doc = "Directed edges outlining a cell's children at child_res, counter-clockwise: (cell, child_res) -> list[int]" },
    // SAT: the vendored CaDiCaL solver (zig/src/sat.zig, priv/cadical/VENDORED.md).
    .{ .ml_name = "_sat_solve", .ml_meth = @ptrCast(&sat.sat_solve), .ml_flags = c.METH_VARARGS, .ml_doc = "Solve CNF: (clauses, assumptions, conflict_limit) -> (status 10|20|0, model | failed assumptions | [])" },

    // Validation functions (SIMD-accelerated via dhi)
    .{ .ml_name = "validate_email", .ml_meth = @ptrCast(&py_validate_email), .ml_flags = c.METH_VARARGS, .ml_doc = "Validate email using SIMD" },
    .{ .ml_name = "validate_int_range", .ml_meth = @ptrCast(&py_validate_int_range), .ml_flags = c.METH_VARARGS, .ml_doc = "Validate int in range using SIMD" },
    .{ .ml_name = "validate_string_length", .ml_meth = @ptrCast(&py_validate_string_length), .ml_flags = c.METH_VARARGS, .ml_doc = "Validate string length" },

    // JSON functions (native serialization + parsing)
    .{ .ml_name = "json_dumps_native", .ml_meth = @ptrCast(&json_writer.py_json_dumps), .ml_flags = c.METH_VARARGS, .ml_doc = "Serialize Python object to JSON bytes" },
    .{ .ml_name = "json_dumps_bind", .ml_meth = @ptrCast(&json_writer.py_json_dumps_bind), .ml_flags = c.METH_VARARGS, .ml_doc = "The JSON document a json/jsonb query parameter is bound as (bind-mode rules)" },
    .{ .ml_name = "_iso_text", .ml_meth = @ptrCast(&json_writer.py_iso_text), .ml_flags = c.METH_O, .ml_doc = "datetime/date/time -> ISO 8601 text with the RFC 9557 zone suffix (coercion.format_datetime / format_time)" },
    .{ .ml_name = "json_loads_native", .ml_meth = @ptrCast(&json_parser.json_loads_native), .ml_flags = c.METH_VARARGS, .ml_doc = "Parse JSON string into Python objects" },

    // String operations (SIMD-accelerated)
    .{ .ml_name = "html_escape_native", .ml_meth = @ptrCast(&string_ops.html_escape), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD HTML escape" },
    .{ .ml_name = "url_encode_native", .ml_meth = @ptrCast(&string_ops.url_encode), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD URL encode" },
    .{ .ml_name = "url_decode_native", .ml_meth = @ptrCast(&string_ops.url_decode), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD URL decode" },
    .{ .ml_name = "url_decode_bytes_native", .ml_meth = @ptrCast(&string_ops.url_decode_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD URL decode to bytes" },
    .{ .ml_name = "parse_query_string_native", .ml_meth = @ptrCast(&string_ops.parse_query_string), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD query string parse" },
    .{ .ml_name = "parse_cookies_native", .ml_meth = @ptrCast(&string_ops.parse_cookies), .ml_flags = c.METH_VARARGS, .ml_doc = "Native cookie header parser" },
    .{ .ml_name = "base_encode_native", .ml_meth = @ptrCast(&string_ops.base_encode), .ml_flags = c.METH_VARARGS, .ml_doc = "Arbitrary-base encode int to string" },
    .{ .ml_name = "base_decode_native", .ml_meth = @ptrCast(&string_ops.base_decode), .ml_flags = c.METH_VARARGS, .ml_doc = "Arbitrary-base decode string to int" },
    .{ .ml_name = "base_encode_bytes_native", .ml_meth = @ptrCast(&string_ops.base_encode_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "Arbitrary-base encode big-endian bytes to string" },
    .{ .ml_name = "base_decode_bytes_native", .ml_meth = @ptrCast(&string_ops.base_decode_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "Arbitrary-base decode string to minimal big-endian bytes" },
    .{ .ml_name = "random_bytes_native", .ml_meth = @ptrCast(&csprng.py_random_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "Cryptographic random bytes from this thread's own generator" },
    .{ .ml_name = "random_unit_native", .ml_meth = @ptrCast(&csprng.py_random_unit), .ml_flags = c.METH_NOARGS, .ml_doc = "Float in [0, 1) with 53 random bits from this thread's own generator" },
    .{ .ml_name = "token_urlsafe_native", .ml_meth = @ptrCast(&csprng.py_token_urlsafe), .ml_flags = c.METH_VARARGS, .ml_doc = "n random bytes as unpadded URL-safe base64, from this thread's own generator" },
    .{ .ml_name = "xor_bytes_native", .ml_meth = @ptrCast(&string_ops.xor_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD XOR bytes with repeating mask" },

    // WebSocket
    .{ .ml_name = "_server_add_ws_route", .ml_meth = @ptrCast(&ws.server_add_ws_route), .ml_flags = c.METH_VARARGS, .ml_doc = "Register WebSocket handler for path" },
    .{ .ml_name = "_server_set_ws_config", .ml_meth = @ptrCast(&ws.server_set_ws_config), .ml_flags = c.METH_VARARGS, .ml_doc = "Configure WS: (max_msg_size, ping_interval_s, pong_timeout_s)" },
    .{ .ml_name = "_server_get_ws_config", .ml_meth = @ptrCast(&ws.server_get_ws_config), .ml_flags = c.METH_NOARGS, .ml_doc = "Get WS config: -> (max_msg_size, ping_interval_s, pong_timeout_s)" },
    .{ .ml_name = "_ws_send", .ml_meth = @ptrCast(&ws.ws_send), .ml_flags = c.METH_VARARGS, .ml_doc = "Send text frame: (conn_id, text)" },
    .{ .ml_name = "_ws_send_bytes", .ml_meth = @ptrCast(&ws.ws_send_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "Send binary frame: (conn_id, bytes)" },
    .{ .ml_name = "_ws_send_text_bytes", .ml_meth = @ptrCast(&ws.ws_send_text_bytes), .ml_flags = c.METH_VARARGS, .ml_doc = "Send text frame from UTF-8 bytes: (conn_id, bytes)" },
    .{ .ml_name = "_ws_try_send", .ml_meth = @ptrCast(&ws.ws_try_send), .ml_flags = c.METH_VARARGS, .ml_doc = "Non-blocking send: (conn_id, opcode, bytes) -> int (0 sent,1 would_block,2 shed,3 closed)" },
    .{ .ml_name = "_ws_flush_send", .ml_meth = @ptrCast(&ws.ws_flush_send), .ml_flags = c.METH_VARARGS, .ml_doc = "Flush buffered outbound (add_writer callback): (conn_id) -> int" },
    .{ .ml_name = "_ws_send_ping", .ml_meth = @ptrCast(&ws.ws_send_ping), .ml_flags = c.METH_VARARGS, .ml_doc = "Send keepalive ping via non-blocking path: (conn_id, bytes) -> int" },
    .{ .ml_name = "_ws_pong_age", .ml_meth = @ptrCast(&ws.ws_pong_age), .ml_flags = c.METH_VARARGS, .ml_doc = "Seconds since last inbound frame: (conn_id) -> float|None" },
    .{ .ml_name = "_ws_recv", .ml_meth = @ptrCast(&ws.ws_recv), .ml_flags = c.METH_VARARGS, .ml_doc = "Recv frame: (conn_id) -> str|bytes|None" },
    .{ .ml_name = "_ws_try_recv", .ml_meth = @ptrCast(&ws.ws_try_recv), .ml_flags = c.METH_VARARGS, .ml_doc = "Non-blocking recv attempt: (conn_id) -> str|bytes|False|None" },
    .{ .ml_name = "_ws_read_close", .ml_meth = @ptrCast(&ws.ws_read_close), .ml_flags = c.METH_VARARGS, .ml_doc = "After this side's close: read to the peer's close, non-blocking: (conn_id) -> bool (True = the peer's side is over)" },
    .{ .ml_name = "_ws_get_fd", .ml_meth = @ptrCast(&ws.ws_get_fd), .ml_flags = c.METH_VARARGS, .ml_doc = "Raw socket fd for asyncio add_reader: (conn_id) -> int|None" },
    .{ .ml_name = "_ws_close", .ml_meth = @ptrCast(&ws.ws_close), .ml_flags = c.METH_VARARGS, .ml_doc = "Close WS: (conn_id, code, reason)" },
    .{ .ml_name = "_ws_release", .ml_meth = @ptrCast(&ws.ws_release), .ml_flags = c.METH_VARARGS, .ml_doc = "Close socket + free connection, once: (conn_id)" },
    .{ .ml_name = "_ws_active_count", .ml_meth = @ptrCast(&ws.ws_active_count), .ml_flags = c.METH_NOARGS, .ml_doc = "Live WebSocket connections holding an admission slot: -> int" },

    // Multipart parser
    .{ .ml_name = "parse_multipart_native", .ml_meth = @ptrCast(&multipart.parse_multipart), .ml_flags = c.METH_VARARGS, .ml_doc = "Parse multipart/form-data body" },
    .{ .ml_name = "configure_form_limits", .ml_meth = @ptrCast(&py_configure_form_limits), .ml_flags = c.METH_VARARGS, .ml_doc = "Bound how many multipart parts the native parser will build" },

    // Logging helpers (hot path acceleration)
    .{ .ml_name = "_log_timestamp_iso", .ml_meth = @ptrCast(&log_helpers.log_timestamp_iso), .ml_flags = c.METH_NOARGS, .ml_doc = "UTC ISO 8601 timestamp as bytes (no datetime overhead)" },
    .{ .ml_name = "_log_basename", .ml_meth = @ptrCast(&log_helpers.log_basename), .ml_flags = c.METH_VARARGS, .ml_doc = "Extract basename from path (native)" },
    .{ .ml_name = "_log_module_name", .ml_meth = @ptrCast(&log_helpers.log_module_name), .ml_flags = c.METH_VARARGS, .ml_doc = "Extract module name from basename (strip .py)" },
    .{ .ml_name = "_time_strftime", .ml_meth = @ptrCast(&time_ops.time_strftime), .ml_flags = c.METH_FASTCALL, .ml_doc = "format(datetime|date, spec) for the numeric, C-locale name and %z strftime directives, or None" },

    // UTC clock and calendar conversion — arithmetic only, so unlike libc's
    // gmtime/localtime these do not serialise on a process-global mutex.
    .{ .ml_name = "_time_local_today", .ml_meth = @ptrCast(&time_ops.time_local_today), .ml_flags = c.METH_NOARGS, .ml_doc = "date.today() from the once-a-second native local time" },
    .{ .ml_name = "_time_utcoffset_us", .ml_meth = @ptrCast(&time_ops.time_utcoffset_us), .ml_flags = c.METH_O, .ml_doc = "datetime -> its UTC offset in microseconds, or None when it states none" },
    .{ .ml_name = "_time_realtime_ns", .ml_meth = @ptrCast(&time_ops.time_realtime_ns), .ml_flags = c.METH_NOARGS, .ml_doc = "Epoch nanoseconds" },
    .{ .ml_name = "_time_unix_seconds", .ml_meth = @ptrCast(&time_ops.time_unix_seconds), .ml_flags = c.METH_NOARGS, .ml_doc = "Epoch seconds as a float (time.time()'s shape), on the moved clock" },
    .{ .ml_name = "_time_realtime_offset", .ml_meth = @ptrCast(&time_ops.time_realtime_offset), .ml_flags = c.METH_NOARGS, .ml_doc = "The wall-clock offset in nanoseconds every realtime read adds" },
    .{ .ml_name = "_time_set_realtime_offset", .ml_meth = @ptrCast(&time_ops.time_set_realtime_offset), .ml_flags = c.METH_O, .ml_doc = "Set the wall-clock offset in nanoseconds (bounded); returns the previous one" },
    .{ .ml_name = "_time_monotonic_ns", .ml_meth = @ptrCast(&time_ops.time_monotonic_ns), .ml_flags = c.METH_NOARGS, .ml_doc = "Monotonic nanoseconds (origin unspecified)" },
    .{ .ml_name = "_time_utc_datetime", .ml_meth = @ptrCast(&time_ops.time_utc_datetime), .ml_flags = c.METH_NOARGS, .ml_doc = "Now as datetime.datetime with tzinfo=UTC" },
    .{ .ml_name = "_time_utc_datetime_from_ns", .ml_meth = @ptrCast(&time_ops.time_utc_datetime_from_ns), .ml_flags = c.METH_O, .ml_doc = "Epoch nanoseconds -> datetime.datetime with tzinfo=UTC" },
    .{ .ml_name = "_time_utc_parts", .ml_meth = @ptrCast(&time_ops.time_utc_parts), .ml_flags = c.METH_NOARGS, .ml_doc = "Now as (y, m, d, hh, mm, ss, us) in UTC" },
    .{ .ml_name = "_time_format_iso", .ml_meth = @ptrCast(&time_ops.time_format_iso), .ml_flags = c.METH_O, .ml_doc = "Epoch nanoseconds -> ISO 8601 UTC string" },
    .{ .ml_name = "_time_format_http", .ml_meth = @ptrCast(&time_ops.time_format_http), .ml_flags = c.METH_O, .ml_doc = "Epoch nanoseconds -> RFC 7231 Date header string" },
    .{ .ml_name = "_time_format_w3c", .ml_meth = @ptrCast(&time_ops.time_format_w3c), .ml_flags = c.METH_O, .ml_doc = "date/datetime -> W3C datetime string (sitemap lastmod)" },
    .{ .ml_name = "_time_format_rfc3339", .ml_meth = @ptrCast(&time_ops.time_format_rfc3339), .ml_flags = c.METH_O, .ml_doc = "datetime -> RFC 3339 UTC string (Atom feed date)" },
    .{ .ml_name = "_time_format_rfc822", .ml_meth = @ptrCast(&time_ops.time_format_rfc822), .ml_flags = c.METH_O, .ml_doc = "datetime -> RFC 822 UTC string (RSS feed date)" },

    // Hash ring (native consistent hashing)
    .{ .ml_name = "_hashring_new", .ml_meth = @ptrCast(&hashring.hashring_new), .ml_flags = c.METH_VARARGS, .ml_doc = "Create hash ring: (replicas, vnodes) -> handle" },
    .{ .ml_name = "_hashring_free", .ml_meth = @ptrCast(&hashring.hashring_free), .ml_flags = c.METH_VARARGS, .ml_doc = "Free hash ring handle" },
    .{ .ml_name = "_hashring_add_node", .ml_meth = @ptrCast(&hashring.hashring_add_node), .ml_flags = c.METH_VARARGS, .ml_doc = "Add node: (handle, name, weight, vnodes, instance)" },
    .{ .ml_name = "_hashring_remove_node", .ml_meth = @ptrCast(&hashring.hashring_remove_node), .ml_flags = c.METH_VARARGS, .ml_doc = "Remove node: (handle, name) -> bool" },
    .{ .ml_name = "_hashring_build", .ml_meth = @ptrCast(&hashring.hashring_build), .ml_flags = c.METH_VARARGS, .ml_doc = "Build ring: (handle) -> point_count" },
    .{ .ml_name = "_hashring_get_node", .ml_meth = @ptrCast(&hashring.hashring_get_node), .ml_flags = c.METH_VARARGS, .ml_doc = "Get node name: (handle, key) -> str" },
    .{ .ml_name = "_hashring_get_node_instance", .ml_meth = @ptrCast(&hashring.hashring_get_node_instance), .ml_flags = c.METH_VARARGS, .ml_doc = "Get node instance: (handle, key) -> object" },
    .{ .ml_name = "_hashring_get_stats", .ml_meth = @ptrCast(&hashring.hashring_get_stats), .ml_flags = c.METH_VARARGS, .ml_doc = "Get ring stats: (handle) -> dict" },
    .{ .ml_name = "_hashring_hash_key", .ml_meth = @ptrCast(&hashring.hashring_hash_key), .ml_flags = c.METH_VARARGS, .ml_doc = "Hash key: (key) -> uint32" },

    // Router functions (native radix trie)
    .{ .ml_name = "_router_new", .ml_meth = @ptrCast(&router_bridge.router_new), .ml_flags = c.METH_NOARGS, .ml_doc = "Create a new radix trie router, return handle" },
    .{ .ml_name = "_router_add", .ml_meth = @ptrCast(&router_bridge.router_add), .ml_flags = c.METH_VARARGS, .ml_doc = "Add route: (handle, method, pattern, key)" },
    .{ .ml_name = "_router_resolve", .ml_meth = @ptrCast(&router_bridge.router_resolve), .ml_flags = c.METH_VARARGS, .ml_doc = "Resolve: (handle, method, path) → (key, params) or None" },
    .{ .ml_name = "_path_param_convert", .ml_meth = @ptrCast(&router_bridge.path_param_convert), .ml_flags = c.METH_VARARGS, .ml_doc = "Read one path segment with a built-in converter: (kind, text) → value; ValueError when it is not one" },
    .{ .ml_name = "_router_finalize", .ml_meth = @ptrCast(&router_bridge.router_finalize), .ml_flags = c.METH_VARARGS, .ml_doc = "Optimize router: compress paths, sort children" },
    .{ .ml_name = "_router_free", .ml_meth = @ptrCast(&router_bridge.router_free), .ml_flags = c.METH_VARARGS, .ml_doc = "Free router handle" },
    .{ .ml_name = "_router_bridge_stats", .ml_meth = @ptrCast(&router_bridge.router_bridge_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Router registry sizes, retirements and reader slots" },

    // Model validation (compile specs at class def, validate entire model in one call)
    .{ .ml_name = "compile_model_specs", .ml_meth = @ptrCast(&model_validator.py_compile_model_specs), .ml_flags = c.METH_VARARGS, .ml_doc = "Pre-compile field specs into native structs: (specs_tuple) -> PyCapsule" },
    .{ .ml_name = "init_model_full", .ml_meth = @ptrCast(&model_validator.py_init_model_full), .ml_flags = c.METH_FASTCALL, .ml_doc = "Full native init: (self, kwargs, capsule, extra_mode) -> None or errors" },
    .{ .ml_name = "validate_field", .ml_meth = @ptrCast(&model_validator.py_validate_field), .ml_flags = c.METH_VARARGS, .ml_doc = "Validate single field: (value, name, constraints) -> validated value" },
    .{ .ml_name = "dump_model_compiled", .ml_meth = @ptrCast(&model_validator.py_dump_model_compiled), .ml_flags = c.METH_VARARGS, .ml_doc = "Ultra-fast model_dump: (self, capsule) -> dict" },
    .{ .ml_name = "dump_model_to_json", .ml_meth = @ptrCast(&py_dump_model_to_json), .ml_flags = c.METH_VARARGS, .ml_doc = "Model → JSON bytes in single call: (self, capsule) -> bytes" },
    .{ .ml_name = "json_loads_model", .ml_meth = @ptrCast(&model_validator.py_json_loads_model), .ml_flags = c.METH_FASTCALL, .ml_doc = "JSON → Model in single pass: (json_bytes, self, capsule, extra_mode) -> None or errors" },

    // Batch validation (SIMD-parallel)
    .{ .ml_name = "validate_int_batch_simd", .ml_meth = @ptrCast(&batch_validator.py_validate_int_batch_simd), .ml_flags = c.METH_VARARGS, .ml_doc = "SIMD batch int range: (list, min, max) -> (results, count)" },
    .{ .ml_name = "validate_string_length_batch", .ml_meth = @ptrCast(&batch_validator.py_validate_string_batch), .ml_flags = c.METH_VARARGS, .ml_doc = "Batch string length: (list, min, max) -> (results, count)" },
    .{ .ml_name = "validate_email_batch", .ml_meth = @ptrCast(&batch_validator.py_validate_email_batch), .ml_flags = c.METH_VARARGS, .ml_doc = "Batch email: (list) -> (results, count)" },
    .{ .ml_name = "validate_batch_direct", .ml_meth = @ptrCast(&batch_validator.py_validate_batch_direct), .ml_flags = c.METH_VARARGS, .ml_doc = "Batch dict validation: (list, specs) -> (results, count)" },
    .{ .ml_name = "validate_model_batch", .ml_meth = @ptrCast(&batch_validator.py_validate_model_batch), .ml_flags = c.METH_VARARGS, .ml_doc = "Batch model validation: (list, capsule) -> list of errors" },

    // File watcher (kqueue/inotify — no polling)
    .{ .ml_name = "_file_watcher_start", .ml_meth = @ptrCast(&file_watcher.py_file_watcher_start), .ml_flags = c.METH_VARARGS, .ml_doc = "Start native file watcher: (dirs, exts, callback) -> handle" },
    .{ .ml_name = "_file_watcher_stop", .ml_meth = @ptrCast(&file_watcher.py_file_watcher_stop), .ml_flags = c.METH_VARARGS, .ml_doc = "Stop file watcher by handle" },

    // Template engine (native Zig compilation + rendering)
    .{ .ml_name = "_template_compile", .ml_meth = @ptrCast(&template_engine.py_template_compile), .ml_flags = c.METH_VARARGS, .ml_doc = "Compile template: (source, path) -> capsule" },
    .{ .ml_name = "_template_render", .ml_meth = @ptrCast(&template_engine.py_template_render), .ml_flags = c.METH_VARARGS, .ml_doc = "Render template: (capsule, context_dict) -> bytes" },
    .{ .ml_name = "_template_register_filter", .ml_meth = @ptrCast(&template_engine.py_template_register_filter), .ml_flags = c.METH_VARARGS, .ml_doc = "Register filter: (registry or template capsule, name, callable) - publishes a new registry snapshot" },
    .{ .ml_name = "_template_filter_registry", .ml_meth = @ptrCast(&template_engine.py_template_filter_registry), .ml_flags = c.METH_NOARGS, .ml_doc = "New empty filter registry: () -> capsule" },
    .{ .ml_name = "_template_bind_filters", .ml_meth = @ptrCast(&template_engine.py_template_bind_filters), .ml_flags = c.METH_VARARGS, .ml_doc = "Bind a template to a filter registry: (template capsule, registry capsule)" },
    .{ .ml_name = "_template_filter_registry_info", .ml_meth = @ptrCast(&template_engine.py_template_filter_registry_info), .ml_flags = c.METH_VARARGS, .ml_doc = "Retained snapshots and bound: (registry or template capsule) -> (int, int)" },
    .{ .ml_name = "_template_set_loader", .ml_meth = @ptrCast(&template_engine.py_template_set_loader), .ml_flags = c.METH_VARARGS, .ml_doc = "Set template loader: (callable)" },
    .{ .ml_name = "_template_set_undefined_mode", .ml_meth = @ptrCast(&template_engine.py_template_set_undefined_mode), .ml_flags = c.METH_VARARGS, .ml_doc = "Set undefined mode: 0=silent, 1=strict, 2=debug" },
    .{ .ml_name = "_template_set_delimiters", .ml_meth = @ptrCast(&template_engine.py_template_set_delimiters), .ml_flags = c.METH_VARARGS, .ml_doc = "Set template delimiters: (block_start, block_end, var_start, var_end, comment_start, comment_end)" },
    .{ .ml_name = "_template_set_sandbox", .ml_meth = @ptrCast(&template_engine.py_template_set_sandbox), .ml_flags = c.METH_VARARGS, .ml_doc = "Enable/disable template sandbox mode: (0 or 1)" },
    .{ .ml_name = "_template_set_block_trimming", .ml_meth = @ptrCast(&template_engine.py_template_set_block_trimming), .ml_flags = c.METH_VARARGS, .ml_doc = "Set Jinja trim_blocks/lstrip_blocks: (trim, lstrip)" },
    .{ .ml_name = "_template_alloc_stats", .ml_meth = @ptrCast(&template_engine.py_template_alloc_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "Template allocator counters: () -> (allocs, frees, bytes)" },
    .{ .ml_name = "_template_alias", .ml_meth = @ptrCast(&template_engine.py_template_alias), .ml_flags = c.METH_VARARGS, .ml_doc = "A second capsule for the same compiled template, holding a reference to the original: (capsule) -> capsule" },
    .{ .ml_name = "_pin_object", .ml_meth = @ptrCast(&template_engine.py_pin_object), .ml_flags = c.METH_VARARGS, .ml_doc = "Stop reference counting a process-lifetime shared object, removing refcount contention: (obj) -> bool" },
    .{ .ml_name = "_template_alloc_reset", .ml_meth = @ptrCast(&template_engine.py_template_alloc_reset), .ml_flags = c.METH_NOARGS, .ml_doc = "Reset template allocator counters" },
    .{ .ml_name = "_test_template_fail_allocs_after", .ml_meth = @ptrCast(&template_engine.py_test_template_fail_allocs_after), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (n) -> previous; on this thread the template engine's next n allocations succeed and every later one fails (-1 = none fail)" },
    .{ .ml_name = "_template_writes_root_scope", .ml_meth = @ptrCast(&template_engine.py_template_writes_root_scope), .ml_flags = c.METH_VARARGS, .ml_doc = "Does rendering assign into the caller's context, and so need a private copy: (capsule) -> bool" },
    .{ .ml_name = "_template_branch_ids", .ml_meth = @ptrCast(&template_engine.py_template_branch_ids), .ml_flags = c.METH_VARARGS, .ml_doc = "Every if/elif/else branch in a template, in source order: (capsule) -> tuple[int]" },
    .{ .ml_name = "_template_branch_labels", .ml_meth = @ptrCast(&template_engine.py_template_branch_labels), .ml_flags = c.METH_VARARGS, .ml_doc = "Each branch.s source text, in the same order as _template_branch_ids" },
    .{ .ml_name = "_template_branch_chains", .ml_meth = @ptrCast(&template_engine.py_template_branch_chains), .ml_flags = c.METH_VARARGS, .ml_doc = "The governing condition of each branch.s chain, index-aligned with _template_branch_labels" },
    .{ .ml_name = "_template_strftime_now", .ml_meth = @ptrCast(&template_engine.py_template_strftime_now), .ml_flags = c.METH_VARARGS, .ml_doc = "strftime over the current local time; None when the format needs Python" },
    .{ .ml_name = "_template_coverage", .ml_meth = @ptrCast(&template_engine.py_template_coverage), .ml_flags = c.METH_VARARGS, .ml_doc = "Enable or disable branch recording: (bool) -> previous" },
    .{ .ml_name = "_template_coverage_reset", .ml_meth = @ptrCast(&template_engine.py_template_coverage_reset), .ml_flags = c.METH_NOARGS, .ml_doc = "Forget every branch recorded so far" },
    .{ .ml_name = "_template_coverage_ids", .ml_meth = @ptrCast(&template_engine.py_template_coverage_ids), .ml_flags = c.METH_NOARGS, .ml_doc = "Branch ids taken since the reset: () -> tuple[int]" },
    .{ .ml_name = "_template_set_autoescape", .ml_meth = @ptrCast(&template_engine.py_template_set_autoescape), .ml_flags = c.METH_VARARGS, .ml_doc = "Set engine-level autoescape default: (0 or 1)" },
    .{ .ml_name = "_template_set_safety_limits", .ml_meth = @ptrCast(&template_engine.py_template_set_safety_limits), .ml_flags = c.METH_VARARGS, .ml_doc = "Set safety limits: (max_string_len, max_array_count, max_expr_depth, max_include_depth, max_include_expansion). 0 = default." },
    .{ .ml_name = "_template_set_i18n_callback", .ml_meth = @ptrCast(&template_engine.py_template_set_i18n_callback), .ml_flags = c.METH_VARARGS, .ml_doc = "Set i18n translation callback for {% trans %} blocks: (callable_or_none)" },
    .{ .ml_name = "_template_serialize", .ml_meth = @ptrCast(&template_engine.py_template_serialize), .ml_flags = c.METH_VARARGS, .ml_doc = "Serialize compiled template: (capsule, source) -> bytes" },
    .{ .ml_name = "_template_deserialize", .ml_meth = @ptrCast(&template_engine.py_template_deserialize), .ml_flags = c.METH_VARARGS, .ml_doc = "Deserialize template: (bytes, source_hash) -> capsule or None" },

    // Profiler (nanosecond precision)
    .{ .ml_name = "_profiler_nanos", .ml_meth = @ptrCast(&profiler.py_profiler_nanos), .ml_flags = c.METH_NOARGS, .ml_doc = "Current nanosecond timestamp" },
    .{ .ml_name = "_profiler_diff_nanos", .ml_meth = @ptrCast(&profiler.py_profiler_diff_nanos), .ml_flags = c.METH_VARARGS, .ml_doc = "Elapsed nanoseconds since start" },

    // Static file helpers (native file I/O + MD5 + gzip)
    .{ .ml_name = "_hash_file_md5", .ml_meth = @ptrCast(&static_helpers.py_hash_file_md5), .ml_flags = c.METH_VARARGS, .ml_doc = "MD5 hash a file: (path) -> 32-char hex digest" },
    .{ .ml_name = "_file_read_with_hash", .ml_meth = @ptrCast(&static_helpers.py_file_read_with_hash), .ml_flags = c.METH_VARARGS, .ml_doc = "Read file + MD5: (path) -> (bytes, hex_digest)" },

    // Build mode query
    .{ .ml_name = "_build_mode", .ml_meth = @ptrCast(&buildMode), .ml_flags = c.METH_NOARGS, .ml_doc = "Zig optimize mode: Debug | ReleaseSafe | ReleaseFast | ReleaseSmall" },

    // HyperGuard bytecode evaluator
    .{ .ml_name = "_guard_evaluate", .ml_meth = @ptrCast(&guard_eval.py_guard_evaluate), .ml_flags = c.METH_VARARGS, .ml_doc = "Evaluate guard bytecode: (bytecode, user_dict, resource_dict, field_names, constants) -> bool" },

    // WhereNode acceleration (compiled query cache)
    .{ .ml_name = "_where_cache_key", .ml_meth = @ptrCast(&where_compiler.where_cache_key), .ml_flags = c.METH_FASTCALL, .ml_doc = "Compute 64-bit FNV-1a hash from filter keys + value shapes" },
    .{ .ml_name = "_where_compile", .ml_meth = @ptrCast(&where_compiler.where_compile), .ml_flags = c.METH_FASTCALL, .ml_doc = "Compile WhereNode tree to (sql, params, next_idx)" },

    // ── Telemetry — native metric primitives (v0.14.19+, task #213-#219) ─────
    // Runtime-dynamic metric registry for Python FFI. Handle-based,
    // atomic-RMW hot paths, zero locks on inc/observe/set. See
    // zig/src/metrics_py.zig and docs/TelemetryArchitecturePlan.md.
    .{ .ml_name = "_metric_counter_register", .ml_meth = @ptrCast(&metrics_py.py_metric_counter_register), .ml_flags = c.METH_VARARGS, .ml_doc = "Register a counter: (name, help) -> handle" },
    .{ .ml_name = "_metric_counter_inc", .ml_meth = @ptrCast(&metrics_py.py_metric_counter_inc), .ml_flags = c.METH_FASTCALL, .ml_doc = "Increment counter: (handle, amount)" },
    .{ .ml_name = "_metric_counter_read", .ml_meth = @ptrCast(&metrics_py.py_metric_counter_read), .ml_flags = c.METH_VARARGS, .ml_doc = "Read counter value: (handle) -> int (test helper)" },
    .{ .ml_name = "_metric_gauge_register", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_register), .ml_flags = c.METH_VARARGS, .ml_doc = "Register a gauge: (name, help) -> handle" },
    .{ .ml_name = "_metric_gauge_set", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_set), .ml_flags = c.METH_FASTCALL, .ml_doc = "Set gauge: (handle, value)" },
    .{ .ml_name = "_metric_gauge_add", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_add), .ml_flags = c.METH_FASTCALL, .ml_doc = "Add to gauge: (handle, delta)" },
    .{ .ml_name = "_metric_gauge_read", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_read), .ml_flags = c.METH_VARARGS, .ml_doc = "Read gauge value: (handle) -> int" },
    .{ .ml_name = "_metric_gauge_vec_register", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_vec_register), .ml_flags = c.METH_VARARGS, .ml_doc = "Register labeled gauge: (name, help, label_names) -> handle" },
    .{ .ml_name = "_metric_gauge_vec_set", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_vec_set), .ml_flags = c.METH_FASTCALL, .ml_doc = "Set labeled gauge: (handle, label_values, value)" },
    .{ .ml_name = "_metric_gauge_vec_read", .ml_meth = @ptrCast(&metrics_py.py_metric_gauge_vec_read), .ml_flags = c.METH_VARARGS, .ml_doc = "Read labeled gauge: (handle, label_values) -> int | None" },
    .{ .ml_name = "_metric_histogram_register", .ml_meth = @ptrCast(&metrics_py.py_metric_histogram_register), .ml_flags = c.METH_VARARGS, .ml_doc = "Register a histogram: (name, help, buckets) -> handle" },
    .{ .ml_name = "_metric_histogram_observe", .ml_meth = @ptrCast(&metrics_py.py_metric_histogram_observe), .ml_flags = c.METH_FASTCALL, .ml_doc = "Observe a histogram value: (handle, value)" },
    .{ .ml_name = "_metric_counter_vec_register", .ml_meth = @ptrCast(&metrics_py.py_metric_counter_vec_register), .ml_flags = c.METH_VARARGS, .ml_doc = "Register labeled counter: (name, help, label_names) -> handle" },
    .{ .ml_name = "_metric_counter_vec_inc", .ml_meth = @ptrCast(&metrics_py.py_metric_counter_vec_inc), .ml_flags = c.METH_FASTCALL, .ml_doc = "Increment labeled counter: (handle, label_values, amount)" },
    .{ .ml_name = "_metric_counter_vec_read", .ml_meth = @ptrCast(&metrics_py.py_metric_counter_vec_read), .ml_flags = c.METH_VARARGS, .ml_doc = "Read labeled counter: (handle, label_values) -> int | None" },
    .{ .ml_name = "_metric_histogram_vec_register", .ml_meth = @ptrCast(&metrics_py.py_metric_histogram_vec_register), .ml_flags = c.METH_VARARGS, .ml_doc = "Register labeled histogram: (name, help, label_names, buckets) -> handle" },
    .{ .ml_name = "_metric_histogram_vec_observe", .ml_meth = @ptrCast(&metrics_py.py_metric_histogram_vec_observe), .ml_flags = c.METH_FASTCALL, .ml_doc = "Observe labeled histogram: (handle, label_values, value)" },
    .{ .ml_name = "_metric_registry_write_prometheus", .ml_meth = @ptrCast(&metrics_py.py_metric_registry_write_prometheus), .ml_flags = c.METH_NOARGS, .ml_doc = "Export all metrics as Prometheus text exposition -> bytes" },
    .{ .ml_name = "_metric_registry_size", .ml_meth = @ptrCast(&metrics_py.py_metric_registry_size), .ml_flags = c.METH_NOARGS, .ml_doc = "Return the number of registered metrics" },

    // ── Telemetry — native span ring (Phase 3, task #226) ────────────────────
    .{ .ml_name = "_span_start", .ml_meth = @ptrCast(&metrics_py.py_span_start), .ml_flags = c.METH_VARARGS, .ml_doc = "Start a span: (trace_high, trace_low, parent_id, name, sampled) -> handle" },
    .{ .ml_name = "_span_set_attr_str", .ml_meth = @ptrCast(&metrics_py.py_span_set_attr_str), .ml_flags = c.METH_VARARGS, .ml_doc = "Set span string attr: (handle, key, value)" },
    .{ .ml_name = "_span_set_attr_int", .ml_meth = @ptrCast(&metrics_py.py_span_set_attr_int), .ml_flags = c.METH_VARARGS, .ml_doc = "Set span int attr: (handle, key, value)" },
    .{ .ml_name = "_span_set_attr_float", .ml_meth = @ptrCast(&metrics_py.py_span_set_attr_float), .ml_flags = c.METH_VARARGS, .ml_doc = "Set span float attr: (handle, key, value)" },
    .{ .ml_name = "_span_set_status", .ml_meth = @ptrCast(&metrics_py.py_span_set_status), .ml_flags = c.METH_VARARGS, .ml_doc = "Set span status code: (handle, code: 0=unset 1=ok 2=error)" },
    .{ .ml_name = "_span_end", .ml_meth = @ptrCast(&metrics_py.py_span_end), .ml_flags = c.METH_VARARGS, .ml_doc = "End a span: (handle) — writes end_ns, transitions slot to complete" },
    .{ .ml_name = "_span_add_event", .ml_meth = @ptrCast(&metrics_py.py_span_add_event), .ml_flags = c.METH_VARARGS, .ml_doc = "Add timestamped event: (handle, name) — packed into slot event arena" },
    .{ .ml_name = "_trace_id_next", .ml_meth = @ptrCast(&metrics_py.py_trace_id_next), .ml_flags = c.METH_NOARGS, .ml_doc = "Mint a 128-bit trace id from this thread's own generator -> (high, low)" },
    .{ .ml_name = "_span_drain", .ml_meth = @ptrCast(&metrics_py.py_span_drain), .ml_flags = c.METH_NOARGS, .ml_doc = "Drain completed spans -> list[dict]. Called by background drain thread." },
    .{ .ml_name = "_span_dropped_count", .ml_meth = @ptrCast(&metrics_py.py_span_dropped_count), .ml_flags = c.METH_NOARGS, .ml_doc = "Spans that were sampled and then lost: ring overflow, or no ring at all" },
    .{ .ml_name = "_span_configure", .ml_meth = @ptrCast(&metrics_py.py_span_configure), .ml_flags = c.METH_VARARGS, .ml_doc = "Set span ring capacity (power of 2, before init)" },
    .{ .ml_name = "_span_capacity", .ml_meth = @ptrCast(&metrics_py.py_span_capacity), .ml_flags = c.METH_NOARGS, .ml_doc = "Read live or configured span ring capacity" },
    .{ .ml_name = "_span_max_capacity", .ml_meth = @ptrCast(&metrics_py.py_span_max_capacity), .ml_flags = c.METH_NOARGS, .ml_doc = "Largest span ring capacity a handle can address" },
    .{ .ml_name = "_span_min_capacity", .ml_meth = @ptrCast(&metrics_py.py_span_min_capacity), .ml_flags = c.METH_NOARGS, .ml_doc = "Smallest span ring capacity the native layer accepts" },
    .{ .ml_name = "_span_is_operational", .ml_meth = @ptrCast(&metrics_py.py_span_is_operational), .ml_flags = c.METH_NOARGS, .ml_doc = "True if ring is allocated and recording (False before init or after failed init)" },
    .{ .ml_name = "_span_reset_for_tests", .ml_meth = @ptrCast(&metrics_py.py_span_reset_for_tests), .ml_flags = c.METH_NOARGS, .ml_doc = "Reset span ring state (test helper)" },

    // ── Test-only lock-correctness stressors (gate: no-op lock primitive) ────
    // Prove py.RwLock / py.Mutex are real mutual-exclusion primitives, not
    // silently-degraded no-ops (the macOS pthread_rwlock sig-clobber bug). Each
    // spins real Zig threads doing lock()+non-atomic-increment+unlock(); a
    // correct lock returns exactly n_threads*iters, a no-op loses updates.
    // Driven by tests/test_freethread_lock_correctness.py.
    .{ .ml_name = "_test_rwlock_stress", .ml_meth = @ptrCast(&test_locks.test_rwlock_stress), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (n_threads, iters) -> counter; == n*iters iff RwLock is real" },
    .{ .ml_name = "_db_cancel_begin", .ml_meth = @ptrCast(&db.db_cancel_begin), .ml_flags = c.METH_NOARGS, .ml_doc = "() -> int: start a cancellable DB operation on this thread; the token _db_cancel takes (0 = not cancellable)" },
    .{ .ml_name = "_db_cancel_end", .ml_meth = @ptrCast(&db.db_cancel_end), .ml_flags = c.METH_NOARGS, .ml_doc = "() -> None: end this thread's cancellable DB operation (after a cancel being sent for it resolves)" },
    .{ .ml_name = "_db_driver_stats", .ml_meth = @ptrCast(&db.db_driver_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "() -> {'connect_failures': {reason: n}, 'connections_replaced': {reason: n}}: the database driver's cumulative counts in this process" },
    .{ .ml_name = "_db_take_driver_notes", .ml_meth = @ptrCast(&db.db_take_driver_notes), .ml_flags = c.METH_NOARGS, .ml_doc = "() -> (list[str], dropped): the notes the database driver recorded since the last take (a handshake that gave up, a refused session), oldest first, and how many were overwritten unread" },
    .{ .ml_name = "_db_cancel", .ml_meth = @ptrCast(&db.db_cancel), .ml_flags = c.METH_VARARGS, .ml_doc = "(token) -> 'sent' | 'pending' | 'finished': send a PostgreSQL CancelRequest for the operation's statement in flight, or refuse its next one" },
    .{ .ml_name = "_db_cancel_stats", .ml_meth = @ptrCast(&db.db_cancel_stats), .ml_flags = c.METH_NOARGS, .ml_doc = "() -> dict: query-cancellation counters" },
    .{ .ml_name = "_test_cancel_hold", .ml_meth = @ptrCast(&db.test_cancel_hold), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (ms) -> None; a cancel that decided to send waits ms first, holding its record" },
    .{ .ml_name = "_test_resolver_stall", .ml_meth = @ptrCast(&db.test_resolver_stall), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (ms) -> int; hostname lookups on the connect path answer nothing for ms, then fail (0 = the real resolver); returns the lookups started so far" },
    .{ .ml_name = "_test_gss_mechanism", .ml_meth = @ptrCast(&db.test_gss_mechanism), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (mode) -> str; the GSSAPI mechanism the driver uses: system, fake (an in-process stand-in a scripted server drives), fake-no-credentials, missing; returns the previous mode" },
    .{ .ml_name = "_test_mutex_stress", .ml_meth = @ptrCast(&test_locks.test_mutex_stress), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (n_threads, iters) -> counter; == n*iters iff Mutex is real" },
    .{ .ml_name = "_test_ws_register", .ml_meth = @ptrCast(&test_lock_hold.test_ws_register), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (fd) -> conn_id; a WebSocket connection over fd, released by _ws_release" },
    .{ .ml_name = "_test_lock_hold", .ml_meth = @ptrCast(&test_lock_hold.test_lock_hold), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (kind, conn_id) -> None; hold route_registry or ws_write on this thread" },
    .{ .ml_name = "_test_lock_release_on", .ml_meth = @ptrCast(&test_lock_hold.test_lock_release_on), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (fd, deadline_ms) -> bool; detached, release the held lock when fd is readable (True) or at the deadline (False)" },
    .{ .ml_name = "_test_metric_first_use", .ml_meth = @ptrCast(&test_metric_publish.test_metric_first_use), .ml_flags = c.METH_VARARGS, .ml_doc = "TEST-ONLY: (family, n_threads, per_thread) -> None; native threads released together each bump a lazily registered metric per_thread times" },

    // Process-lifetime objects. Pinning one takes its reference count out of
    // every read, which is what lets twenty-four threads read a settings table
    // or a route table without contending for it. What may be pinned is a
    // question about an object's LIFETIME; nothing here can see that, so the
    // rules live in hyperdjango/immortal.py where the callers read them.
    .{ .ml_name = "_immortalize", .ml_meth = @ptrCast(&lifetime.immortalize), .ml_flags = c.METH_O, .ml_doc = "Pin an object for the life of the process; returns it" },
    .{ .ml_name = "_is_immortal", .ml_meth = @ptrCast(&lifetime.is_immortal), .ml_flags = c.METH_O, .ml_doc = "Whether an object is immortal" },

    // Per-thread state in native thread-local arrays: one C call, no Python
    // container, no shared reference count anywhere on the read path. Slots and
    // flags are allocated by name in hyperdjango/threadstate.py.
    .{ .ml_name = "_tls_get", .ml_meth = @ptrCast(&threadstate.tls_get), .ml_flags = c.METH_O, .ml_doc = "This thread's object in a slot, or None" },
    .{ .ml_name = "_tls_set", .ml_meth = @ptrCast(&threadstate.tls_set), .ml_flags = c.METH_VARARGS, .ml_doc = "(slot, obj) -> None; None clears the slot" },
    .{ .ml_name = "_tls_flag_enter", .ml_meth = @ptrCast(&threadstate.tls_flag_enter), .ml_flags = c.METH_O, .ml_doc = "Take a per-thread flag; False if this thread already holds it" },
    .{ .ml_name = "_tls_flag_exit", .ml_meth = @ptrCast(&threadstate.tls_flag_exit), .ml_flags = c.METH_O, .ml_doc = "Release a per-thread flag" },
    .{ .ml_name = "_tls_capacity", .ml_meth = @ptrCast(&threadstate.tls_capacity), .ml_flags = c.METH_NOARGS, .ml_doc = "(slot_count, flag_count) the native arrays hold" },

    // Process-wide high-water marks: a raise is one atomic fetch-max, a read
    // one acquire load returning an int only the caller holds. Cells are taken
    // per (watch, database) in hyperdjango/generations.py.
    .{ .ml_name = "_watermark_alloc", .ml_meth = @ptrCast(&watermark.watermark_alloc), .ml_flags = c.METH_NOARGS, .ml_doc = "A new high-water cell's index (its mark starts at 0)" },
    .{ .ml_name = "_watermark_raise", .ml_meth = @ptrCast(&watermark.watermark_raise), .ml_flags = c.METH_VARARGS, .ml_doc = "(cell, value) -> the mark after a forward-only raise" },
    .{ .ml_name = "_watermark_read", .ml_meth = @ptrCast(&watermark.watermark_read), .ml_flags = c.METH_O, .ml_doc = "A cell's mark" },

    // sentinel
    .{ .ml_name = null, .ml_meth = null, .ml_flags = 0, .ml_doc = null },
};

// ── Validation wrappers (call dhi SIMD validators from Python) ──────────────

fn py_validate_email(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var email_ptr: [*c]const u8 = undefined;
    var email_len: c.Py_ssize_t = undefined;
    if (c.PyArg_ParseTuple(args, "s#", &email_ptr, &email_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const email_slice = email_ptr[0..@intCast(email_len)];
    // Use dhi's Email validator
    if (validator.Email.init(email_slice)) |_| {
        return py.pyTrue();
    } else |_| {
        return py.pyFalse();
    }
}

fn py_validate_int_range(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var value: c_long = undefined;
    var min_val: c_long = undefined;
    var max_val: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "lll", &value, &min_val, &max_val) == 0) return null;
    return if (value >= min_val and value <= max_val) py.pyTrue() else py.pyFalse();
}

fn py_validate_string_length(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var str_ptr: [*c]const u8 = undefined;
    var str_len: c.Py_ssize_t = undefined;
    var min_len: c.Py_ssize_t = undefined;
    var max_len: c.Py_ssize_t = undefined;
    if (c.PyArg_ParseTuple(args, "s#nn", &str_ptr, &str_len, &min_len, &max_len) == 0) return null;
    return if (str_len >= min_len and str_len <= max_len) py.pyTrue() else py.pyFalse();
}

/// configure_form_limits(max_fields, max_files) → None
///
/// The multipart parser runs in the native server before any Python code sees
/// the request, so it cannot read a setting the way the query-string parser's
/// caller can pass one. This is the settings→native bridge for it, called from
/// `_export_native_config` at server start.
///
/// The bound is the SUM of the two caps because a multipart body's parts are
/// its fields plus its files, and the Python side checks those two counts
/// separately afterwards. A body with more parts than the sum cannot pass
/// either check, so stopping there never changes the accept/reject answer —
/// it only stops the parser building 200,000 parts before something counts
/// them. Either cap at 0 means unlimited, and so does the sum.
fn py_configure_form_limits(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var max_fields: c.Py_ssize_t = 0;
    var max_files: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "nn", &max_fields, &max_files) == 0) return null;
    if (max_fields <= 0 or max_files <= 0) {
        multipart.setMaxParts(0);
    } else {
        multipart.setMaxParts(@intCast(max_fields + max_files));
    }
    return py.pyNone();
}

/// dump_model_to_json(model_instance, compiled_capsule) → JSON bytes
/// Single Zig call: walks compiled field specs, reads field values from model __dict__,
/// writes JSON directly to buffer. Skips intermediate Python dict entirely.
/// 3-5x faster than model_dump() + json_dumps().
fn py_dump_model_to_json(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var model_self: ?*c.PyObject = null;
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OO", &model_self, &capsule) == 0) return null;

    // With no compiled specs there is nothing to walk: None tells
    // model_dump_json to take its Python path, which writes the model forms.
    // (The response writer this used to fall back to does not: a timedelta
    // raised, bytes went out raw.)
    const ms_ptr = c.PyCapsule_GetPointer(capsule.?, "hyperdjango.compiled_specs") orelse {
        c.PyErr_Clear();
        return py.pyNone();
    };
    const ms: *model_validator.CompiledModelSpecs = @ptrCast(@alignCast(ms_ptr));

    const obj_dict = c.PyObject_GenericGetDict(model_self.?, null) orelse return null;
    defer c.Py_DECREF(obj_dict);

    // bounded: the first 4 KB of the model's JSON; the writer grows to the heap buffer below,
    // sized from the document, when it needs more.
    var stack_buf: [4096]u8 = undefined;
    var buf: []u8 = &stack_buf;
    var heap_buf: ?[]u8 = null;
    defer if (heap_buf) |hb| std.heap.c_allocator.free(hb);
    var pos: usize = 0;

    if (modelToJson(obj_dict, ms, &buf, &pos, &heap_buf, 0)) {
        return py.newBytes(buf[0..pos]);
    } else {
        // A named failure (an un-serialisable field value) is the answer. An
        // unnamed one — nesting past what this walk takes — answers None, and
        // model_dump_json writes the model through its Python path, which
        // applies the same model forms at any depth.
        if (c.PyErr_Occurred() != null) return null;
        return py.pyNone();
    }
}

/// Walk compiled model specs and write JSON directly to buffer.
fn modelToJson(obj_dict: *c.PyObject, ms: *model_validator.CompiledModelSpecs, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    if (depth > 32) return false;
    if (!json_writer.jsonWriteByte(buf, pos, heap_buf, '{')) return false;

    var first = true;
    var i: usize = 0;
    while (i < ms.n_fields) : (i += 1) {
        const fs = &ms.specs[i];
        // A strong reference: the instance may be a cached one every reader
        // shares (LocMemCache and the TwoTierCache L1 hand out the same
        // object), so a field can be reassigned by another thread while its
        // value is being written — and writing it runs Python (`isoformat`,
        // a nested model's own walk).
        const value = (py.dictGetRef(obj_dict, fs.name_obj) catch return false) orelse continue;
        defer c.Py_DecRef(value);

        if (!first) {
            if (!json_writer.jsonWriteByte(buf, pos, heap_buf, ',')) return false;
        }
        first = false;

        // Write field name as JSON key
        var klen: c.Py_ssize_t = 0;
        const kptr = c.PyUnicode_AsUTF8AndSize(fs.name_obj, &klen) orelse return false;
        if (!json_writer.jsonWriteString(buf, pos, heap_buf, kptr[0..@intCast(klen)])) return false;
        if (!json_writer.jsonWriteByte(buf, pos, heap_buf, ':')) return false;

        if (!writeFieldValue(fs, value, buf, pos, heap_buf, depth)) {
            nameFieldRefusal(fs.name_obj);
            return false;
        }
    }

    return json_writer.jsonWriteByte(buf, pos, heap_buf, '}');
}

/// A value the model writer refused by name (a ValueError — bytes that are not
/// UTF-8) is re-raised naming the field it came from, `"<field>: <reason>"`,
/// the text `BaseModel.model_dump` raises for the same value. A nested model's
/// field names its own field first, so the message reads outermost-first.
fn nameFieldRefusal(field_name: *c.PyObject) void {
    if (c.PyErr_ExceptionMatches(c.PyExc_ValueError) == 0) return;
    const raised = c.PyErr_GetRaisedException() orelse return;
    defer c.Py_DecRef(raised);
    const reason = c.PyObject_Str(raised) orelse return;
    defer c.Py_DecRef(reason);
    _ = c.PyErr_Format(c.PyExc_ValueError, "%U: %U", field_name, reason);
}

/// Write one field's value, dispatching on its type code.
fn writeFieldValue(fs: *const model_validator.CompiledFieldSpec, value: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    switch (fs.type_code) {
        6 => {
            // Nested model — check for compiled specs and recurse
            if (!serializeModelOrValue(value, buf, pos, heap_buf, depth + 1)) return false;
        },
        7 => {
            // List of models
            if (c.PyList_Check(value) != 0) {
                if (!json_writer.jsonWriteByte(buf, pos, heap_buf, '[')) return false;
                const raw_len = c.PyList_Size(value);
                // bounded: guarded by the PyList_Check above, and PyList_Size on
                // a real list reads the field rather than calling back into
                // Python, so it cannot report a negative length.
                const len: usize = @intCast(raw_len);
                // The list can be shared (a cached instance's field) and the
                // walk runs Python per item, so the length is a snapshot: each
                // item is read as a strong reference, and a list that changed
                // size is refused by name — the borrowed read asserted non-null
                // and, past a shrunken end, had nothing to assert on.
                for (0..len) |j| {
                    if (j > 0) {
                        if (!json_writer.jsonWriteByte(buf, pos, heap_buf, ',')) return false;
                    }
                    // checked: the loop index is below the list length read from the same object, which is
                    // already a Py_ssize_t.
                    const item = py.listGetRef(value, @intCast(j)) catch {
                        if (c.PyErr_ExceptionMatches(c.PyExc_IndexError) != 0) {
                            c.PyErr_Clear();
                            py.setListResized("JSON serialization", len);
                        }
                        return false;
                    };
                    defer c.Py_DecRef(item);
                    if (!serializeModelOrValue(item, buf, pos, heap_buf, depth + 1)) return false;
                }
                if (c.PyList_Size(value) != raw_len) {
                    py.setListResized("JSON serialization", len);
                    return false;
                }
                if (!json_writer.jsonWriteByte(buf, pos, heap_buf, ']')) return false;
            } else {
                if (!json_writer.serializeForModel(value, buf, pos, heap_buf, depth + 1)) return false;
            }
        },
        16 => {
            // A `dict[K, V]` whose reader turns each key's text back into a K
            // is the one field whose top-level non-str keys the model form may
            // spell as text; its spec says so. Every other coerced field — a
            // scalar (datetime, Decimal, ...) or a container read through its
            // element coercer (`dict[str, Decimal]`) — is written by the
            // generic model mode, which refuses a non-str key.
            if (fs.coerce_spells_keys) {
                if (!json_writer.serializeForModelSpelledKeys(value, buf, pos, heap_buf, depth + 1)) return false;
            } else if (!json_writer.serializeForModel(value, buf, pos, heap_buf, depth + 1)) return false;
        },
        else => {
            // Primitive or unknown — the model mode of the generic writer
            if (!json_writer.serializeForModel(value, buf, pos, heap_buf, depth + 1)) return false;
        },
    }
    return true;
}

/// Serialize a value that might be a model (has __dhi_compiled_specs__) or a plain value.
fn serializeModelOrValue(value: *c.PyObject, buf: *[]u8, pos: *usize, heap_buf: *?[]u8, depth: usize) bool {
    // Check if it's a model with compiled specs. Looked up by the interned name
    // (see names.zig): a name built per call misses the type
    // attribute cache and serialises every thread walking the MRO. Optional:
    // a value whose class has no specs is the common case, not an error.
    var compiled_attr: ?*c.PyObject = null;
    if (c.PyObject_GetOptionalAttr(
        @as(*c.PyObject, @ptrCast(c.Py_TYPE(value))),
        pynames.get(.__dhi_compiled_specs__),
        &compiled_attr,
    ) < 0) return false;
    if (compiled_attr != null and compiled_attr != @as(?*c.PyObject, @ptrCast(&c._Py_NoneStruct))) {
        defer c.Py_DECREF(compiled_attr.?);
        const nested_ptr = c.PyCapsule_GetPointer(compiled_attr.?, "hyperdjango.compiled_specs");
        if (nested_ptr) |np| {
            const nested_ms: *model_validator.CompiledModelSpecs = @ptrCast(@alignCast(np));
            const nested_dict = c.PyObject_GenericGetDict(value, null) orelse return json_writer.serializeForModel(value, buf, pos, heap_buf, depth);
            defer c.Py_DECREF(nested_dict);
            // The specs are the whole of the nested model's JSON form only on
            // the terms `model_dump_json` walks them at the top level: the
            // class's `__dhi_native_dump_ok__` (no computed field, no
            // `exclude=True` field, no enum-keyed dict) and no `extra` values
            // on this instance. Otherwise the generic model mode writes it,
            // as its own `model_dump(mode="json")`.
            if (model_validator.nestedWalkAnswers(value, nested_dict)) {
                return modelToJson(nested_dict, nested_ms, buf, pos, heap_buf, depth);
            }
            if (c.PyErr_Occurred() != null) return false;
            return json_writer.serializeForModel(value, buf, pos, heap_buf, depth);
        }
    }
    if (compiled_attr) |ca| c.Py_DECREF(ca);
    // Not a model — use generic serialization
    return json_writer.serializeForModel(value, buf, pos, heap_buf, depth);
}

// ── Module definition ───────────────────────────────────────────────────────

fn module_free(_: ?*anyopaque) callconv(.c) void {
    // Abandon Python object references before interpreter shutdown.
    // During finalization, Python may have already freed objects — calling
    // Py_DecRef on them would SIGABRT. Instead, null out all references
    // and let process exit reclaim the memory.
    template_engine.module_cleanup();
    db.module_cleanup();
}

fn buildMode(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // The ONE answer to how this extension was built: the exact optimize mode,
    // never just "is it a release". CI runs a ReleaseSafe rung whose purpose is
    // Zig's safety checks, and a caller comparing performance against
    // ReleaseFast numbers — or reporting the build to an operator — has to be
    // able to see the difference. Python derives is_release_build from this.
    // The names are OURS (the loader, the runner, the scaling ledger and
    // HYPER_NATIVE_BUILD all speak them), mapped here from the toolchain's
    // `std.lang.Optimize` so a rename in Zig never reaches Python.
    return py.newString(switch (@import("builtin").optimize) {
        .debug => "Debug",
        .safe => "ReleaseSafe",
        .fast => "ReleaseFast",
        .small => "ReleaseSmall",
    });
}

// Multi-phase init slot table. Required by Python 3.14 free-threaded
// builds (3.14.5+ enforces this — single-phase init via PyModule_Create
// segfaults inside PyModule_Create2 on macOS/3.14.5). Py_mod_gil declares
// this extension is free-threading-safe and skips the GIL re-enable.
// bounded: the module's init slot table, written out in full at compile time.
var module_slots = [_]c.PyModuleDef_Slot{
    .{ .slot = c.Py_mod_exec, .value = @ptrCast(@constCast(&module_exec)) },
    .{ .slot = c.Py_mod_gil, .value = c.Py_MOD_GIL_NOT_USED },
    .{ .slot = 0, .value = null },
};

var module_def = c.PyModuleDef{
    .m_base = std.mem.zeroes(c.PyModuleDef_Base),
    .m_name = "_hyperdjango_native",
    .m_doc = "HyperDjango Native — Zig HTTP server + pg.zig + SIMD validation",
    .m_size = 0,
    .m_methods = @ptrCast(&methods),
    .m_slots = &module_slots,
    .m_traverse = null,
    .m_clear = null,
    .m_free = @ptrCast(&module_free),
};

// Bootstrap Python wrapper classes directly into the module
const bootstrap_code: [*:0]const u8 =
    \\class ResponseView:
    \\    def __init__(self, status_code=None):
    \\        self._state = _m._rv_new(status_code if status_code is not None else 200)
    \\        self.status_code = status_code if status_code is not None else 200
    \\    def set_header(self, name, value):
    \\        _m._rv_set_header(self._state, name, value)
    \\    def get_header(self, name):
    \\        return _m._rv_get_header(self._state, name)
    \\    def set_body(self, body):
    \\        _m._rv_set_body(self._state, body)
    \\    def set_body_bytes(self, body):
    \\        _m._rv_set_body_bytes(self._state, body)
    \\    def get_body_str(self):
    \\        b = self._state.get('body', b'')
    \\        return b.decode('utf-8') if isinstance(b, bytes) else str(b)
    \\    def get_body_bytes(self):
    \\        return self._state.get('body', b'')
    \\    def json(self, data):
    \\        _m._rv_json(self._state, data)
    \\    def text(self, data):
    \\        _m._rv_text(self._state, data)
    \\
    \\class HyperServer:
    \\    def __init__(self, host=None, port=None, max_body_size=None):
    \\        args = [host or "127.0.0.1", port or 8000, max_body_size or 10485760]
    \\        self._state = _m._server_new(*args)
    \\    def add_route(self, method, path, handler, unclaimed=False):
    \\        _m._server_add_route(method, path, handler, unclaimed)
    \\    def add_route_typed(self, method, path, handler, param_types_json):
    \\        _m._server_add_route_typed(method, path, handler, param_types_json)
    \\    def add_route_fast(self, method, path, handler, handler_type, param_types_json, original_handler):
    \\        _m._server_add_route_fast(method, path, handler, handler_type, param_types_json, original_handler)
    \\    def set_route_schema(self, method, path, schema_json):
    \\        _m._server_set_route_schema(method, path, schema_json)
    \\    def add_route_async_fast(self, method, path, handler, handler_type, param_types_json, original_handler):
    \\        _m._server_add_route_async_fast(method, path, handler, handler_type, param_types_json, original_handler)
    \\    def add_native_route(self, method, path, lib_path, symbol_name):
    \\        _m._server_add_native_route(method, path, lib_path, symbol_name)
    \\    def add_static_route(self, method, path, status, content_type, body):
    \\        _m._server_add_static_route(method, path, status, content_type, body)
    \\    def run(self):
    \\        _m._server_run()
    \\    def configure_security_headers(self, block):
    \\        _m._server_configure_security_headers(block)
    \\    def configure_db_route_cors(self, origin, block):
    \\        _m._server_configure_db_route_cors(origin, block)
    \\    def enable_response_cache(self):
    \\        _m._server_enable_response_cache()
    \\    def configure_db(self, conn_string, pool_size=16):
    \\        _m._db_configure(conn_string, pool_size)
    \\    def configure_db_handle(self, handle):
    \\        _m._db_set_active_handle(handle)
    \\    def add_db_route(self, method, path, op, table, pk_column, pk_param, columns, pool_handle=-1):
    \\        _m._db_add_route(method, path, op, table, pk_column or "", pk_param or "", columns or "", pool_handle)
    \\
    \\_m.ResponseView = ResponseView
    \\_m.HyperServer = HyperServer
;

// Module-exec slot: runs after the module object exists. Returns 0 on
// success, -1 on failure (Python prints the pending exception).
fn module_exec(m: ?*c.PyObject) callconv(.c) c_int {
    const mod = m orelse return -1;

    // Every attribute, method and key name native code asks objects for on a
    // request path, interned and pinned FIRST, before anything below or any
    // entry point can read one: a name spelled as a C string per call misses
    // the type attribute cache, and interning later — under a native lock, or
    // by the first caller — was a stop-the-world hazard (see names.zig).
    if (pynames.init() != 0) return -1;

    // Bind datetime's C API before any entry point can be called, so the
    // `_time_*` functions that build datetimes never have to check whether it
    // is bound — and so the pointer is published once, from the importing
    // thread, rather than raced for by workers.
    if (time_ops.initDatetimeApi() != 0) return -1;

    // The Python types the database driver decodes into and binds from,
    // resolved here — on the importing thread, before any entry point can run
    // — rather than by the first decode that needs them, which had to lock
    // around an import (see db.initPythonTypes).
    if (db.initPythonTypes() != 0) return -1;

    const globals = c.PyDict_New() orelse return -1;
    defer c.Py_DecRef(globals);

    // attr-name: once: module exec builds the bootstrap globals a single time.
    _ = c.PyDict_SetItemString(globals, "_m", mod);
    _ = c.PyDict_SetItemString(globals, "__builtins__", c.PyEval_GetBuiltins()); // attr-name: once: same.

    const result = c.PyRun_String(bootstrap_code, c.Py_file_input, globals, globals) orelse return -1;
    c.Py_DecRef(result);

    // The base converter's digit ceiling, published so a Python caller can size
    // its own payload against it rather than guess at it. A module that builds
    // a value for `base_encode_bytes` — the signed-token format is the one that
    // does — has to know how wide a value the converter will still write, or
    // its own "too large" refusal sits somewhere other than the converter's and
    // a caller one byte past the real limit is told the wrong thing by the
    // wrong layer. One number, read from the constant the refusal is written
    // against, so the two cannot drift apart.
    // checked: MAX_BASE_DIGITS is a compile-time constant far inside c_long.
    if (c.PyModule_AddIntConstant(mod, "BASE_MAX_DIGITS", @intCast(string_ops.MAX_BASE_DIGITS)) < 0) return -1;

    // The most edges `_h3_gosper_boundary_edges` returns, published for the
    // same reason: `geo.gosper_boundary_edges` documents and tests the refusal
    // against the constant it is written with, never a copy of the number.
    // checked: MAX_GOSPER_EDGES is a compile-time constant far inside c_long.
    if (c.PyModule_AddIntConstant(mod, "H3_GOSPER_MAX_EDGES", @intCast(h3.MAX_GOSPER_EDGES)) < 0) return -1;

    // The largest radius `_h3_grid_disk` / `_h3_grid_disk_distances` answer,
    // and the cells a disk that size holds — published so `geo.grid_disk`
    // documents and tests its refusal against the constants it is written with.
    // checked: MAX_GRID_DISK_K and MAX_GRID_DISK_CELLS are compile-time constants far inside c_long.
    if (c.PyModule_AddIntConstant(mod, "H3_GRID_DISK_MAX_K", @intCast(h3.MAX_GRID_DISK_K)) < 0) return -1;
    if (c.PyModule_AddIntConstant(mod, "H3_GRID_DISK_MAX_CELLS", @intCast(h3.MAX_GRID_DISK_CELLS)) < 0) return -1;

    // The label every native message that names a connection string puts in
    // front of it, last in the message (`db.DSN_LABEL`). Published so a Python
    // reader of those messages splits on the constant they are written with.
    if (c.PyModule_AddStringConstant(mod, "DSN_LABEL", db.DSN_LABEL) < 0) return -1;

    // The exception type every database failure is raised as, carrying the
    // SQLSTATE the Python driver classifies by.
    if (py.initDbErrorType(mod) < 0) return -1;

    return 0;
}

// Initialize PyModuleDef.m_base at runtime — the equivalent of the
// C `PyModuleDef_HEAD_INIT` macro. Required by the docs for any static
// PyModuleDef: zero-init leaves ob_flags=0 and ob_ref_local=0, so the
// def fails the _Py_IsImmortal check and a later Py_DECREF on it (which
// CPython does in _PyImport_RunModInitFunc) crashes in _Py_DecRefShared.
// Done at runtime (rather than a comptime const initializer) so the
// compiler can't fold the def into a read-only data section — CPython
// also writes ob_type via Py_SET_TYPE inside PyModuleDef_Init and that
// write must succeed.
fn ensureModuleBaseInit() void {
    const base = &module_def.m_base.ob_base;
    if (@hasField(c.PyObject, "ob_flags")) {
        // Free-threaded (Py_GIL_DISABLED): split refcount + ob_flags.
        base.ob_flags = c._Py_STATICALLY_ALLOCATED_FLAG;
        base.ob_ref_local = c._Py_IMMORTAL_REFCNT_LOCAL;
    } else if (@hasField(c.PyObject, "ob_refcnt_full")) {
        base.ob_refcnt_full = c._Py_STATIC_IMMORTAL_INITIAL_REFCNT;
    } else {
        base.ob_refcnt = c._Py_STATIC_IMMORTAL_INITIAL_REFCNT;
    }
}

export fn PyInit__hyperdjango_native() ?*c.PyObject {
    ensureModuleBaseInit();
    return c.PyModuleDef_Init(&module_def);
}

// First in the unit-test binary (never in the extension: a test block is not
// compiled into it, and there CPython's faulthandler owns SIGSEGV): a test
// that crashes reports the signal, the faulting address and a stack trace.
// The handler is on by default only with runtime safety, so a ReleaseFast
// crash otherwise said "terminated with signal SEGV" and nothing more.
test "a crash in any unit test reports where it happened" {
    std.debug.attachSegfaultHandler();
}

test "sanity" {
    var r = try router.Router.init(std.testing.allocator);
    defer r.deinit();
}

test "router parameterized match" {
    var r = try router.Router.init(std.testing.allocator);
    defer r.deinit();

    try r.addRoute("GET", "/users/{id}/posts/{post_id}", "GET /users/{id}/posts/{post_id}");

    var m = r.findRoute("GET", "/users/42/posts/7").?;
    defer m.deinit();

    try std.testing.expectEqualStrings("42", m.params.get("id").?);
    try std.testing.expectEqualStrings("7", m.params.get("post_id").?);
}

// Pull imported modules' `test` blocks (e.g. db.zig's wire-decoding tests)
// into this `b.addTest`-rooted-at-main.zig suite. Zig only runs tests from a
// non-root file when that file's decls are referenced in a test context.
test {
    std.testing.refAllDecls(db);
}

// The SAT wrapper: a model that satisfies, a core of the assumptions used, an
// empty clause.
test {
    _ = @import("sat.zig");
}

// Pull the pre-GIL body validator's tests into the suite: its refusals are
// keyed and worded as the Python validator's, and bounded in number.
test {
    _ = @import("dhi_validator.zig");
}

// Pull json_parser's recursion-depth-guard tests into the suite (over-deep
// array/object nesting must error, not SIGSEGV the worker). See ws23-json-depth.
test {
    _ = @import("json_parser.zig");
}

// Pull the HTTP reactor's unit tests into the suite (kqueue/epoll readiness,
// wakeup, register/remove). See docs/design/http-connection-reactor.md.
test {
    _ = @import("reactor.zig");
}

// Pull the two lifetime primitives' tests into the suite: the free-threaded
// object-header field read that decides whether an object is immortal, and
// every hostile index the two fixed thread-local arrays can be handed.
test {
    _ = @import("lifetime.zig");
}

test {
    _ = @import("threadstate.zig");
}

test {
    _ = @import("watermark.zig");
}

// The path converter grammars shared by the HTTP server, the WebSocket gate
// and the Python router.
test {
    _ = @import("path_param.zig");
}

// The thread-owned generator: fills, refill boundaries, per-thread
// independence, and the unit-float and URL-safe shapes drawn from it.
test {
    _ = @import("csprng.zig");
}

// The build-target record exported into the artifact.
test {
    _ = @import("build_target.zig");
}

// The connection-URL parser every native entry point that takes a URL shares:
// the pool and the dedicated LISTEN connection.
test {
    _ = @import("dsn.zig");
}
