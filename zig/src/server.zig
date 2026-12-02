// TurboServer – Zig HTTP server core.
// Placeholder that registers routes and runs an event loop.
// The actual HTTP serving uses Zig's std.net / std.http.

const std = @import("std");
const repeat = @import("repeat").repeat;
const builtin = @import("builtin");
const py = @import("py.zig");
const c = py.c;
const router_mod = @import("router.zig");
const path_param = @import("path_param.zig");
const string_ops = @import("string_ops.zig");
const dhi = @import("dhi_validator.zig");
const multipart = @import("multipart.zig");
const db = @import("db.zig");
const ws = @import("websocket_server.zig");
const json_parser = @import("json_parser.zig");
const metrics = @import("metrics_py.zig");
/// Pinning the two process-lifetime Python objects this file resolves once —
/// see `getCoroRunner` and `getNativeLogger`.
const lifetime = @import("lifetime.zig");
const pynames = @import("names.zig");
const reactor_mod = @import("reactor.zig");
const route_epoch = @import("route_epoch.zig");
const http_status = @import("http_status.zig");

// Shared allocator authority: c_allocator in production, or the safety-checking
// SafeAllocator under -Dheap-safety=true. Every allocation the request path,
// the route registry and the retire list make flows through here, so the safety
// build actually instruments the server rather than watching it from outside.
//
// This is also a correctness requirement, not only an observability one. Memory
// crosses module boundaries in both directions — db.zig builds a route key and
// this file frees it, route_epoch.retireBytes takes an allocator so a retired
// buffer goes back to the one that made it — and a free must always reach the
// allocator that made the allocation. db.zig and route_epoch.zig already name
// this same authority; a second, different one here was a cross-allocator free
// waiting for the safety build to be switched on.
const allocator = @import("heap.zig").gpa;

/// The one deliberate exception to the authority above. A metric's name, its
/// help text and its MetricEntry are handed INTO the shared metric registry and
/// belong to the registry from that moment on; the registry allocates and frees
/// its own storage with the libc allocator, so anything that joins it has to be
/// made with the same one. Using the file allocator here would hand the registry
/// memory it could not give back.
const metrics_registry_allocator = std.heap.c_allocator;

// ── Route storage ───────────────────────────────────────────────────────────

const MAX_PARAMS: usize = 32;

/// A parameter's declared converter. The grammar of each lives in
/// path_param.zig, shared with the WebSocket gate and the Python router.
const ParamType = path_param.Kind;

const ParamMeta = struct {
    name: []const u8,
    type_tag: ParamType,
    has_default: bool, // true → skip if missing (let Python use its own default)
};

fn parseParamType(s: []const u8) ParamType {
    return path_param.Kind.fromName(s) orelse .str;
}

/// Parse "name:type|name:type|..." into out[]. Returns count of parsed params.
/// Slices point into meta_str, so meta_str must outlive the result.
/// Parse "name:type[?]|name:type[?]|..." into out[]. Returns count of parsed params.
/// '?' suffix on type means the param has a Python default — skip if missing.
/// Slices point into meta_str, so meta_str must outlive the result.
// bounded: MAX_PARAMS entries, and the parse loop below stops at that count rather than writing
// past the caller's array.
fn parseParamMeta(meta_str: []const u8, out: *[MAX_PARAMS]ParamMeta) usize {
    if (meta_str.len == 0) return 0;
    var count: usize = 0;
    var it = std.mem.splitScalar(u8, meta_str, '|');
    while (it.next()) |pair| {
        if (pair.len == 0 or count >= MAX_PARAMS) break;
        const colon = std.mem.findScalar(u8, pair, ':') orelse continue;
        var type_str = pair[colon + 1 ..];
        const has_default = type_str.len > 0 and type_str[type_str.len - 1] == '?';
        if (has_default) type_str = type_str[0 .. type_str.len - 1];
        out[count] = .{
            .name = pair[0..colon],
            .type_tag = parseParamType(type_str),
            .has_default = has_default,
        };
        count += 1;
    }
    return count;
}

/// The raw (still percent-encoded) value of the first query-string pair whose
/// NAME decodes to `key`. Format: "k1=v1&k2=v2&...".
///
/// The name is compared decoded, as `Request.query_params` reads it —
/// `?%6E=5` names `n` there, so it names `n` here — and the value is handed
/// back raw for the caller to decode as its converter reads it.
fn queryStringGet(qs: []const u8, key: []const u8) ?[]const u8 {
    var it = std.mem.splitScalar(u8, qs, '&');
    while (it.next()) |pair| {
        const eq = std.mem.findScalar(u8, pair, '=') orelse continue;
        if (decodedEquals(pair[0..eq], key, true)) return pair[eq + 1 ..];
    }
    return null;
}

/// Answer a query-sourced `str` parameter whose percent-decoded bytes are not
/// UTF-8 with the refusal `Request.query_params` gives the same octets: 400,
/// "Query string is not valid UTF-8 (query-string value: <codec reason>)." in
/// the unified body. There is no Latin-1 reading and no U+FFFD. True when the
/// pending error was that refusal and it was sent (the error is consumed);
/// false for any other failure, which is left pending for the caller.
fn sendQueryTextRefusal(stream: py.NetStream) bool {
    if (c.PyErr_ExceptionMatches(c.PyExc_UnicodeDecodeError) == 0) return false;
    const exc = c.PyErr_GetRaisedException() orelse return false;
    defer c.Py_DecRef(exc);
    const reason_obj = c.PyUnicodeDecodeError_GetReason(exc);
    defer if (reason_obj) |r| c.Py_DecRef(r);
    var reason_len: c.Py_ssize_t = 0;
    const reason_ptr: ?[*]const u8 = if (reason_obj) |r| c.PyUnicode_AsUTF8AndSize(r, &reason_len) else null;
    c.PyErr_Clear();
    // checked: the pointer and length come from one PyUnicode_AsUTF8AndSize call, which
    // returns null rather than a pointer that does not cover its length.
    const reason: []const u8 = if (reason_ptr) |p| p[0..@intCast(reason_len)] else "query-string value";
    // bounded: the refusal sentence around the codec's reason; the write below refuses past it.
    var detail_buf: [256]u8 = undefined;
    // bounded: the refusal sentence; bufPrint refuses past detail_buf and the sentence
    // without the codec's reason is sent instead — never a cut reason.
    const detail = std.mem.print(&detail_buf, "Query string is not valid UTF-8 ({s}).", .{reason}) catch
        "Query string is not valid UTF-8.";
    sendErrorResponse(stream, 400, detail);
    return true;
}

fn hexNibble(ch: u8) ?u8 {
    return switch (ch) {
        '0'...'9' => ch - '0',
        'a'...'f' => ch - 'a' + 10,
        'A'...'F' => ch - 'A' + 10,
        else => null,
    };
}

/// Percent-decode src into buf. '+' → space, '%XX' → byte. Returns decoded slice.
/// If buf is too small, copies as many bytes as fit (safe truncation).
///
/// Fast path: most query strings and form values contain few or no '%' / '+'
/// bytes. We use indexOfAny to find the next decode-trigger byte and bulk
/// @memcpy the clean run, falling back to per-byte handling only at the
/// trigger. Long unencoded values (search terms, JSON, URLs) are O(chunks)
/// rather than O(bytes).
pub fn percentDecode(src: []const u8, buf: []u8, plus_space: bool) []u8 {
    var out: usize = 0;
    var i: usize = 0;
    // Only the QUERY string uses `+` as an alias for space (application/x-www-
    // form-urlencoded). In a URL PATH `+` is a literal plus, so path-sourced
    // values must NOT be `+`-decoded (F3). Callers pass plus_space accordingly.
    const triggers: []const u8 = if (plus_space) "%+" else "%";
    while (i < src.len and out < buf.len) {
        // Find the next byte that needs special handling.
        const rest = src[i..];
        const trigger_off = std.mem.findAny(u8, rest, triggers);
        if (trigger_off == null) {
            // Clean tail — bulk-copy and finish.
            const remaining = src.len - i;
            const space = buf.len - out;
            const copy_n = if (remaining < space) remaining else space;
            @memcpy(buf[out .. out + copy_n], src[i .. i + copy_n]);
            out += copy_n;
            return buf[0..out];
        }
        const off = trigger_off.?;
        if (off > 0) {
            // Bulk-copy the literal prefix before the trigger byte.
            const space = buf.len - out;
            const copy_n = if (off < space) off else space;
            @memcpy(buf[out .. out + copy_n], src[i .. i + copy_n]);
            out += copy_n;
            i += copy_n;
            if (out >= buf.len) return buf[0..out];
        }
        // i now points at '%' or '+'.
        if (src[i] == '+') {
            buf[out] = ' ';
            out += 1;
            i += 1;
        } else if (i + 2 < src.len) {
            // src[i] == '%'
            const hi = hexNibble(src[i + 1]);
            const lo = hexNibble(src[i + 2]);
            if (hi != null and lo != null) {
                buf[out] = (hi.? << 4) | lo.?;
                out += 1;
                i += 3;
            } else {
                buf[out] = src[i];
                out += 1;
                i += 1;
            }
        } else {
            // Truncated '%' near end of input — copy literally.
            buf[out] = src[i];
            out += 1;
            i += 1;
        }
    }
    return buf[0..out];
}

const HandlerType = enum(u8) {
    simple_sync_noargs,
    simple_sync,
    body_sync,
    enhanced,
};

/// Whether a positional fast-path handler may read `query_string` at all: when
/// any of its parameters is not supplied by the path (so it is looked up in the
/// query string), every name and value there must decode to UTF-8 text, judged
/// by the codec `parse_query_string` uses — the whole query string, as
/// `Request.query_params` judges it, not only the pair the handler wants.
/// Otherwise the request is answered with that parser's 400 and false is
/// returned. Runs under the GIL. An allocation failure is a 500.
fn fastPathQueryIsText(
    entry: HandlerEntry,
    params: *const router_mod.RouteParams,
    query_string: []const u8,
    stream: py.NetStream,
) bool {
    if (query_string.len == 0) return true;
    const reads_query = for (entry.param_meta[0..entry.param_count]) |pm| {
        if (params.get(pm.name) == null) break true;
    } else false;
    if (!reads_query) return true;
    const scratch = reqAllocator().alloc(u8, query_string.len) catch {
        sendErrorResponse(stream, 500, "Internal Server Error");
        return false;
    };
    var it = std.mem.splitScalar(u8, query_string, '&');
    while (it.next()) |pair| {
        if (pair.len == 0) continue;
        const eq = std.mem.findScalar(u8, pair, '=');
        // bounded: a pair has exactly a name and a value; nothing is written past the two.
        const fields = [2]struct { raw: []const u8, what: [:0]const u8 }{
            .{ .raw = if (eq) |e| pair[0..e] else pair, .what = "query-string key" },
            .{ .raw = if (eq) |e| pair[e + 1 ..] else "", .what = "query-string value" },
        };
        for (fields) |f| {
            // ASCII text with nothing to decode is text; only the rest meets the codec.
            if (isPlainAscii(f.raw)) continue;
            const text = string_ops.newStrUtf8Strict(percentDecode(f.raw, scratch, true), f.what) orelse {
                if (sendQueryTextRefusal(stream)) return false;
                c.PyErr_Clear();
                sendErrorResponse(stream, 500, "Internal Server Error");
                return false;
            };
            c.Py_DecRef(text);
        }
    }
    return true;
}

/// No percent-escape and no byte at or above 0x80: text as it stands.
fn isPlainAscii(raw: []const u8) bool {
    for (raw) |b| if (b == '%' or b >= 0x80) return false;
    return true;
}

/// The refusal for a query string that does not percent-decode to UTF-8 text —
/// naming the "query-string key" or "query-string value" of the first pair
/// that does not — or null when every name and value is text. This is the rule
/// `parse_query_string` (and so `Request.query_params`) applies, for a native
/// reader that binds query values without building the dict: the whole query
/// string is judged, not only the pair the reader wants, so a request the
/// Python layer refuses is refused here too.
///
/// `scratch` must be at least `qs.len` bytes (decoding never lengthens), so no
/// name or value is judged on a cut prefix.
pub fn queryNonUtf8Refusal(qs: []const u8, scratch: []u8) ?[]const u8 {
    std.debug.assert(scratch.len >= qs.len);
    var it = std.mem.splitScalar(u8, qs, '&');
    while (it.next()) |pair| {
        if (pair.len == 0) continue;
        const eq = std.mem.findScalar(u8, pair, '=');
        const key = if (eq) |e| pair[0..e] else pair;
        const value = if (eq) |e| pair[e + 1 ..] else "";
        if (!std.unicode.utf8ValidateSlice(percentDecode(key, scratch, true)))
            return "Query string is not valid UTF-8 (query-string key).";
        if (!std.unicode.utf8ValidateSlice(percentDecode(value, scratch, true)))
            return "Query string is not valid UTF-8 (query-string value).";
    }
    return null;
}

/// Does `encoded` percent-decode to exactly `plain`?
///
/// A query-string NAME has to be compared decoded — `?a%2Db=1` names `a-b` —
/// and comparing it needs no buffer, because the comparison can walk the two
/// strings together and stop at the first byte that differs. Which matters: a
/// name is attacker-chosen and any length, so a fixed decode buffer for it
/// would be one more place to truncate.
pub fn decodedEquals(encoded: []const u8, plain: []const u8, plus_space: bool) bool {
    var i: usize = 0;
    var j: usize = 0;
    while (i < encoded.len) {
        if (j >= plain.len) return false;
        var ch = encoded[i];
        if (ch == '%' and i + 2 < encoded.len) {
            const hi = hexNibble(encoded[i + 1]);
            const lo = hexNibble(encoded[i + 2]);
            if (hi != null and lo != null) {
                ch = (hi.? << 4) | lo.?;
                i += 2;
            }
        } else if (plus_space and ch == '+') {
            ch = ' ';
        }
        if (ch != plain[j]) return false;
        i += 1;
        j += 1;
    }
    return j == plain.len;
}

fn parseHandlerType(s: []const u8) HandlerType {
    if (std.mem.eql(u8, s, "simple_sync_noargs")) return .simple_sync_noargs;
    if (std.mem.eql(u8, s, "simple_sync")) return .simple_sync;
    if (std.mem.eql(u8, s, "body_sync")) return .body_sync;
    return .enhanced;
}

const HandlerEntry = struct {
    handler: *c.PyObject,
    handler_type: []const u8,
    handler_tag: HandlerType = .enhanced,
    param_types_json: []const u8,
    original_handler: ?*c.PyObject,
    // Vectorcall dispatch: ordered param metadata parsed at registration time
    // bounded: MAX_PARAMS entries; parseParamMeta fills at most that many and records how many
    // in param_count.
    param_meta: [MAX_PARAMS]ParamMeta = undefined,
    param_count: usize = 0,
    // Which string fields this entry OWNS. The registration paths differ: some
    // store compile-time literals ("enhanced", "{}"), others store duplicates of
    // a Python string buffer. `release` frees exactly the owned ones, so a
    // re-registration cannot free a literal or strand an allocation.
    handler_type_owned: bool = false,
    param_types_json_owned: bool = false,
    /// The "nobody claimed this" entry point the application installs for an
    /// OPTIONS no route registered (so a CORS preflight reaches the middleware
    /// chain). It serves the path for no method of its own: a 405's `Allow`
    /// never names it (`AllowProbe`).
    unclaimed: bool = false,

    /// Give up everything this entry holds: the Python references it incref'd at
    /// registration and the strings it duplicated. Called when a route is
    /// re-registered over an existing one, so the displaced handler does not
    /// stay alive (and unreachable) for the life of the process.
    ///
    /// Decrefs require an attached thread state — every caller is on a Python
    /// thread inside a registration call, so that holds.
    fn release(self: HandlerEntry) void {
        c.Py_DecRef(self.handler);
        if (self.original_handler) |o| c.Py_DecRef(o);
        if (self.handler_type_owned) allocator.free(self.handler_type);
        if (self.param_types_json_owned) allocator.free(self.param_types_json);
    }
};

/// Serializes handler-map mutation. Registration is not confined to startup —
/// the dev-server hot reload re-imports the module and re-runs every route
/// decorator — so two registrations must not interleave their reserve/publish/
/// store sequence on the shared map and trie.
///
/// Every site takes it with `lockDetaching`, never `lock`. A registration runs
/// Python while it holds it — it raises the refusal it decided on, takes the
/// handler's references — and on the free-threaded build any Python call can
/// stop at a safe point for a stop-the-world pause. A second registration
/// blocked on this mutex while ATTACHED would be a thread the pause waits for,
/// waiting on a thread the pause has stopped: every thread in the process would
/// stop. Waiting detached, it is not one the pause waits for. Uncontended, the
/// detaching lock is one trylock.
var route_registry_mutex: py.Mutex = .{};

/// TEST-ONLY (`test_lock_hold.zig`): the registry mutex itself, so a test can
/// hold it on one thread while another registers through the real path.
pub fn routeRegistryMutexForTest() *py.Mutex {
    return &route_registry_mutex;
}

/// Release a displaced handler entry. Reached only through the retire list, so
/// by the time it runs no request is still dereferencing the entry.
fn releaseHandlerBox(ctx: *anyopaque) void {
    const box: *HandlerEntry = @ptrCast(@alignCast(ctx));
    box.release();
    allocator.destroy(box);
}

/// Release a displaced static route's pre-rendered bytes. Retire-list only.
fn releaseStaticBox(ctx: *anyopaque) void {
    const box: *StaticRouteEntry = @ptrCast(@alignCast(ctx));
    allocator.free(box.head);
    allocator.free(box.body);
    allocator.destroy(box);
}

/// Release a displaced file route's owned paths. Retire-list only.
fn releaseFileBox(ctx: *anyopaque) void {
    const box: *FileRouteEntry = @ptrCast(@alignCast(ctx));
    allocator.free(box.file_path);
    allocator.free(box.content_type);
    allocator.destroy(box);
}

/// Release a displaced native route entry. The dynamic library it names is
/// deliberately left loaded — another route may still resolve into the same
/// image, and nothing tracks that. Retire-list only.
fn releaseNativeBox(ctx: *anyopaque) void {
    const box: *NativeHandlerEntry = @ptrCast(@alignCast(ctx));
    allocator.destroy(box);
}

/// Release a displaced db route entry — the entry's own strings and arrays as
/// well as the box holding it. Retiring only the box left the table name, every
/// column string and the array holding them, the pk column and parameter names,
/// all four rendered SQL statements and the prepared-statement cache name alive
/// and unreachable, once per re-registration of the route. Retire-list only.
fn releaseDbBox(ctx: *anyopaque) void {
    const box: *db.DbRouteEntry = @ptrCast(@alignCast(ctx));
    box.deinit();
    allocator.destroy(box);
}

/// Hand a displaced entry box to the retire list. The one case where that is
/// impossible — the census itself could not be recorded — strands the box, which
/// is the only answer that cannot pull memory out from under a live request.
fn retireEntryBox(ctx: *anyopaque, free_fn: *const fn (ctx: *anyopaque) void) void {
    if (route_epoch.retire(ctx, free_fn)) return;
    std.debug.print("[ZIG] route registry: displaced entry stranded (out of memory)\n", .{});
}

/// Store (or REPLACE) a handler-map entry under `key`. The caller holds the
/// registry exclusively and has already reserved capacity, so this cannot fail.
///
/// Re-registering the same method+path is routine (a module reloaded in-process
/// re-runs every route decorator). The map keeps its ORIGINAL key on a replace,
/// so the caller's freshly built key would otherwise be stranded — it is freed
/// here — and the entry being displaced is RETIRED rather than released on the
/// spot. A worker that resolved this route a moment ago is still holding the old
/// entry's handler, its parameter metadata and the strings those point into;
/// releasing them here would take them out from under a live request. Retirement
/// gives them back only once every request that could be holding them is done.
///
/// Returns the key the map actually holds — which is NOT `key` on a replace, so
/// a caller that keys another structure by the same string must use this one.
fn storeRouteEntry(routes_map: *std.StringHashMap(*HandlerEntry), key: []u8, box: *HandlerEntry) []const u8 {
    const gop = routes_map.getOrPutAssumeCapacity(key);
    if (gop.found_existing) {
        allocator.free(key);
        const displaced = gop.value_ptr.*;
        gop.value_ptr.* = box;
        retireEntryBox(displaced, releaseHandlerBox);
    } else {
        gop.value_ptr.* = box;
    }
    return gop.key_ptr.*;
}

const HeaderPair = struct {
    name: []const u8,
    value: []const u8,
};

const PythonResponse = struct {
    status_code: u16,
    content_type: []const u8,
    body: []const u8,
    extra_headers: []const u8 = "", // Pre-formatted "\r\nKey: Value" string for Set-Cookie, etc.
    ct_owned: bool = true,
    // When non-null the response is a CHUNKED STREAM: an OWNED reference to a
    // Python no-arg callable that yields the next body chunk (bytes) or None at
    // end. The dispatch site drives it via sendChunkedResponse (which CONSUMES /
    // decrefs it). `body` is empty in this case. Requires the GIL to decref, so
    // deinit deliberately does NOT touch it — sendChunkedResponse owns cleanup.
    stream_pull: ?*c.PyObject = null,

    fn deinit(self: PythonResponse) void {
        if (self.ct_owned and self.content_type.len > 0) allocator.free(self.content_type);
        if (self.body.len > 0) allocator.free(self.body);
        if (self.extra_headers.len > 0) allocator.free(self.extra_headers);
    }
};

// ── FFI native handler types (matching turboapi_ffi.h) ──────────────────────

const FfiRequest = extern struct {
    method: [*c]const u8,
    method_len: usize,
    path: [*c]const u8,
    path_len: usize,
    query_string: [*c]const u8,
    query_len: usize,
    body: [*c]const u8,
    body_len: usize,
    header_names: [*c]const [*c]const u8,
    header_name_lens: [*c]const usize,
    header_values: [*c]const [*c]const u8,
    header_value_lens: [*c]const usize,
    header_count: usize,
    param_names: [*c]const [*c]const u8,
    param_name_lens: [*c]const usize,
    param_values: [*c]const [*c]const u8,
    param_value_lens: [*c]const usize,
    param_count: usize,
};

const FfiResponse = extern struct {
    status_code: u16,
    content_type: [*c]const u8,
    content_type_len: usize,
    body: [*c]const u8,
    body_len: usize,
};

const NativeHandlerFn = *const fn (*const FfiRequest) callconv(.c) FfiResponse;
const NativeInitFn = *const fn () callconv(.c) c_int;

const NativeHandlerEntry = struct {
    handler_fn: NativeHandlerFn,
    lib_handle: *anyopaque,
};
// ── Static route entry — pre-rendered head + body, with a fresh Date per send ──
// The status line + fixed headers are rendered once at registration and stored
// WITHOUT a Date (which must be current at send time, not frozen at registration).
// The send path writev-splices a fresh Date between `head` and `body` — still one
// syscall, and the Date now matches every other response path.
const StaticRouteEntry = struct {
    head: []const u8, // "HTTP/1.1 <s> <t>\r\nContent-Type: ...\r\nContent-Length: N" (Connection + Date spliced per-send)
    body: []const u8, // response body bytes
};

// Every per-kind entry map stores a POINTER to a heap box, never the entry
// itself. The dispatch map holds one of those pointers for every route and hands
// it to the request that matched, which keeps using it long after the table-read
// window closes. A map value cannot survive that: registering one more route
// rehashes the map and relocates every value in it, so the dispatch map would be
// left pointing at moved-from storage. A box does not move, whatever the map
// does around it.
var routes: ?std.StringHashMap(*HandlerEntry) = null;
var native_routes: ?std.StringHashMap(*NativeHandlerEntry) = null;
var static_routes: ?std.StringHashMap(*StaticRouteEntry) = null;
const MAX_CACHE_ENTRIES: usize = 10_000; // bounded to prevent OOM via unique paths
var model_schemas: ?std.StringHashMap(*dhi.ModelSchema) = null;
var router: ?router_mod.Router = null;

// ── Unified dispatch map (single-probe route resolution) ─────────────────────
// The router returns a `handler_key` ("METHOD path"); the dispatch path used to
// probe up to SIX StringHashMaps sequentially with that same key
// (static/file/native/db/python/model_schema). Those maps are still the
// registration source of truth (registration APIs unchanged), but at server
// start we fold them into ONE map whose value is a tagged union carrying the
// resolved handler kind + a pointer into the owning map's value (+ the optional
// model-schema pointer for the python body path). Hot-path lookup is then a
// single probe. The pointers stay valid because the source maps are frozen
// (read-only) once serving begins — buildDispatchMap runs after all
// registrations complete and before any worker starts.
const PyDispatch = struct {
    entry: *const HandlerEntry,
    schema: ?*const dhi.ModelSchema = null,
};
const DispatchEntry = union(enum) {
    static: *const StaticRouteEntry,
    file: *const FileRouteEntry,
    native: *const NativeHandlerEntry,
    db: *const db.DbRouteEntry,
    python: PyDispatch,
};
var dispatch_map: ?std.StringHashMap(DispatchEntry) = null;
var server_host: []const u8 = "127.0.0.1";
/// False while `server_host` is the compile-time literal above (which must never
/// be freed); true once server_new has replaced it with an owned duplicate.
var server_host_owned: bool = false;
var server_port: u16 = 8000;
var server_max_body_size: usize = 10 * 1024 * 1024; // 10MB default, wired from MAX_BODY_SIZE setting
var cache_noargs_responses: bool = false;

// ── Resolved-once server configuration (Part 1) ──────────────────────────────
// The per-connection path used to re-read HYPER_SEND_TIMEOUT_MS /
// HYPER_IDLE_TIMEOUT_MS from the environment (getenv + parse) on EVERY accepted
// connection and every reactor arm. The env can't change after the server is
// up, so we resolve every server knob ONCE in server_run — before any worker or
// the accept loop starts — into this struct and have the hot paths read fields.
// Written exactly once (server_run, single-threaded, pre-workers) then read-only
// for the serving lifetime: no lock, no data race.
//
// py.zig owns HYPER_TCP_NODELAY and the BSD-only setBlocking; resolveServerConfig
// calls py.resolveNetConfig() so that knob is resolved on the same single-threaded
// pass and the accept path pays no getenv either.
//
// Every knob the native layer takes from the environment is resolved here, and
// nothing outside this pass reads one. That is what makes the record
// answerable: `_native_config_snapshot()` reports these fields, so the doctor
// can say what the SERVER holds instead of re-reading the settings it hoped
// were delivered and reporting those as fact.
const ServerConfig = struct {
    resolved: bool = false,
    // null is no limit (`none`): idle connections are never reaped and no
    // receive timeout is set. There is no numeric spelling of it.
    idle_timeout_ms: ?u64 = DEFAULT_IDLE_TIMEOUT_MS,
    send_timeout_ms: u64 = DEFAULT_SEND_TIMEOUT_MS,
    thread_pool_size: usize = 0,
    thread_stack_size: usize = DEFAULT_STACK_SIZE,
    // 0 = auto (one group per WORKERS_PER_REACTOR workers).
    reactor_count: usize = 0,
    // The shed cap, and whether the environment named one at all: 0 is a legal
    // explicit value meaning "never shed", so its absence is a different fact
    // from its being zero.
    max_pending: usize = 0,
    max_pending_set: bool = false,
    append_slash: bool = true,
    http_server_model: HttpModel = .threaded,
    cpu_budget: usize = 0,
    // Mirrors of the knobs owned by py.zig / json_parser.zig /
    // websocket_server.zig, resolved on this same pass so one call reports the
    // whole configuration.
    listen_backlog: u32 = 0,
    tcp_nodelay: bool = true,
    json_max_depth: u32 = 0,
    ws_max_connections: usize = 0,
    ws_send_high_water: usize = 0,
    // Whether telemetry is on for the NATIVE half: what the server actually
    // resolved, so the doctor reports the gate the counters are behind rather
    // than the setting Python hoped it delivered.
    telemetry_enabled: bool = false,
    // How many header fields one request may carry. The native server is the
    // only server this platform ships, so this is where REQUEST_MAX_HEADERS
    // becomes a ceiling rather than a description.
    max_request_headers: usize = DEFAULT_MAX_REQUEST_HEADERS,
    // A streamed request body (larger than MAX_BODY_SIZE, pulled by its
    // handler) must keep arriving at this many bytes per second once the
    // grace period has passed, or the read is refused (0 = no floor). Without
    // it a client could trickle one byte per receive timeout and hold the
    // handler's worker for as long as it liked.
    body_min_rate: u64 = DEFAULT_BODY_MIN_RATE,
    body_min_rate_grace_ms: u64 = DEFAULT_BODY_MIN_RATE_GRACE_MS,
};
var server_config: ServerConfig = .{};
/// Orders the configuration pass's one write of `server_config` against the
/// snapshot's copy of it. The snapshot is read from any thread, and may be read
/// the moment a server starts: written as one plain struct store, a reader
/// could see `resolved` set beside fields still at their defaults (a cap of 0,
/// "unlimited", read back for a server holding 10000). Workers read the
/// fields without it: they start after the pass and the pass does not repeat
/// while they run.
var server_config_mutex: py.Mutex = .{};

const DEFAULT_BODY_MIN_RATE: u64 = 1024;
const DEFAULT_BODY_MIN_RATE_GRACE_MS: u64 = 5000;

/// Resolve every env knob the native layer reads into `server_config`. MUST be
/// called from server_run (single-threaded) before any worker/accept loop
/// starts. The modules that own their own knobs resolve them here too, so the
/// whole configuration is decided on one single-threaded pass and every later
/// read is a field load.
fn resolveServerConfig() void {
    py.resolveNetConfig();
    const pending_named = std.c.getenv("HYPER_HTTP_MAX_PENDING") != null;
    // Every knob is read first, with no lock held (the readers touch only the
    // environment and their own caches); the result is published in one locked
    // store, so the snapshot sees the whole configuration or none of it.
    const resolved: ServerConfig = .{
        .resolved = true,
        .idle_timeout_ms = getIdleTimeoutMs(),
        .send_timeout_ms = getSendTimeoutMs(),
        .thread_pool_size = getPoolSize(),
        .thread_stack_size = getStackSize(),
        .reactor_count = getConfiguredReactorCount(),
        .max_pending = if (pending_named) @intCast(py.envUnsigned("HYPER_HTTP_MAX_PENDING", 0)) else 0,
        .max_pending_set = pending_named,
        .append_slash = appendSlashEnabled(),
        .http_server_model = readHttpServerModel(),
        .cpu_budget = cpuBudget(),
        .listen_backlog = py.resolvedListenBacklog(),
        .tcp_nodelay = py.resolvedTcpNoDelay(),
        .json_max_depth = json_parser.resolveMaxDepth(),
        .ws_max_connections = ws.resolveMaxConnections(),
        .ws_send_high_water = ws.resolveSendHighWater(),
        .telemetry_enabled = telemetryEnabled(),
        .max_request_headers = maxRequestHeaders(),
        .body_min_rate = py.envUnsigned("HYPER_REQUEST_BODY_MIN_RATE", DEFAULT_BODY_MIN_RATE),
        .body_min_rate_grace_ms = py.envUnsigned("HYPER_REQUEST_BODY_MIN_RATE_GRACE_MS", DEFAULT_BODY_MIN_RATE_GRACE_MS),
    };
    server_config_mutex.lockDetaching();
    defer server_config_mutex.unlock();
    server_config = resolved;
}

/// _native_config_snapshot() -> dict
///
/// What the native layer HOLDS, not what Python hoped it delivered. Before
/// this existed the doctor reported the knobs by reading the same settings the
/// bridge reads, which said nothing about whether they arrived: nine of the
/// fourteen were never exported at all, so it reported a listen backlog of 128
/// on a server listening with 4096. `resolved` is false until a server has
/// started, because until then these are defaults and not a configuration.
pub fn native_config_snapshot(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const cfg = blk: {
        server_config_mutex.lockDetaching();
        defer server_config_mutex.unlock();
        break :blk server_config;
    };
    const d = c.PyDict_New() orelse return null;
    // bounded: the configuration fields written out in full immediately below, a compile-time
    // table.
    const fields = [_]struct { name: [*c]const u8, value: c_long }{
        .{ .name = "resolved", .value = if (cfg.resolved) 1 else 0 },
        .{ .name = "thread_pool_size", .value = @intCast(cfg.thread_pool_size) },
        .{ .name = "thread_stack_size", .value = @intCast(cfg.thread_stack_size) },
        .{ .name = "reactor_count", .value = @intCast(cfg.reactor_count) },
        .{ .name = "max_pending", .value = @intCast(cfg.max_pending) },
        .{ .name = "send_timeout_ms", .value = @intCast(cfg.send_timeout_ms) },
        .{ .name = "listen_backlog", .value = @intCast(cfg.listen_backlog) },
        .{ .name = "tcp_nodelay", .value = if (cfg.tcp_nodelay) 1 else 0 },
        .{ .name = "append_slash", .value = if (cfg.append_slash) 1 else 0 },
        .{ .name = "json_max_depth", .value = @intCast(cfg.json_max_depth) },
        .{ .name = "ws_max_connections", .value = @intCast(cfg.ws_max_connections) },
        .{ .name = "ws_send_high_water", .value = @intCast(cfg.ws_send_high_water) },
        .{ .name = "cpu_budget", .value = @intCast(cfg.cpu_budget) },
        .{ .name = "telemetry_enabled", .value = if (cfg.telemetry_enabled) 1 else 0 },
        .{ .name = "max_request_headers", .value = @intCast(cfg.max_request_headers) },
        .{ .name = "body_min_rate", .value = @intCast(cfg.body_min_rate) },
        .{ .name = "body_min_rate_grace_ms", .value = @intCast(cfg.body_min_rate_grace_ms) },
    };
    for (fields) |f| {
        const v = c.PyLong_FromLong(f.value) orelse {
            c.Py_DecRef(d);
            return null;
        };
        const rc: c_int = if (py.dictSetCStr(d, f.name, v)) 0 else -1;
        c.Py_DecRef(v);
        if (rc != 0) {
            c.Py_DecRef(d);
            return null;
        }
    }
    // No limit is None, the same value the setting holds for it, so the
    // read-back never has to translate a number that means "unbounded".
    const idle: *c.PyObject = blk: {
        const ms = cfg.idle_timeout_ms orelse break :blk py.pyNone();
        break :blk c.PyLong_FromUnsignedLongLong(ms) orelse {
            c.Py_DecRef(d);
            return null;
        };
    };
    const idle_rc: c_int = if (py.dictSetCStr(d, "idle_timeout_ms", idle)) 0 else -1;
    c.Py_DecRef(idle);
    if (idle_rc != 0) {
        c.Py_DecRef(d);
        return null;
    }
    const model = c.PyUnicode_FromString(if (cfg.http_server_model == .reactor) "reactor" else "threaded") orelse {
        c.Py_DecRef(d);
        return null;
    };
    const rc: c_int = if (py.dictSetCStr(d, "http_server_model", model)) 0 else -1;
    c.Py_DecRef(model);
    if (rc != 0) {
        c.Py_DecRef(d);
        return null;
    }
    return d;
}

// ── Streaming body reader (per-worker-thread state) ────────────────────────
// When a request body exceeds server_max_body_size AND the handler supports
// streaming, we don't buffer the full body. Instead we store the socket +
// remaining byte count here, and Python pulls chunks via _read_body_chunk().
const StreamBodyState = struct {
    stream: ?py.NetStream = null,
    content_length: usize = 0,
    bytes_read: usize = 0,
    already_read: []const u8 = "",
    already_read_offset: usize = 0,
    // Monotonic ms when the body began to stream: the minimum rate is
    // measured from here, after the grace period.
    started_ms: i64 = 0,
};
threadlocal var _stream_body: StreamBodyState = .{};

/// How long a streamed body's next read may wait for bytes, in ms: the idle
/// timeout, cut to the moment the body would fall below the minimum rate.
/// 0 means that moment has passed; -1 means no bound at all.
fn streamBodyWaitMs(state: *const StreamBodyState) i32 {
    // checked: a limit is clamped to MAX_IDLE_TIMEOUT_MS by its resolver.
    var budget: i64 = if (server_config.idle_timeout_ms) |ms| @intCast(ms) else -1;
    const rate = server_config.body_min_rate;
    if (rate > 0) {
        // The instant the body read so far stops meeting the floor.
        const due_ms: u64 = server_config.body_min_rate_grace_ms + (@as(u64, state.bytes_read) * 1000) / rate;
        // checked: due_ms is bounded by the grace setting plus a body's size in
        // ms at 1 B/s; both fit an i64 many times over.
        const left = state.started_ms + @as(i64, @intCast(due_ms)) - nowMonoMs();
        if (left <= 0) return 0;
        budget = if (budget < 0) left else @min(budget, left);
    }
    // checked: the budget is at most the idle timeout (clamped to 7 days) or
    // the rate deadline, and is cut to what poll takes.
    return @intCast(@min(budget, std.math.maxInt(i32)));
}

/// Python-callable: read the next chunk of body bytes from the TCP socket.
/// Called by request.stream() on the Python side. Returns bytes or empty
/// bytes when done. Runs on the same Zig worker thread that owns the socket.
pub fn read_body_chunk(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var max_bytes: c.Py_ssize_t = 262144; // 256KB default
    if (args) |a| {
        if (c.PyTuple_Size(a) >= 1) {
            const arg = c.PyTuple_GetItem(a, 0);
            if (arg) |item| {
                if (c.PyLong_Check(item) != 0) {
                    const v = c.PyLong_AsSsize_t(item);
                    // Only accept a positive size. A negative chunk_size would make
                    // the `@intCast(max_bytes)` below wrap (ReleaseFast) or panic
                    // (ReleaseSafe) — F6. On overflow PyLong_AsSsize_t returns -1
                    // and sets an exception; clear it and keep the default so no
                    // pending error rides back into Python.
                    if (v == -1 and c.PyErr_Occurred() != null) {
                        c.PyErr_Clear();
                    } else if (v > 0) {
                        max_bytes = v;
                    }
                }
            }
        }
    }

    var state = &_stream_body;
    const remaining = state.content_length - state.bytes_read;
    if (remaining == 0 or state.stream == null) {
        // Done — return empty bytes
        return c.PyBytes_FromStringAndSize("", 0);
    }

    const to_read = @min(@as(usize, @intCast(max_bytes)), remaining);
    // checked: the next line uses this buffer only when the read fits it, and takes a heap
    // allocation sized from the request otherwise.
    var buf: [262144]u8 = undefined;
    const read_buf = if (to_read <= buf.len) buf[0..to_read] else blk: {
        break :blk allocator.alloc(u8, to_read) catch {
            return c.PyBytes_FromStringAndSize("", 0);
        };
    };
    defer if (to_read > buf.len) allocator.free(read_buf);

    // First: drain any already-read bytes from the header buffer
    var filled: usize = 0;
    if (state.already_read_offset < state.already_read.len) {
        const avail = state.already_read.len - state.already_read_offset;
        const copy_len = @min(avail, to_read);
        @memcpy(read_buf[0..copy_len], state.already_read[state.already_read_offset..][0..copy_len]);
        state.already_read_offset += copy_len;
        filled = copy_len;
        state.bytes_read += copy_len;
    }

    // Then: read from socket for the rest. Each wait is bounded by the idle
    // timeout and by the minimum rate; a body that stops arriving fast enough
    // or ends early is refused by name, never handed back as a short body a
    // handler would take for the whole of it.
    while (filled < to_read) {
        // bounded: one descriptor, the socket this body streams from.
        var pfd = [1]std.c.pollfd{.{ .fd = state.stream.?.handle, .events = std.c.POLL.IN, .revents = 0 }};
        const wait_ms = streamBodyWaitMs(state);
        // Raw poll: it returns the errno rather than asserting on it. An
        // interrupted wait is waited again; any other error is the peer gone,
        // which the read below reports as the body ending early.
        const ready: c_int = if (wait_ms == 0) 0 else blk: {
            while (true) {
                const rc = std.c.poll(&pfd, 1, wait_ms);
                if (rc >= 0) break :blk rc;
                if (std.c.errno(rc) != .INTR) break :blk 1;
            }
        };
        if (ready == 0) {
            // bounded: a message of two counts, a rate and a grace as decimal integers, which the
            // format below fits with room to spare; printSentinel refuses the rest.
            var msg_buf: [160]u8 = undefined;
            // bounded: printSentinel refuses output past msg_buf (the catch then
            // names the refusal without the counts), so nothing is written past it.
            const msg = std.mem.printSentinel(&msg_buf, "request body arrived too slowly: {d} of {d} bytes (minimum {d} bytes/s after {d} ms)", .{ state.bytes_read, state.content_length, server_config.body_min_rate, server_config.body_min_rate_grace_ms }, 0) catch "request body arrived too slowly";
            c.PyErr_SetString(c.PyExc_TimeoutError, msg.ptr);
            return null;
        }
        const n = state.stream.?.read(read_buf[filled..to_read]) catch 0;
        if (n == 0) {
            // bounded: a message of two counts as decimal integers, which the
            // format below fits with room to spare; printSentinel refuses the rest.
            var msg_buf: [128]u8 = undefined;
            // bounded: printSentinel refuses output past msg_buf (the catch then
            // names the refusal without the counts), so nothing is written past it.
            const msg = std.mem.printSentinel(&msg_buf, "request body ended early: {d} of {d} bytes", .{ state.bytes_read, state.content_length }, 0) catch "request body ended early";
            c.PyErr_SetString(c.PyExc_ConnectionError, msg.ptr);
            return null;
        }
        filled += n;
        state.bytes_read += n;
    }

    return c.PyBytes_FromStringAndSize(@ptrCast(read_buf.ptr), @intCast(filled));
}

// Graceful shutdown state
var shutdown_flag: std.atomic.Value(bool) = std.atomic.Value(bool).init(false);
// bounded: the two ends of one self-pipe.
var shutdown_pipe: [2]std.posix.fd_t = .{ -1, -1 };
const DRAIN_TIMEOUT_S: u64 = 30;

// ── In-flight request gauge: per-worker cells, no shared hot-path atomic ─────
//
// A single global atomic incremented AND decremented on every request is one
// cache line written by every core twice per request — at high worker/core
// counts that ping-pong caps throughput (it dominated the 128-core scaling
// collapse). Instead each worker owns ONE cache-line-isolated cell that only
// IT writes (its worker id is unique), so the per-request update has zero
// cross-core contention. Readers (the shutdown drain, and a periodic gauge
// reconcile) sum the cells; the sum is exact once writes settle and never
// races (single writer per cell, relaxed loads elsewhere). The `/metrics`
// gauge is published from a worker at most once per GAUGE_RECONCILE_MS — the
// buffered-reconcile pattern, so the hot path never touches the shared gauge.
const CACHE_LINE: usize = 64;
const InflightCell = struct {
    value: std.atomic.Value(i64) align(CACHE_LINE) = std.atomic.Value(i64).init(0),
    // Threaded model: the connection this worker is parked reading the next
    // request of (IDLE_NONE when it is not), so a shutdown can end the read
    // (see readIdle / closeIdleConnections). Written by the worker, claimed
    // once by the shutdown — on the worker's own line, like `value`.
    idle_fd: std.atomic.Value(i64) = std.atomic.Value(i64).init(IDLE_NONE),
    _pad: [CACHE_LINE - 2 * @sizeOf(std.atomic.Value(i64))]u8 = undefined,
};
var inflight_cells: []InflightCell = &.{};

// ── Threaded model: idle keep-alive reads end when shutdown begins ──────────
//
// A threaded worker serves one connection at a time and, between requests,
// blocks in read() for the next one. That worker counts as in flight, so an
// idle keep-alive client held the drain until its idle timeout. The worker
// publishes the fd in its cell before a read that has none of a request yet,
// and the shutdown claims every published fd and shuts its read side: the read
// returns end-of-stream and the worker closes the connection. A read that has
// any byte of a request is never published, so no request is cut mid-read.
//
// The publish-then-check (worker) and set-flag-then-scan (shutdown) pair is
// sequentially consistent on both sides, so at least one sees the other: the
// worker sees the flag and does not read, or the shutdown sees the fd. The
// claim marks the fd while shutdown(2) runs; the worker waits it out before it
// unpublishes, so the fd stays this connection's (never closed and reused)
// until the shutdown is done with it.
const IDLE_NONE: i64 = -1;
/// Added to a published fd while the shutdown holds it. fds are below 2^31.
const IDLE_CLAIMED: i64 = 1 << 40;
/// This worker's cell (threaded model), null on every other thread.
threadlocal var _worker_cell: ?*InflightCell = null;

/// Read the first bytes of a connection's next request (threaded model): a
/// read the shutdown may end. End-of-stream when shutdown has begun.
fn readIdle(stream: py.NetStream, buf: []u8) !usize {
    const cell = _worker_cell orelse return stream.read(buf);
    const fd: i64 = stream.handle;
    cell.idle_fd.store(fd, .seq_cst);
    if (shutdown_flag.load(.seq_cst)) {
        unpublishIdle(cell, fd);
        return error.EndOfStream;
    }
    const result = stream.read(buf);
    unpublishIdle(cell, fd);
    return result;
}

/// Take `fd` out of `cell`, first waiting for a shutdown that claimed it to
/// finish its shutdown(2) call (one syscall).
fn unpublishIdle(cell: *InflightCell, fd: i64) void {
    while (cell.idle_fd.cmpxchgWeak(fd, IDLE_NONE, .acq_rel, .acquire)) |seen| {
        if (seen == IDLE_NONE) return;
        std.atomic.spinLoopHint();
    }
}

/// End every idle keep-alive read in the threaded model: shut the read side of
/// each published connection, so its worker's read returns end-of-stream and
/// the worker closes it instead of holding the drain. Returns how many.
fn closeIdleConnections() usize {
    // Sequentially consistent, paired with readIdle's publish-then-check.
    shutdown_flag.store(true, .seq_cst);
    var closed: usize = 0;
    for (inflight_cells) |*cell| {
        const fd = cell.idle_fd.load(.seq_cst);
        if (fd < 0 or fd >= IDLE_CLAIMED) continue;
        if (cell.idle_fd.cmpxchgStrong(fd, fd + IDLE_CLAIMED, .seq_cst, .seq_cst) != null) continue;
        // checked: a published value below IDLE_CLAIMED is an fd the worker stored from an fd_t.
        _ = std.c.shutdown(@intCast(fd), std.c.SHUT.RD);
        cell.idle_fd.store(IDLE_NONE, .release);
        closed += 1;
    }
    return closed;
}

/// Startup barrier for reactor-mode workers. They must not touch `shards` until
/// `pool.init` has sized and created them, which it can only do once it knows
/// how many workers actually started. Released exactly once per server start.
var worker_shards_ready: std.atomic.Value(bool) = std.atomic.Value(bool).init(false);

/// Set while a server_run call owns the process-global server state (the worker
/// pool, the reactor shards, the self-pipe, the shutdown flag). A second
/// concurrent run would spawn a second pool over the same globals, so re-entry
/// is refused rather than silently doubling the process's workers.
var server_running: std.atomic.Value(u8) = std.atomic.Value(u8).init(0);

/// Worker counts from the last `pool.init`: what it asked for, and what actually
/// started. Kept as plain globals rather than read off `pool` (which is undefined
/// until the first init) so a degraded start is reportable rather than invisible.
var pool_requested_threads: usize = 0;
var pool_started_threads: usize = 0;

/// Adjust THIS worker's in-flight cell. Single writer per cell → a plain
/// load+store (relaxed) is race-free and contention-free; no RMW, no fence.
inline fn inflightAdd(worker_id: usize, delta: i64) void {
    const cell = &inflight_cells[worker_id].value;
    cell.store(cell.load(.monotonic) +% delta, .monotonic);
}

/// Sum every worker's cell — the authoritative in-flight count. Used by the
/// drain loop (not hot) and the periodic gauge reconcile. Clamped at 0: a
/// concurrent reconcile can momentarily observe a decrement before its paired
/// increment across cells.
fn activeRequests() u64 {
    var sum: i64 = 0;
    for (inflight_cells) |*cell| sum += cell.value.load(.monotonic);
    return if (sum < 0) 0 else @intCast(sum);
}

// Periodic gauge reconcile: one worker publishes sum(cells) to the shared
// `/metrics` gauge per interval, so the shared gauge is never touched on the
// per-request path. Losers of the interval CAS skip — the per-request cost is
// a single relaxed load and a branch.
const GAUGE_RECONCILE_MS: i64 = 1000;
var last_gauge_reconcile_ms = std.atomic.Value(i64).init(0);

inline fn maybeReconcileInflightGauge() void {
    const now = nowMonoMs();
    const last = last_gauge_reconcile_ms.load(.monotonic);
    if (now - last < GAUGE_RECONCILE_MS) return;
    // Only the worker that wins the timestamp CAS publishes this interval.
    if (last_gauge_reconcile_ms.cmpxchgStrong(last, now, .monotonic, .monotonic) != null) return;
    if (loadGauge(&_srv_active_gauge)) |g| g.set(@intCast(activeRequests()));
}

// ── Native server metrics (v0.15.2, task #261) ────────────────────────────
//
// Registered in the shared metric registry (metrics_py.zig) so they show
// up in `/metrics` alongside the Python-side telemetry series. Initialized
// lazily on first request so the cost is zero when the server is used as
// a WSGI bridge (runziserver) without telemetry.
//
// Each counter is one atomic increment per response (~35 ns) — less than
// 0.1% overhead on a typical 50 μs Zig-native response.

var _srv_metrics: metrics.Once = .{};
var _srv_responses_counter: ?*metrics.DynCounter = null;
var _srv_static_counter: ?*metrics.DynCounter = null;
var _srv_active_gauge: ?*metrics.DynGauge = null;
var _srv_idle_reaped_counter: ?*metrics.DynCounter = null;

// Per-status-class response tally (task #3). A labeled counter_vec would be
// ideal (native_responses_total{status_class="2xx"}) but DynCounterVec is not
// part of metrics_py's pub surface, so we register four distinct plain counters
// — a valid, unambiguous Prometheus representation of the same breakdown.
var _srv_resp_2xx_counter: ?*metrics.DynCounter = null;
var _srv_resp_3xx_counter: ?*metrics.DynCounter = null;
var _srv_resp_4xx_counter: ?*metrics.DynCounter = null;
var _srv_resp_5xx_counter: ?*metrics.DynCounter = null;
// Bumped at every site that sets _write_failed (partial/failed response write).
var _srv_write_failures_counter: ?*metrics.DynCounter = null;
// Listener (accept-loop) health: incremented on a fatal accept() error.
var _srv_accept_errors_counter: ?*metrics.DynCounter = null;
// Accepted connections, and the high-water number drained from the kernel accept
// queue in a SINGLE poll wakeup. The burst gauge is the only server-side signal
// for listen-queue overflow: the kernel drops an over-capacity connection
// silently (no errno here, no error at the peer), so a burst approaching the
// configured backlog is the fingerprint of connections that were never accepted
// and will report zero responses with zero errors.
var _srv_accepted_counter: ?*metrics.DynCounter = null;
var _srv_accept_burst_gauge: ?*metrics.DynGauge = null;
var accept_burst_max = std.atomic.Value(i64).init(0);

// ── Reactor connection-state observability (bounded, no labels) ─────────────
// Throughput and latency describe the connections that ARE being served and say
// nothing about the ones that aren't. These are the series that make a starved
// keep-alive set visible from the server side: how many connections are parked
// on a reactor, how many of those have never completed a single response, and
// how deep the dispatch queues are. All are plain gauges/counters recomputed
// once per sweep tick from the fd-indexed tables — no per-connection series.
var _srv_dispatched_counter: ?*metrics.DynCounter = null;
var _srv_rearm_counter: ?*metrics.DynCounter = null;
var _srv_rearm_fail_counter: ?*metrics.DynCounter = null;
var _srv_requeue_counter: ?*metrics.DynCounter = null;
var _srv_parked_gauge: ?*metrics.DynGauge = null;
var _srv_parked_unserved_gauge: ?*metrics.DynGauge = null;
var _srv_queue_depth_gauge: ?*metrics.DynGauge = null;

// ── Degraded responses ──────────────────────────────────────────────────────
// A response the native layer could not emit as the handler described it, and
// therefore replaced with a 500. Losing part of a response is never a success:
// a login that returns 200 but silently drops its Set-Cookie is an invisible
// auth failure, and a handler result the unpacker cannot read is a bug, not a
// 200. Since a degraded response is indistinguishable from a genuine 500 on the
// wire, this counter is the only signal that the degradation happened at all —
// a non-zero value means a handler contract was violated, not that traffic failed.
var _srv_degraded_counter: ?*metrics.DynCounter = null;

// ── Metric-pointer publication ─────────────────────────────────────────────
// Every worker and reactor thread calls initServerMetrics at startup and then
// reads these pointers on the serving path. Registration runs once, under a
// `metrics.Once`, and a thread returns from initServerMetrics only after it has
// finished — so a worker that starts while another is still registering waits
// for the counters rather than serving its first responses uncounted. Each
// pointer is published with a RELEASE store after its counter/gauge is fully
// constructed, and every reader ACQUIRE-loads it, so a reader on any thread
// sees null (telemetry off, or a registration that could not complete) or a
// fully built metric — one atomic load per bump on the serving path.
inline fn storeCounter(p: *?*metrics.DynCounter, v: ?*metrics.DynCounter) void {
    @atomicStore(?*metrics.DynCounter, p, v, .release);
}
inline fn storeGauge(p: *?*metrics.DynGauge, v: ?*metrics.DynGauge) void {
    @atomicStore(?*metrics.DynGauge, p, v, .release);
}
inline fn loadCounter(p: *?*metrics.DynCounter) ?*metrics.DynCounter {
    return @atomicLoad(?*metrics.DynCounter, p, .acquire);
}
inline fn loadGauge(p: *?*metrics.DynGauge) ?*metrics.DynGauge {
    return @atomicLoad(?*metrics.DynGauge, p, .acquire);
}

/// Register one plain DynCounter in the shared registry. Returns null (leaving
/// the slot unregistered) on any allocation failure — metrics are best-effort.
/// Name/help are duped so callers can pass string literals.
fn registerDynCounter(name_lit: []const u8, help_lit: []const u8) ?*metrics.DynCounter {
    const alloc = metrics_registry_allocator;
    const counter = metrics.DynCounter.init() catch return null;
    const name = alloc.dupe(u8, name_lit) catch return null;
    const help = alloc.dupe(u8, help_lit) catch return null;
    const entry = alloc.create(metrics.MetricEntry) catch return null;
    entry.* = .{ .kind = .counter, .name = name, .help = help, .impl = counter };
    _ = metrics.registerEntry(entry) catch return null;
    return counter;
}

/// Register one plain DynGauge in the shared registry (gauge twin of
/// registerDynCounter). Returns null on any allocation failure.
fn registerDynGauge(name_lit: []const u8, help_lit: []const u8) ?*metrics.DynGauge {
    const alloc = metrics_registry_allocator;
    const gauge = metrics.DynGauge.init() catch return null;
    const name = alloc.dupe(u8, name_lit) catch return null;
    const help = alloc.dupe(u8, help_lit) catch return null;
    const entry = alloc.create(metrics.MetricEntry) catch return null;
    entry.* = .{ .kind = .gauge, .name = name, .help = help, .impl = gauge };
    _ = metrics.registerEntry(entry) catch return null;
    return gauge;
}

/// Classify a response status into its {2xx,3xx,4xx,5xx} bucket and bump the
/// matching counter. Called from every response-emitting funnel (sendResponse,
/// sendFullResponse, static path). 1xx and unknown classes are not tallied.
inline fn bumpStatusClass(status: u16) void {
    const cnt = switch (status / 100) {
        2 => loadCounter(&_srv_resp_2xx_counter),
        3 => loadCounter(&_srv_resp_3xx_counter),
        4 => loadCounter(&_srv_resp_4xx_counter),
        5 => loadCounter(&_srv_resp_5xx_counter),
        else => null,
    };
    if (cnt) |c2| c2.inc(1);
}

/// Tally `n` connections drained from the kernel accept queue in one wakeup and
/// raise the burst high-water mark. Runs only on the acceptor thread, so the
/// high-water update needs no CAS loop.
fn noteAcceptBurst(n: usize) void {
    if (loadCounter(&_srv_accepted_counter)) |cnt| cnt.inc(n);
    // checked: n is the number of connections accepted in one drain loop, bounded by
    // ACCEPT_BATCH.
    const v: i64 = @intCast(n);
    if (v > accept_burst_max.load(.monotonic)) {
        accept_burst_max.store(v, .monotonic);
        if (loadGauge(&_srv_accept_burst_gauge)) |g| g.set(v);
    }
}

/// Mark the current response write as failed AND tally it. Replaces bare
/// `_write_failed = true` assignments so every failure is observable.
inline fn noteWriteFailure() void {
    _write_failed = @as(bool, true);
    if (loadCounter(&_srv_write_failures_counter)) |c2| c2.inc(1);
}

// Always-valid tally of connections closed by the reactor idle sweep. The
// DynCounter mirror above may momentarily be null (registration is lazy on the
// first worker/reactor start), so the sweep bumps this atomic unconditionally
// and the counter opportunistically.
var idle_reaped_total = std.atomic.Value(u64).init(0);

// ── The telemetry gate ──────────────────────────────────────────────────────
// TELEMETRY_ENABLED gated the Python half of the metric system and nothing on
// this side: these counters registered and bumped on every response whether the
// operator had asked for telemetry or not, and the Prometheus exposition served
// them. So one scrape showed two epochs — native series carrying the traffic
// from before telemetry was configured, Python series starting at zero — and
// the setting's stated contract, "disabled by default; zero cost when off", was
// false here.
//
// The flag now reaches the native layer through the same settings bridge every
// other knob uses, and it gates REGISTRATION rather than each bump: an
// unregistered counter leaves its pointer null, the null check the serving path
// already does skips it, and the registry holds no native series for a scrape to
// print. That costs nothing per response and makes "disabled" mean absent rather
// than present-and-stale.
//
// Cached after the first read, because a getenv per worker start is one getenv
// per thread. 2 means "not read yet".
var _telemetry_enabled: std.atomic.Value(u8) = std.atomic.Value(u8).init(2);

fn telemetryEnabled() bool {
    const cached = _telemetry_enabled.load(.acquire);
    if (cached != 2) return cached == 1;
    const on = blk: {
        const env_ptr = std.c.getenv("HYPER_TELEMETRY_ENABLED") orelse break :blk false;
        const v = std.mem.sliceTo(env_ptr, 0);
        break :blk !(v.len == 0 or std.ascii.eqlIgnoreCase(v, "0") or
            std.ascii.eqlIgnoreCase(v, "false") or std.ascii.eqlIgnoreCase(v, "no") or
            std.ascii.eqlIgnoreCase(v, "off"));
    };
    _telemetry_enabled.store(if (on) 1 else 0, .release);
    return on;
}

fn initServerMetrics() void {
    // Nothing registered while telemetry is off, so nothing bumped and nothing
    // exported. Checked BEFORE the registration so a process that enables
    // telemetry and then starts a server still registers.
    if (!telemetryEnabled()) return;
    _srv_metrics.run(registerServerMetrics);
}

/// TEST-ONLY (test_metric_publish.zig): what a worker does with the responses
/// counter — register at start, then one acquire load and a bump per response —
/// without a socket, so a test can race many workers' first responses.
pub fn testWorkerResponses(n: u64) void {
    initServerMetrics();
    var i: u64 = 0;
    while (i < n) : (i += 1) {
        if (loadCounter(&_srv_responses_counter)) |cnt| cnt.inc(1);
    }
}

fn registerServerMetrics() void {
    // Total responses from the native server (all paths).
    storeCounter(&_srv_responses_counter, registerDynCounter("hyperdjango_native_responses_total", "HTTP responses from the native Zig server (all paths)."));
    // Static route hits (pre-rendered bytes, bypass Python entirely).
    storeCounter(&_srv_static_counter, registerDynCounter("hyperdjango_native_static_responses_total", "Static route responses served from pre-rendered cache."));
    // Active in-flight requests (reconciled from the per-worker cells).
    storeGauge(&_srv_active_gauge, registerDynGauge("hyperdjango_native_connections_active", "In-flight requests currently being processed by the Zig server."));
    // Connections reaped by the reactor idle sweep (zero-byte/slowloris parked
    // fds the SO_RCVTIMEO guard can't catch — see sweepIdle).
    storeCounter(&_srv_idle_reaped_counter, registerDynCounter("hyperdjango_native_idle_connections_reaped_total", "Idle connections closed by the reactor idle sweep."));

    // Per-status-class response breakdown.
    storeCounter(&_srv_resp_2xx_counter, registerDynCounter("hyperdjango_native_responses_2xx_total", "Native server responses with a 2xx status."));
    storeCounter(&_srv_resp_3xx_counter, registerDynCounter("hyperdjango_native_responses_3xx_total", "Native server responses with a 3xx status."));
    storeCounter(&_srv_resp_4xx_counter, registerDynCounter("hyperdjango_native_responses_4xx_total", "Native server responses with a 4xx status."));
    storeCounter(&_srv_resp_5xx_counter, registerDynCounter("hyperdjango_native_responses_5xx_total", "Native server responses with a 5xx status."));
    // Failed/partial response writes (desynced connections).
    storeCounter(&_srv_write_failures_counter, registerDynCounter("hyperdjango_native_write_failures_total", "Response writes that failed or were truncated (connection closed)."));
    // Listener/accept-loop health: fatal accept() errors.
    storeCounter(&_srv_accept_errors_counter, registerDynCounter("hyperdjango_native_accept_errors_total", "Fatal accept() errors on the listen socket (accept-loop health)."));
    storeCounter(&_srv_accepted_counter, registerDynCounter("hyperdjango_native_accepted_connections_total", "Connections accepted from the listen socket."));
    storeGauge(&_srv_accept_burst_gauge, registerDynGauge("hyperdjango_native_accept_burst_max", "Largest number of connections drained from the kernel accept queue in one wakeup; approaching the listen backlog means connections were silently dropped."));
    // Reactor connection-state series — the starved-keep-alive signal.
    storeCounter(&_srv_dispatched_counter, registerDynCounter("hyperdjango_native_reactor_dispatched_total", "Readable connections dispatched from a reactor to a worker."));
    storeCounter(&_srv_rearm_counter, registerDynCounter("hyperdjango_native_reactor_rearm_total", "Connections re-armed on a reactor after being served."));
    storeCounter(&_srv_rearm_fail_counter, registerDynCounter("hyperdjango_native_reactor_rearm_failures_total", "Re-arm registrations that failed (connection dropped)."));
    storeCounter(&_srv_requeue_counter, registerDynCounter("hyperdjango_native_reactor_requeue_total", "Connections handed back to a shard queue at the pipelining fairness cap."));
    storeGauge(&_srv_parked_gauge, registerDynGauge("hyperdjango_native_reactor_parked_connections", "Keep-alive connections currently parked on a reactor (armed, owned by nobody)."));
    storeGauge(&_srv_parked_unserved_gauge, registerDynGauge("hyperdjango_native_reactor_parked_unserved", "Parked connections that have never completed a response — a non-zero steady value is a starved keep-alive set."));
    storeGauge(&_srv_queue_depth_gauge, registerDynGauge("hyperdjango_native_reactor_queue_depth", "Connections waiting in the shard dispatch queues for a worker."));
    // Responses the native layer could not emit as described and replaced with a 500.
    storeCounter(&_srv_degraded_counter, registerDynCounter("hyperdjango_native_response_degraded_total", "Handler responses the native layer could not emit as described and replaced with a 500 (malformed result tuple, or a header block too large to serialize)."));
}

/// The answer when a response's own header block will not fit the buffer that
/// serialises it: the unified 500, not silence.
///
/// The alternative every one of these sites used to take was `catch return`,
/// which sends nothing at all — the client holds a connection that accepted its
/// request and then says nothing until its own timeout expires, which reads as
/// a hung server rather than as a refused response.
fn degradedHeaderBlock(stream: py.NetStream) void {
    noteDegradedResponse();
    sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
}

/// Record that a handler response could not be emitted as described. Bump this
/// at every site that substitutes a 500 for the handler's own result, BEFORE
/// sending, so the metric records even if the write then fails.
inline fn noteDegradedResponse() void {
    if (loadCounter(&_srv_degraded_counter)) |cnt| cnt.inc(1);
}

/// The unified error body every degraded/native-500 shares, matching the
/// framework-wide {"detail", "status"} contract.
const DEGRADED_BODY = "{\"detail\":\"Internal Server Error\",\"status\":500}";
const DEGRADED_CT = "application/json";

// Interpreter reference captured before releasing the GIL at server start.
// Workers use this to create their own PyThreadState rather than calling
// PyGILState_Ensure (which pays a per-call thread-state lookup cost).
var py_interp: ?*py.PyInterpreterState = null;

fn getRoutes() *std.StringHashMap(*HandlerEntry) {
    if (routes == null) {
        routes = std.StringHashMap(*HandlerEntry).init(allocator);
    }
    return &routes.?;
}

fn getNativeRoutes() *std.StringHashMap(*NativeHandlerEntry) {
    if (native_routes == null) {
        native_routes = std.StringHashMap(*NativeHandlerEntry).init(allocator);
    }
    return &native_routes.?;
}

fn getStaticRoutes() *std.StringHashMap(*StaticRouteEntry) {
    if (static_routes == null) {
        static_routes = std.StringHashMap(*StaticRouteEntry).init(allocator);
    }
    return &static_routes.?;
}

// ── Sharded response cache ──────────────────────────────────────────────────
// The response cache was a single process-wide StringHashMap behind ONE rwlock:
// every cached request took a shared read-lock on that lock, so the read path
// serialised on one cache line's reader count across all workers. Shard it into
// N independent (map + rwlock) buckets picked by hash(key) & (N-1). Reads and
// writes for different shards never touch the same lock, so the reader-count
// contention on the hot path is cut by a factor of N. Each shard keeps its own
// entry count against a per-shard slice of MAX_CACHE_ENTRIES so the global cap
// is preserved. The cache is populated once per key (first miss) then read
// forever, so writes are rare and only ever contend within a single shard.
const CACHE_SHARDS: usize = 16; // power of two → mask with (N-1)

/// A pre-rendered response held in the response cache.
///
/// Status and content type are cached alongside the body because a cache hit
/// replays the WHOLE response: serving a cached body under a hardcoded
/// "200 application/json" would turn a handler's 404 into a 200 and its
/// text/html into JSON on every request after the first — a miss and a hit
/// would answer differently for the same key.
const CachedResponse = struct {
    status: u16,
    content_type: []const u8,
    body: []const u8,
};

const CacheShard = struct {
    map: ?std.StringHashMap(CachedResponse) = null,
    count: usize = 0,
    // Sum of cached VALUE bytes in this shard, capped independently of the entry
    // count: 10k small entries and a handful of huge ones are both bounded, so a
    // future enable of this cache can't OOM via large values (mirrors db.zig's
    // byte-capped response cache). Entries are insert-once/read-forever, so this
    // only grows on a successful first insert.
    bytes: usize = 0,
    rwlock: py.RwLock = .{},
};
// bounded: CACHE_SHARDS shards, indexed only by a hash taken modulo that same constant.
var cache_shards: [CACHE_SHARDS]CacheShard = @splat(.{});
const MAX_CACHE_ENTRIES_PER_SHARD: usize = MAX_CACHE_ENTRIES / CACHE_SHARDS;
// 128 MB total value ceiling (matches db.zig), split evenly across shards.
const MAX_CACHE_BYTES_PER_SHARD: usize = (128 * 1024 * 1024) / CACHE_SHARDS;

inline fn cacheShardFor(key: []const u8) *CacheShard {
    return &cache_shards[std.hash.Wyhash.hash(0, key) & (CACHE_SHARDS - 1)];
}

/// Cache a pre-rendered response, respecting the per-shard cap to prevent OOM.
/// Only the owning shard's write lock is taken — writes to other shards proceed
/// concurrently. getOrPut prevents a race where two threads cache the same key.
/// Takes ownership of `rendered.content_type` and `rendered.body` either way:
/// on refusal both are freed here, so callers never have a partial-ownership case.
fn cacheResponse(key: []const u8, rendered: CachedResponse) void {
    const value_bytes = rendered.body.len + rendered.content_type.len;
    const shard = cacheShardFor(key);
    shard.rwlock.lock();
    defer shard.rwlock.unlock();

    // Refuse insertion past EITHER the entry cap or the byte ceiling — both keep
    // the cache bounded so unique paths (entries) or large values (bytes) can't
    // grow it without limit.
    if (shard.count >= MAX_CACHE_ENTRIES_PER_SHARD or shard.bytes + value_bytes > MAX_CACHE_BYTES_PER_SHARD) {
        allocator.free(rendered.body);
        allocator.free(rendered.content_type);
        return;
    }
    if (shard.map == null) shard.map = std.StringHashMap(CachedResponse).init(allocator);
    const new_key = allocator.dupe(u8, key) catch {
        allocator.free(rendered.body);
        allocator.free(rendered.content_type);
        return;
    };
    const gop = shard.map.?.getOrPut(new_key) catch {
        allocator.free(new_key);
        allocator.free(rendered.body);
        allocator.free(rendered.content_type);
        return;
    };
    if (gop.found_existing) {
        // Another thread already cached this. StringHashMap keeps the EXISTING
        // stored key, not our `new_key` — so free `new_key` (our fresh dup), NOT
        // gop.key_ptr.* (the live stored key, which would be a UAF/double-free).
        allocator.free(rendered.body);
        allocator.free(rendered.content_type);
        allocator.free(new_key);
    } else {
        gop.value_ptr.* = rendered;
        shard.count += 1;
        shard.bytes += value_bytes;
    }
}

/// Build the response-cache key for one request: "METHOD /path?query".
///
/// Returns false when the request does not fit the caller's buffer, and the
/// caller must then answer WITHOUT the cache. There is no shorter key that is
/// still correct: the method, the path and the query string each select which
/// answer this request wants, so a key missing any of them is a key several
/// different requests share, and the cache would hand the first one's response
/// to all of them. A buffer this cannot fill is a request that is simply not
/// cacheable, which costs one Python call and nothing else.
fn buildRequestCacheKey(
    kb: *py.bounds.Builder,
    method: []const u8,
    path: []const u8,
    query_string: []const u8,
) bool {
    kb.append(method) catch return false;
    kb.appendByte(' ') catch return false;
    kb.append(path) catch return false;
    if (query_string.len > 0) {
        kb.appendByte('?') catch return false;
        kb.append(query_string) catch return false;
    }
    return true;
}

/// Thread-safe response cache lookup — takes only the owning shard's read lock,
/// so concurrent reads across different keys almost never contend.
fn getCachedResponse(key: []const u8) ?CachedResponse {
    const shard = cacheShardFor(key);
    shard.rwlock.lockShared();
    defer shard.rwlock.unlockShared();
    const m = shard.map orelse return null;
    return m.get(key);
}

/// Duplicate a rendered response for the cache. Returns null (caching skipped)
/// if either copy fails, never a half-owned pair.
fn dupeForCache(status: u16, content_type: []const u8, body: []const u8) ?CachedResponse {
    const ct = allocator.dupe(u8, content_type) catch return null;
    const b = allocator.dupe(u8, body) catch {
        allocator.free(ct);
        return null;
    };
    return .{ .status = status, .content_type = ct, .body = b };
}

fn getModelSchemas() *std.StringHashMap(*dhi.ModelSchema) {
    if (model_schemas == null) {
        model_schemas = std.StringHashMap(*dhi.ModelSchema).init(allocator);
    }
    return &model_schemas.?;
}

/// The route trie, made on first use: `error.OutOfMemory` when its root cannot
/// be allocated, which the registration or server start that asked refuses as
/// a MemoryError. `server_new` and `server_run` both make it before a worker
/// exists, so the request path reads it with `servingRouter`.
pub fn getRouter() error{OutOfMemory}!*router_mod.Router {
    if (router == null) {
        router = try router_mod.Router.init(allocator);
        // This trie is read by workers that keep the matched handler key for the
        // rest of the request, so a key a re-registration displaces is retired
        // rather than freed on the spot.
        router.?.key_release = .retire;
    }
    return &router.?;
}

/// The route trie on the request path. Made before any worker runs
/// (`server_new` and `server_run` refuse to go on without it), so a worker
/// never makes it and never races another making it.
fn servingRouter() *router_mod.Router {
    // checked: server_run made the trie (getRouter) before spawning the
    // worker running this, and nothing sets it back to null while serving.
    return &router.?;
}

/// Publish `key` for `method path` in the route trie, making the trie first
/// if no route has been registered yet.
fn addToTrie(method: []const u8, path: []const u8, key: []const u8) router_mod.AddRouteError!void {
    const rt = try getRouter();
    try rt.addRoute(method, path, key);
}

// ── Per-worker request arena ────────────────────────────────────────────────
// Request-transient allocations (currently the parseHeaders header list) used
// to churn the process-wide c_allocator (malloc/free) once per request AND
// contend the global allocator across parallel workers. Each worker thread now
// owns a private ArenaAllocator, reset with retain_capacity at the start of each
// request. ONLY genuinely request-transient allocations use it — anything that
// outlives the request (response-cache dupes, PythonResponse owned buffers, body
// copies that may be up to MAX_BODY_SIZE) stays on the global allocator so the
// arena never pins large or long-lived memory.
threadlocal var req_arena: ?std.heap.ArenaAllocator = null;

// Set by the response writers (sendResponse/sendFullResponse/static) when a
// write to the client fails or only partially completes. Those writers return
// void (their errors are otherwise swallowed), so this flag is how the
// per-request loop learns a response was NOT fully delivered and must close the
// connection instead of continuing a now-desynced keep-alive. Reset at the top
// of each handleOneRequest.
threadlocal var _write_failed: bool = false;

// Set per-request in handleOneRequest from the client's `Connection: close`
// token (or HTTP/1.0 default-close semantics). Threadlocal, so it is safe under
// free-threading — each worker sees only its own current request. The response
// builders read it to emit `Connection: close` instead of `keep-alive`, and the
// per-connection loops (threaded handleConnection, reactor serveConnectionBurst)
// read it after handleOneRequest to close the socket instead of re-arming/
// keeping it alive — so a close request never hangs until SO_RCVTIMEO. Reset at
// the top of each handleOneRequest.
threadlocal var _conn_close: bool = false;
// Set once by every reactor worker. A reactor worker never waits on a client
// for the rest of a request: a head, or a Content-Length body, that is still
// incomplete when the socket has nothing more buffered goes back to the reactor
// (`error.RequestIncomplete` → `BurstOutcome.park`) — its bytes as carry, and a
// body too large for the buffer in the body stash. A blocking read there held
// the worker until the client finished or SO_RCVTIMEO (30 s) fired: eight
// half-sent heads, or eight partial bodies, took eight of sixty-four workers
// out of a burst for its whole hold deadline (peak 56 of 64). The threaded
// model keeps the blocking read: there the thread belongs to the connection. A
// streamed body (larger than MAX_BODY_SIZE) is pulled by its handler and is not
// parked.
threadlocal var _reactor_worker: bool = false;

// Set per-request in handleOneRequest from the request method. A HEAD request
// must receive the IDENTICAL status line + headers a GET would (including the
// Content-Length the GET body would have) but ZERO body bytes (RFC 7230 §3.3.3)
// — sending the body desyncs the next keep-alive/pipelined request. Threadlocal
// so each worker sees only its own current request; the response writers read it
// to suppress the body. Reset at the top of each handleOneRequest so a stale
// HEAD from a prior request can't strip the body of a following GET's error.
threadlocal var _req_is_head: bool = false;

/// The `Connection:` header token for the current request's response.
inline fn connectionHeaderValue() []const u8 {
    return if (_conn_close) "close" else "keep-alive";
}

/// Answer and then close: an error exit whose caller returns an error from
/// `handleOneRequest`, which closes the socket. Setting `_conn_close` BEFORE
/// the header is built is what makes the `Connection:` token the response
/// advertises agree with what the server does next. Advertising `keep-alive` on
/// a response sent precisely because the connection cannot continue — an
/// ambiguous framing, a header block that did not fit, a shed connection, a
/// refused upgrade — makes a pooling client or proxy return the socket to its
/// pool and discover the FIN on the next request, turning one refusal into two.
inline fn sendTerminalError(stream: py.NetStream, status: u16, detail: []const u8) void {
    _conn_close = true;
    sendErrorResponse(stream, status, detail);
}

/// The same, for a terminal error that carries headers of its own — the 426
/// that advertises the WebSocket version this server speaks.
inline fn sendTerminalErrorWithHeaders(
    stream: py.NetStream,
    status: u16,
    extra_headers: []const u8,
    detail: []const u8,
) void {
    _conn_close = true;
    sendErrorResponseWithHeaders(stream, status, extra_headers, detail);
}

/// The same, for a terminal answer whose body is already rendered — the framing
/// reject, which carries the unified error body the framing scanner built.
inline fn sendTerminalResponse(stream: py.NetStream, status: u16, content_type: []const u8, body: []const u8) void {
    _conn_close = true;
    sendResponse(stream, status, content_type, body);
}

/// RFC 7230 §3.3.{1,2}: 1xx, 204 and 304 responses MUST NOT carry a message
/// body, and MUST NOT frame one with Content-Length either (304 may keep a
/// Content-Length reflecting the would-be GET, but we simply omit it — never a
/// body). Writing a body for these desyncs the connection just like a HEAD body.
inline fn statusForbidsBody(status: u16) bool {
    return (status >= 100 and status < 200) or status == 204 or status == 304;
}

/// Header fields one request may carry, the native half of REQUEST_MAX_HEADERS.
/// The default mirrors `conf.py`'s; `_export_native_config` publishes the
/// resolved setting so the two are one number rather than two that agree by
/// coincidence. The only bound this path used to have was the 8 KiB header
/// block, under which about two thousand minimal headers fit — so lowering
/// REQUEST_MAX_HEADERS for a public edge, which the security documentation
/// tells operators to do, changed nothing on the only server this platform runs.
const DEFAULT_MAX_REQUEST_HEADERS: usize = 100;

fn maxRequestHeaders() usize {
    const v = py.envUnsigned("HYPER_REQUEST_MAX_HEADERS", DEFAULT_MAX_REQUEST_HEADERS);
    if (v == 0) return DEFAULT_MAX_REQUEST_HEADERS;
    return @intCast(v);
}

/// APPEND_SLASH parity with the ASGI dispatch path. The framework default is
/// True (see conf.py APPEND_SLASH); the native server honours the setting via
/// HYPER_APPEND_SLASH — set to "0"/"false"/"no"/"off" to disable. The Python
/// side should export this env from get_setting("APPEND_SLASH") so native and
/// ASGI agree (orchestrator/app.py counterpart). Default: enabled.
fn appendSlashEnabled() bool {
    const env_ptr = std.c.getenv("HYPER_APPEND_SLASH") orelse return true;
    // Resolved once by resolveServerConfig; the request path reads the field.
    const v = std.mem.sliceTo(env_ptr, 0);
    if (std.ascii.eqlIgnoreCase(v, "0") or std.ascii.eqlIgnoreCase(v, "false") or
        std.ascii.eqlIgnoreCase(v, "no") or std.ascii.eqlIgnoreCase(v, "off")) return false;
    return true;
}

/// Pure APPEND_SLASH decision (env gate applied separately at the call site):
/// true when the request `path` lacks a trailing slash but the matched route's
/// registered pattern has one. The pattern is the tail of `handler_key`
/// ("METHOD /pattern"), so a handler_key ending in '/' means the pattern did.
/// Mirrors the ASGI `Router.resolve` check `not path.endswith("/") and
/// route.pattern.endswith("/")`.
fn needsAppendSlashRedirect(path: []const u8, handler_key: []const u8) bool {
    return path.len > 0 and path[path.len - 1] != '/' and
        handler_key.len > 0 and handler_key[handler_key.len - 1] == '/';
}

/// Strip CR/LF from a handler-controlled header VALUE to prevent response
/// splitting / header injection (RFC 7230 §3.2.4 forbids CR/LF in field values).
/// The common case (no CR/LF) returns the original slice with zero copy; a value
/// containing CR/LF is compacted into `buf` (mirrors the CORS-config guard, but
/// strips rather than rejecting since this runs per-response). Over-long values
/// are truncated to `buf`.
/// A header value with its CR and LF removed, or null when the result does not
/// fit `buf`.
///
/// Null rather than a shorter string. The old version stopped at `buf.len` and
/// returned the prefix, so a content type longer than the caller's buffer went
/// out as a DIFFERENT content type — one the client then acts on, and one no
/// log records as having been altered. A value that cannot be emitted as it was
/// given is a response this layer cannot emit as described, which every other
/// such case here answers with the unified 500 and the degraded counter.
fn sanitizeHeaderValue(value: []const u8, buf: []u8) ?[]const u8 {
    if (std.mem.findAny(u8, value, "\r\n") == null) {
        // Untouched values are returned as they are, whatever their length —
        // the buffer is only needed when bytes have to be removed.
        return value;
    }
    var n: usize = 0;
    for (value) |ch| {
        if (ch == '\r' or ch == '\n') continue;
        if (n >= buf.len) return null;
        buf[n] = ch;
        n += 1;
    }
    return buf[0..n];
}

/// Guard a PRE-FORMATTED header block ("\r\nKey: Value\r\n...") against response
/// splitting: a blank line ("\r\n\r\n") embedded in it would prematurely
/// terminate the headers and inject an attacker-controlled body. Legit blocks are
/// runs of "\r\nKey: Value" and never contain a blank line, so truncate at the
/// first one. (Individual values from Django are already newline-rejected at the
/// source via BadHeaderError; this is defense in depth for every full-header path.)
fn sanitizeHeaderBlock(headers: []const u8) []const u8 {
    if (std.mem.find(u8, headers, "\r\n\r\n")) |i| return headers[0..i];
    return headers;
}

inline fn reqArenaReset() void {
    if (req_arena) |*a| {
        // Bounded retain: reclaim the request's transient allocations but cap the
        // capacity a worker holds between requests, so a single huge request can't
        // pin an oversized arena for the worker's whole life. 64 KB comfortably
        // covers a normal header list; anything larger is released.
        _ = a.reset(.{ .retain_with_limit = 64 * 1024 });
    } else {
        req_arena = std.heap.ArenaAllocator.init(allocator);
    }
}

inline fn reqAllocator() std.mem.Allocator {
    return (req_arena orelse blk: {
        req_arena = std.heap.ArenaAllocator.init(allocator);
        break :blk req_arena.?;
    }).allocator();
}

/// Fold the per-kind registration maps into the single dispatch map and stamp
/// every trie node with the address of its resolved entry.
///
/// Called from server_run before any worker starts, and again from
/// `republishDispatchMap` whenever a route is registered after that — the whole
/// map is rebuilt each time rather than patched, because the addresses of its
/// own entries are what the trie holds, and a single insert can rehash the map
/// and move all of them. Rebuild + re-stamp keeps those two structures in
/// agreement by construction.
///
/// Every caller must hold the route registry exclusively (see route_epoch), so
/// no worker can be reading the trie or the dispatch map while either changes.
fn buildDispatchMap() void {
    if (dispatch_map == null) dispatch_map = std.StringHashMap(DispatchEntry).init(allocator);
    const dm = &dispatch_map.?;

    // Insert in REVERSE of the old sequential-probe priority (static > file >
    // native > db > python) so that if a key ever appeared in two kind-maps the
    // higher-priority kind still wins the single lookup — exactly preserving the
    // old first-match-wins behaviour. (In practice each route registers into
    // exactly one kind-map, so no key collides.)
    {
        var it = getRoutes().iterator();
        while (it.next()) |kv| dm.put(kv.key_ptr.*, .{ .python = .{ .entry = kv.value_ptr.* } }) catch {};
    }
    {
        var it = db.getDbRoutes().iterator();
        while (it.next()) |kv| dm.put(kv.key_ptr.*, .{ .db = kv.value_ptr.* }) catch {};
    }
    {
        var it = getNativeRoutes().iterator();
        while (it.next()) |kv| dm.put(kv.key_ptr.*, .{ .native = kv.value_ptr.* }) catch {};
    }
    {
        var it = getFileRoutes().iterator();
        while (it.next()) |kv| dm.put(kv.key_ptr.*, .{ .file = kv.value_ptr.* }) catch {};
    }
    {
        var it = getStaticRoutes().iterator();
        while (it.next()) |kv| dm.put(kv.key_ptr.*, .{ .static = kv.value_ptr.* }) catch {};
    }
    {
        // Merge model schemas into the python entries registered above. A key
        // overwritten by a higher-priority kind is skipped (no python entry),
        // matching the old behaviour where the higher-priority path never
        // consulted the schema.
        var it = getModelSchemas().iterator();
        while (it.next()) |kv| {
            if (dm.getPtr(kv.key_ptr.*)) |de| {
                if (de.* == .python) de.python.schema = kv.value_ptr.*;
            }
        }
    }

    // Stamp each trie node's embedded dispatch slot with the integer value of
    // its resolved *DispatchEntry, so findRouteInto surfaces the entry pointer
    // directly and the hot path skips a second `dispatch_map.get(handler_key)`
    // probe. Both the stamp and the probe are only ever read inside the
    // table-read window, which is exactly the window this rebuild excludes.
    if (router) |*rt| rt.forEachHandler(stampDispatchSlot);
}

/// Rebuild the dispatch map for a route registered AFTER the map was first
/// built, so that route is reachable and every pre-existing route still resolves
/// to the entry it owns now. A no-op before the first build (server_run folds
/// everything in one pass), which keeps startup registration linear.
///
/// The caller holds the registry exclusively.
fn republishDispatchMap() void {
    if (dispatch_map == null) return;
    dispatch_map.?.clearRetainingCapacity();
    buildDispatchMap();
}

/// forEachHandler callback: resolve `key` in the dispatch map and write the
/// entry pointer's integer value into the trie node's slot. A key with no entry
/// is stamped 0 — never left holding the address it had before the rebuild —
/// and the hot path falls back to a map probe for it.
fn stampDispatchSlot(key: []const u8, slot: *usize) void {
    if (dispatch_map) |*dm| {
        slot.* = if (dm.getPtr(key)) |entry| @intFromPtr(entry) else 0;
    }
}

// ── server_new(host, port) -> state dict ────────────────────────────────────

pub fn server_new(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // The bind target and the max body size are process-global and are read by
    // the running accept loop and every worker. Rewriting them under a live
    // server silently changes what a later restart binds to (and what body size
    // the current one enforces) with no way to observe it, so refuse instead.
    if (server_running.load(.acquire) != 0) {
        py.setError("server already running — cannot reconfigure the listener", .{});
        return null;
    }

    var host: [*c]const u8 = "127.0.0.1";
    var port: c_long = 8000;

    if (args) |a| {
        const n = c.PyTuple_Size(a);
        if (n >= 1) {
            const h = c.PyTuple_GetItem(a, 0);
            if (h) |item| {
                if (c.PyUnicode_Check(item) != 0) {
                    host = c.PyUnicode_AsUTF8(item) orelse "127.0.0.1";
                }
            }
        }
        if (n >= 2) {
            const p = c.PyTuple_GetItem(a, 1);
            if (p) |item| {
                if (c.PyLong_Check(item) != 0) {
                    port = c.PyLong_AsLong(item);
                }
            }
        }
        if (n >= 3) {
            const mbs = c.PyTuple_GetItem(a, 2);
            if (mbs) |item| {
                if (c.PyLong_Check(item) != 0) {
                    const val = c.PyLong_AsLong(item);
                    if (val > 0) {
                        // checked: the branch above accepts only a positive c_long, which is a non-negative value
                        // inside a usize on every platform this extension builds for.
                        server_max_body_size = @intCast(val);
                    }
                }
            }
        }
    }

    // Validate port range before truncating to u16
    if (port < 1 or port > 65535) {
        py.setError("port must be in range 1-65535, got {d}", .{port});
        return null;
    }

    // Dupe the host string — the Python string's internal buffer may be freed
    // by the GC once the Python object is collected. Fail loudly rather than
    // falling back to 127.0.0.1: silently binding a public listener to loopback
    // is worse than not starting. The previous dupe is freed here so repeated
    // configuration does not accumulate copies (the initial value is a literal
    // and must never be freed, hence the ownership flag).
    const new_host = allocator.dupe(u8, std.mem.span(host)) catch {
        py.setError("out of memory duplicating host '{s}'", .{std.mem.span(host)});
        return null;
    };
    if (server_host_owned) allocator.free(server_host);
    server_host = new_host;
    server_host_owned = true;
    server_port = @intCast(port);

    // Eagerly initialize all globals — workers must never hit the lazy-init
    // path, which has a check-then-act race condition.
    _ = getRoutes();
    _ = getNativeRoutes();
    _ = getStaticRoutes();
    _ = getModelSchemas();
    _ = getRouter() catch {
        py.setMemoryError("out of memory making the route table", .{});
        return null;
    };
    // Return a state dict
    const d = c.PyDict_New() orelse return null;
    const h_obj = c.PyUnicode_FromString(host) orelse return null;
    _ = py.dictSetCStr(d, "host", h_obj);
    c.Py_DecRef(h_obj);
    const p_obj = c.PyLong_FromLong(@intCast(port)) orelse return null;
    _ = py.dictSetCStr(d, "port", p_obj);
    c.Py_DecRef(p_obj);
    return d;
}

// ── Route registration: transactional ordering ──────────────────────────────
// A registration touches two structures that must agree — the radix trie (which
// decides whether a path resolves at all) and the handler map (which holds the
// incref'd Python callable the resolved key names). Both can fail.
//
// The ordering used by every add_route* below makes a failed registration a
// no-op instead of a corruption:
//   1. duplicate every string the entry will own;
//   2. RESERVE the handler-map slot (`ensureUnusedCapacity` — the map's only
//      fallible step);
//   3. publish into the trie (fallible, but transactional — see router.zig);
//   4. incref the handler and store the entry with `putAssumeCapacity`, which
//      cannot fail because step 2 already bought the space.
// Nothing is incref'd or published until every fallible step has succeeded, so
// there is no window in which the map holds an unreachable handler (a
// permanently leaked Python reference) or the trie resolves a key the map has
// never heard of.

/// Raise the Python exception for a route registration the trie refused.
/// A malformed pattern is a defect in the caller's route table, so it raises
/// ValueError naming the exact typo rather than registering something subtly
/// different; only a genuine allocation failure raises RuntimeError.
fn setRouteRegistrationError(
    err: router_mod.AddRouteError,
    method: []const u8,
    path: []const u8,
) void {
    switch (err) {
        error.InvalidPath => py.setValueError("route pattern must start with '/': {s} {s}", .{ method, path }),
        error.UnclosedParam => py.setValueError("unclosed '{{' in route pattern: {s} {s}", .{ method, path }),
        error.EmptyParamName => py.setValueError("empty parameter name in route pattern: {s} {s}", .{ method, path }),
        error.MalformedParam => py.setValueError("misplaced '{{' or '}}' in route pattern: {s} {s}", .{ method, path }),
        error.UnnamedWildcard => py.setValueError("wildcard needs a name (e.g. '*path') in route pattern: {s} {s}", .{ method, path }),
        error.WildcardNotLast => py.setValueError(
            "a wildcard ('*name' or '{{name:path}}') matches every remaining segment, " ++
                "so nothing written after it can match. Move it to the end of the " ++
                "pattern, or use a single-segment parameter: {s} {s}",
            .{ method, path },
        ),
        error.TooManyParams => py.setValueError(
            "route pattern declares more than {d} parameters, which a match cannot carry: {s} {s}",
            .{ router_mod.MAX_ROUTE_PARAMS, method, path },
        ),
        error.OutOfMemory => py.setMemoryError("out of memory registering route: {s} {s}", .{ method, path }),
    }
}

/// Take the route table exclusively for the duration of a registration: the trie
/// insert, the entry-map store and the dispatch-map rebuild all move memory the
/// dispatch path reads without a lock, so no worker may be inside the table-read
/// window while they run.
///
/// Sets a Python error and returns false if the in-flight windows do not drain —
/// the window is a trie walk, so that means a thread is wedged and refusing the
/// registration is the only safe answer. Nothing has been changed in that case.
fn claimRouteTable(method: []const u8, path: []const u8) bool {
    if (route_epoch.beginExclusive()) return true;
    py.setError("route registration timed out waiting for in-flight requests: {s} {s}", .{ method, path });
    return false;
}

/// Publish a Zig-native DB route. The db module builds the entry (it owns the
/// SQL rendering); the registry lives here, so the trie insert, the boxed store
/// and the dispatch-map rebuild — and the exclusive window that makes all three
/// safe against live traffic — are done here too. Takes ownership of `key` and,
/// on success, of the entry's allocations. Returns false with a Python error set.
pub fn publishDbRoute(method: []const u8, path: []const u8, key: []u8, entry: db.DbRouteEntry) bool {
    const box = allocator.create(db.DbRouteEntry) catch {
        allocator.free(key);
        py.setError("out of memory registering db route: {s} {s}", .{ method, path });
        return false;
    };

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    const db_map = db.getDbRoutes();
    db_map.ensureUnusedCapacity(1) catch {
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering db route: {s} {s}", .{ method, path });
        return false;
    };
    if (!claimRouteTable(method, path)) {
        allocator.free(key);
        allocator.destroy(box);
        return false;
    }
    defer route_epoch.endExclusive();

    addToTrie(method, path, key) catch |err| {
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method, path);
        return false;
    };
    box.* = entry;
    const gop = db_map.getOrPutAssumeCapacity(key);
    if (gop.found_existing) {
        allocator.free(key);
        const displaced = gop.value_ptr.*;
        gop.value_ptr.* = box;
        retireEntryBox(displaced, releaseDbBox);
    } else {
        gop.value_ptr.* = box;
    }
    republishDispatchMap();
    return true;
}

// ── add_route(method, path, handler) ────────────────────────────────────────

pub fn server_add_route(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var path: [*c]const u8 = null;
    var handler: ?*c.PyObject = null;
    var unclaimed: c_int = 0;
    if (c.PyArg_ParseTuple(args, "ssO|p", &method, &path, &handler, &unclaimed) == 0) return null;

    const method_s = std.mem.span(method);
    const path_s = std.mem.span(path);
    const key = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    const box = allocator.create(HandlerEntry) catch {
        allocator.free(key);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    const routes_map = getRoutes();
    routes_map.ensureUnusedCapacity(1) catch {
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    if (!claimRouteTable(method_s, path_s)) {
        allocator.free(key);
        allocator.destroy(box);
        return null;
    }
    defer route_epoch.endExclusive();

    addToTrie(method_s, path_s, key) catch |err| {
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method_s, path_s);
        return null;
    };

    c.Py_IncRef(handler.?);
    box.* = .{
        .handler = handler.?,
        .handler_type = "enhanced",
        .handler_tag = .enhanced,
        .param_types_json = "{}",
        .original_handler = null,
        .unclaimed = unclaimed != 0,
    };
    _ = storeRouteEntry(routes_map, key, box);
    republishDispatchMap();

    return py.pyNone();
}

// ── add_route_typed(method, path, handler, param_types_json) ────────────────
// Enhanced handler with typed path parameters. Zig creates typed Python objects
// (PyLong, PyFloat, PyBool) directly in the path_params dict instead of strings.
// Eliminates the Python-side string→type conversion round-trip.

pub fn server_add_route_typed(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var path: [*c]const u8 = null;
    var handler: ?*c.PyObject = null;
    var ptj: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ssOs", &method, &path, &handler, &ptj) == 0) return null;

    const method_s = std.mem.span(method);
    const path_s = std.mem.span(path);

    // Dupe param_types_json — Python string buffer may be collected.
    const ptj_s = allocator.dupe(u8, std.mem.span(ptj)) catch {
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    const key = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        allocator.free(ptj_s);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    const box = allocator.create(HandlerEntry) catch {
        allocator.free(ptj_s);
        allocator.free(key);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };

    box.* = .{
        .handler = handler.?,
        .handler_type = "enhanced",
        .handler_tag = .enhanced,
        .param_types_json = ptj_s,
        .param_types_json_owned = true,
        .original_handler = null,
    };

    // Parse "name:type|..." metadata into ordered ParamMeta array.
    if (ptj_s.len > 0) {
        box.param_count = parseParamMeta(ptj_s, &box.param_meta);
    }

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    const routes_map = getRoutes();
    routes_map.ensureUnusedCapacity(1) catch {
        allocator.free(ptj_s);
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    if (!claimRouteTable(method_s, path_s)) {
        allocator.free(ptj_s);
        allocator.free(key);
        allocator.destroy(box);
        return null;
    }
    defer route_epoch.endExclusive();

    addToTrie(method_s, path_s, key) catch |err| {
        allocator.free(ptj_s);
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method_s, path_s);
        return null;
    };

    c.Py_IncRef(handler.?);
    _ = storeRouteEntry(routes_map, key, box);
    republishDispatchMap();

    return py.pyNone();
}

// ── add_route_fast(method, path, handler, handler_type, param_types_json, original) ──

pub fn server_add_route_fast(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var path: [*c]const u8 = null;
    var handler: ?*c.PyObject = null;
    var ht: [*c]const u8 = null;
    var ptj: [*c]const u8 = null;
    var orig: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "ssOssO", &method, &path, &handler, &ht, &ptj, &orig) == 0) return null;

    const method_s = std.mem.span(method);
    const path_s = std.mem.span(path);

    // Dupe handler_type and param_types_json — the Python string's internal buffer
    // becomes a dangling pointer once the Python object is collected.
    const ht_s = allocator.dupe(u8, std.mem.span(ht)) catch {
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    const ptj_s = allocator.dupe(u8, std.mem.span(ptj)) catch {
        allocator.free(ht_s);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    const key = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        allocator.free(ht_s);
        allocator.free(ptj_s);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };

    const box = allocator.create(HandlerEntry) catch {
        allocator.free(ht_s);
        allocator.free(ptj_s);
        allocator.free(key);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };

    // For simple_sync: parse "name:type|..." metadata into ordered ParamMeta array.
    // Slices in param_meta point into ptj_s which we own.
    box.* = .{
        .handler = handler.?,
        .handler_type = ht_s,
        .handler_type_owned = true,
        .handler_tag = parseHandlerType(ht_s),
        .param_types_json = ptj_s,
        .param_types_json_owned = true,
        .original_handler = orig,
    };

    if (std.mem.eql(u8, ht_s, "simple_sync")) {
        box.param_count = parseParamMeta(ptj_s, &box.param_meta);
    }

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    const routes_map = getRoutes();
    routes_map.ensureUnusedCapacity(1) catch {
        allocator.free(ht_s);
        allocator.free(ptj_s);
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    if (!claimRouteTable(method_s, path_s)) {
        allocator.free(ht_s);
        allocator.free(ptj_s);
        allocator.free(key);
        allocator.destroy(box);
        return null;
    }
    defer route_epoch.endExclusive();

    addToTrie(method_s, path_s, key) catch |err| {
        allocator.free(ht_s);
        allocator.free(ptj_s);
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method_s, path_s);
        return null;
    };

    c.Py_IncRef(handler.?);
    c.Py_IncRef(orig.?);
    _ = storeRouteEntry(routes_map, key, box);
    republishDispatchMap();

    return py.pyNone();
}

// ── set_route_schema(method, path, schema_json) ─────────────────────────────

/// Attach a request-body schema to a route that is already registered, so the
/// body is checked in Zig before the request reaches the GIL.
///
/// The schema is deliberately separate from route registration rather than
/// bundled into a registration of its own. A route registered WITH a schema
/// would be a second kind of route, dispatched down a different path with a
/// different handler protocol, and the framework has exactly one: a request
/// arrives as a Request, walks the middleware chain, and its errors resolve
/// through the app's handlers. Pre-GIL body validation is an optimization on
/// that path, not an alternative to it — so it hangs off the existing route.
///
/// The route must already exist. A schema attached to a key nothing serves
/// would sit there doing nothing, and the misspelling that put it there would
/// never surface.
pub fn server_set_route_schema(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var path: [*c]const u8 = null;
    var schema_json: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "sss", &method, &path, &schema_json) == 0) return null;

    const method_s = std.mem.span(method);
    const path_s = std.mem.span(path);

    const lookup = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        py.setError("out of memory attaching a body schema to {s} {s}", .{ method_s, path_s });
        return null;
    };
    defer allocator.free(lookup);

    // Declared first so it unwinds last, after the exclusive window is released
    // and the registry unlocked (same discipline as the registration paths).
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    // The schema map does not copy its keys, so it has to be keyed by a string
    // that outlives this call: the one the routes map already owns.
    const live_key = getRoutes().getKey(lookup) orelse {
        py.setError("no route registered for {s} {s} — register the route before its body schema", .{ method_s, path_s });
        return null;
    };

    const schema = dhi.parseSchema(allocator, std.mem.span(schema_json)) orelse {
        py.setError("body schema for {s} {s} did not parse", .{ method_s, path_s });
        return null;
    };

    if (!claimRouteTable(method_s, path_s)) {
        dhi.deinitSchema(allocator, schema);
        return null;
    }
    defer route_epoch.endExclusive();

    storeModelSchema(live_key, schema);
    republishDispatchMap();

    return py.pyNone();
}

/// Release a displaced model schema — its field array, every name it duplicated,
/// every nested schema box. Retire-list only.
fn releaseSchemaBox(ctx: *anyopaque) void {
    const box: *dhi.ModelSchema = @ptrCast(@alignCast(ctx));
    dhi.deinitSchema(allocator, box.*);
    allocator.destroy(box);
}

/// Box `schema` and publish it under `key`. Boxed for the same reason the entry
/// maps are: the dispatch map hands the pointer to whichever request matched,
/// and that request is still dereferencing the schema when a later registration
/// rehashes the map out from under it.
///
/// Re-registering a validated model route parses a FRESH schema every pass and
/// displaces the one already stored. The displaced schema — its field array,
/// every field name it duplicated, every nested schema box beneath it — is
/// retired here; it used to be simply overwritten, so a route re-registered
/// on each in-process module reload stranded one whole schema tree per pass.
///
/// The caller holds the registry exclusively.
fn storeModelSchema(key: []const u8, schema: dhi.ModelSchema) void {
    const schemas = getModelSchemas();
    const box = allocator.create(dhi.ModelSchema) catch return;
    box.* = schema;
    const gop = schemas.getOrPut(key) catch {
        allocator.destroy(box);
        return;
    };
    if (gop.found_existing) {
        const displaced = gop.value_ptr.*;
        gop.value_ptr.* = box;
        retireEntryBox(displaced, releaseSchemaBox);
    } else {
        gop.value_ptr.* = box;
    }
}

// ── add_route_async_fast(method, path, handler, handler_type, param_types_json, original) ──

pub fn server_add_route_async_fast(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // Same signature as add_route_fast
    return server_add_route_fast(null, args);
}

// ── add_native_route(method, path, lib_path, symbol_name) ───────────────────

pub fn server_add_native_route(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var path: [*c]const u8 = null;
    var lib_path: [*c]const u8 = null;
    var symbol_name: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ssss", &method, &path, &lib_path, &symbol_name) == 0) return null;

    const method_s = std.mem.span(method);
    const path_s = std.mem.span(path);
    const lib_path_s = std.mem.span(lib_path);
    const symbol_name_s = std.mem.span(symbol_name);

    // dlopen the shared library
    const lib_path_z = allocator.dupeSentinel(u8, lib_path_s, 0) catch {
        py.setError("OOM for lib path", .{});
        return null;
    };
    defer allocator.free(lib_path_z);

    const handle = std.c.dlopen(lib_path_z, .{}) orelse {
        py.setError("dlopen failed for {s}", .{lib_path_s});
        return null;
    };

    // Try to call turboapi_init if it exists
    const init_sym = std.c.dlsym(handle, "turboapi_init");
    if (init_sym) |sym| {
        const init_fn: NativeInitFn = @ptrCast(@alignCast(sym));
        const rc = init_fn();
        if (rc != 0) {
            py.setError("turboapi_init returned {d}", .{rc});
            _ = std.c.dlclose(handle);
            return null;
        }
    }

    // Resolve the handler symbol
    const sym_z = allocator.dupeSentinel(u8, symbol_name_s, 0) catch {
        py.setError("OOM for symbol name", .{});
        _ = std.c.dlclose(handle);
        return null;
    };
    defer allocator.free(sym_z);

    const handler_sym = std.c.dlsym(handle, sym_z) orelse {
        py.setError("dlsym failed for {s} in {s}", .{ symbol_name_s, lib_path_s });
        _ = std.c.dlclose(handle);
        return null;
    };
    const handler_fn: NativeHandlerFn = @ptrCast(@alignCast(handler_sym));

    // Register in router + native_routes (transactional ordering — see the
    // add_route* block above: reserve the map slot, publish into the trie, then
    // store with the infallible putAssumeCapacity).
    const key = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        py.setError("out of memory registering native route: {s} {s}", .{ method_s, path_s });
        _ = std.c.dlclose(handle);
        return null;
    };
    const box = allocator.create(NativeHandlerEntry) catch {
        allocator.free(key);
        py.setError("out of memory registering native route: {s} {s}", .{ method_s, path_s });
        _ = std.c.dlclose(handle);
        return null;
    };

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    const native_map = getNativeRoutes();
    native_map.ensureUnusedCapacity(1) catch {
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering native route: {s} {s}", .{ method_s, path_s });
        _ = std.c.dlclose(handle);
        return null;
    };
    if (!claimRouteTable(method_s, path_s)) {
        allocator.free(key);
        allocator.destroy(box);
        _ = std.c.dlclose(handle);
        return null;
    }
    defer route_epoch.endExclusive();

    addToTrie(method_s, path_s, key) catch |err| {
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method_s, path_s);
        _ = std.c.dlclose(handle);
        return null;
    };
    box.* = .{
        .handler_fn = handler_fn,
        .lib_handle = handle,
    };
    const gop = native_map.getOrPutAssumeCapacity(key);
    if (gop.found_existing) {
        allocator.free(key);
        const displaced = gop.value_ptr.*;
        gop.value_ptr.* = box;
        retireEntryBox(displaced, releaseNativeBox);
    } else {
        gop.value_ptr.* = box;
    }
    republishDispatchMap();

    std.debug.print("[FFI] Registered native handler: {s} {s} -> {s}:{s}\n", .{ method_s, path_s, lib_path_s, symbol_name_s });
    return py.pyNone();
}

// ── add_static_route(method, path, status, content_type, body) ──────────────
// Pre-renders the complete HTTP response at registration time.
// At dispatch time: single writeAll, zero parsing, zero allocation.

pub fn server_add_static_route(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var path: [*c]const u8 = null;
    var status: c_int = 200;
    var content_type: [*c]const u8 = null;
    var body: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ssiss", &method, &path, &status, &content_type, &body) == 0) return null;

    const method_s = std.mem.span(method);
    const path_s = std.mem.span(path);
    const ct_s = std.mem.span(content_type);
    const body_s = std.mem.span(body);
    const st: u16 = if (status >= 100 and status <= 599) @intCast(status) else 200;

    const status_text = statusText(st);
    // Head only — Date is spliced in fresh at send time (see the static dispatch
    // arm), so it is deliberately NOT part of the pre-rendered bytes.
    // Connection is intentionally NOT baked in — it is spliced per-send along
    // with Date (see the static dispatch arm) so a `Connection: close` request
    // gets the correct token on this shared, pre-rendered head.
    const head = allocator.print(
        "HTTP/1.1 {d} {s}\r\nContent-Type: {s}\r\nContent-Length: {d}",
        .{ st, status_text, ct_s, body_s.len },
    ) catch return null;
    const body_owned = allocator.dupe(u8, body_s) catch {
        allocator.free(head);
        return null;
    };

    const key = allocator.print("{s} {s}", .{ method_s, path_s }) catch {
        allocator.free(head);
        allocator.free(body_owned);
        py.setError("out of memory registering static route: {s} {s}", .{ method_s, path_s });
        return null;
    };

    const box = allocator.create(StaticRouteEntry) catch {
        allocator.free(head);
        allocator.free(body_owned);
        allocator.free(key);
        py.setError("out of memory registering static route: {s} {s}", .{ method_s, path_s });
        return null;
    };

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    // Transactional ordering — see the add_route* block above.
    const static_map = getStaticRoutes();
    static_map.ensureUnusedCapacity(1) catch {
        allocator.free(head);
        allocator.free(body_owned);
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering static route: {s} {s}", .{ method_s, path_s });
        return null;
    };
    if (!claimRouteTable(method_s, path_s)) {
        allocator.free(head);
        allocator.free(body_owned);
        allocator.free(key);
        allocator.destroy(box);
        return null;
    }
    defer route_epoch.endExclusive();

    addToTrie(method_s, path_s, key) catch |err| {
        allocator.free(head);
        allocator.free(body_owned);
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method_s, path_s);
        return null;
    };
    box.* = .{ .head = head, .body = body_owned };
    // Re-registration: the map keeps its original key (so ours is freed) and the
    // displaced entry is retired — a request that resolved it a moment ago may
    // still be writing those exact pre-rendered bytes to a socket.
    const gop = static_map.getOrPutAssumeCapacity(key);
    if (gop.found_existing) {
        allocator.free(key);
        const displaced = gop.value_ptr.*;
        gop.value_ptr.* = box;
        retireEntryBox(displaced, releaseStaticBox);
    } else {
        gop.value_ptr.* = box;
    }
    republishDispatchMap();

    std.debug.print("[STATIC] Registered: {s} {s} -> {d} ({d} body bytes pre-rendered)\n", .{ method_s, path_s, st, body_owned.len });
    return py.pyNone();
}

// Pre-rendered security-header block ("\r\nX-Frame-Options: ...\r\n...") applied
// to FRAMEWORK-GENERATED responses (sendResponse: 404/400/500/503/preflight) so
// they carry the same X-Frame-Options/nosniff/HSTS/CSP the Python
// SecurityHeadersMiddleware sets on ROUTED responses. Routed responses use a
// separate writer + the middleware, so this never double-applies. "" = unset.
var security_headers: []const u8 = "";

/// Serve a file with zero-copy transfer and Range request support.
/// Called from the request handling path when a file route is matched.
/// Uses kernel sendfile on Linux, chunked read+write on macOS.
pub fn serveFile(stream: py.NetStream, file_path: []const u8, content_type: []const u8, range_header: ?[]const u8) void {
    const file = py.NativeFile.open(file_path) catch {
        sendErrorResponse(stream, 404, "File not found");
        return;
    };
    defer file.close();

    const file_size: u64 = file.size() catch {
        sendErrorResponse(stream, 500, "Cannot stat file");
        return;
    };

    // Parse a single HTTP byte range (RFC 7233 §2.1) — mirrors the Python
    // reference `staticfiles._parse_byte_range`. Three forms are accepted:
    //   bytes=A-B  → bytes A..B          bytes=A-  → bytes A..EOF
    //   bytes=-N   → the final N bytes (start computed from the END, not 0)
    // Three outcomes, distinguished so we never mislabel bytes:
    //   .full  — no Range, a malformed/unparseable spec, or a multi-range
    //            request we decline → serve the whole file as 200.
    //   .range — a valid, satisfiable range → 206 slice.
    //   .unsat — a syntactically valid but unsatisfiable range (start past
    //            EOF, start>end, or a `-0` suffix) → 416 with no body.
    // `file_size - 1` underflows for a 0-byte file (safety-panic in Debug,
    // wrap in ReleaseFast); Range handling is meaningless for an empty file,
    // so a 0-byte file is always .full (served as an empty 200).
    const RangeParse = struct { start: u64, end: u64, kind: enum { full, range, unsat } };
    const parsed: RangeParse = blk: {
        const full: RangeParse = .{ .start = 0, .end = if (file_size > 0) file_size - 1 else 0, .kind = .full };
        if (file_size == 0) break :blk full;
        const rh = range_header orelse break :blk full;
        if (!std.mem.startsWith(u8, rh, "bytes=")) break :blk full;
        const spec = std.mem.trim(u8, rh[6..], " ");
        // Multi-range ("," present) or a spec with no dash → decline (full body).
        if (std.mem.findScalar(u8, spec, ',') != null) break :blk full;
        const dash = std.mem.findScalar(u8, spec, '-') orelse break :blk full;
        const start_str = spec[0..dash];
        const end_str = spec[dash + 1 ..];

        var s: u64 = 0;
        var e: u64 = file_size - 1;
        if (start_str.len == 0) {
            // Suffix range: the final N bytes. An empty or unparseable N is a
            // malformed spec → ignore (full body). `-0` is valid-but-unsatisfiable.
            const n = std.fmt.parseInt(u64, end_str, 10) catch break :blk full;
            if (n == 0) break :blk .{ .start = 0, .end = 0, .kind = .unsat };
            s = if (n >= file_size) 0 else file_size - n; // clamp to start-of-file
            e = file_size - 1;
        } else {
            // `bytes=A-` / `bytes=A-B`. An unparseable A or B is malformed → full body.
            s = std.fmt.parseInt(u64, start_str, 10) catch break :blk full;
            if (end_str.len == 0) {
                e = file_size - 1;
            } else {
                const pe = std.fmt.parseInt(u64, end_str, 10) catch break :blk full;
                // An end past EOF clamps to the last byte and still 206 (RFC 7233).
                e = if (pe >= file_size) file_size - 1 else pe;
            }
        }
        // Unsatisfiable: start beyond EOF, or start>end after clamping → 416.
        if (s >= file_size or s > e) break :blk .{ .start = 0, .end = 0, .kind = .unsat };
        break :blk .{ .start = s, .end = e, .kind = .range };
    };

    const range_start: u64 = parsed.start;
    const range_end: u64 = parsed.end;
    const is_range = parsed.kind == .range;
    const is_unsat = parsed.kind == .unsat;

    const content_length = if (is_range) range_end - range_start + 1 else file_size;
    const status: u16 = if (is_range) 206 else 200;

    // Reject CR/LF in the content_type (header injection defense in depth).
    // bounded: 256 bytes of sanitised content type; a value that needs more
    // after its CR and LF are removed is refused below rather than shortened.
    var ct_buf: [256]u8 = undefined;
    const safe_ct = sanitizeHeaderValue(content_type, &ct_buf) orelse {
        noteDegradedResponse();
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    };

    // Server + Date on every branch — serveFile was the only writer that omitted
    // them, diverging from every other native response (dual-path drift).
    // bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is a fixed-
    // width grammar, and httpDate fills precisely that many bytes.
    var sf_date: [HTTP_DATE_LEN]u8 = undefined;
    httpDate(&sf_date);

    // A valid-but-unsatisfiable range: 416 with `Content-Range: bytes */<size>`
    // and no body (RFC 7233 §4.4). `nosniff` mirrors the Python 416 branch.
    // Returns here — no seek, no body transfer.
    if (is_unsat) {
        // The body is the unified error body like every other refusal; the
        // range headers RFC 7233 mandates ride alongside it.
        // bounded: a fixed range-header block plus one decimal file size - at most twenty
        // digits - well inside 256; bufPrint refuses rather than overruns and the catch falls
        // back to the Accept-Ranges header alone.
        var un_buf: [256]u8 = undefined;
        const uh = std.mem.print(
            &un_buf,
            "\r\nContent-Range: bytes */{d}" ++
                "\r\nAccept-Ranges: bytes" ++
                "\r\nX-Content-Type-Options: nosniff",
            .{file_size},
        ) catch "\r\nAccept-Ranges: bytes";
        sendErrorResponseWithHeaders(stream, 416, uh, "Range Not Satisfiable");
        return;
    }

    // Build response headers
    // bounded: the status line, Date, content type, Content-Length, a byte range and
    // Connection. The content type is the only caller-chosen part and a block that will not fit
    // is answered with the unified 500 below rather than with silence.
    var header_buf: [512]u8 = undefined;
    var header_len: usize = 0;

    if (is_range) {
        const h = std.mem.print(
            &header_buf,
            "HTTP/1.1 206 Partial Content\r\n" ++
                "Server: HyperDjango\r\nDate: {s}\r\n" ++
                "Content-Type: {s}\r\n" ++
                "Content-Length: {d}\r\n" ++
                "Content-Range: bytes {d}-{d}/{d}\r\n" ++
                "Accept-Ranges: bytes\r\n" ++
                "X-Content-Type-Options: nosniff\r\n" ++
                "Connection: {s}\r\n\r\n",
            .{ sf_date[0..], safe_ct, content_length, range_start, range_end, file_size, connectionHeaderValue() },
        ) catch {
            // A header block that does not fit is a response this layer cannot
            // emit as described. `catch return` sent NOTHING — the client saw a
            // connection that answered a request with silence and waited out its
            // own timeout. The unified 500 is the answer every other such case
            // here gives.
            noteDegradedResponse();
            sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
            return;
        };
        header_len = h.len;
    } else {
        const h = std.mem.print(
            &header_buf,
            "HTTP/1.1 200 OK\r\n" ++
                "Server: HyperDjango\r\nDate: {s}\r\n" ++
                "Content-Type: {s}\r\n" ++
                "Content-Length: {d}\r\n" ++
                "Accept-Ranges: bytes\r\n" ++
                "Cache-Control: public, max-age=86400\r\n" ++
                "X-Content-Type-Options: nosniff\r\n" ++
                "Connection: {s}\r\n\r\n",
            .{ sf_date[0..], safe_ct, content_length, connectionHeaderValue() },
        ) catch {
            // A header block that does not fit is a response this layer cannot
            // emit as described. `catch return` sent NOTHING — the client saw a
            // connection that answered a request with silence and waited out its
            // own timeout. The unified 500 is the answer every other such case
            // here gives.
            noteDegradedResponse();
            sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
            return;
        };
        header_len = h.len;
    }

    // Send headers. Any write failure here (or below, mid-body) leaves the
    // response short of the Content-Length we already committed to, so the
    // connection is desynced — flag _write_failed so the request loop closes it
    // instead of re-arming keep-alive and pinning the worker to the idle timeout.
    // checked: header_len is what one of the two bufPrints above reported, which is at most
    // this buffer's length.
    stream.writeAll(header_buf[0..header_len]) catch {
        noteWriteFailure();
        return;
    };

    // HEAD: the headers above (with the full Content-Length a GET would produce)
    // are the complete response — never send the file body (RFC 7230 §3.3.3).
    if (_req_is_head) return;

    // Seek to range start. A seek failure after headers were sent also desyncs
    // the stream (headers promised a body we can't deliver) → force-close.
    if (range_start > 0) {
        file.seekTo(range_start) catch {
            noteWriteFailure();
            return;
        };
    }

    // Zero-copy file transfer
    if (builtin.target.os.tag == .linux) {
        // Linux: sendfile(2) — true zero-copy kernel→socket, through libc.
        const c_sendfile = std.c.sendfile;
        var offset: i64 = @intCast(range_start);
        var remaining: u64 = content_length;
        while (remaining > 0) {
            const chunk = @min(remaining, 1024 * 1024); // 1MB chunks
            const sent = c_sendfile(stream.handle, file.fd, &offset, chunk);
            if (sent <= 0) {
                // sent < 0 is a socket error; sent == 0 before draining the full
                // Content-Length is a truncated body. Either way the stream is
                // desynced — close rather than keep-alive.
                noteWriteFailure();
                break;
            }
            // checked: sent is what sendfile reported it transferred, which is at most the
            // count it was asked for - and the loop above breaks on a negative return.
            remaining -= @intCast(sent);
        }
    } else {
        // macOS / other: chunked read + write (64KB chunks for good throughput)
        // bounded: one 64 KB read-and-write chunk; the read is given this length and the loop
        // repeats for the rest of the file.
        var buf: [65536]u8 = undefined;
        var remaining: u64 = content_length;
        while (remaining > 0) {
            const to_read = @min(remaining, buf.len);
            const n = file.read(buf[0..to_read]) catch {
                noteWriteFailure();
                break;
            };
            if (n == 0) {
                noteWriteFailure();
                break;
            }
            stream.writeAll(buf[0..n]) catch {
                noteWriteFailure();
                break;
            };
            remaining -= n;
        }
    }
    _ = status;
}

// File route registry: url_path → (file_path, content_type)
const FileRouteEntry = struct {
    file_path: []const u8,
    content_type: []const u8,
};
var file_routes: ?std.StringHashMap(*FileRouteEntry) = null;

fn getFileRoutes() *std.StringHashMap(*FileRouteEntry) {
    if (file_routes) |*fr| return fr;
    file_routes = std.StringHashMap(*FileRouteEntry).init(allocator);
    return &file_routes.?;
}

/// _server_add_file_route(method, url_path, file_path, content_type)
/// Register a file to be served with zero-copy transfer + Range support.
pub fn server_add_file_route(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var method: [*c]const u8 = null;
    var url_path_c: [*c]const u8 = null;
    var file_path_c: [*c]const u8 = null;
    var content_type_c: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "ssss", &method, &url_path_c, &file_path_c, &content_type_c) == 0) return null;

    const method_s = std.mem.span(method);
    const url_raw = std.mem.span(url_path_c);
    // Every owned string is duplicated up front so the failure paths below have a
    // single, uniform set of frees to perform.
    const url_s = allocator.dupe(u8, url_raw) catch {
        py.setError("out of memory registering file route: {s} {s}", .{ method_s, url_raw });
        return null;
    };
    // url_s is scratch: the key copies it and the trie duplicates it internally,
    // so nothing below retains it. Freeing it here covers the success path too,
    // which used to strand one copy per registered file route.
    defer allocator.free(url_s);
    const fp = allocator.dupe(u8, std.mem.span(file_path_c)) catch {
        py.setError("out of memory registering file route: {s} {s}", .{ method_s, url_raw });
        return null;
    };
    const ct = allocator.dupe(u8, std.mem.span(content_type_c)) catch {
        allocator.free(fp);
        py.setError("out of memory registering file route: {s} {s}", .{ method_s, url_raw });
        return null;
    };
    const key = allocator.print("{s} {s}", .{ method_s, url_s }) catch {
        allocator.free(fp);
        allocator.free(ct);
        py.setError("out of memory registering file route: {s} {s}", .{ method_s, url_raw });
        return null;
    };
    const box = allocator.create(FileRouteEntry) catch {
        allocator.free(fp);
        allocator.free(ct);
        allocator.free(key);
        py.setError("out of memory registering file route: {s} {s}", .{ method_s, url_raw });
        return null;
    };

    // Declared first so it unwinds last: after the exclusive window is released
    // and the registry unlocked, hand back whatever this registration displaced
    // — as soon as every request that could still be holding it has finished.
    defer route_epoch.reclaim();
    route_registry_mutex.lockDetaching();
    defer route_registry_mutex.unlock();

    // Transactional ordering — see the add_route* block above.
    const file_map = getFileRoutes();
    file_map.ensureUnusedCapacity(1) catch {
        allocator.free(fp);
        allocator.free(ct);
        allocator.free(key);
        allocator.destroy(box);
        py.setError("out of memory registering file route: {s} {s}", .{ method_s, url_raw });
        return null;
    };
    if (!claimRouteTable(method_s, url_s)) {
        allocator.free(fp);
        allocator.free(ct);
        allocator.free(key);
        allocator.destroy(box);
        return null;
    }
    defer route_epoch.endExclusive();

    addToTrie(method_s, url_s, key) catch |err| {
        allocator.free(fp);
        allocator.free(ct);
        allocator.free(key);
        allocator.destroy(box);
        setRouteRegistrationError(err, method_s, url_s);
        return null;
    };
    box.* = .{ .file_path = fp, .content_type = ct };
    // Re-registration: the map keeps its original key (so ours is freed) and the
    // displaced entry is retired — a request that resolved it a moment ago may
    // still be reading from the path it names.
    const gop = file_map.getOrPutAssumeCapacity(key);
    if (gop.found_existing) {
        allocator.free(key);
        const displaced = gop.value_ptr.*;
        gop.value_ptr.* = box;
        retireEntryBox(displaced, releaseFileBox);
    } else {
        gop.value_ptr.* = box;
    }
    republishDispatchMap();

    return py.pyNone();
}

/// Configure the security-header block spliced into framework-generated
/// (short-circuit) responses. `block` is a pre-rendered "\r\nKey: Value..."
/// string built by the Python SecurityHeadersMiddleware. Guarded against a
/// blank line (which would terminate the header section early / inject a body).
pub fn server_configure_security_headers(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var block: [*c]const u8 = "";
    if (c.PyArg_ParseTuple(args, "s", &block) == 0) return null;
    const block_s = std.mem.span(block);
    if (std.mem.find(u8, block_s, "\r\n\r\n") != null) {
        py.setError("security-header block must not contain a blank line", .{});
        return null;
    }
    // Own a stable copy (the Python str may be freed after the call returns).
    security_headers = allocator.dupe(u8, block_s) catch return null;
    return py.pyNone();
}

// ── CORS for native auto-CRUD routes ────────────────────────────────────────
// A db route is answered here and never enters Python, so the middleware chain
// — CORSMiddleware with it — never sees the request. Nothing below DECIDES a
// CORS policy: CORSMiddleware renders the header bytes it would itself have
// written for each origin its policy admits, and this is a lookup of those
// bytes by the request's Origin. An origin the policy refuses is simply absent,
// and the response then grants nothing, which is the refusal a browser reads.

const DbRouteCorsAnswer = struct {
    /// The request Origin these bytes answer, or "*" when the policy is
    /// origin-independent and every request gets the same answer.
    origin: []const u8,
    /// Pre-rendered "\r\nName: Value..." run, spliced into the response.
    block: []const u8,
};

/// Published once per allowed origin during route registration, before any
/// worker thread starts serving, and never written afterwards.
var db_route_cors: []DbRouteCorsAnswer = &.{};

/// The CORS answer for a request Origin, or "" when the policy grants none.
fn dbRouteCorsBlock(origin: []const u8) []const u8 {
    for (db_route_cors) |answer| {
        // A wildcard policy answers every request the same way, INCLUDING one
        // that carries no Origin at all — the same thing CorsPolicy.resolve
        // does, so the two paths cannot disagree about a wildcard.
        if (std.mem.eql(u8, answer.origin, "*")) return answer.block;
        if (origin.len != 0 and std.mem.eql(u8, answer.origin, origin)) return answer.block;
    }
    return "";
}

/// The CORS answer for the auto-CRUD request this thread is serving. Set for
/// the duration of one db-route dispatch and cleared after it; the fn-pointer
/// the responder takes has nowhere to carry a per-request value.
threadlocal var db_cors_block: []const u8 = "";

/// The response writer handed to the auto-CRUD responder: every answer it
/// produces — the row, its 404, its 500 — carries the policy headers, which is
/// what CORSMiddleware would have done to each of them.
fn sendDbRouteResponse(stream: py.NetStream, status: u16, content_type: []const u8, body: []const u8) void {
    sendResponseWithExtra(stream, status, content_type, body, db_cors_block);
}

/// The error writer handed to the same responder: the unified
/// `{"detail","status"}` body `sendErrorResponse` renders for every other
/// native refusal, carrying this request's CORS answer like the responder's
/// other writes. An auto-CRUD route used to spell its own failures
/// `{"error": "..."}`, so the one path in the server that answers a request
/// without entering Python was also the one path whose errors a client had to
/// parse differently from every other error the same server sends.
fn sendDbRouteError(stream: py.NetStream, status: u16, detail: []const u8) void {
    // bounded: the unified error body - a fixed shape plus a detail string - and errorBody
    // refuses to write past it, falling back to the detail-free form.
    var body_buf: [512]u8 = undefined;
    sendResponseWithExtra(
        stream,
        status,
        "application/json",
        errorBody(&body_buf, status, detail),
        db_cors_block,
    );
}

/// Publish one origin's CORS answer for native auto-CRUD routes. Called once
/// per allowed origin at startup with bytes CORSMiddleware rendered.
pub fn server_configure_db_route_cors(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var origin: [*c]const u8 = "";
    var block: [*c]const u8 = "";
    if (c.PyArg_ParseTuple(args, "ss", &origin, &block) == 0) return null;
    const origin_s = std.mem.span(origin);
    const block_s = std.mem.span(block);
    if (origin_s.len == 0) {
        py.setError("CORS answer origin must not be empty", .{});
        return null;
    }
    // A blank line would end the header section early and turn everything after
    // it into a response body — the same guard the security-header block takes.
    if (std.mem.find(u8, block_s, "\r\n\r\n") != null) {
        py.setError("CORS answer block must not contain a blank line", .{});
        return null;
    }
    // Own stable copies: the Python strings may be freed after this returns.
    const origin_copy = allocator.dupe(u8, origin_s) catch return null;
    const block_copy = allocator.dupe(u8, block_s) catch {
        allocator.free(origin_copy);
        return null;
    };
    const grown = allocator.realloc(db_route_cors, db_route_cors.len + 1) catch {
        allocator.free(origin_copy);
        allocator.free(block_copy);
        return null;
    };
    grown[grown.len - 1] = .{ .origin = origin_copy, .block = block_copy };
    db_route_cors = grown;
    return py.pyNone();
}

// ── Response cache for noargs handlers ──────────────────────────────────────
// After the first Python call, the pre-rendered response bytes are cached.
// Subsequent calls serve from cache — zero Python, zero GIL, single writeAll.

pub fn server_enable_response_cache(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    cache_noargs_responses = true;
    std.debug.print("[CACHE] Response caching enabled for noargs handlers\n", .{});
    return py.pyNone();
}

/// Pre-render a full HTTP response into a heap-allocated buffer.
// ── Cached RFC-2822 Date header ──────────────────────────────────────────────
// HTTP Date has 1-second resolution, so computing the full civil-time breakdown
// and bufPrint on every response is pure waste. Cache the formatted 29-byte
// string keyed by epoch second. The fast path is one timestamp() + a seqlock
// read + memcpy. Torn-read-safe under free-threading via a seqlock: readers
// retry when the sequence is odd (writer active) or changes across the copy; a
// mutex serialises the (at most once-per-second) writers.
const HTTP_DATE_LEN = 29; // "Wed, 19 Mar 2026 11:30:27 GMT"
var date_cache_seq = std.atomic.Value(u32).init(0);
var date_cache_epoch: i64 = 0;
// bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is a fixed-width
// grammar, and httpDate fills precisely that many bytes.
var date_cache_buf: [HTTP_DATE_LEN]u8 = "Thu, 01 Jan 2026 00:00:00 GMT".*;
var date_write_mutex: py.Mutex = .{};

fn formatHttpDate(dst: *[HTTP_DATE_LEN]u8, epoch: i64) void {
    // A wall clock can read before 1970 — an unset RTC, a container started
    // with its clock at zero, an operator stepping time backwards. The cast
    // into the unsigned seconds this calendar takes has no answer for that: a
    // safety build panics the worker mid-response, and a ReleaseFast one wraps
    // to ~1.8e19 seconds and prints whatever year that lands on. Clamp to the
    // epoch instead; one wrong header on a machine whose clock is already
    // wrong beats a crash or an invented date.
    // bounded: @max with 0 is non-negative, and every non-negative i64 fits u64.
    const es: std.time.epoch.EpochSeconds = .{ .secs = @intCast(@max(epoch, 0)) };
    const ds = es.getDaySeconds();
    const ed = es.getEpochDay();
    const yd = ed.calculateYearDay();
    const md = yd.calculateMonthDay();
    // i64, not i32: the day count this calendar produces is a u47, and a clock
    // far enough ahead makes that exceed an i32 — a second panic for the same
    // reason as the one above. i64 holds every u47 by widening, so there is no
    // narrowing cast left to fail.
    // bounded: @mod by 7 is 0..6, exactly the index range of `dw` below.
    const di: usize = @intCast(@mod(@as(i64, ed.day) + 3, 7)); // 0=Mon
    const dw = [7][]const u8{ "Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun" };
    const mn = [12][]const u8{ "Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec" };
    _ = std.mem.print(dst, "{s}, {d:0>2} {s} {d} {d:0>2}:{d:0>2}:{d:0>2} GMT", .{
        dw[di],               md.day_index + 1,        mn[@backingInt(md.month) - 1], yd.year,
        ds.getHoursIntoDay(), ds.getMinutesIntoHour(), ds.getSecondsIntoMinute(),
    }) catch {};
}

/// Fill `dst` with the current RFC-2822 Date header (exactly 29 bytes).
/// Fast path: one timestamp() + atomic loads + memcpy. Recomputes only when the
/// epoch second advances. Safe under true parallelism (free-threaded builds).
fn httpDate(dst: *[HTTP_DATE_LEN]u8) void {
    const now = py.timestamp();

    // Seqlock read fast path. Bounded: a preempted writer holding the odd seq
    // must not spin readers forever, so after MAX_SEQ_SPINS we fall back to
    // formatting the date locally (correct, just not cache-shared for this call).
    const MAX_SEQ_SPINS: usize = 1024;
    var spins: usize = 0;
    while (true) {
        const s1 = date_cache_seq.load(.acquire);
        if (s1 & 1 != 0) {
            spins += 1;
            if (spins >= MAX_SEQ_SPINS) return formatHttpDate(dst, now); // writer stalled
            std.atomic.spinLoopHint(); // writer in progress
            continue;
        }
        const epoch = @atomicLoad(i64, &date_cache_epoch, .acquire);
        @memcpy(dst, &date_cache_buf);
        const s2 = date_cache_seq.load(.acquire);
        if (s1 != s2) {
            spins += 1;
            if (spins >= MAX_SEQ_SPINS) return formatHttpDate(dst, now); // writer stalled
            std.atomic.spinLoopHint(); // torn read
            continue;
        }
        if (epoch == now) return; // clean read, still current
        break; // clean read but stale → refresh below
    }

    // Slow path (≤ once per second): recompute and publish under the seqlock.
    date_write_mutex.lock();
    defer date_write_mutex.unlock();
    // Re-check: another writer may have refreshed while we waited on the mutex.
    if (@atomicLoad(i64, &date_cache_epoch, .acquire) != now) {
        const seq0 = date_cache_seq.load(.monotonic);
        // Publish the odd (write-in-progress) marker with an acq_rel RMW rather
        // than a plain release store: a release store only orders PRIOR writes
        // before it, which on a weak (ARM) memory model would let the buffer
        // stores below hoist ABOVE the odd marker — a reader could then observe
        // an even-matched seq over a torn buffer. The acq_rel RMW is a full
        // barrier for this location, so the buffer writes cannot be reordered
        // before the marker becomes visible.
        _ = date_cache_seq.fetchAdd(1, .acq_rel); // → seq0+1, odd
        formatHttpDate(&date_cache_buf, now);
        @atomicStore(i64, &date_cache_epoch, now, .release);
        date_cache_seq.store(seq0 +% 2, .release); // even → done
    }
    // Safe: serialised against other writers by the mutex.
    @memcpy(dst, &date_cache_buf);
}

fn renderResponse(status: u16, content_type: []const u8, body: []const u8) ?[]const u8 {
    // bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is a fixed-
    // width grammar, and httpDate fills precisely that many bytes.
    var date_buf: [HTTP_DATE_LEN]u8 = undefined;
    httpDate(&date_buf);
    const dt = date_buf[0..];
    return allocator.print(
        "HTTP/1.1 {d} {s}\r\nServer: HyperDjango\r\nDate: {s}\r\nContent-Type: {s}\r\nContent-Length: {d}\r\nConnection: {s}\r\n\r\n{s}",
        .{ status, statusText(status), dt, content_type, body.len, connectionHeaderValue(), body },
        // bounded: the whole response is built with allocPrint, sized from the pieces it is given,
        // so nothing is written into a fixed buffer here; null is this function's answer when there
        // is no memory for it, and the caller renders the response the ordinary way instead.
    ) catch null;
}

// ── Graceful shutdown signal handler ─────────────────────────────────────────

fn shutdown_signal_handler(_: std.c.SIG) callconv(.c) void {
    shutdown_flag.store(true, .release);
    // Write one byte to self-pipe to wake the poll() in the accept loop.
    // This is async-signal-safe (write to a pipe is guaranteed safe).
    _ = std.c.write(shutdown_pipe[1], &[_]u8{1}, 1);
}

fn install_signal_handlers() void {
    // Create self-pipe for waking the accept loop from signal context
    if (std.c.pipe(&shutdown_pipe) != 0) {
        @panic("shutdown pipe creation failed — cannot handle signals safely");
    }

    const action = std.posix.Sigaction{
        .handler = .{ .handler = shutdown_signal_handler },
        .mask = std.posix.sigemptyset(),
        .flags = 0,
    };

    // Handle both SIGTERM (systemd/docker stop) and SIGINT (Ctrl-C)
    // posix-safe: one-time, single-threaded startup install with static valid
    // args; not a socket path, so the unreachable errnos cannot arise here.
    std.posix.sigaction(std.posix.SIG.TERM, &action, null);
    // posix-safe: see above — static signal install, no fd/socket involved.
    std.posix.sigaction(std.posix.SIG.INT, &action, null);
}

/// _server_pool_stats() -> dict
///
/// Reports what the worker pool actually is, not what was asked for. The two can
/// differ: the spawn loop is bounded, so a memory-constrained host serves on
/// fewer workers than requested rather than aborting, and that difference is
/// otherwise invisible from Python. `running` tells whether a server_run call
/// currently owns the process-global server state.
pub fn server_pool_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const d = c.PyDict_New() orelse return null;
    // bounded: the fields written out in full immediately below, a compile-time table.
    const fields = [_]struct { name: [*c]const u8, value: c_long }{
        .{ .name = "requested_threads", .value = @intCast(pool_requested_threads) },
        .{ .name = "started_threads", .value = @intCast(pool_started_threads) },
        .{ .name = "reactor_shards", .value = @intCast(shards.len) },
        .{ .name = "running", .value = @intCast(server_running.load(.acquire)) },
    };
    for (fields) |f| {
        const v = c.PyLong_FromLong(f.value) orelse {
            c.Py_DecRef(d);
            return null;
        };
        const rc: c_int = if (py.dictSetCStr(d, f.name, v)) 0 else -1;
        c.Py_DecRef(v);
        if (rc != 0) {
            c.Py_DecRef(d);
            return null;
        }
    }
    return d;
}

/// _server_reactor_shard_stats() -> list[dict[str, int]]
///
/// One dict per reactor shard of the running (or last) server: how many workers
/// are bound to it, how many of them have ever taken a request
/// (`workers_reached`), how many connections were armed on its reactor
/// (`placed`), how many requests its reactor dispatched (`dispatched`), and the
/// connections waiting in its work queue right now (`queued`). A shard whose
/// `queued` is non-zero while another shard has `workers_reached < workers` is
/// work waiting beside a worker that never ran. `moved_in` / `moved_out` count
/// the requests balanced onto / off this shard's queue because it or a sibling
/// had work its own workers could not start. Empty in threaded mode.
pub fn server_reactor_shard_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const n = shards.len;
    const list = py.newList(n) orelse return null;
    for (shards, 0..) |*sh, s| {
        const d = c.PyDict_New() orelse {
            c.Py_DecRef(list);
            return null;
        };
        // bounded: the fields written out in full immediately below, a compile-time table.
        const fields = [_]struct { name: [*:0]const u8, value: u64 }{
            .{ .name = "shard", .value = s },
            .{ .name = "workers", .value = workersOnShard(s, pool_started_threads, n) },
            .{ .name = "workers_reached", .value = shard_stats[s].workers_reached.load(.monotonic) },
            .{ .name = "placed", .value = shard_stats[s].placed.load(.monotonic) },
            .{ .name = "dispatched", .value = shard_stats[s].dispatched.load(.monotonic) },
            .{ .name = "queued", .value = sh.work.depth() },
            .{ .name = "parked", .value = sh.work.parked() },
            .{ .name = "moved_in", .value = shard_stats[s].moved_in.load(.monotonic) },
            .{ .name = "moved_out", .value = shard_stats[s].moved_out.load(.monotonic) },
        };
        for (fields) |f| {
            if (!py.dictSetStringOwned(d, f.name, c.PyLong_FromUnsignedLongLong(f.value))) {
                c.Py_DecRef(d);
                c.Py_DecRef(list);
                return null;
            }
        }
        // PyList_SetItem steals `d`.
        // checked: s < n, the list's own length.
        _ = c.PyList_SetItem(list, @intCast(s), d);
    }
    return list;
}

/// Python-callable: what the route registry currently holds.
///
/// `pending_retired` is the one number that is not just a size: it counts the
/// displaced allocations still waiting for the requests that could be holding
/// them to finish. It settles back to zero once traffic stops and one more
/// registration drives reclamation, which is what makes "re-registering a route
/// does not accumulate anything" an assertion rather than an inference.
///
/// The three `reader_slot*` numbers say how the epoch's reader slots have been
/// handed out: how many threads have ever claimed one, how many of those ran
/// past the end of the pool and reused a slot, and how many of THOSE found no
/// quiet slot and had to share a live one. The last is the number that makes a
/// retirement wait on two threads' requests instead of one, so it is the first
/// thing to read if `pending_retired` is not settling.
///
/// `exclusive_writer_waits` counts registrations that found another
/// registration already holding the table, and `exclusive_timeouts` counts the
/// ones that gave up waiting for the read windows to drain. The second is the
/// only number here that becomes a refused registration.
pub fn server_route_registry_stats(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const slot_claims = route_epoch.slotClaims();
    const exclusive = route_epoch.exclusiveStats();
    route_registry_mutex.lockDetaching();
    // bounded: the counts written out in full immediately below, a compile-time table.
    const counts = [_]struct { name: [*c]const u8, value: c_long }{
        .{ .name = "routes", .value = @intCast(getRoutes().count()) },
        .{ .name = "static_routes", .value = @intCast(getStaticRoutes().count()) },
        .{ .name = "file_routes", .value = @intCast(getFileRoutes().count()) },
        .{ .name = "native_routes", .value = @intCast(getNativeRoutes().count()) },
        .{ .name = "db_routes", .value = @intCast(db.getDbRoutes().count()) },
        .{ .name = "model_schemas", .value = @intCast(getModelSchemas().count()) },
        .{ .name = "dispatch_entries", .value = if (dispatch_map) |*dm| @intCast(dm.count()) else 0 },
        .{ .name = "pending_retired", .value = @intCast(route_epoch.pendingRetired()) },
        .{ .name = "reader_slots_claimed", .value = @intCast(slot_claims.claimed) },
        .{ .name = "reader_slot_recycles", .value = @intCast(slot_claims.recycled) },
        .{ .name = "reader_slot_busy_shares", .value = @intCast(slot_claims.busy_shares) },
        .{ .name = "exclusive_writer_waits", .value = @intCast(exclusive.writer_waits) },
        .{ .name = "exclusive_timeouts", .value = @intCast(exclusive.timeouts) },
    };
    route_registry_mutex.unlock();

    const d = c.PyDict_New() orelse return null;
    for (counts) |f| {
        const v = c.PyLong_FromLong(f.value) orelse {
            c.Py_DecRef(d);
            return null;
        };
        const rc: c_int = if (py.dictSetCStr(d, f.name, v)) 0 else -1;
        c.Py_DecRef(v);
        if (rc != 0) {
            c.Py_DecRef(d);
            return null;
        }
    }
    return d;
}

/// Python-callable: trigger graceful shutdown programmatically.
pub fn server_shutdown(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    shutdown_flag.store(true, .release);
    _ = std.c.write(shutdown_pipe[1], &[_]u8{1}, 1);
    return py.pyNone();
}

// ── run() – start the HTTP server ──

// ── Thread pool for connection handling ─────────────────────────────────────

// ── Capacity detection & self-scaling defaults ──────────────────────────────
//
// Static defaults ("24 workers, 1 reactor") were tuned on a ~12-core laptop.
// On a big machine they leave it idle (24 workers on 512 cores), and on a
// hand-scaled big machine the single reactor/queue becomes the bottleneck. So
// when the operator has NOT pinned a value, the server sizes itself from the
// machine's usable capacity — and workers and reactors scale TOGETHER, so the
// per-shard work queue never has to serve more than WORKERS_PER_REACTOR
// workers. Any explicit HYPER_* override always wins verbatim (clamped only to
// a sane hard ceiling); the equations only fill the unset case.
const DEFAULT_POOL_SIZE = 24; // floor for auto-sizing — never size BELOW the historically-tuned default
const WORKER_AUTO_CEILING: usize = 512; // auto never exceeds this; override to go higher
const WORKER_HARD_MAX: usize = 4096; // clamp for an explicit override (guards a fat-finger)

/// Usable core count. `std.Thread.getCpuCount` reads sched_getaffinity on
/// Linux, so inside a cpuset/cgroup (a container pinned to 4 of 128 cores) it
/// correctly reports 4 — the server scales to what it may actually use, not
/// the host's raw core count.
fn detectCores() usize {
    return std.Thread.getCpuCount() catch DEFAULT_POOL_SIZE;
}

/// Operator budget knob: how much of the detected machine to use. Unset = all
/// cores. A fraction ("0.5") or percent ("50%") scales the core count; a bare
/// integer ("8") is an absolute core budget. Lets one big box be shared
/// without hand-sizing every pool.
fn cpuBudget() usize {
    const cores = detectCores();
    const env_ptr = std.c.getenv("HYPER_CPU_BUDGET") orelse return cores;
    const s = std.mem.sliceTo(env_ptr, 0);
    if (s.len == 0) return cores;
    // '%' → percent of cores; '.' → fraction of cores; else absolute count.
    if (s[s.len - 1] == '%') {
        const pct = std.fmt.parseFloat(f64, s[0 .. s.len - 1]) catch return cores;
        return scaleCores(cores, pct / 100.0);
    }
    if (std.mem.findScalar(u8, s, '.') != null) {
        const frac = std.fmt.parseFloat(f64, s) catch return cores;
        return scaleCores(cores, frac);
    }
    // Absolute core count. Strict digits-only, and a value we cannot use is
    // reported rather than silently collapsing to "all cores" — a budget knob
    // that quietly stops budgeting is how one tenant ends up using a whole box.
    if (!py.isAllAsciiDigits(s)) {
        std.debug.print(
            "⚠️  HYPER_CPU_BUDGET=\"{s}\" is not a count, fraction or percent — ignoring it, using all {d} core(s)\n",
            .{ s, cores },
        );
        return cores;
    }
    const n = std.fmt.parseInt(usize, s, 10) catch return cores;
    return if (n == 0) cores else @min(n, cores);
}

/// Scale `cores` by `frac` (guarded: only finite fractions in (0,1] scale;
/// anything else falls back to all cores). Result floored at 1.
fn scaleCores(cores: usize, frac: f64) usize {
    if (!std.math.isFinite(frac) or frac <= 0 or frac > 1.0) return cores;
    const scaled: usize = @intFromFloat(@ceil(@as(f64, @floatFromInt(cores)) * frac));
    return @max(scaled, 1);
}

/// Auto worker count from the budget: at least the historic default (so small
/// machines are byte-for-byte unchanged), at most WORKER_AUTO_CEILING.
fn autoWorkers(budget: usize) usize {
    return std.math.clamp(budget, DEFAULT_POOL_SIZE, WORKER_AUTO_CEILING);
}

fn getPoolSize() usize {
    // 0 (and an unset/unusable value) = auto-size from the machine's capacity;
    // any positive value is an explicit override, clamped at the hard ceiling.
    const parsed = py.envUnsigned("HYPER_THREAD_POOL_SIZE", 0);
    if (parsed != 0) return @intCast(@min(parsed, @as(u64, WORKER_HARD_MAX)));
    return autoWorkers(cpuBudget());
}

// Zig's default worker thread stack is 16 MB (std.Thread.SpawnConfig).
// That's a safe, conservative default for arbitrary deep call chains
// (nested ORM queries, template includes, serializer recursion) — left
// unchanged unless explicitly overridden. Each pool thread reserves this
// much address space (only touched pages become resident), and with
// long-lived WebSocket connections tying up one thread each, that's a
// real, tunable trade-off: a workload of many lightweight handlers (e.g.
// a pure echo/proxy endpoint with shallow call depth) can safely run a
// smaller stack per thread and reclaim memory; a workload with deep
// synchronous call chains should keep the default. Set via
// HYPER_THREAD_STACK_SIZE (bytes) — mirrors HYPER_THREAD_POOL_SIZE.
const DEFAULT_STACK_SIZE: usize = std.Thread.SpawnConfig.default_stack_size;
const MIN_STACK_SIZE: usize = 256 * 1024; // floor — below this risks overflow for any real Python call chain

fn getStackSize() usize {
    const parsed = py.envUnsigned("HYPER_THREAD_STACK_SIZE", 0);
    if (parsed == 0) return DEFAULT_STACK_SIZE;
    return @max(@as(usize, @intCast(parsed)), MIN_STACK_SIZE);
}

const ConnectionPool = struct {
    queue: Queue,
    threads: []std.Thread = &.{},
    thread_count: usize = 0,

    /// Growable ring buffer for accepted connections.
    /// Starts at 4096 capacity, doubles when full instead of dropping connections.
    const Queue = struct {
        items: []py.NetStream,
        capacity: usize,
        head: usize = 0,
        tail: usize = 0,
        count: usize = 0,
        mutex: py.Mutex = .{},
        not_empty: py.Condition = .{},
        // Workers currently parked in pop() on `not_empty`. Maintained under
        // `mutex`, so pushBatch can wake EXACTLY the number of sleeping workers
        // (never more) — zero futex wakes when all workers are busy.
        waiters: usize = 0,
        // `count - waiters`, republished under `mutex` after every change to
        // either, so a SIBLING shard can read it without the lock: > 0 is work
        // no worker of this queue is free to start, < 0 is a worker parked
        // with nothing to do. Read and written seq_cst — the balancing between
        // shards is a store-then-load handshake on two of these (see
        // `offerSurplus` / `popShared`), which needs a total order.
        surplus: std.atomic.Value(i64) = std.atomic.Value(i64).init(0),
        fn init() Queue {
            const initial_cap: usize = 4096;
            // unreachable: the connection queue is allocated once, before any worker starts and
            // before the listener is armed. A server that cannot allocate its queue has not
            // started serving, so there is no request to answer badly and nothing to unwind -
            // stopping is the only honest outcome.
            const items = allocator.alloc(py.NetStream, initial_cap) catch @panic("OOM: connection queue");
            return .{ .items = items, .capacity = initial_cap };
        }

        /// Enqueue a connection. Returns false if the queue was full AND could
        /// not grow (OOM) — in that case the stream is closed here and the caller
        /// must clean up any per-fd state it staged (e.g. a carry stash) so a
        /// later accept() reusing the fd number can't inherit it.
        fn push(self: *Queue, stream: py.NetStream) bool {
            self.mutex.lockSpinning();
            if (self.count >= self.capacity) {
                self.grow() catch {
                    self.mutex.unlock();
                    // Truly out of memory — drop connection as last resort
                    stream.close();
                    return false;
                };
            }
            self.items[self.tail] = stream;
            self.tail = (self.tail + 1) % self.capacity;
            self.count += 1;
            self.publish();
            const wake = self.waiters > 0;
            self.mutex.unlock();
            // Signalled after the unlock (a waiter re-checks `count` under the
            // lock, so no wakeup is lost) — the woken worker does not run
            // straight into the lock its waker still holds.
            if (wake) self.not_empty.signal();
            return true;
        }

        /// Republish `surplus` from `count` and `waiters`. Caller holds `mutex`.
        inline fn publish(self: *Queue) void {
            // checked: count and waiters are in-memory tallies of connections and threads, far
            // inside an i64.
            self.surplus.store(@as(i64, @intCast(self.count)) - @as(i64, @intCast(self.waiters)), .seq_cst);
        }

        /// Take the head item. Caller holds `mutex` and has seen `count > 0`.
        inline fn takeHead(self: *Queue) py.NetStream {
            const stream = self.items[self.head];
            self.head = (self.head + 1) % self.capacity;
            self.count -= 1;
            self.publish();
            return stream;
        }

        fn pop(self: *Queue) ?py.NetStream {
            self.mutex.lockSpinning();
            defer self.mutex.unlock();
            while (self.count == 0) {
                if (shutdown_flag.load(.acquire)) return null;
                self.waiters += 1;
                self.publish();
                self.not_empty.wait(&self.mutex);
                self.waiters -= 1;
                self.publish();
            }
            return self.takeHead();
        }

        /// Current backlog depth (accepted-but-not-yet-picked-up connections).
        /// Used by the accept loop for load-shedding in threaded mode.
        fn depth(self: *Queue) usize {
            self.mutex.lockSpinning();
            defer self.mutex.unlock();
            return self.count;
        }

        /// Workers counted as parked on this queue (waiting, or scanning the
        /// siblings just before waiting). With `depth`, the answer to "was
        /// work queued here while a worker had nothing to do".
        fn parked(self: *Queue) usize {
            self.mutex.lockSpinning();
            defer self.mutex.unlock();
            return self.waiters;
        }

        /// Non-blocking pop — returns null immediately if empty. Used by the
        /// reactor thread, which must not block on this queue (it also waits on
        /// the reactor for socket readiness).
        fn tryPop(self: *Queue) ?py.NetStream {
            self.mutex.lockSpinning();
            defer self.mutex.unlock();
            if (self.count == 0) return null;
            return self.takeHead();
        }

        /// Push a batch of items under a SINGLE lock and wake up to N waiting
        /// workers. The reactor dispatches a whole kevent batch of readable
        /// connections at once, so this replaces N lock/signal pairs with one —
        /// the work-queue lock was the dominant contention point at high worker
        /// counts (profiled).
        fn pushBatch(self: *Queue, streams: []const py.NetStream) void {
            if (streams.len == 0) return;
            self.mutex.lockSpinning();
            var queued: usize = 0;
            var dropped: usize = 0;
            for (streams) |stream| {
                if (self.count >= self.capacity) {
                    self.grow() catch {
                        dropped += 1;
                        continue;
                    };
                }
                self.items[self.tail] = stream;
                self.tail = (self.tail + 1) % self.capacity;
                self.count += 1;
                queued += 1;
            }
            self.publish();
            // Wake exactly as many sleeping workers as we have new items, capped
            // by the number actually parked in pop(). Under steady load every
            // worker is busy (`waiters == 0`) so this issues ZERO futex wakes —
            // the per-item signal storm is gone. Never a broadcast: no thundering
            // herd of workers waking only to find nothing.
            var to_wake = @min(queued, self.waiters);
            self.mutex.unlock();
            // Signals and closes are syscalls: after the unlock (a waiter
            // re-checks `count` under the lock, so no wakeup is lost).
            while (to_wake > 0) : (to_wake -= 1) self.not_empty.signal();
            if (dropped > 0) {
                // grow() failed part way: the streams past the last one queued
                // are the ones it could not take, in order.
                for (streams[streams.len - dropped ..]) |stream| stream.close();
            }
        }

        /// Move queued work from `src` to `dst` while `src` holds work none of
        /// its own workers is free to start and `dst` has a parked worker with
        /// nothing to do — as many items as both allow — and wake that many of
        /// `dst`'s workers. Both locks are held at once, taken in address
        /// order so two transfers in opposite directions cannot deadlock, so an
        /// item is never in flight outside a queue where a sibling's scan could
        /// miss it. Returns how many items moved (0 when either side changed
        /// since its `surplus` was read).
        fn transfer(src: *Queue, dst: *Queue) usize {
            if (src == dst) return 0;
            const first, const second = if (@intFromPtr(src) < @intFromPtr(dst)) .{ src, dst } else .{ dst, src };
            first.mutex.lockSpinning();
            second.mutex.lockSpinning();
            if (src.count <= src.waiters or dst.waiters <= dst.count) {
                second.mutex.unlock();
                first.mutex.unlock();
                return 0;
            }
            const n = @min(src.count - src.waiters, dst.waiters - dst.count);
            var moved: usize = 0;
            while (moved < n) : (moved += 1) {
                if (dst.count >= dst.capacity) dst.grow() catch break;
                dst.items[dst.tail] = src.items[src.head];
                src.head = (src.head + 1) % src.capacity;
                src.count -= 1;
                dst.tail = (dst.tail + 1) % dst.capacity;
                dst.count += 1;
            }
            src.publish();
            dst.publish();
            second.mutex.unlock();
            first.mutex.unlock();
            var to_wake = moved;
            while (to_wake > 0) : (to_wake -= 1) dst.not_empty.signal();
            return moved;
        }

        /// Wake all waiting workers so they can check shutdown_flag and exit.
        fn wakeAll(self: *Queue) void {
            self.mutex.lock();
            defer self.mutex.unlock();
            self.not_empty.broadcast();
        }

        fn grow(self: *Queue) !void {
            const new_cap = self.capacity * 2;
            const new_items = try allocator.alloc(py.NetStream, new_cap);
            // Linearize ring buffer into new array
            for (0..self.count) |i| {
                new_items[i] = self.items[(self.head + i) % self.capacity];
            }
            allocator.free(self.items);
            self.items = new_items;
            self.head = 0;
            self.tail = self.count;
            self.capacity = new_cap;
        }
    };

    pub const InitError = error{ OutOfMemory, NoWorkersStarted, NoReactorsStarted };

    /// Start the worker pool, and in reactor mode the reactor groups it feeds from.
    ///
    /// The requested worker count is a ceiling, not a promise: with a 16 MB
    /// default stack and a pool size that may be pinned as high as the hard max,
    /// a memory-constrained container hits a spawn failure partway through. That
    /// used to abort the whole process, when serving on the workers that DID
    /// start is the correct outcome. The spawn loop is bounded instead: it stops
    /// at the first failure, records how many actually started, and only fails
    /// when that number is zero (surfaced to Python as an exception, never a
    /// panic). Everything sized per worker — the in-flight cells, the reactor
    /// shard count, the load-shed cap — is then derived from the ACTUAL count,
    /// so a degraded start is internally consistent rather than carrying holes.
    fn init(self: *ConnectionPool) InitError!void {
        const requested = server_config.thread_pool_size;
        const stack_size = server_config.thread_stack_size;
        pool_requested_threads = requested;
        self.queue = Queue.init();

        const threads_buf = std.heap.page_allocator.alloc(std.Thread, requested) catch return error.OutOfMemory;
        errdefer std.heap.page_allocator.free(threads_buf);
        const cells = std.heap.page_allocator.alloc(InflightCell, requested) catch return error.OutOfMemory;
        errdefer std.heap.page_allocator.free(cells);
        for (cells) |*cell| cell.* = .{};

        // Publish the in-flight cells BEFORE any worker starts — each worker
        // writes only its own slot. Trimmed to the actual count below.
        inflight_cells = cells;

        const reactor_mode = httpServerModel() == .reactor;
        // Reactor workers resolve their shard AFTER the shards are created,
        // because the shard count is derived from how many workers start.
        worker_shards_ready.store(false, .release);

        var started: usize = 0;
        while (started < requested) : (started += 1) {
            threads_buf[started] = (if (reactor_mode)
                std.Thread.spawn(.{ .stack_size = stack_size }, workerLoopReactor, .{started})
            else
                std.Thread.spawn(.{ .stack_size = stack_size }, workerLoop, .{ &self.queue, started })) catch break;
        }

        if (started == 0) {
            inflight_cells = &.{};
            pool_started_threads = 0;
            return error.NoWorkersStarted;
        }

        pool_started_threads = started;
        self.thread_count = started;
        self.threads = threads_buf[0..started];
        inflight_cells = cells[0..started];

        if (reactor_mode) {
            // Create the reactor groups (+ their reactor threads) sized from the
            // workers that actually started, then release the barrier so each
            // worker binds to a group's work queue (round-robin): a group's
            // reactor feeds only its own workers via its own queue.
            setupReactorShards(started) catch |err| {
                // The workers are parked on the barrier; the shutdown flag is
                // the only thing that releases them without shards.
                shutdown_flag.store(true, .release);
                for (threads_buf[0..started]) |t| t.join();
                self.threads = &.{};
                self.thread_count = 0;
                pool_started_threads = 0;
                inflight_cells = &.{};
                return err;
            };
            worker_shards_ready.store(true, .release);
        }

        if (started < requested) {
            std.debug.print(
                "⚠️  only {d} of {d} requested worker threads could be started — serving degraded\n",
                .{ started, requested },
            );
        }
    }

    // Each worker creates its own PyThreadState once and reuses it for every
    // request. This replaces PyGILState_Ensure/Release (which re-does a
    // thread-state lookup on every call) with the cheaper AcquireThread path.
    fn workerLoop(queue: *Queue, worker_id: usize) void {
        const tstate = py.PyThreadState_New(py_interp) orelse @panic("PyThreadState_New failed");
        defer {
            py.PyEval_AcquireThread(tstate);
            py.PyThreadState_Clear(tstate);
            py.PyThreadState_DeleteCurrent();
        }

        // Register the server metrics on first worker start. Every worker
        // calls it; one registers, and any that arrive meanwhile wait until
        // the counters are published, so no worker serves uncounted.
        initServerMetrics();
        runWorkerStart(tstate);
        _worker_cell = &inflight_cells[worker_id];

        while (!shutdown_flag.load(.acquire)) {
            const stream = queue.pop() orelse break; // null = shutdown
            // In-flight tracked in THIS worker's own cell — no shared atomic on
            // the hot path. The /metrics gauge is reconciled from the summed
            // cells at most once per second (see maybeReconcileInflightGauge).
            inflightAdd(worker_id, 1);
            handleConnection(stream, tstate);
            inflightAdd(worker_id, -1);
            maybeReconcileInflightGauge();
        }
    }
};

var pool: ConnectionPool = undefined;

// ── Connection-dispatch reactor (HTTP_SERVER_MODEL=reactor — the DEFAULT) ────
//
// Removes the "one worker thread per keep-alive connection" ceiling: IDLE
// keep-alive connections wait in a kqueue/epoll reactor (zero worker threads),
// armed EV_ONESHOT/EPOLLONESHOT; when one becomes readable the kernel disarms
// its filter and the reactor hands the WHOLE connection to a worker for exactly
// ONE request, then the worker re-arms it directly on the shard's poll fd.
// Strict single-owner baton — a disarmed ONESHOT fd is owned by exactly one
// worker until that worker's re-arm call returns, and an armed fd is owned by
// the kernel — so there is no concurrent access to a socket. Registration is a
// thread-safe kevent()/epoll_ctl() issued off the reactor thread (acceptor arms
// new fds, workers re-arm served fds), keeping the reactor thread out of the
// per-request path entirely. The active-request path is the unchanged,
// proven `handleOneRequest`. This is the SAFE default: it holds thousands of
// concurrent connections and degrades gracefully, where the threaded model
// starves connections past THREAD_POOL_SIZE (see the threaded-ceiling note at
// `handleConnection`). 'threaded' is the opt-in max-throughput mode for
// known-bounded connection counts. See docs/design/http-connection-reactor.md.

const HttpModel = enum { threaded, reactor };

fn readHttpServerModel() HttpModel {
    const env_ptr = std.c.getenv("HYPER_HTTP_SERVER_MODEL") orelse return .threaded;
    const v = std.mem.sliceTo(env_ptr, 0);
    if (std.ascii.eqlIgnoreCase(v, "reactor")) return .reactor;
    return .threaded;
}

/// The model the running server is using — resolved once, read everywhere.
inline fn httpServerModel() HttpModel {
    return server_config.http_server_model;
}

// SHARDED reactor GROUPS: R independent (reactor + work-queue + worker subset)
// groups. A connection is homed on a group by fd (fd % R) for its whole life:
// that group's reactor watches it and dispatches its requests onto that group's
// work queue, drained by that group's workers — no global shared queue, so
// dispatch parallelizes across groups. Only when groups are out of balance does
// a request move to a sibling's queue (see "Balancing work between shards").
//
// Registration is done DIRECTLY on the shard's poll fd via thread-safe
// kevent()/epoll_ctl(): the acceptor arms a new connection (addOneshotRead) and
// each worker re-arms the connection it just served (rearmOneshotRead). No
// register queue, no self-pipe wake per request, and the reactor thread is out
// of the re-arm path entirely. The single-owner-per-fd invariant still holds:
// a ONESHOT fd is disarmed the instant its event fires, so it is owned by the
// one worker draining it until that worker's re-arm call returns.
const Shard = struct {
    reactor: reactor_mod.Reactor,
    // Readable connections dispatched by this group's reactor to its workers.
    work: ConnectionPool.Queue,
    // Carry-over stash for fairness requeues (see the carry-stash section):
    // fd → buffered-bytes copy. Shard-local because a fd is pinned to its
    // shard for the connection's whole life, so no cross-shard lookup can
    // ever be needed — and a single global map would put one mutex on EVERY
    // request dispatch across all workers. `carry_count` mirrors the map's
    // size so the (overwhelmingly common) empty case is a single shared
    // atomic read with no lock and no cache-line invalidation traffic.
    carry_mutex: py.Mutex = .{},
    carry_map: std.AutoHashMapUnmanaged(std.posix.fd_t, []u8) = .{},
    carry_count: std.atomic.Value(usize) = std.atomic.Value(usize).init(0),
    // A parked request's body so far, for a body too large for the connection
    // buffer (see the body-stash section). Guarded by carry_mutex; the count
    // keeps the empty case one atomic read, as for the carry map.
    body_map: std.AutoHashMapUnmanaged(std.posix.fd_t, BodyStash) = .{},
    body_count: std.atomic.Value(usize) = std.atomic.Value(usize).init(0),
    // Reactor-thread-only: monotonic ms of the last idle sweep.
    last_sweep_ms: i64 = 0,
};

// Monotonic milliseconds — used for the idle sweep so a wall-clock adjustment
// can't make a connection look spuriously idle (or immortal).
fn nowMonoMs() i64 {
    var ts: std.c.timespec = undefined;
    _ = std.c.clock_gettime(std.c.CLOCK.MONOTONIC, &ts);
    return @as(i64, @intCast(ts.sec)) * 1000 + @divTrunc(@as(i64, @intCast(ts.nsec)), std.time.ns_per_ms);
}

// ── Idle-reaping registry (lock-free, fd-indexed) ───────────────────────────
// A connection is PARKED when it is armed ONESHOT on its shard's reactor and
// owned by nobody; `parked_at[fd]` then holds the monotonic ms of its last
// activity, and 0 means "not parked" (worker-owned, closed, or never seen). The
// entry is written BEFORE the arm/re-arm — so a connection that becomes readable
// immediately can't be dispatched-then-lost — and cleared the instant the
// reactor dispatches it, which is what keeps the sweep from ever closing an fd a
// worker holds.
//
// This was a per-shard `AutoHashMapUnmanaged` behind a mutex. That mutex sat on
// the ACCEPT path (once per new connection), on every worker re-arm (once per
// request) and on every reactor dispatch batch — one lock shared by the
// acceptor, the reactor thread and every worker in the shard. The acceptor is a
// single thread that must place an entire connection burst before the kernel
// listen queue overflows, so making it queue behind W workers' per-request
// traffic turned a scaling knob into a correctness cliff: overflowed
// connections are dropped by the kernel with no error visible to either side.
//
// fds are small dense integers, so a flat array indexed by fd is both smaller
// and faster than a hash map and needs no lock at all: mark/unmark are single
// atomic stores and the sweep claims an entry with a compare-exchange.
var parked_at: []std.atomic.Value(i64) = &.{};
// One past the highest fd ever parked — bounds the sweep scan so a table sized
// for RLIMIT_NOFILE costs nothing when only a few hundred fds are in use.
var parked_high_water = std.atomic.Value(usize).init(0);

/// Size the fd-indexed parked table from RLIMIT_NOFILE. Called once at reactor
/// setup (startup, single-threaded). An fd beyond the table simply isn't
/// idle-tracked — only reachable if the fd limit is raised after startup.
fn initParkedTable() void {
    const n = py.fdTableCapacity();
    // unreachable: the parked table is allocated once at startup, before any connection exists.
    // A server that cannot allocate it has not started serving.
    const table = std.heap.page_allocator.alloc(std.atomic.Value(i64), n) catch @panic("reactor: parked table alloc");
    for (table) |*slot| slot.* = std.atomic.Value(i64).init(0);
    parked_at = table;
    // unreachable: the served table is allocated once at startup, before any connection exists.
    // A server that cannot allocate it has not started serving.
    const served = std.heap.page_allocator.alloc(std.atomic.Value(u32), n) catch @panic("reactor: served table alloc");
    for (served) |*slot| slot.* = std.atomic.Value(u32).init(0);
    served_n = served;
}

// Completed responses per fd, reset when the fd is (re-)accepted. Paired with
// `parked_at` it answers the only question a rps/latency number can't: is a
// connection the client considers live actually being SERVED? A connection that
// is parked (armed on the reactor, so the server is waiting on the client) but
// has never completed a response is one the reactor is not delivering readiness
// for — invisible in throughput, invisible as an error, and the exact shape of a
// starved keep-alive set. Summarised into bounded gauges once per sweep tick, so
// nothing per-fd ever reaches the metric registry.
var served_n: []std.atomic.Value(u32) = &.{};

inline fn noteServed(fd: std.posix.fd_t) void {
    // checked: fd is a descriptor this process accepted, so it is a small non-negative integer;
    // the next line returns when the index is past the table's own length.
    const i: usize = @intCast(fd);
    if (i >= served_n.len) return;
    _ = served_n[i].fetchAdd(1, .monotonic);
}

inline fn resetServed(fd: std.posix.fd_t) void {
    // checked: fd is a descriptor this process accepted, so it is a small non-negative integer;
    // the next line returns when the index is past the table's own length.
    const i: usize = @intCast(fd);
    if (i >= served_n.len) return;
    served_n[i].store(0, .monotonic);
}

/// Record `fd` as parked with a fresh activity timestamp. Called before
/// arming/re-arming so the sweep can find it. Sequentially consistent: a worker
/// re-arming checks the shutdown flag after it, and `shutParkedConnections`
/// sets the flag before it scans, so one always sees the other.
fn markParked(fd: std.posix.fd_t) void {
    // checked: fd is a descriptor this process accepted, so it is a small non-negative integer;
    // the next line returns when the index is past the table's own length.
    const i: usize = @intCast(fd);
    if (i >= parked_at.len) return;
    parked_at[i].store(nowMonoMs(), .seq_cst);
    var hw = parked_high_water.load(.monotonic);
    while (hw <= i) {
        hw = parked_high_water.cmpxchgWeak(hw, i + 1, .monotonic, .monotonic) orelse break;
    }
}

/// Drop `fd` from the parked registry (arm failed, dispatched, or closed).
/// For the reactor thread and the acceptor, both stopped before a shutdown
/// claims a parked entry; a worker uses `releaseParked`.
fn unmarkParked(fd: std.posix.fd_t) void {
    // checked: fd is a descriptor this process accepted, so it is a small non-negative integer;
    // the next line returns when the index is past the table's own length.
    const i: usize = @intCast(fd);
    if (i >= parked_at.len) return;
    parked_at[i].store(0, .release);
}

/// A parked entry the shutdown holds while it shuts the connection (one
/// shutdown(2) call); activity stamps are monotonic milliseconds, above 0.
const PARKED_CLAIMED: i64 = -1;

/// Take `fd` out of the parked registry from a worker, first waiting out a
/// shutdown that holds the entry, so the worker closes the fd only once the
/// shutdown is done with it (the number is never closed and reused under it).
fn releaseParked(fd: std.posix.fd_t) void {
    // checked: fd is a descriptor this process accepted, so it is a small non-negative integer;
    // the next line returns when the index is past the table's own length.
    const i: usize = @intCast(fd);
    if (i >= parked_at.len) return;
    var seen = parked_at[i].load(.acquire);
    while (true) {
        if (seen == PARKED_CLAIMED) {
            std.atomic.spinLoopHint();
            seen = parked_at[i].load(.acquire);
            continue;
        }
        seen = parked_at[i].cmpxchgWeak(seen, 0, .acq_rel, .acquire) orelse return;
    }
}

/// Reactor model: end every idle keep-alive connection when the shutdown
/// begins. Parked connections are not in flight, so they never held the drain,
/// but they stayed open through it: a client that sent its next request was
/// left waiting for an answer no one would give (the reactor threads are
/// joined first, so nothing parked is dispatched again) until the drain ended.
/// Each parked connection is shut both ways now -- the client reads
/// end-of-stream at once -- and closed with the registry after the drain.
///
/// No request is cut: a parked connection is owned by no worker, and with the
/// reactors stopped none of its bytes would ever be read. The fd is shut, not
/// closed, so its number cannot be reused while a worker that re-armed it is
/// still about to (see `releaseParked` for one that closes it itself).
/// Called after the reactor threads are joined. Returns how many.
fn shutParkedConnections() usize {
    // Sequentially consistent, paired with markParked's store and the worker's
    // shutdown check after it: a worker parking a connection now either sees
    // the flag (and closes it itself) or is seen here.
    shutdown_flag.store(true, .seq_cst);
    const scan_end = @min(parked_high_water.load(.seq_cst), parked_at.len);
    var shut: usize = 0;
    for (parked_at[0..scan_end], 0..) |*slot, fd| {
        const stamp = slot.load(.seq_cst);
        if (stamp <= 0) continue;
        if (slot.cmpxchgStrong(stamp, PARKED_CLAIMED, .seq_cst, .seq_cst) != null) continue;
        // checked: fd indexes the parked table, whose length is clamped to 1 << 20 where it is
        // allocated - far inside a descriptor's type.
        _ = std.c.shutdown(@intCast(fd), std.c.SHUT.RDWR);
        // Still parked: the registry closes it after the drain.
        slot.store(stamp, .release);
        shut += 1;
    }
    return shut;
}

// Per-shard census cells. Each reactor thread writes only its own cell during
// its sweep tick; the gauges are published as the sum, so N reactors don't
// overwrite each other's view. Sized to the shard-count ceiling so the cells are
// a fixed array with no allocation and no lock.
const CensusCell = struct {
    parked: std.atomic.Value(i64) = std.atomic.Value(i64).init(0),
    unserved: std.atomic.Value(i64) = std.atomic.Value(i64).init(0),
    queued: std.atomic.Value(i64) = std.atomic.Value(i64).init(0),
    // Pad to a cache line: adjacent cells are written by different reactor
    // threads once per tick, and false sharing here would be free contention.
    // bounded: padding to a cache line, a compile-time size; nothing is written into it.
    _pad: [40]u8 = undefined,
};

// bounded: one cell per reactor shard, and the shard count is clamped to MAX_REACTOR_COUNT
// where it is chosen.
var census_cells: [MAX_REACTOR_COUNT]CensusCell = @splat(.{});

// Per-shard placement counters: where connections were armed, how many
// requests each reactor dispatched, and how many of the shard's workers have
// ever taken work. Together they answer "was queued work waiting beside a
// worker that never ran?" — the question a total throughput number hides. Each
// counter has one writer on its hot path (the acceptor for `placed`, the
// shard's reactor thread for `dispatched`), so those are plain load+store on a
// line of their own; `workers_reached` is written once per worker lifetime.
const ShardStats = struct {
    placed: std.atomic.Value(u64) align(CACHE_LINE) = std.atomic.Value(u64).init(0),
    dispatched: std.atomic.Value(u64) align(CACHE_LINE) = std.atomic.Value(u64).init(0),
    workers_reached: std.atomic.Value(u64) align(CACHE_LINE) = std.atomic.Value(u64).init(0),
    // Requests moved between shards' queues by `offerSurplus`/`popShared`.
    // Written only when shards are out of balance, never on the balanced path.
    moved_in: std.atomic.Value(u64) = std.atomic.Value(u64).init(0),
    moved_out: std.atomic.Value(u64) = std.atomic.Value(u64).init(0),
};

// bounded: one cell per reactor shard, and the shard count is clamped to MAX_REACTOR_COUNT
// where it is chosen.
var shard_stats: [MAX_REACTOR_COUNT]ShardStats = @splat(.{});

/// Single-writer bump: the caller is the only thread that writes this counter.
inline fn bumpOwned(counter: *std.atomic.Value(u64), n: u64) void {
    counter.store(counter.load(.monotonic) +% n, .monotonic);
}

/// Workers bound to shard `s` when `workers` workers are spread round-robin
/// over `nshards` shards (`worker_id % nshards`).
fn workersOnShard(s: usize, workers: usize, nshards: usize) usize {
    return workers / nshards + @intFromBool(s < workers % nshards);
}

/// Recompute this shard's slice of the connection census and publish the summed
/// gauges. Runs on the reactor thread once per sweep tick (default 1 s) over the
/// fds this shard owns — the scan is already bounded by the sweep's high-water
/// mark, so this rides along on a walk the sweep does anyway.
fn censusParked(shard_index: usize, nshards: usize, scan_end: usize) void {
    var parked: i64 = 0;
    var unserved: i64 = 0;
    var i: usize = shard_index;
    while (i < scan_end) : (i += nshards) {
        if (parked_at[i].load(.monotonic) == 0) continue;
        parked += 1;
        if (i < served_n.len and served_n[i].load(.monotonic) == 0) unserved += 1;
    }
    const cell = &census_cells[shard_index];
    cell.parked.store(parked, .monotonic);
    cell.unserved.store(unserved, .monotonic);
    // checked: a queue depth is a non-negative count of items this process is holding in
    // memory.
    cell.queued.store(@intCast(shards[shard_index].work.depth()), .monotonic);

    var tot_parked: i64 = 0;
    var tot_unserved: i64 = 0;
    var tot_queued: i64 = 0;
    for (census_cells[0..nshards]) |*c2| {
        tot_parked += c2.parked.load(.monotonic);
        tot_unserved += c2.unserved.load(.monotonic);
        tot_queued += c2.queued.load(.monotonic);
    }
    if (loadGauge(&_srv_parked_gauge)) |g| g.set(tot_parked);
    if (loadGauge(&_srv_parked_unserved_gauge)) |g| g.set(tot_unserved);
    if (loadGauge(&_srv_queue_depth_gauge)) |g| g.set(tot_queued);
}

/// Close connections parked idle longer than `timeout_ms`. Runs on the reactor
/// thread off its wait() tick, over the fds this shard owns (fd-pinned by
/// `shardFor`). An entry is claimed with a compare-exchange against the exact
/// timestamp that was read, so a connection dispatched or re-armed in the
/// meantime (value changed to 0 or to a newer stamp) is never reaped out from
/// under its owner — strictly tighter than the old lock, which only held across
/// the scan. Bounded per call; any overflow is caught by the next sweep.
fn sweepIdle(shard: *Shard, shard_index: usize, timeout_ms: u64) void {
    // bounded: timeout_ms is the settings-derived idle timeout, clamped to
    // MAX_IDLE_TIMEOUT_MS by resolveIdleTimeoutMs before it reaches here, so it
    // is far inside an i64.
    const cutoff = nowMonoMs() - @as(i64, @intCast(timeout_ms));
    const nshards = shards.len;
    const scan_end = @min(parked_high_water.load(.monotonic), parked_at.len);
    // checked: the sweep loop below breaks when rn reaches this array's own length, so a sweep
    // that finds more than 256 idle connections reaps 256 of them this tick and the rest on the
    // next.
    var reap: [256]std.posix.fd_t = undefined;
    var rn: usize = 0;
    var i: usize = shard_index;
    while (i < scan_end) : (i += nshards) {
        const stamp = parked_at[i].load(.acquire);
        if (stamp <= 0 or stamp > cutoff) continue;
        if (parked_at[i].cmpxchgStrong(stamp, 0, .acq_rel, .monotonic) != null) continue;
        // checked: i indexes the parked table, whose length is clamped to 1 << 20 where it is
        // allocated - far inside a descriptor's type - and rn is bounded by the break two lines
        // below.
        reap[rn] = @intCast(i);
        rn += 1;
        if (rn == reap.len) break;
    }

    censusParked(shard_index, nshards, scan_end);

    for (reap[0..rn]) |fd| {
        // Unregister from the reactor BEFORE close so the fd number can't be
        // reused by a concurrent accept() while a filter still references it.
        shard.reactor.remove(fd);
        // A connection parked mid-request holds a stash; drop it before the fd
        // number can be handed to a new connection.
        dropStashes(fd);
        (py.NetStream{ .handle = fd }).close();
        _ = idle_reaped_total.fetchAdd(1, .monotonic);
        if (loadCounter(&_srv_idle_reaped_counter)) |ctr| ctr.inc(1);
    }
}

var shards: []Shard = &.{};
var reactor_threads: []std.Thread = &.{};
/// The FULL allocations `shards` / `reactor_threads` are trimmed views of. Both
/// slices above are narrowed to the groups that actually came up, and
/// `page_allocator.free` needs the original buffer, not the trimmed view — so
/// the buffers are kept here to be released when a later start replaces them.
var shard_alloc: []Shard = &.{};
var reactor_thread_alloc: []std.Thread = &.{};

// Reactor/shard count scales WITH the worker count. Each reactor owns one
// shard = one work queue, and workers bind round-robin across shards, so this
// bounds how many workers convoy on any single queue mutex. One reactor
// dispatches fine for a modest worker set (a single reactor core is not the
// bottleneck there — the historic finding), but once workers exceed
// WORKERS_PER_REACTOR the single queue's lock/cache-line contention is what
// collapses throughput at high core counts. Sharding at exactly that knee
// keeps small machines on the old 1-reactor path (workers ≤ 32 → 1 reactor,
// byte-for-byte unchanged) while a big machine gets one queue per ~32 workers.
// WORKERS_PER_REACTOR sits at the observed single-queue knee and is the
// primary knob the matrix benchmark calibrates.
const MAX_REACTOR_COUNT: usize = 64;
const WORKERS_PER_REACTOR: usize = 32;

/// Auto reactor/shard count for `workers`: one queue per WORKERS_PER_REACTOR
/// workers, at least 1, capped at MAX_REACTOR_COUNT.
fn autoReactors(workers: usize) usize {
    return std.math.clamp(workers / WORKERS_PER_REACTOR, 1, MAX_REACTOR_COUNT);
}

/// The configured group count (0 = auto), read once by resolveServerConfig.
fn getConfiguredReactorCount() usize {
    const p = py.envUnsigned("HYPER_HTTP_REACTOR_COUNT", 0);
    if (p == 0) return 0;
    return @intCast(@min(p, @as(u64, MAX_REACTOR_COUNT)));
}

fn getReactorCount(workers: usize) usize {
    if (server_config.reactor_count > 0) return server_config.reactor_count;
    return autoReactors(workers);
}

// ── Load-shedding (threaded mode) ───────────────────────────────────────────
// When all THREAD_POOL_SIZE workers are pinned to keep-alive connections, more
// connections queue unserved. Instead of accept-and-starve (a "fairness collapse"
// where the excess get one response then hang — see the threaded-ceiling note),
// once the accept backlog exceeds this cap we fail new connections FAST with
// 503 Service Unavailable + Connection: close. The client gets a clear
// retry/failover signal instead of a hung request — the threaded mode "expands
// gracefully to capacity, then sheds cleanly" rather than exploding at the margin.
// Cap defaults to THREAD_POOL_SIZE × 8; set HYPER_HTTP_MAX_PENDING=0 to disable
// (unbounded queue), or to a specific backlog size. Reactor mode never sheds.
const DEFAULT_MAX_PENDING_FACTOR: usize = 8;
var shed_total = std.atomic.Value(u64).init(0);

// How many connections the acceptor pulls off the kernel queue before pausing to
// set them up. Large enough that a normal connection storm is drained in one or
// two passes, small enough to stay a stack array and to bound how long a
// freshly-accepted connection waits for its reactor registration.
const ACCEPT_BATCH: usize = 512;

fn getMaxPending(thread_count: usize) usize {
    // 0 is a legal explicit value here (disable shedding), so the default must
    // come from the absence of the variable, not from a zero reading — which is
    // why resolveServerConfig records the absence separately.
    if (!server_config.max_pending_set) return thread_count * DEFAULT_MAX_PENDING_FACTOR;
    return server_config.max_pending;
}

/// Allocate the reactor groups and spawn one reactor thread per group. Called
/// from pool.init in reactor mode (startup — allocation failure panics).
/// Create the reactor groups for `workers` worker threads.
///
/// Bounded like the worker spawn: a kqueue/epoll or thread-spawn failure part
/// way through trims the shard array to the groups that are fully live instead
/// of aborting the process, and only a total failure (zero groups) is an error.
/// `shards` is left sized to exactly the groups that have a running reactor, so
/// no connection is ever armed on a group nothing is polling.
fn setupReactorShards(workers: usize) ConnectionPool.InitError!void {
    const rc = getReactorCount(workers);
    initParkedTable();

    // An in-process restart (server_run after a shutdown) re-enters here. The
    // shutdown path deliberately leaves `shards` valid for the whole serving
    // lifetime — a worker finishing its last request may still index it — so
    // this, the point where a new set is about to take over, is where the
    // previous groups' memory is released. Their reactor threads were joined
    // during shutdown, and their reactors closed once the workers were joined;
    // a shutdown whose drain timed out left them open, so close them here
    // (deinit is once-only).
    for (shards) |*s| s.reactor.deinit();
    if (shard_alloc.len != 0) {
        std.heap.page_allocator.free(shard_alloc);
        shard_alloc = &.{};
        shards = &.{};
    }
    if (reactor_thread_alloc.len != 0) {
        std.heap.page_allocator.free(reactor_thread_alloc);
        reactor_thread_alloc = &.{};
        reactor_threads = &.{};
    }

    // A restart starts its placement counters from zero, like its shards.
    for (&shard_stats) |*st| st.* = .{};

    const shard_buf = std.heap.page_allocator.alloc(Shard, rc) catch return error.OutOfMemory;
    errdefer std.heap.page_allocator.free(shard_buf);
    const thread_buf = std.heap.page_allocator.alloc(std.Thread, rc) catch return error.OutOfMemory;
    errdefer std.heap.page_allocator.free(thread_buf);

    var ready: usize = 0;
    while (ready < rc) : (ready += 1) {
        shard_buf[ready] = .{
            .reactor = reactor_mod.Reactor.init() catch break,
            .work = ConnectionPool.Queue.init(),
        };
    }
    if (ready == 0) return error.NoReactorsStarted;

    // Publish before spawning: reactorLoop(i) indexes `shards`.
    shards = shard_buf[0..ready];

    var spawned: usize = 0;
    while (spawned < ready) : (spawned += 1) {
        thread_buf[spawned] = std.Thread.spawn(.{ .stack_size = server_config.thread_stack_size }, reactorLoop, .{spawned}) catch break;
    }
    if (spawned == 0) {
        for (shard_buf[0..ready]) |*s| s.reactor.deinit();
        shards = &.{};
        return error.NoReactorsStarted;
    }
    // Drop any group whose reactor thread never started — nothing may be armed
    // on a group with no thread polling it.
    if (spawned < ready) {
        for (shard_buf[spawned..ready]) |*s| s.reactor.deinit();
        std.debug.print(
            "⚠️  only {d} of {d} reactor groups could be started — serving degraded\n",
            .{ spawned, ready },
        );
    }
    shards = shard_buf[0..spawned];
    reactor_threads = thread_buf[0..spawned];
    // Remember the full buffers so a later start can free exactly what was
    // allocated (the slices above are trimmed views).
    shard_alloc = shard_buf;
    reactor_thread_alloc = thread_buf;
}

/// Index of the shard that owns `fd` (fd-pinned for the connection's whole life).
inline fn shardIndexFor(fd: std.posix.fd_t) usize {
    // checked: fd is a descriptor this process accepted, a small non-negative integer, and the
    // modulo puts the result inside the shard array.
    return @as(usize, @intCast(fd)) % shards.len;
}

/// Return the shard that owns `fd` (fd-pinned for the connection's whole life).
inline fn shardFor(fd: std.posix.fd_t) *Shard {
    return &shards[shardIndexFor(fd)];
}

// ── Balancing work between shards ───────────────────────────────────────────
//
// A connection's HOME shard is `fd % shards`: its reactor registration, its
// carry stash and the idle sweep that may reap it all live there for the
// connection's whole life, and every request it sends is dispatched onto the
// home queue first. That is the whole placement rule on balanced load — no
// request crosses a shard, and no shard's lock is touched by another shard.
//
// A descriptor number says nothing about load, though. A shard whose home
// connections hold more long requests than it has workers (SSE, streaming, a
// slow upstream, a burst whose descriptors happened to fall on its residue)
// would queue them behind its busy workers while another shard's workers sat
// parked with nothing to do, for as long as the handlers held. Two moves close
// that, and both run only when shards are out of balance:
//
//   * `offerSurplus` — after work lands on a queue (a reactor's dispatch, a
//     fairness requeue), anything its own workers cannot start at once
//     (`surplus > 0`) is transferred to a sibling queue with a parked worker
//     (`surplus < 0`).
//   * `popShared` — a worker whose own queue is empty counts itself parked
//     FIRST, then pulls from any sibling holding work its own workers cannot
//     start, and only then sleeps.
//
// Each side publishes its own `surplus` and then reads the other's, both
// seq_cst, so for any dispatcher/worker pair at least one sees the other: a
// request is never left queued behind busy workers while a worker elsewhere is
// asleep on an empty queue. `transfer` holds both queue locks while it moves
// items, so nothing is ever in flight outside a queue where a scan could miss
// it. On uniform saturation no queue has a parked worker and on light load no
// queue has surplus, so neither move takes a sibling's lock: the contention
// bound the shards exist for (WORKERS_PER_REACTOR per queue lock) holds.

/// Offer the work `groups[home]` holds beyond its free workers to siblings that
/// have a parked worker. Returns how many requests moved.
fn offerSurplus(comptime G: type, groups: []G, home: usize) usize {
    const n = groups.len;
    if (n <= 1) return 0;
    const src = &groups[home].work;
    var moved: usize = 0;
    var k: usize = 1;
    while (k < n) : (k += 1) {
        if (src.surplus.load(.seq_cst) <= 0) break;
        const j = (home + k) % n;
        if (groups[j].work.surplus.load(.seq_cst) >= 0) continue;
        const m = ConnectionPool.Queue.transfer(src, &groups[j].work);
        noteMoved(home, j, m);
        moved += m;
    }
    return moved;
}

/// Pull into `groups[home]` — which has a worker counted as parked — work that
/// a sibling's own workers cannot start. Returns how many requests moved.
fn pullSurplus(comptime G: type, groups: []G, home: usize) usize {
    const n = groups.len;
    if (n <= 1) return 0;
    const dst = &groups[home].work;
    var moved: usize = 0;
    var k: usize = 1;
    while (k < n) : (k += 1) {
        if (dst.surplus.load(.seq_cst) >= 0) break;
        const j = (home + k) % n;
        if (groups[j].work.surplus.load(.seq_cst) <= 0) continue;
        const m = ConnectionPool.Queue.transfer(&groups[j].work, dst);
        noteMoved(j, home, m);
        moved += m;
    }
    return moved;
}

inline fn noteMoved(from: usize, to: usize, m: usize) void {
    if (m == 0) return;
    // bounded: `from` and `to` index a shard array whose length is clamped to
    // MAX_REACTOR_COUNT, the length of shard_stats.
    _ = shard_stats[from].moved_out.fetchAdd(m, .monotonic);
    _ = shard_stats[to].moved_in.fetchAdd(m, .monotonic);
}

/// A reactor-mode worker's pop: its own queue first; when that is empty, pull
/// what a sibling cannot start before sleeping. Null on shutdown.
fn popShared(comptime G: type, groups: []G, home: usize) ?py.NetStream {
    const q = &groups[home].work;
    q.mutex.lockSpinning();
    defer q.mutex.unlock();
    while (q.count == 0) {
        if (shutdown_flag.load(.acquire)) return null;
        // Count this worker parked BEFORE looking at the siblings: a dispatcher
        // that queued work it cannot start and then scans sees this queue's
        // surplus go negative, or this scan sees its surplus — never neither.
        q.waiters += 1;
        q.publish();
        if (groups.len > 1) {
            q.mutex.unlock();
            _ = pullSurplus(G, groups, home);
            q.mutex.lockSpinning();
        }
        if (q.count == 0 and !shutdown_flag.load(.acquire)) q.not_empty.wait(&q.mutex);
        q.waiters -= 1;
        q.publish();
    }
    return q.takeHead();
}

// Bound how long a blocking writev to a client may stall a worker (or, on the
// shed path, the accept thread). Without SO_SNDTIMEO a zero-window / slow-reading
// client can pin the writing thread indefinitely. Default 30s, override via
// HYPER_SEND_TIMEOUT_MS (0 = leave the kernel default / unbounded).
const DEFAULT_SEND_TIMEOUT_MS: u64 = 30_000;

fn getSendTimeoutMs() u64 {
    const parsed = py.envUnsigned("HYPER_SEND_TIMEOUT_MS", DEFAULT_SEND_TIMEOUT_MS);
    // Clamp so the timeval @intCast in setSendTimeout can't overflow (see
    // MAX_IDLE_TIMEOUT_MS). 0 stays 0 (leave kernel default).
    return if (parsed == 0) 0 else @min(parsed, MAX_IDLE_TIMEOUT_MS);
}

/// `struct linger` — the same two ints on darwin and Linux.
const Linger = extern struct { l_onoff: c_int, l_linger: c_int };

/// Make the next close() of `handle` abortive (SO_LINGER on, 0 s): the kernel
/// discards the connection with a RST instead of an orderly FIN, so this side
/// keeps NO state for it — no FIN_WAIT, no TIME_WAIT on the listening port.
/// For the load-shed answer only: the server closes a connection it never
/// read from, at the client's connection rate, and an orderly close there
/// leaves one server-side TIME_WAIT per shed connection — state a later
/// client reusing that address pair then depends on the OS to step over
/// (on darwin a SYN on such a pair is dropped unless its timestamp is newer,
/// and the client's connect() waits out the TIME_WAIT). Bytes already written
/// went out first: the RST follows them in order, and a reader still reads
/// them. Best-effort, direct libc for the same reason as setSendTimeout.
fn abortOnClose(handle: std.posix.fd_t) void {
    const lg = Linger{ .l_onoff = 1, .l_linger = 0 };
    _ = std.c.setsockopt(handle, @as(c_int, std.posix.SOL.SOCKET), @as(c_int, std.posix.SO.LINGER), std.mem.asBytes(&lg), @sizeOf(Linger));
}

/// Set SO_SNDTIMEO on `handle` to `ms` milliseconds (no-op when ms == 0).
fn setSendTimeout(handle: std.posix.fd_t, ms: u64) void {
    if (ms == 0) return;
    const tv = std.posix.timeval{
        // bounded: ms is a settings-derived timeout already clamped to
        // MAX_IDLE_TIMEOUT_MS by its resolver, so the seconds fit a time_t and
        // the microseconds are 0..999_000 by construction.
        .sec = @intCast(ms / 1000),
        .usec = @intCast((ms % 1000) * 1000), // bounded: 0..999_000
    };
    // Direct libc call, NOT std.posix.setsockopt: same reason as
    // py.setTcpNoDelay — the wrapper asserts `unreachable` on EBADF/ENOTSOCK/
    // EINVAL, which a peer that closed this connection produces, panicking the
    // server thread under ReleaseSafe (silent UB under ReleaseFast). Setting a
    // send timeout is best-effort; ignore the result.
    _ = std.c.setsockopt(handle, @as(c_int, std.posix.SOL.SOCKET), @as(c_int, std.posix.SO.SNDTIMEO), std.mem.asBytes(&tv), @sizeOf(std.posix.timeval));
}

// Idle-connection reaping. SO_RCVTIMEO only fires on an IN-PROGRESS blocking
// read, so a connection parked on the reactor (armed ONESHOT, waiting for
// readability) that has sent ZERO bytes never trips it and would hold an fd
// forever. The reactor's periodic sweep (sweepIdle) closes parked connections
// idle beyond this bound; the SAME value drives the SO_RCVTIMEO slowloris guard
// in both modes so threaded and reactor agree on when a silent client is dropped.
// Default 30s; HYPER_IDLE_TIMEOUT_MS overrides with a positive number of ms,
// or `none` -- the platform's one spelling of no limit -- which disables idle
// reaping AND leaves RCVTIMEO unset, so connections may then idle unbounded.
// 0 is refused: it used to mean no limit, and a limit removed by a number that
// reads like the tightest possible bound is the kind of typo nobody notices.
const DEFAULT_IDLE_TIMEOUT_MS: u64 = 30_000;
// Clamp ceiling (7 days). Keeps every downstream cast to i64 (sweep cutoff) and
// to timeval.sec/usec well within range — an out-of-range env value would make
// those @intCasts undefined behavior under ReleaseFast, so bound at the source.
const MAX_IDLE_TIMEOUT_MS: u64 = 7 * 24 * 60 * 60 * 1000;

fn getIdleTimeoutMs() ?u64 {
    return resolveIdleTimeoutMs(std.c.getenv("HYPER_IDLE_TIMEOUT_MS"));
}

/// The idle timeout one environment value asks for: null (no limit) for
/// `none`, the clamped number for a positive one, and the default -- with a
/// startup warning -- for 0 or anything that is not a plain number. The
/// settings bridge refuses 0 before it gets here; this is the backstop for a
/// process started without it.
fn resolveIdleTimeoutMs(env_ptr: ?[*:0]const u8) ?u64 {
    const ptr = env_ptr orelse return DEFAULT_IDLE_TIMEOUT_MS;
    const raw = std.mem.sliceTo(ptr, 0);
    if (std.mem.eql(u8, raw, "none")) return null;
    const parsed: u64 = if (py.isAllAsciiDigits(raw)) std.fmt.parseInt(u64, raw, 10) catch MAX_IDLE_TIMEOUT_MS else {
        std.debug.print(
            "⚠️  HYPER_IDLE_TIMEOUT_MS=\"{s}\" is neither a plain decimal number nor `none` — ignoring it, using {d}\n",
            .{ raw, DEFAULT_IDLE_TIMEOUT_MS },
        );
        return DEFAULT_IDLE_TIMEOUT_MS;
    };
    if (parsed == 0) {
        std.debug.print(
            "⚠️  HYPER_IDLE_TIMEOUT_MS=0 is refused (`none` is no limit) — using {d}\n",
            .{DEFAULT_IDLE_TIMEOUT_MS},
        );
        return DEFAULT_IDLE_TIMEOUT_MS;
    }
    return @min(parsed, MAX_IDLE_TIMEOUT_MS);
}

/// Set SO_RCVTIMEO on `handle` to `ms` milliseconds (no-op for no limit).
fn setRecvTimeout(handle: std.posix.fd_t, limit_ms: ?u64) void {
    const ms = limit_ms orelse return;
    const tv = std.posix.timeval{
        // bounded: ms is a settings-derived timeout already clamped to
        // MAX_IDLE_TIMEOUT_MS by its resolver, so the seconds fit a time_t and
        // the microseconds are 0..999_000 by construction.
        .sec = @intCast(ms / 1000),
        .usec = @intCast((ms % 1000) * 1000), // bounded: 0..999_000
    };
    // Direct libc call (see setSendTimeout): std.posix.setsockopt asserts
    // `unreachable` on EBADF/ENOTSOCK/EINVAL from a peer-closed socket, which
    // panics the server thread under ReleaseSafe. Best-effort; ignore result.
    _ = std.c.setsockopt(handle, @as(c_int, std.posix.SOL.SOCKET), @as(c_int, std.posix.SO.RCVTIMEO), std.mem.asBytes(&tv), @sizeOf(std.posix.timeval));
}

/// Arm a freshly-accepted connection: apply the socket options and the slowloris
/// read + send timeouts ONCE (they persist on the fd for the connection's life,
/// so the reactor path never re-sets them per request), then register it ONESHOT
/// directly on its owning shard's poll fd. Called from the acceptor thread —
/// kevent()/epoll_ctl() is thread-safe, so no reactor round trip is needed.
/// Drops the connection if it can't be watched.
fn armNewConnection(stream: py.NetStream) void {
    py.TcpServer.prepareAccepted(stream.handle);
    resetServed(stream.handle);
    setRecvTimeout(stream.handle, server_config.idle_timeout_ms);
    setSendTimeout(stream.handle, server_config.send_timeout_ms);
    // Mark parked BEFORE arming: once armed the connection can be found readable
    // and dispatched (which removes it) at any instant, so the registry entry
    // must already exist or the dispatch-side remove would be a lost no-op and
    // leave the fd untracked. On arm failure, drop the entry and close.
    markParked(stream.handle);
    bumpOwned(&shard_stats[shardIndexFor(stream.handle)].placed, 1);
    shardFor(stream.handle).reactor.addOneshotRead(stream.handle) catch {
        unmarkParked(stream.handle);
        stream.close();
    };
}

// ── Per-connection read carry-over ──────────────────────────────────────────
// A single read() can return the end of request N AND the start of request N+1
// (HTTP pipelining, or a client that sends the next request before reading the
// previous response). handleOneRequest consumes EXACTLY one request; the excess
// bytes live in `st.buf[0..st.len]` and seed the next call. Dropping them (the
// old behaviour) silently loses requests, and in reactor mode stalls forever —
// buffered userspace bytes never fire a fresh kevent, so a re-armed connection
// with a buffered request would hang until the client happened to send more.
const CONN_BUF_SIZE: usize = 8192;
const ConnState = struct {
    // bounded: CONN_BUF_SIZE bytes of carry-over between requests on one connection; the reader
    // stops at that length and a request head longer than it is refused rather than
    // accumulated.
    buf: [CONN_BUF_SIZE]u8,
    len: usize, // valid carry-over bytes in buf[0..len]
};

// ── Reactor carry stash (fairness overflow) ─────────────────────────────────
// A worker serves at most REACTOR_BURST_MAX pipelined requests per hand-off so
// one hot pipelining connection can't monopolise a worker. On overflow with
// bytes still buffered, the connection is pushed back onto its shard's work
// queue WITH its carry stashed here (keyed by fd) rather than re-armed — the fd
// is single-owner while stashed/queued, so another worker resumes it in order.
const REACTOR_BURST_MAX: usize = 32;

/// Stash `bytes` (a copy) as the carry-over for `fd` on its shard. Returns
/// false on OOM. The fd is single-owner (the calling worker) while stashed,
/// so no entry for it can already exist.
fn stashCarry(fd: std.posix.fd_t, bytes: []const u8) bool {
    const dup = allocator.dupe(u8, bytes) catch return false;
    const shard = shardFor(fd);
    shard.carry_mutex.lock();
    defer shard.carry_mutex.unlock();
    shard.carry_map.put(allocator, fd, dup) catch {
        allocator.free(dup);
        return false;
    };
    _ = shard.carry_count.fetchAdd(1, .release);
    return true;
}

/// Take (and remove) any stashed carry-over for `fd`. Caller owns the slice.
/// Called on EVERY dispatch, so the empty-map common case (carry only exists
/// after a >REACTOR_BURST_MAX pipelined burst) must stay lock-free: one
/// shared atomic read, no mutex, no cache-line ping-pong across workers.
fn takeCarry(fd: std.posix.fd_t) ?[]u8 {
    const shard = shardFor(fd);
    if (shard.carry_count.load(.acquire) == 0) return null;
    shard.carry_mutex.lock();
    defer shard.carry_mutex.unlock();
    const kv = shard.carry_map.fetchRemove(fd) orelse return null;
    _ = shard.carry_count.fetchSub(1, .release);
    return kv.value;
}

// ── Reactor body stash (a large body parked part-way) ───────────────────────
// A request whose body is larger than the connection buffer is read into its
// own allocation. When the client has sent only part of it, a reactor worker
// parks the connection (BurstOutcome.park): the head goes back as carry and
// the allocation, with how much of it is filled, waits here keyed by fd. The
// dispatch that resumes the connection re-parses the head from the carry and
// takes the allocation back to finish the body. Whoever closes a parked fd
// drops both stashes first (dropStashes), so a reused fd number never
// inherits another client's bytes.

const BodyStash = struct {
    buf: []u8, // exactly Content-Length bytes
    read: usize, // bytes of buf already filled
};

/// Keep `stash` for `fd` on its shard. Returns false on OOM, leaving the
/// allocation with the caller.
fn stashBody(fd: std.posix.fd_t, stash: BodyStash) bool {
    const shard = shardFor(fd);
    shard.carry_mutex.lock();
    defer shard.carry_mutex.unlock();
    shard.body_map.put(allocator, fd, stash) catch return false;
    _ = shard.body_count.fetchAdd(1, .release);
    return true;
}

/// Take (and remove) a parked body for `fd`; the caller owns its buffer.
fn takeBody(fd: std.posix.fd_t) ?BodyStash {
    const shard = shardFor(fd);
    if (shard.body_count.load(.acquire) == 0) return null;
    shard.carry_mutex.lock();
    defer shard.carry_mutex.unlock();
    const kv = shard.body_map.fetchRemove(fd) orelse return null;
    _ = shard.body_count.fetchSub(1, .release);
    return kv.value;
}

/// Free everything stashed for `fd`: its carry and any parked body. Called by
/// every path that closes a connection another thread may have parked, BEFORE
/// the close, so the fd number cannot be accepted again while bytes for the
/// old connection are still keyed by it.
fn dropStashes(fd: std.posix.fd_t) void {
    if (takeCarry(fd)) |orphan| allocator.free(orphan);
    if (takeBody(fd)) |orphan| allocator.free(orphan.buf);
}

const BurstOutcome = enum {
    done, // fd already closed (error / WebSocket handoff)
    rearm, // buffer fully drained — park on the reactor for the next request
    requeue, // burst cap hit with bytes still buffered — hand back to the queue
    park, // a request arrived only in part — carry it, wait on the reactor
};

/// Serve a burst of requests on a connection the reactor found readable,
/// draining any pipelined/eagerly-sent follow-up requests already in the buffer
/// before yielding. Bounded by REACTOR_BURST_MAX for fairness.
fn serveConnectionBurst(stream: py.NetStream, tstate: ?*py.PyThreadState, st: *ConnState) BurstOutcome {
    var count: usize = 0;
    while (true) {
        handleOneRequest(stream, tstate, st) catch |e| {
            // A request still arriving (head, or a body that fits the
            // buffer): not an error, and not this worker's to wait for.
            if (e == error.RequestIncomplete) return .park;
            // WebSocketReleased: the WS layer owns the fd now — never touch it.
            if (e != error.WebSocketReleased) stream.close();
            return .done;
        };
        count += 1;
        noteServed(stream.handle);
        // Client requested close (Connection: close, or HTTP/1.0 default) — the
        // response already carried `Connection: close`, so send the FIN now and
        // never re-arm or process carry-over on this connection.
        if (_conn_close) {
            stream.close();
            return .done;
        }
        // Fully drained: nothing buffered. Re-arm and wait for the kernel to
        // signal the next request (no speculative read — we only ever act on
        // bytes we already hold).
        if (st.len == 0) return .rearm;
        // Bytes remain (a buffered follow-up request). Serve it inline until the
        // fairness cap, then hand the connection (and its carry) back.
        if (count >= REACTOR_BURST_MAX) return .requeue;
    }
}

fn workerLoopReactor(worker_id: usize) void {
    const tstate = py.PyThreadState_New(py_interp) orelse @panic("PyThreadState_New failed");
    defer {
        py.PyEval_AcquireThread(tstate);
        py.PyThreadState_Clear(tstate);
        py.PyThreadState_DeleteCurrent();
    }
    initServerMetrics();
    runWorkerStart(tstate);

    // The shard count is derived from how many workers actually started, so the
    // shards do not exist until every worker has been spawned. Park here until
    // pool.init publishes them (or gives up and sets the shutdown flag).
    while (!worker_shards_ready.load(.acquire)) {
        if (shutdown_flag.load(.acquire)) return;
        py.sleep(200 * std.time.ns_per_us);
    }
    const my_shard = worker_id % shards.len;
    var reached = false;
    _reactor_worker = true;

    while (!shutdown_flag.load(.acquire)) {
        // Own shard's queue first; a sibling's surplus before sleeping.
        const stream = popShared(Shard, shards, my_shard) orelse break; // null = shutdown
        if (!reached) {
            reached = true;
            _ = shard_stats[my_shard].workers_reached.fetchAdd(1, .monotonic);
        }
        // In-flight tracked in this worker's own cell (no shared hot-path
        // atomic); the /metrics gauge reconciles from summed cells ~1×/s.
        inflightAdd(worker_id, 1);

        // Seed carry-over from a prior burst-overflow re-queue, if any.
        // Only `len` says what is valid, so the buffer is left unwritten: a
        // struct literal compiled to an 8,200-byte bzero per dispatch.
        var st: ConnState = undefined;
        st.len = 0;
        if (takeCarry(stream.handle)) |carried| {
            // checked: the carry slice was duplicated from a ConnState buffer of exactly this size, so
            // it cannot be longer than the one it is copied back into.
            @memcpy(st.buf[0..carried.len], carried);
            st.len = carried.len;
            allocator.free(carried);
        }

        const outcome = serveConnectionBurst(stream, tstate, &st);
        inflightAdd(worker_id, -1);
        maybeReconcileInflightGauge();

        // A server that is shutting down keeps no connection alive: a response
        // finished during the drain (a stream told to end) is the connection's
        // last, and its shard's reactor is being torn down, so a re-arm or a
        // requeue would hand the fd to a poll fd that is closing.
        if (outcome != .done and shutdown_flag.load(.acquire)) {
            stream.close();
            continue;
        }

        switch (outcome) {
            .done => {},
            .rearm => {
                // Buffer drained — re-arm ONESHOT DIRECTLY on the shard's reactor
                // (thread-safe kevent), holding no worker thread meanwhile. Mark
                // parked (fresh activity timestamp) BEFORE re-arming, same ordering
                // as armNewConnection, so an immediately-readable connection can't
                // be dispatched before it is tracked. If the re-arm fails (e.g.
                // reactor torn down during shutdown), drop the entry and close.
                markParked(stream.handle);
                // A shutdown that began after the check above shuts every
                // parked connection; one that this scan may have missed is
                // closed here instead (see shutParkedConnections).
                if (shutdown_flag.load(.seq_cst)) {
                    releaseParked(stream.handle);
                    stream.close();
                    continue;
                }
                if (shardFor(stream.handle).reactor.rearmOneshotRead(stream.handle)) |_| {
                    if (loadCounter(&_srv_rearm_counter)) |cnt| cnt.inc(1);
                } else |_| {
                    releaseParked(stream.handle);
                    stream.close();
                    if (loadCounter(&_srv_rearm_fail_counter)) |cnt| cnt.inc(1);
                }
            },
            .park => {
                // Stash what arrived of the head, then wait on the reactor like
                // a drained connection: the rest of the head is new bytes, so
                // it fires the re-armed read, and the dispatch that follows
                // seeds the head from the stash (takeCarry). A client that
                // never finishes is reaped by the idle sweep, which drops the
                // stash with the connection.
                if (st.len > 0 and !stashCarry(stream.handle, st.buf[0..st.len])) {
                    stream.close();
                    continue;
                }
                markParked(stream.handle);
                if (shutdown_flag.load(.seq_cst)) {
                    releaseParked(stream.handle);
                    dropStashes(stream.handle);
                    stream.close();
                    continue;
                }
                if (shardFor(stream.handle).reactor.rearmOneshotRead(stream.handle)) |_| {
                    if (loadCounter(&_srv_rearm_counter)) |cnt| cnt.inc(1);
                } else |_| {
                    releaseParked(stream.handle);
                    dropStashes(stream.handle);
                    stream.close();
                    if (loadCounter(&_srv_rearm_fail_counter)) |cnt| cnt.inc(1);
                }
            },
            .requeue => {
                // Fairness cap hit with bytes still buffered — stash the carry and
                // hand the connection back to this shard's work queue so other fds
                // get a turn. Do NOT re-arm: buffered bytes would never fire a
                // kevent. On stash OOM, drop the connection.
                if (loadCounter(&_srv_requeue_counter)) |cnt| cnt.inc(1);
                if (stashCarry(stream.handle, st.buf[0..st.len])) {
                    // push() closes the stream on OOM and returns false; if it
                    // dropped the connection we MUST remove the carry we just
                    // stashed, or a future accept() reusing this fd number would
                    // inherit another client's buffered bytes (cross-client leak).
                    const home = shardIndexFor(stream.handle);
                    if (!shards[home].work.push(stream)) {
                        if (takeCarry(stream.handle)) |orphan| allocator.free(orphan);
                    } else {
                        // The carry is keyed by fd on the home shard, so any
                        // worker of any shard can resume it.
                        _ = offerSurplus(Shard, shards, home);
                    }
                } else {
                    stream.close();
                }
            },
        }
    }
}

fn reactorLoop(shard_index: usize) void {
    const shard = &shards[shard_index];
    // Ensure the idle-reaped metric counter is registered even if this reactor
    // thread bumps it before any worker has run initServerMetrics.
    initServerMetrics();
    const idle_ms = server_config.idle_timeout_ms;
    // Sweep granularity: coarse enough that idle bookkeeping is negligible, fine
    // enough that a reaped connection is closed within ~1s of its deadline.
    const sweep_interval_ms: i64 = 1000;
    // With idle reaping disabled there is no periodic work, so block indefinitely
    // (the shutdown wake pipe still returns us promptly). Otherwise wake at the
    // sweep granularity — NOT the old redundant 100ms, since the wake pipe (not a
    // timeout) is what serves shutdown.
    const wait_timeout: i32 = if (idle_ms == null) -1 else @intCast(sweep_interval_ms);
    shard.last_sweep_ms = nowMonoMs();
    // bounded: 256 events per wait, and the reactor is given this array by its own length.
    var events: [256]reactor_mod.Event = undefined;
    // bounded: one entry per event in the array above.
    var work_batch: [256]py.NetStream = undefined;
    // bounded: one entry per event in the array above.
    var hup: [256]std.posix.fd_t = undefined;
    while (!shutdown_flag.load(.acquire)) {
        const n = shard.reactor.wait(&events, wait_timeout);
        // Every connection was armed ONESHOT, so the kernel already disarmed the
        // filter the instant this event fired — NO explicit remove() syscall per
        // request. Collect the whole readable batch and hand it to this group's
        // workers in ONE locked push (pushBatch); the fd is single-owner (the
        // dispatched worker) until that worker re-arms it via rearmOneshotRead.
        // Dispatching REMOVES the fd from the parked registry (it becomes
        // worker-owned), so the idle sweep can never close a fd a worker holds.
        var wb: usize = 0;
        var hn: usize = 0;
        for (events[0..n]) |e| {
            if (e.wake) continue; // shutdown nudge — loop re-checks shutdown_flag
            if (e.readable) {
                work_batch[wb] = py.NetStream{ .handle = e.fd };
                wb += 1;
                unmarkParked(e.fd);
            } else if (e.hangup) {
                // Peer closed while parked. ONESHOT already disarmed the filter;
                // close() also removes the fd from the poll set.
                hup[hn] = e.fd;
                hn += 1;
                unmarkParked(e.fd);
            }
        }
        for (hup[0..hn]) |fd| {
            dropStashes(fd);
            (py.NetStream{ .handle = fd }).close();
        }
        if (wb > 0) {
            if (loadCounter(&_srv_dispatched_counter)) |cnt| cnt.inc(wb);
            bumpOwned(&shard_stats[shard_index].dispatched, wb);
            shard.work.pushBatch(work_batch[0..wb]);
            // What this shard's workers cannot start at once goes to a sibling
            // with a parked worker (a no-op unless the shards are unbalanced).
            _ = offerSurplus(Shard, shards, shard_index);
        }

        // Periodic idle sweep — reaps zero-byte/slowloris connections parked past
        // their deadline that SO_RCVTIMEO can't catch (no blocking read is ever in
        // progress on a parked fd).
        if (idle_ms) |limit_ms| {
            const now = nowMonoMs();
            if (now - shard.last_sweep_ms >= sweep_interval_ms) {
                shard.last_sweep_ms = now;
                sweepIdle(shard, shard_index, limit_ms);
            }
        }
    }
}

pub fn server_run(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    // Re-entry guard. Everything this function drives is process-global — the
    // worker pool, the reactor shards, the shutdown self-pipe, the shutdown
    // flag — so a second concurrent call would spawn a second set of workers
    // over one set of globals and leave the first pool's threads orphaned. Take
    // ownership with a CAS and release it on every exit path, so a sequential
    // restart after a clean shutdown still works.
    if (@cmpxchgStrong(u8, &server_running.raw, 0, 1, .acq_rel, .acquire) != null) {
        py.setError("server already running", .{});
        return null;
    }

    // A previous clean shutdown left the flag set; a restart must not inherit it
    // (the accept loop and every worker loop would exit on their first check).
    shutdown_flag.store(false, .release);
    workers_warmed.store(0, .release);

    // The route trie exists before any worker does: workers read it through
    // `servingRouter`, never making it (a lazy make there is a race).
    _ = getRouter() catch {
        server_running.store(0, .release);
        py.setMemoryError("out of memory making the route table", .{});
        return null;
    };

    // Signal handlers FIRST — before the socket exists. The kernel completes
    // TCP handshakes the moment listen() returns, so anything watching the
    // port for readiness can deliver SIGINT/SIGTERM while this function is
    // still starting workers. Until sigaction lands, SIGINT hits CPython's
    // default handler, which only sets a pending KeyboardInterrupt that can
    // never fire once this thread parks in the GIL-released accept poll —
    // the signal is swallowed and the server shuts down never. Installing
    // before bind closes the window: port reachable ⇒ handlers live.
    install_signal_handlers();

    // Before any listener exists: every fd the accept loop takes records its
    // peer here, which the request path reads instead of calling getpeername().
    py.initPeerTable();

    var tcp_server = py.TcpServer.init(server_host, server_port) catch {
        py.setError("Failed to bind to {s}:{d}", .{ server_host, server_port });
        server_running.store(0, .release);
        return null;
    };
    defer tcp_server.deinit();

    // Second listener for the other IP family, when the configured host names a
    // place rather than one particular address. The default host is the IPv4
    // loopback, so without this a client that reaches for ::1 — which is what
    // resolving "localhost" hands back first on a dual-stacked machine, and what
    // `http://[::1]:PORT/` asks for outright — finds nothing listening on a
    // server that is running perfectly well.
    //
    // Absent (null) for a specific address, which was asked for exactly, and for
    // "::", whose own socket already accepts both families. Also absent when the
    // bind fails, so a machine with IPv6 switched off still starts and serves
    // the family it does have.
    var companion = py.TcpServer.initCompanion(server_host, server_port);
    defer if (companion) |*c2| c2.deinit();

    // Capture interpreter state before releasing the GIL.
    // Workers need this to create their own PyThreadState.
    py_interp = py.PyInterpreterState_Get();

    // Resolve every server env knob ONCE (Part 1) before workers/accept start.
    resolveServerConfig();

    // Freeze route registration into the single-probe dispatch map. Must run
    // after all add_route* calls and before any worker starts.
    buildDispatchMap();

    // Start thread pool. In reactor mode, pool.init also stands up the reactor
    // groups (their reactor threads + per-group work queues) and binds each
    // worker to a group's queue. The acceptor hands new connections to a group
    // via armNewConnection().
    pool.init() catch |err| {
        switch (err) {
            error.OutOfMemory => py.setError("server: out of memory allocating the worker pool", .{}),
            error.NoWorkersStarted => py.setError("server: could not start a single worker thread (lower THREAD_POOL_SIZE or HYPER_STACK_SIZE)", .{}),
            error.NoReactorsStarted => py.setError("server: could not start a single reactor group (kqueue/epoll unavailable)", .{}),
        }
        server_running.store(0, .release);
        return null;
    };
    const reactor_mode = httpServerModel() == .reactor;
    // Threaded-mode load-shedding cap (0 = reactor mode or disabled).
    const shed_cap: usize = if (reactor_mode) 0 else getMaxPending(pool.thread_count);
    // Correct the record to what was actually built. The spawn loop is bounded
    // and the shard count derives from the workers that started, so a degraded
    // start must report the pool it has rather than the one it asked for —
    // otherwise the snapshot is the same kind of hopeful claim it replaced.
    server_config.thread_pool_size = pool.thread_count;
    server_config.reactor_count = if (reactor_mode) shards.len else 0;
    server_config.max_pending = shed_cap;

    std.debug.print("🚀 HyperDjango server listening on {s}:{d}\n", .{ server_host, server_port });
    std.debug.print("🎯 Zig HTTP core active – {d}-thread pool ({s}), per-worker tstate!\n", .{
        pool.thread_count,
        if (reactor_mode) "reactor keep-alive" else "threaded",
    });
    // Self-report the capacity decision so an operator can see what was
    // auto-detected vs pinned, and why the pool is the size it is. "auto"
    // means the value came from the machine's usable capacity; "pinned" means
    // a HYPER_* override supplied it.
    const workers_pinned = std.c.getenv("HYPER_THREAD_POOL_SIZE") != null;
    std.debug.print(
        "⚙️  capacity: {d} usable core(s), budget {d} → workers={d} ({s})\n",
        .{
            detectCores(),
            cpuBudget(),
            pool.thread_count,
            if (workers_pinned) "pinned" else "auto",
        },
    );
    if (reactor_mode) {
        const reactors_pinned = std.c.getenv("HYPER_HTTP_REACTOR_COUNT") != null;
        std.debug.print("⚙️  reactor shards={d} ({s}) — ~{d} worker(s) per queue\n", .{
            shards.len,
            if (reactors_pinned) "pinned" else "auto",
            (pool.thread_count + shards.len - 1) / shards.len,
        });
    }

    // Release the GIL — workers acquire it per-request via AcquireThread.
    const save = py.PyEval_SaveThread();

    // Every worker builds its per-thread state (runWorkerStart) before the first
    // connection is accepted: one arriving meanwhile waits in the listen backlog,
    // so a server that answers is a warm one. The workers run their hooks on
    // their own thread states; this thread is detached above, so none waits on it.
    while (workers_warmed.load(.acquire) < pool.thread_count and !shutdown_flag.load(.acquire)) {
        py.sleep(std.time.ns_per_ms);
    }

    // Accept loop: poll on both listen socket and shutdown pipe.
    // When shutdown_pipe becomes readable, the loop breaks.
    //
    // The listen socket is non-blocking so each POLL.IN wakeup drains the whole
    // kernel accept queue (accept until EWOULDBLOCK) instead of one connection
    // per poll() — under connection storms poll() coalesces many pending SYNs
    // into a single wakeup, and the old one-per-wakeup accept let the queue back
    // up and drop SYNs before load-shedding could fire. Each accepted connection
    // still runs the full per-connection dispatch below (reactor arm, or threaded
    // load-shed vs enqueue).
    tcp_server.setNonBlocking();
    const listen_fd = tcp_server.stream.handle;
    if (companion) |*c2| c2.setNonBlocking();
    // Slot 2 is the other-family listener. A negative fd is ignored by poll and
    // reports no events, so the set has a fixed shape whether or not there is a
    // second listener and the loop below needs no special case for its absence.
    // bounded: the listener, the shutdown pipe and the optional second-family listener - a
    // fixed shape, with a negative fd for an absent listener so poll ignores it.
    var poll_fds = [3]std.posix.pollfd{
        .{ .fd = listen_fd, .events = std.posix.POLL.IN, .revents = 0 },
        .{ .fd = shutdown_pipe[0], .events = std.posix.POLL.IN, .revents = 0 },
        .{ .fd = if (companion) |c2| c2.stream.handle else -1, .events = std.posix.POLL.IN, .revents = 0 },
    };
    // Listener slot → its index in the poll set.
    // bounded: the two listener slots' indices in the poll set above, written out at compile
    // time.
    const listener_poll_slot = [2]usize{ 0, 2 };

    while (!shutdown_flag.load(.acquire)) {
        // Block indefinitely: the shutdown self-pipe is IN this poll set and BOTH
        // shutdown paths (signal handler, server_shutdown) write it, so a fully
        // quiescent acceptor sleeps instead of waking 10×/s just to re-check the
        // flag. (-1 = infinite; EINTR surfaces as an error and re-polls.)
        // posix-safe: poll's unreachable errnos are EFAULT/EINVAL; poll_fds is
        // a stack array (no EFAULT) and nfds is fixed (no EINVAL). The polled
        // fds (listen socket + shutdown pipe) are server-owned and never
        // peer-closed. EINTR surfaces as a returned error and re-polls.
        const ready = std.posix.poll(&poll_fds, -1) catch continue;
        if (ready == 0) continue; // (only reachable if a timeout is ever set)

        // Shutdown signal received via self-pipe
        if (poll_fds[1].revents & std.posix.POLL.IN != 0) break;

        // New connection(s) ready — drain the accept queue in one wakeup.
        //
        // TWO PHASES PER PASS, and the split is the point: accept() until the
        // queue is empty (or the batch is full) FIRST, then do per-connection
        // setup. Setup is ~6 syscalls plus a reactor registration — several times
        // the cost of accept() itself — and interleaving it drops the drain rate
        // to the accept+setup rate. A client that opens N keep-alive connections
        // at once only has to outrun that rate for the kernel to overflow the
        // listen queue, and an overflowed connection is dropped with NO error on
        // either side: the client waits out an exponential SYN-ACK backoff having
        // already sent its request, so it reports zero responses, zero errors,
        // and stays dead for the rest of a short benchmark window. Draining first
        // makes the burst the listener can absorb a function of accept() alone.
        //
        // Each listener is drained in turn. There are at most two — the
        // configured one and the other-family companion — and each has its own
        // kernel accept queue, so one having work says nothing about the other.
        var listener_slot: usize = 0;
        while (listener_slot < 2) : (listener_slot += 1) {
            const srv: *py.TcpServer = switch (listener_slot) {
                0 => &tcp_server,
                else => if (companion) |*c2| c2 else continue,
            };
            if (poll_fds[listener_poll_slot[listener_slot]].revents & std.posix.POLL.IN == 0) continue;
            drain: while (true) {
                // bounded: ACCEPT_BATCH connections per drain, and the accept loop stops at
                // that count.
                var batch: [ACCEPT_BATCH]py.NetStream = undefined;
                var bn: usize = 0;
                var queue_empty = false;
                while (bn < batch.len) {
                    // Re-check shutdown inside the drain loop so a connection storm
                    // (a full accept queue keeping tryAccept perpetually non-empty)
                    // can't delay shutdown indefinitely.
                    if (shutdown_flag.load(.acquire)) {
                        queue_empty = true;
                        break;
                    }
                    switch (srv.tryAccept()) {
                        .conn => |c2| {
                            batch[bn] = c2.stream;
                            bn += 1;
                        },
                        .retry => {}, // EINTR — retry same wakeup
                        .drained => {
                            queue_empty = true;
                            break;
                        },
                        .fatal => {
                            // ECONNABORTED/EMFILE/… — a listener-health event.
                            // Tally it and stop draining this wakeup; the loop
                            // retries on the next poll.
                            if (loadCounter(&_srv_accept_errors_counter)) |cnt| cnt.inc(1);
                            queue_empty = true;
                            break;
                        },
                    }
                }
                if (bn > 0) noteAcceptBurst(bn);
                for (batch[0..bn]) |stream| {
                    if (reactor_mode) {
                        // Socket options + the read timeout once, then hand the new
                        // connection to its group's reactor: it parks there until
                        // the first request arrives, then dispatches to one of that
                        // group's workers.
                        armNewConnection(stream);
                    } else if (shed_cap != 0 and pool.queue.depth() >= shed_cap) {
                        // Load-shed: workers saturated and the backlog is full. Fail
                        // fast with 503 rather than accept-and-starve, so the client
                        // can retry or fail over instead of hanging. (Threaded mode
                        // only; reactor never sheds — it holds all connections.)
                        // This write happens ON THE ACCEPT THREAD, so bound it with
                        // a short send timeout: a slow-reading shed client must
                        // never be able to stall the accept loop for everyone else.
                        // The close is abortive (abortOnClose): the server keeps no
                        // state for a connection it shed.
                        py.TcpServer.prepareAccepted(stream.handle);
                        setSendTimeout(stream.handle, 1000);
                        sendTerminalError(stream, 503, "Server at connection capacity, retry shortly");
                        abortOnClose(stream.handle);
                        stream.close();
                        _ = shed_total.fetchAdd(1, .monotonic);
                    } else {
                        py.TcpServer.prepareAccepted(stream.handle);
                        _ = pool.queue.push(stream);
                    }
                }
                if (queue_empty) break :drain;
            }
        }
    }

    std.debug.print("\n[SHUTDOWN] Draining {d} active requests and {d} WebSocket connections (timeout {d}s)...\n", .{
        activeRequests(), ws.activeConnections(), DRAIN_TIMEOUT_S,
    });

    // Accept loop ended — tcp_server.deinit() will close the socket via defer.

    // Stop the reactor threads first (they hold no GIL, so joining is always
    // safe). Each wakes from its 100ms wait on shutdown_flag; wake() nudges it
    // to return promptly. Their poll fds stay open until every worker is
    // joined (below): a worker finishing its last request may be past its
    // shutdown check and about to re-arm its connection, and closing the poll
    // fd under it would let that re-arm land on whatever the fd number is
    // reused for next — another thread's kqueue/epoll among them. On a live
    // poll fd nobody waits on, the re-arm is harmless: the connection is in
    // the parked registry and is closed with it after the join.
    for (shards) |*s| s.reactor.wake();
    for (reactor_threads) |t| t.join();

    // Wake all worker threads so they can exit. Reactor-mode workers wait on
    // their group's work queue; threaded workers wait on pool.queue. Do NOT
    // clear `shards` here — a worker finishing its final request may still call
    // rearmOneshotRead() (which indexes `shards`); the slice stays valid until
    // process exit.
    for (shards) |*s| s.work.wakeAll();
    pool.queue.wakeAll();

    // Threaded model: a worker parked reading an idle keep-alive connection's
    // next request counts as in flight and would hold the drain until the idle
    // timeout; end those reads now (no request is cut — see readIdle).
    // Reactor model: a parked connection holds no drain, but its client would
    // wait through it; shut each one now (see shutParkedConnections).
    const idle_closed = closeIdleConnections() + shutParkedConnections();
    if (idle_closed > 0) {
        std.debug.print("[SHUTDOWN] Closed {d} idle keep-alive connection(s)\n", .{idle_closed});
    }

    // Tell the requests that never finish by themselves (a Server-Sent Events
    // stream, an open WebSocket) to end, so the drain below waits for ordinary
    // requests only and not for its bound.
    runShutdownBegin(save);

    // Wait for in-flight requests and open WebSocket connections to complete.
    // A WebSocket was told to go away by the hook above (close 1001) and ends
    // when its client answers or the application's short close bound passes;
    // waiting for it is what lets that close reach the wire before the
    // process exits, whichever model runs its handler.
    const drain_deadline = py.nanoTimestamp() + @as(i128, DRAIN_TIMEOUT_S) * std.time.ns_per_s;
    var drained = true;
    while (activeRequests() > 0 or ws.activeConnections() > 0) {
        if (py.nanoTimestamp() > drain_deadline) {
            std.debug.print("[SHUTDOWN] Drain timeout — {d} requests and {d} WebSocket connections still active, forcing exit\n", .{
                activeRequests(), ws.activeConnections(),
            });
            drained = false;
            break;
        }
        py.sleep(10 * std.time.ns_per_ms);
    }

    // Join all worker threads BEFORE restoring the GIL.
    // Workers' defer blocks call PyEval_AcquireThread → PyThreadState_DeleteCurrent.
    // We must let them complete before main thread takes the GIL back via
    // PyEval_RestoreThread, otherwise workers and main race for the GIL during
    // Python finalization, causing use-after-free (SIGSEGV).
    //
    // If drain timed out, workers may still be in Python code and join() would
    // block indefinitely. In that case, skip joining — the Py_DecRef guards in
    // db.zig (module_shutting_down checks) protect against use-after-free, and
    // process exit will reclaim all resources.
    if (drained) {
        for (pool.threads) |thread| {
            thread.join();
        }
    } else {
        std.debug.print("[SHUTDOWN] Skipping thread join (drain timed out) — Py_DecRef guards active\n", .{});
    }

    // Shutdown hygiene — only when workers are truly joined, so nothing else can
    // touch the queues or the carry map concurrently. Close any connections left
    // sitting in the accept queue or the shard work queues (e.g. reactor requeues
    // that were never picked up) so their fds don't leak, and free every carry
    // stash entry so no buffered bytes are left owned.
    if (drained) {
        while (pool.queue.tryPop()) |leftover| leftover.close();
        // Close every still-parked connection — the reactor threads are joined
        // and the workers are drained, so nothing else touches the registry.
        const parked_end = @min(parked_high_water.load(.monotonic), parked_at.len);
        for (parked_at[0..parked_end], 0..) |*slot, fd| {
            if (slot.swap(0, .acq_rel) != 0) (py.NetStream{ .handle = @intCast(fd) }).close();
        }
        for (shards) |*s| {
            while (s.work.tryPop()) |leftover| leftover.close();
            s.carry_mutex.lock();
            var cit = s.carry_map.iterator();
            while (cit.next()) |kv| allocator.free(kv.value_ptr.*);
            s.carry_map.clearAndFree(allocator);
            s.carry_count.store(0, .release);
            s.carry_mutex.unlock();
            // Every worker is joined: nothing can arm a connection on this
            // reactor any more, so its poll fd can close.
            s.reactor.deinit();
        }
    }
    // Not drained: a worker may still be serving, and may still re-arm. The
    // reactors stay open (a re-arm on them is harmless) until a restart
    // replaces them or the process exits.

    // Clean up self-pipe
    _ = std.posix.system.close(shutdown_pipe[0]);
    _ = std.posix.system.close(shutdown_pipe[1]);

    std.debug.print("[SHUTDOWN] Server stopped cleanly.\n", .{});

    py.PyEval_RestoreThread(save);
    // Release ownership of the process-global server state so a sequential
    // restart in the same process is possible.
    server_running.store(0, .release);
    return py.pyNone();
}

const HeaderList = std.ArrayList(HeaderPair);

fn parseHeaders(alloc: std.mem.Allocator, request_data: []const u8, first_line_end: usize, header_end_pos: usize) HeaderList {
    var headers: HeaderList = .empty;

    var pos = first_line_end + 2; // skip past first \r\n
    while (pos < header_end_pos) {
        const line_end = std.mem.findPos(u8, request_data, pos, "\r\n") orelse header_end_pos;
        const line = request_data[pos..line_end];
        pos = line_end + 2;

        if (line.len == 0) break;

        // Consistent with scanRequestHead's smuggling rejects (which run first
        // and 400 the whole request): never surface an obs-fold continuation or
        // a "name <ws>: value" header as a real header pair.
        if (line[0] == ' ' or line[0] == '\t') continue; // obs-fold continuation
        const colon = std.mem.findScalar(u8, line, ':') orelse continue;
        if (colon > 0 and (line[colon - 1] == ' ' or line[colon - 1] == '\t')) continue; // ws before colon
        const name = std.mem.trim(u8, line[0..colon], " \t");
        const value = std.mem.trim(u8, line[colon + 1 ..], " \t");

        if (name.len == 0) continue;
        headers.append(alloc, .{ .name = name, .value = value }) catch continue;
    }

    return headers;
}

// ── HeaderView capture (Part 2) ──────────────────────────────────────────────
// scanRequestHead already walks every header line once for framing/WS/CT/Range.
// It now ALSO fills this fixed stack array with the SAME {name, value} pairs
// parseHeaders would produce (identical skips: obs-fold, ws-before-colon,
// missing colon, empty name) — so the header-consuming dispatch paths (enhanced
// Python, native FFI, Django catch-all) reuse the pre-filled views instead of
// re-walking the block. The views are slices into the read buffer (st.buf),
// which outlives dispatch — zero allocation. Requests with more than
// MAX_HEADER_VIEWS headers set `truncated` and fall back to parseHeaders (arena)
// so behavior is byte-identical even in that rare case.
const MAX_HEADER_VIEWS: usize = 64;
const HeaderViews = struct {
    // bounded: MAX_HEADER_VIEWS headers, and the scanner sets `truncated` and stops rather than
    // writing past this - a request with more headers than this is answered as a refusal, not
    // parsed short.
    items: [MAX_HEADER_VIEWS]HeaderPair = undefined,
    count: usize = 0,
    truncated: bool = false,

    fn slice(self: *const HeaderViews) []const HeaderPair {
        return self.items[0..self.count];
    }
};

/// Resolve the full header list for a header-consuming dispatch path: the
/// pre-filled HeaderView slice on the common path, or a one-off parseHeaders
/// re-walk into the per-request arena when the header count overflowed the fixed
/// array (rare). Arena memory is reclaimed at the next reqArenaReset, so the
/// fallback needs no explicit deinit.
fn headerItems(hviews: *const HeaderViews, request_head: []const u8, first_line_end: usize, header_end: usize) []const HeaderPair {
    if (!hviews.truncated) return hviews.slice();
    const list = parseHeaders(reqAllocator(), request_head, first_line_end, header_end);
    return list.items;
}

/// The value of one request header by name (ASCII case-insensitive, as HTTP
/// field-names are), or "" when the request carries none.
fn headerValue(items: []const HeaderPair, name: []const u8) []const u8 {
    for (items) |h| {
        if (std.ascii.eqlIgnoreCase(h.name, name)) return h.value;
    }
    return "";
}

/// ASCII-lowercase `name` into freshly-arena-allocated bytes (Part 6). HTTP
/// header field-names are ASCII tokens, so this equals Python's str.lower() for
/// every valid header name. On allocation failure the original slice is returned
/// (degrades to the pre-existing mixed-case behavior rather than failing).
fn asciiLowerName(arena: std.mem.Allocator, name: []const u8) []const u8 {
    const buf = arena.alloc(u8, name.len) catch return name;
    for (name, 0..) |ch, i| buf[i] = std.ascii.toLower(ch);
    return buf;
}

/// Unified, request-smuggling-safe framing scan. Determines the exact body
/// length (needed for byte-exact carry-over) and rejects the ambiguous cases —
/// applied to EVERY route, not just the Python path, so no handler can be fed a
/// mis-framed body. Chunked (Transfer-Encoding) is not implemented, so it is
/// rejected rather than silently mis-parsed.
const FramingResult = union(enum) {
    ok: usize, // content_length
    reject: struct { status: u16, body: []const u8 },
};

/// Single-pass header capture. The header block is walked EXACTLY once, folding
/// what used to be three separate scans — scanFraming (Content-Length /
/// Transfer-Encoding), isWebSocketUpgrade (Connection / Upgrade), and the
/// per-route Content-Type / Range re-scans — into one traversal that records the
/// handful of headers-of-interest in this fixed stack struct. The full arbitrary
/// header list (parseHeaders) is still built ONLY for the paths that genuinely
/// need it (Python request object, Django catch-all, native FFI), from the
/// per-worker arena. WebSocket detection stays complete regardless of a framing
/// reject (the caller checks is_ws_upgrade first, matching the old ordering where
/// the upgrade check ran before framing).
const RequestScan = struct {
    framing: FramingResult,
    /// Header fields present in the block, counted by the same walk that
    /// captures them — including the ones past MAX_HEADER_VIEWS, so the count
    /// describes the request rather than what fit in the view array.
    header_count: usize = 0,
    is_ws_upgrade: bool = false,
    content_type: []const u8 = "",
    range: []const u8 = "",
    // Connection header tokens (comma-list, case-insensitive) — drive keep-alive
    // vs close for the response and whether the connection is re-armed afterwards.
    conn_close: bool = false,
    conn_keepalive: bool = false,
};

/// RFC 7230 1*DIGIT check: non-empty and every byte in '0'..'9'. Rejects the
/// signs and '_' separators Zig's parseInt would otherwise silently accept.
fn isAllAsciiDigits(s: []const u8) bool {
    if (s.len == 0) return false;
    for (s) |ch| {
        if (ch < '0' or ch > '9') return false;
    }
    return true;
}

fn scanRequestHead(request_head: []const u8, first_line_end: usize, header_end: usize, views: *HeaderViews) RequestScan {
    var has_cl = false;
    var has_te = false;
    var content_length: usize = 0;
    var conn_upgrade = false;
    var conn_close = false;
    var conn_keepalive = false;
    var upgrade_ws = false;
    var content_type: []const u8 = "";
    var range: []const u8 = "";
    // A framing reject is recorded but does NOT stop the scan, so WebSocket
    // detection (and the other captures) stays complete — the caller branches on
    // is_ws_upgrade before ever acting on a framing reject.
    var reject: ?FramingResult = null;
    var header_count: usize = 0;

    var pos = first_line_end + 2;
    while (pos < header_end) {
        const line_end = std.mem.findPos(u8, request_head, pos, "\r\n") orelse header_end;
        const line = request_head[pos..line_end];
        pos = line_end + 2;
        if (line.len == 0) break;
        // RFC 7230 §3.2.4: a line beginning with SP/HT is an obs-fold
        // continuation. We don't unfold, and silently dropping it would let a
        // proxy and this server disagree on the header set (a smuggling vector),
        // so reject the message.
        if (line[0] == ' ' or line[0] == '\t') {
            if (reject == null) reject = .{ .reject = .{ .status = 400, .body = "{\"detail\":\"Obsolete line folding not allowed\",\"status\":400}" } };
            continue;
        }
        const colon = std.mem.findScalar(u8, line, ':') orelse continue;
        // RFC 7230 §3.2.4: no whitespace is allowed between field-name and the
        // colon. "Content-Length : 5" is a classic smuggling trick — proxies
        // disagree on whether it names Content-Length. Reject.
        if (colon > 0 and (line[colon - 1] == ' ' or line[colon - 1] == '\t')) {
            if (reject == null) reject = .{ .reject = .{ .status = 400, .body = "{\"detail\":\"Whitespace before header colon\",\"status\":400}" } };
            continue;
        }
        const name = std.mem.trim(u8, line[0..colon], " \t");
        const value = std.mem.trim(u8, line[colon + 1 ..], " \t");

        // Part 2: capture the header view (identical filter to parseHeaders —
        // this point is reached only after the same obs-fold / ws-before-colon /
        // colon-present skips). Overflow past the fixed array flags a fallback.
        if (name.len != 0) {
            header_count += 1;
            if (views.count < MAX_HEADER_VIEWS) {
                views.items[views.count] = .{ .name = name, .value = value };
                views.count += 1;
            } else {
                views.truncated = true;
            }
        }

        if (std.ascii.eqlIgnoreCase(name, "content-length")) {
            if (has_cl) {
                // Duplicate Content-Length — a smuggling vector. Reject.
                if (reject == null) reject = .{ .reject = .{ .status = 400, .body = "{\"detail\":\"Duplicate Content-Length\",\"status\":400}" } };
            } else {
                has_cl = true;
                // RFC 7230 §3.3.2: Content-Length = 1*DIGIT. Zig's parseInt also
                // accepts '_' separators and a leading '+'/'-' sign, so "1_0",
                // "+5", "-0" would sneak through and desync framing. Require every
                // byte to be an ASCII digit before trusting the value.
                if (!isAllAsciiDigits(value)) {
                    if (reject == null) reject = .{ .reject = .{ .status = 400, .body = "{\"detail\":\"Invalid Content-Length\",\"status\":400}" } };
                } else content_length = std.fmt.parseInt(usize, value, 10) catch blk: {
                    if (reject == null) reject = .{ .reject = .{ .status = 400, .body = "{\"detail\":\"Invalid Content-Length\",\"status\":400}" } };
                    break :blk 0;
                };
            }
        } else if (std.ascii.eqlIgnoreCase(name, "transfer-encoding")) {
            has_te = true;
        } else if (std.ascii.eqlIgnoreCase(name, "content-type")) {
            content_type = value;
        } else if (std.ascii.eqlIgnoreCase(name, "range")) {
            range = value;
        } else if (std.ascii.eqlIgnoreCase(name, "connection")) {
            // Connection may be comma-separated: "keep-alive, Upgrade" / "close".
            var vit = std.mem.splitScalar(u8, value, ',');
            while (vit.next()) |part| {
                const tok = std.mem.trim(u8, part, " \t");
                if (std.ascii.eqlIgnoreCase(tok, "upgrade")) {
                    conn_upgrade = true;
                } else if (std.ascii.eqlIgnoreCase(tok, "close")) {
                    conn_close = true;
                } else if (std.ascii.eqlIgnoreCase(tok, "keep-alive")) {
                    conn_keepalive = true;
                }
            }
        } else if (std.ascii.eqlIgnoreCase(name, "upgrade")) {
            if (std.ascii.eqlIgnoreCase(value, "websocket")) upgrade_ws = true;
        }
    }

    const framing: FramingResult = blk: {
        if (has_te) {
            if (has_cl) {
                // TE + CL = smuggling attack (RFC 7230 §3.3.3).
                break :blk .{ .reject = .{ .status = 400, .body = "{\"detail\":\"Conflicting Transfer-Encoding and Content-Length\",\"status\":400}" } };
            }
            break :blk .{ .reject = .{ .status = 501, .body = "{\"detail\":\"Transfer-Encoding not supported\",\"status\":501}" } };
        }
        if (reject) |r| break :blk r;
        break :blk .{ .ok = content_length };
    };

    return .{
        .framing = framing,
        .header_count = header_count,
        .is_ws_upgrade = conn_upgrade and upgrade_ws,
        .content_type = content_type,
        .range = range,
        .conn_close = conn_close,
        .conn_keepalive = conn_keepalive,
    };
}

fn handleConnection(stream: py.NetStream, tstate: ?*py.PyThreadState) void {
    // Slowloris protection: if the client sends nothing for the idle timeout,
    // read() times out and the worker is freed. No kqueue needed — just a socket
    // option. Same knob (HYPER_IDLE_TIMEOUT_MS) as the reactor idle sweep so both
    // modes drop a silent client on the same deadline; `none` leaves it unbounded.
    setRecvTimeout(stream.handle, server_config.idle_timeout_ms);
    // Bound blocking writes too: a zero-window / slow-reading client must not be
    // able to pin this worker forever on a writev.
    setSendTimeout(stream.handle, server_config.send_timeout_ms);

    // Per-connection carry-over: a pipelined/eagerly-sent request N+1 read
    // alongside request N seeds the next iteration instead of being dropped.
    // Only `len` says what is valid, so the buffer is left unwritten: a
    // struct literal compiled to an 8,200-byte bzero per dispatch.
    var st: ConnState = undefined;
    st.len = 0;
    while (true) {
        handleOneRequest(stream, tstate, &st) catch |e| {
            // A WebSocket that transferred ownership owns its own fd close
            // (via _ws_release) — closing here would double-close a possibly
            // reused fd. Every other exit closes the socket normally.
            if (e != error.WebSocketReleased) stream.close();
            return;
        };
        // Honor Connection: close (and HTTP/1.0 default-close): FIN promptly
        // instead of looping into a blocking read that hangs until SO_RCVTIMEO —
        // which would pin this worker for the whole idle timeout. A server that
        // is shutting down keeps no connection alive either: a response finished
        // during the drain (a stream told to end) would otherwise hold the drain
        // for the idle timeout waiting for a next request that never comes here.
        if (_conn_close or shutdown_flag.load(.acquire)) {
            stream.close();
            return;
        }
    }
}

fn handleOneRequest(stream: py.NetStream, tstate: ?*py.PyThreadState, st: *ConnState) !void {
    // Reclaim the previous request's transient arena allocations (header list)
    // with retain_capacity, so this request's parseHeaders reuses that memory
    // instead of hitting the global allocator. Everything the arena backs lives
    // and dies within this one call.
    reqArenaReset();
    _write_failed = false;
    _conn_close = false;
    _req_is_head = false;

    // Phase 1: ensure a full header block is buffered. st.buf[0..st.len] holds
    // carry-over from a prior read that pulled in (part of) this request — reuse
    // it and only read() when more bytes are actually needed. In reactor mode
    // this is also what lets a re-armed connection whose next request was already
    // buffered make progress WITHOUT waiting for a fresh kevent.
    var total_read: usize = st.len;
    // Bytes of st.buf belonging to THIS request; the remainder (buf[consumed..])
    // is carry-over for the next request. maxInt until the boundary is known, so
    // any early error exit (all of which close the connection) carries nothing.
    var consumed: usize = std.math.maxInt(usize);
    defer {
        const cs = @min(consumed, total_read);
        if (cs < total_read) {
            // checked: cs is @min(consumed, total_read) and total_read is at most st.buf.len, so both
            // slices lie inside the buffer and the destination is the shorter of the two.
            std.mem.copyForwards(u8, st.buf[0 .. total_read - cs], st.buf[cs..total_read]);
            st.len = total_read - cs;
        } else {
            st.len = 0;
        }
    }

    var header_end_pos: ?usize = std.mem.find(u8, st.buf[0..total_read], "\r\n\r\n");
    while (header_end_pos == null and total_read < st.buf.len) {
        const n = if (_reactor_worker) switch (stream.tryRead(st.buf[total_read..])) {
            .n => |got| got,
            .closed => return error.ConnectionClosed,
            .would_block => {
                // Nothing more buffered and the head is incomplete: every byte
                // read so far is carry, kept for the dispatch that resumes it.
                consumed = 0;
                return error.RequestIncomplete;
            },
        } else if (total_read == 0)
            // None of a request yet: an idle read, which shutdown may end.
            readIdle(stream, st.buf[0..]) catch return error.ReadError
        else
            stream.read(st.buf[total_read..]) catch return error.ReadError;
        if (n == 0) return error.ConnectionClosed;
        // Re-scan from just before the freshly appended bytes so a \r\n\r\n split
        // across two reads is still found.
        const scan_from = if (total_read >= 3) total_read - 3 else 0;
        total_read += n;
        header_end_pos = std.mem.findPos(u8, st.buf[0..total_read], scan_from, "\r\n\r\n");
    }
    if (total_read == 0) return error.ConnectionClosed;

    const he = header_end_pos orelse {
        sendTerminalError(stream, 431, "Request Header Fields Too Large");
        return error.HeadersTooLarge;
    };

    const request_head = st.buf[0..total_read];

    // Phase 2: Parse the first line to get method + path (cheap — no allocs)
    const first_line_end = std.mem.find(u8, request_head, "\r\n") orelse return error.ConnectionClosed;
    const first_line = request_head[0..first_line_end];

    var parts = std.mem.splitScalar(u8, first_line, ' ');
    const method = parts.next() orelse return error.ConnectionClosed;
    const raw_path = parts.next() orelse return error.ConnectionClosed;

    const q_idx = std.mem.find(u8, raw_path, "?");
    const path = if (q_idx) |i| raw_path[0..i] else raw_path;
    const query_string = if (q_idx) |i| raw_path[i + 1 ..] else "";

    // HEAD gets the identical headers a GET would but zero body bytes (RFC 7230
    // §3.3.3). The response writers read this threadlocal to suppress the body on
    // every dispatch path (static/file/native/db/python/Django) at once.
    _req_is_head = std.mem.eql(u8, method, "HEAD");

    // Phase 2.5: ONE header-block traversal captures everything the downstream
    // paths need — framing (Content-Length / Transfer-Encoding), WebSocket
    // upgrade (Connection / Upgrade), Content-Type (multipart) and Range — so no
    // later phase re-scans the header bytes.
    // Clamp the start: when the request line is terminated by the SAME CRLF that
    // begins the CRLF-CRLF header terminator (e.g. "GET /\r\n\r\n" — no version,
    // no headers), first_line_end == he, so first_line_end+2 > he and the naive
    // slice [first_line_end+2 .. he] is INVERTED → an out-of-bounds panic that
    // crashed the worker on a 9-byte unauthenticated request (remote DoS). @min
    // yields an empty header section for that degenerate case instead.
    const headers_section = request_head[@min(first_line_end + 2, he)..he];
    // Part 2: the single header walk also fills the HeaderView array (slices into
    // request_head/st.buf, alive through dispatch) for the consuming paths.
    var hviews: HeaderViews = .{};
    const scan = scanRequestHead(request_head, first_line_end, he, &hviews);

    // The header-count ceiling, applied on the one server this platform ships.
    // It is checked here — before the WebSocket ladder, before framing, before
    // any of it reaches Python — because the count is what drives the dict the
    // dispatch path builds, and a ceiling applied after the allocation is not a
    // ceiling. 431 is the status for a header block the server will not accept,
    // and the connection closes because the request was never framed.
    if (scan.header_count > server_config.max_request_headers) {
        sendTerminalError(stream, 431, "Too many header fields");
        return error.HeadersTooLarge;
    }

    // WebSocket upgrade is checked BEFORE framing (a WS upgrade is bodyless and
    // hands the fd off, so it never carries over — and the old code ran this
    // check ahead of framing). The handshake sub-scans only run on real upgrades.
    if (scan.is_ws_upgrade) {
        // Ordered pre-handshake gate. Everything that can disqualify the upgrade
        // is decided while the connection is still plain HTTP, so a rejection is
        // an HTTP status that a proxy, a load balancer and ordinary client
        // tooling can all see — never a completed 101 followed by a WebSocket
        // close frame that no proxy in front of us is watching for.
        //
        // RFC 6455 §4.1: the opening handshake is a GET over HTTP/1.1. Anything
        // else is a client that cannot speak the protocol it is asking to be
        // upgraded to, and committing the socket to it helps no one.
        if (!std.mem.eql(u8, method, "GET")) {
            sendTerminalError(stream, 405, "WebSocket upgrade requires GET");
            return error.ConnectionClosed;
        }
        if (!std.mem.endsWith(u8, first_line, "HTTP/1.1")) {
            sendTerminalError(stream, 400, "WebSocket upgrade requires HTTP/1.1");
            return error.ConnectionClosed;
        }
        // A repeated Authorization / Origin / Sec-WebSocket-Key /
        // Sec-WebSocket-Version makes the request mean different things to
        // different hops (first-wins here, last-wins at the edge). Refuse the
        // ambiguity rather than pick a winner.
        if (ws.hasDuplicateSecurityHeader(headers_section)) {
            sendTerminalError(stream, 400, "Duplicate WebSocket security header");
            return error.ConnectionClosed;
        }
        // RFC 6455 §4.2.1: the client MUST offer version 13. If it names any
        // other version, reject with 426 and advertise the version we speak so
        // the client can retry — the upgrade is NOT completed. An absent header
        // is tolerated (lenient): a compliant client always sends 13, and
        // rejecting its absence would regress clients/tests that omit it, while
        // the conformance-critical case is an explicit non-13 offer.
        {
            var vit = std.mem.splitSequence(u8, headers_section, "\r\n");
            while (vit.next()) |line| {
                if (line.len == 0) break;
                const colon = std.mem.findScalar(u8, line, ':') orelse continue;
                if (std.ascii.eqlIgnoreCase(std.mem.trim(u8, line[0..colon], " "), "sec-websocket-version")) {
                    const ver = std.mem.trim(u8, line[colon + 1 ..], " ");
                    if (!std.mem.eql(u8, ver, "13")) {
                        sendTerminalErrorWithHeaders(
                            stream,
                            426,
                            "\r\nSec-WebSocket-Version: 13",
                            "Upgrade Required: this server speaks WebSocket version 13",
                        );
                        return error.ConnectionClosed;
                    }
                    break;
                }
            }
        }
        const ws_key = ws.getWebSocketKey(headers_section) orelse {
            sendTerminalError(stream, 400, "Missing Sec-WebSocket-Key");
            return error.ConnectionClosed;
        };
        // §4.1: the key is a base64-encoded 16-byte nonce. A malformed key can
        // only yield an Accept value the client will reject — catch it here,
        // while a 400 is still possible, instead of after the 101.
        if (!ws.isValidWebSocketKey(ws_key)) {
            sendTerminalError(stream, 400, "Invalid Sec-WebSocket-Key");
            return error.ConnectionClosed;
        }
        // §4.2.2: the subprotocol the server names in the handshake must be one
        // the client offered. The client's header has no length this process
        // chooses, so it is checked HERE, on the last rung where a status is
        // still possible: after the 101 there is nothing to refuse with, and a
        // subprotocol shortened to fit the handshake would name one the client
        // never asked for — which the client is required to fail the connection
        // over, having already cost it a completed handshake and us a slot.
        const subprotocol = ws.getWebSocketProtocol(headers_section);
        if (!ws.isEchoableSubprotocol(subprotocol)) {
            sendTerminalError(stream, 400, "Sec-WebSocket-Protocol too long");
            return error.ConnectionClosed;
        }
        // Route lookup and the route's optional upgrade guard, both BEFORE the
        // 101. An unknown path is a 404 that never becomes a WebSocket, and a
        // policy denial is the status the guard chose — visible to every proxy
        // and rate limiter in front of us, and costing neither a completed
        // handshake nor a connection registry slot. The response is status-only:
        // a denial must not reflect anything back to an unauthenticated peer.
        // The pattern is resolved through the WebSocket radix trie, so a
        // parameterized route matches a real path and the captured parameters
        // travel with the decision into the dispatch below.
        var gate = ws.preUpgrade(path, query_string, headers_section, tstate);
        if (gate.status != 0) {
            sendTerminalError(stream, gate.status, "");
            return error.ConnectionClosed;
        }
        // From here the gate holds an owned reference to the route; every exit
        // that does not reach handleWebSocket must hand it back.
        // Admission: take a connection slot before committing to the upgrade, so
        // a server at capacity sheds with a 503 the client can act on rather
        // than accepting a connection it has no worker left to serve. Ownership
        // passes to handleWebSocket below, which transfers it to the connection
        // or returns it; only the handshake-write failure between here and there
        // is ours to unwind.
        if (!ws.tryAcquireWsSlot()) {
            ws.releaseUpgrade(&gate, tstate);
            sendTerminalError(stream, 503, "");
            return error.ConnectionClosed;
        }
        // permessage-deflate is intentionally NOT negotiated: the receive path
        // never decompressed RSV1 frames (it returned the compressed bytes as-is),
        // so advertising it produced garbage. Declining the extension keeps us
        // honest and lets the frame parser reject any reserved bit (RFC 6455 §5.2).
        ws.sendHandshakeEx(stream, ws_key, subprotocol, false) catch {
            ws.releaseWsSlot();
            ws.releaseUpgrade(&gate, tstate);
            sendTerminalError(stream, 500, "WebSocket handshake failed");
            return error.ConnectionClosed;
        };
        // Handshake complete — hand the connection to the WebSocket layer, which
        // takes ownership of both the admission slot and the gate's route.
        // WebSocketReleased means _ws_release owns the fd close; skip our close.
        const transferred = ws.handleWebSocket(stream, gate, path, query_string, headers_section, tstate);
        return if (transferred) error.WebSocketReleased else error.ConnectionClosed;
    }

    // Keep-alive decision (RFC 7230 §6.1). HTTP/1.1 keeps the connection alive
    // unless the client sent `Connection: close`; HTTP/1.0 closes by default
    // unless it sent `Connection: keep-alive`. The response builders emit the
    // matching Connection token, and the per-connection loop closes (rather than
    // re-arming) when this is set, so a `Connection: close` request gets a prompt
    // FIN instead of hanging until SO_RCVTIMEO — which in threaded mode would pin
    // a worker for the whole idle timeout.
    const is_http10 = std.mem.endsWith(u8, first_line, "HTTP/1.0");
    _conn_close = scan.conn_close or (is_http10 and !scan.conn_keepalive);

    // Phase 3: unified, smuggling-safe framing for EVERY route — the exact body
    // length pins the request boundary, which is what makes carry-over exact.
    var content_length: usize = 0;
    switch (scan.framing) {
        .ok => |cl| content_length = cl,
        .reject => |rj| {
            sendTerminalResponse(stream, rj.status, "application/json", rj.body);
            return error.BadFraming; // ambiguous framing — never keep-alive
        },
    }

    // Phase 4: read the body ONCE, up front, for every downstream path. This
    // pins the request boundary and drains the body even for handlers that
    // ignore it (static, 404, …), keeping the stream byte-aligned for the next
    // keep-alive request. A body larger than the already-buffered prefix is read
    // into its own allocation (never over-reads past the body); an over-large
    // body streams (Python pulls chunks) and forces a close afterwards.
    const already_read_body = request_head[he + 4 .. total_read];
    const use_streaming = content_length > server_max_body_size;
    var body: []const u8 = "";
    var body_owned: ?[]u8 = null;
    defer if (body_owned) |b| allocator.free(b);
    defer _stream_body = .{};

    if (content_length == 0) {
        body = ""; // No body — any excess bytes are the NEXT pipelined request.
    } else if (use_streaming) {
        _stream_body = .{
            .stream = stream,
            .content_length = content_length,
            .bytes_read = 0,
            .already_read = already_read_body,
            .already_read_offset = 0,
            .started_ms = nowMonoMs(),
        };
        body = ""; // Python pulls chunks via _read_body_chunk().
    } else if (already_read_body.len >= content_length) {
        body = already_read_body[0..content_length];
    } else if (_reactor_worker and content_length <= st.buf.len - (he + 4)) {
        // The whole request fits the connection buffer, so a reactor worker
        // reads the rest of the body there without blocking, and parks the
        // connection when the client has sent no more (the same carry-and-
        // re-arm the head uses): eight partial bodies otherwise held eight of
        // sixty-four workers for the whole receive timeout. The resume
        // re-parses the head from the carried bytes. Bytes past the body are
        // the next pipelined request, left in the buffer as carry-over.
        const request_end = he + 4 + content_length;
        while (total_read < request_end) {
            switch (stream.tryRead(st.buf[total_read..])) {
                .n => |got| total_read += got,
                .closed => return error.ConnectionClosed,
                .would_block => {
                    consumed = 0;
                    return error.RequestIncomplete;
                },
            }
        }
        body = st.buf[he + 4 .. request_end];
    } else {
        // A body larger than the connection buffer, in its own allocation — or
        // the one this connection parked part-way, when a reactor worker is
        // resuming it (the head was re-parsed from the carry, so nothing of the
        // body is in the buffer and the stash holds all of it so far).
        var full_body: []u8 = undefined;
        var body_read: usize = 0;
        if (if (_reactor_worker) takeBody(stream.handle) else null) |resumed| {
            full_body = resumed.buf;
            body_read = resumed.read;
        } else {
            full_body = allocator.alloc(u8, content_length) catch {
                sendTerminalResponse(stream, 500, "application/json", "{\"detail\":\"Out of memory\",\"status\":500}");
                return error.ConnectionClosed;
            };
            @memcpy(full_body[0..already_read_body.len], already_read_body);
            body_read = already_read_body.len;
        }
        body_owned = full_body;
        while (body_read < content_length) {
            if (_reactor_worker) {
                switch (stream.tryRead(full_body[body_read..content_length])) {
                    .n => |got| body_read += got,
                    .closed => return error.ConnectionClosed, // truncated body — close
                    .would_block => {
                        // Park: the head goes back as carry, the body so far to
                        // the body stash; the allocation changes hands there.
                        if (!stashBody(stream.handle, .{ .buf = full_body, .read = body_read })) {
                            return error.ConnectionClosed;
                        }
                        body_owned = null;
                        total_read = he + 4;
                        consumed = 0;
                        return error.RequestIncomplete;
                    },
                }
            } else {
                const n = stream.read(full_body[body_read..content_length]) catch return error.ReadError;
                if (n == 0) return error.ConnectionClosed; // truncated body — close
                body_read += n;
            }
        }
        body = full_body;
    }
    // The request occupies buf[0 .. he+4+content_length] when the body is fully
    // buffered; when it isn't (large body read separately, or streaming), the min
    // clamps to total_read so no next-request bytes are mis-attributed and no
    // partial body is mis-carried.
    consumed = @min(he + 4 + content_length, total_read);

    // Phase 5: route match + dispatch. Every arm funnels through `break :dispatch`
    // to the single tail so an over-large (streamed) body can force a close —
    // its exact drain can't be guaranteed across all handler types.
    dispatch: {
        // A path that is not UTF-8 once percent-decoded names no route: the
        // unified 404, before any lookup — static, native, db, Python or the
        // Django fallback. Handing it on meant a handler read its bytes escaped
        // here and replaced with U+FFFD under ASGI: two readings of one path.
        // bounded: scratch for the decoded path; decodedIsText takes the request arena for a
        // longer one, so its length is never the input's limit.
        var path_scratch: [256]u8 = undefined;
        const path_is_text = path_param.decodedIsText(path, &path_scratch, reqAllocator()) catch {
            sendErrorResponse(stream, 503, "Service Unavailable");
            break :dispatch;
        };
        if (!path_is_text) {
            sendErrorResponse(stream, 404, "Not Found");
            break :dispatch;
        }
        const rt = servingRouter();
        // HEAD is an implicit alias for GET: HyperApp.run registers only the
        // GET route with the Zig router (the GET→HEAD twin lives in the Python
        // Router._route_map, which never reaches native), so HEAD on a GET-only
        // endpoint used to 404 in production while it 200s under ASGI. Mirror
        // ASGI: when there is no explicit HEAD route, dispatch the GET handler —
        // the response funnels already strip the body for HEAD (_req_is_head).
        //
        // Part 4: fill `match` in place (no by-value RouteMatch copy). `match` is
        // left with an empty, safe-to-deinit owned_values on a miss.
        var match: router_mod.RouteMatch = undefined;
        match.owned_values = .empty;

        // ── Route-table borrow ──
        // What the match hands back — the handler key, the entry box, the Python
        // callable, every string those point into — is borrowed from the registry
        // for the whole of this request, which for a streamed response means for
        // as long as the stream lives. A route replaced in the meantime does not
        // give any of it back until this census says every borrower has finished.
        const table_slot = route_epoch.slot();
        route_epoch.beginRequest(table_slot);
        defer route_epoch.endRequest(table_slot);

        // ── Route-table read window ──
        // The trie and the dispatch map are mutable: registering a route
        // reallocates node arrays and rehashes the map whose entry addresses are
        // stamped into those nodes. Registration takes this window exclusively,
        // so the walk below and the one dispatch-entry load after it see a table
        // nobody is rewriting. The window closes as soon as the entry is in hand
        // — it deliberately does NOT cover running the handler, which can hold a
        // streamed response open for minutes.
        route_epoch.enterTable(table_slot);
        const matched = rt.findRouteInto(method, path, &match) or
            (_req_is_head and rt.findRouteInto("GET", path, &match));
        // Resolve the dispatch entry here, inside the window: `match.data` is the
        // address the trie node was stamped with, and the fallback probe reads
        // the dispatch map itself. Both are only meaningful while the table is
        // held. What comes out is a value — the entry POINTERS it carries are
        // boxes, which outlive any rebuild.
        const resolved: ?DispatchEntry = if (!matched)
            null
        else if (match.data != 0)
            @as(*const DispatchEntry, @ptrFromInt(match.data)).*
        else
            dispatch_map.?.get(match.handler_key);
        // A miss on a path some OTHER method serves is a 405 naming those
        // methods, asked here while the table is held. Only misses pay for it.
        // bounded: Method.COUNT — allowedMethods lists each standard method at most once.
        var allowed: [router_mod.Method.COUNT]router_mod.Method = undefined;
        const allowed_count: usize = if (matched) 0 else rt.allowedMethods(path, &allowed, AllowProbe{});
        route_epoch.leaveTable(table_slot);

        if (!matched) {
            // No matching route — Django catch-all (WSGI) if registered: what
            // this application does not serve, Django may.
            if (djangoHandler() != null) {
                dispatchDjango(stream, tstate, method, path, query_string, body, headerItems(&hviews, request_head, first_line_end, he));
                break :dispatch;
            }
            if (allowed_count > 0) {
                // bounded: router_mod.ALLOW_MAX plus the header's own name and line break.
                var allow_header: [router_mod.ALLOW_MAX + 16]u8 = undefined;
                // bounded: router_mod.ALLOW_MAX — formatAllow stops at its buffer.
                var allow_value: [router_mod.ALLOW_MAX]u8 = undefined;
                const value = router_mod.formatAllow(allowed[0..allowed_count], &allow_value);
                const header = std.mem.print(&allow_header, "\r\nAllow: {s}", .{value}) catch "";
                sendErrorResponseWithHeaders(stream, 405, header, "Method Not Allowed");
                break :dispatch;
            }
            // Unified error contract with the ASGI path (HTTPException → JSON
            // {"detail","status"}); previously a bare {"error":...} shape.
            sendResponse(stream, 404, "application/json", "{\"detail\":\"Not Found\",\"status\":404}");
            break :dispatch;
        }
        defer match.deinit();

        // ── APPEND_SLASH parity with ASGI _dispatch ──
        // The Zig radix trie collapses trailing slashes, so `GET /posts` matches
        // a route registered as `/posts/` directly. The ASGI path emits a 301 to
        // the slash-terminated URL in that case (Router.resolve →
        // _APPEND_SLASH_REDIRECT); mirror it here so native == ASGI. The matched
        // route's registered pattern is the tail of handler_key ("METHOD /pattern").
        // Redirects for any method, matching ASGI (which redirects regardless of
        // method). The query string is preserved on the redirect target.
        if (server_config.append_slash and needsAppendSlashRedirect(path, match.handler_key)) {
            // checked: both bufPrints below refuse rather than writing a prefix, and the branch
            // after them skips the redirect entirely when neither fit - a truncated Location is
            // a redirect to a different place.
            var loc_buf: [2048]u8 = undefined;
            const location = if (query_string.len > 0)
                appendSlashLocation(&loc_buf, path, query_string)
            else
                // checked: bufPrint refuses rather than writing a prefix; a null here means no
                // redirect is sent at all.
                std.mem.print(&loc_buf, "\r\nLocation: {s}/", .{path}) catch null;
            if (location) |loc| {
                sendFullResponse(stream, 301, loc, "");
                break :dispatch;
            }
            // Location too long to frame — fall through and serve normally rather
            // than emit a redirect with no target.
        }

        // The entry was resolved inside the table-read window above.
        const de: DispatchEntry = resolved orelse {
            std.debug.print("[ZIG] handler entry missing for key: {s}\n", .{match.handler_key});
            sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
            break :dispatch;
        };

        const entry, const schema_ptr = switch (de) {
            // Static routes — single writeAll of pre-rendered bytes
            .static => |static_entry| {
                if (loadCounter(&_srv_static_counter)) |cnt| cnt.inc(1);
                if (loadCounter(&_srv_responses_counter)) |cnt| cnt.inc(1);
                bumpStatusClass(200);
                // Splice a fresh Date (cheap seqlock read) between the pre-rendered
                // head and body — one writev, still zero body copy.
                // bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is
                // a fixed-width grammar, and httpDate fills precisely that many bytes.
                var date_buf: [HTTP_DATE_LEN]u8 = undefined;
                httpDate(&date_buf);
                // bounded: a fixed Connection value, the literal Server header and a
                // 29-character date - 96 bytes covers it, and the catch below falls back to a
                // fixed header block.
                var dh_buf: [96]u8 = undefined;
                // Connection is spliced here (not baked into head) so a close
                // request gets `Connection: close` on the shared static bytes.
                // bounded: the three fixed-width pieces above; bufPrint refuses rather than
                // overruns and the catch supplies a complete fallback block.
                const date_hdr = std.mem.print(&dh_buf, "\r\nConnection: {s}\r\nServer: HyperDjango\r\nDate: {s}\r\n\r\n", .{ connectionHeaderValue(), date_buf[0..] }) catch "\r\nConnection: close\r\n\r\n";
                // HEAD: identical head (Content-Length is baked into static_entry.head)
                // but zero body bytes (RFC 7230 §3.3.3).
                const static_body: []const u8 = if (_req_is_head) "" else static_entry.body;
                stream.writeAllVectored(&.{ static_entry.head, date_hdr, static_body }) catch {
                    noteWriteFailure();
                };
                break :dispatch;
            },
            // File routes — zero-copy file serving with Range support. The Range
            // header was captured in the single header scan above.
            .file => |file_entry| {
                const range_header: ?[]const u8 = if (scan.range.len > 0) scan.range else null;
                serveFile(stream, file_entry.file_path, file_entry.content_type, range_header);
                break :dispatch;
            },
            // Native FFI routes — no GIL, no Python
            .native => |native_entry| {
                const ffi_resp = callNativeHandler(native_entry.*, method, path, query_string, body, headerItems(&hviews, request_head, first_line_end, he), &match.params);
                const resp_ct = ffi_resp.content_type[0..ffi_resp.content_type_len];
                const resp_body = ffi_resp.body[0..ffi_resp.body_len];
                sendResponse(stream, ffi_resp.status_code, resp_ct, resp_body);
                break :dispatch;
            },
            // DB routes — full Zig request cycle, no Python, no GIL
            .db => |db_entry| {
                // The CORS answer for THIS request, resolved before the
                // responder runs because the responder writes the response and
                // its fn-pointer signature carries nothing per-request. Cleared
                // afterwards so the next request on this thread — of any kind —
                // cannot inherit it.
                db_cors_block = dbRouteCorsBlock(headerValue(headerItems(&hviews, request_head, first_line_end, he), "origin"));
                defer db_cors_block = "";
                db.handleDbRoute(stream, db_entry, body, &match.params, query_string, &sendDbRouteResponse, &sendDbRouteError);
                break :dispatch;
            },
            // Python handler — fall through to the shared Python dispatch below.
            .python => |pyd| .{ pyd.entry.*, pyd.schema },
        };

        // A path segment that does not read as the converter its pattern
        // declares (`/items/abc` on `{id:int}`) means this route does not
        // describe this request, so it gets exactly what an unmatched path gets.
        // Judged here, before the GIL and before any handler shape is chosen,
        // so no dispatch arm below can hand a handler a value the converter
        // could not have produced.
        switch (typedPathParamsMatch(&entry, &match.params)) {
            .match => {},
            .refused => {
                if (djangoHandler() != null) {
                    dispatchDjango(stream, tstate, method, path, query_string, body, headerItems(&hviews, request_head, first_line_end, he));
                    break :dispatch;
                }
                sendResponse(stream, 404, "application/json", "{\"detail\":\"Not Found\",\"status\":404}");
                break :dispatch;
            },
            .failed => {
                sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
                break :dispatch;
            },
        }

        // ── Ultra-fast path: simple handlers that don't need headers or body ──
        switch (entry.handler_tag) {
            .simple_sync_noargs => {
                if (cache_noargs_responses) {
                    if (getCachedResponse(match.handler_key)) |cached| {
                        sendResponse(stream, cached.status, cached.content_type, cached.body);
                        break :dispatch;
                    }
                    callPythonNoArgsCaching(tstate, entry, stream, match.handler_key);
                } else {
                    callPythonNoArgs(tstate, entry, stream);
                }
                break :dispatch;
            },
            .simple_sync => {
                // The cache key is the whole request this handler answers: the
                // method, the path, and the query string that selects WHICH
                // answer. All three come from the wire and none of them has a
                // length this process chooses, so a key that does not fit is
                // refused — the request is answered by calling the handler,
                // uncached, exactly as if caching were off. It must never be
                // answered under a SHORTER key: dropping the query string (or
                // the method with it) makes every long-query request to this
                // path one key, and the first answer is then served to all of
                // them.
                // bounded: every append into this goes through bounds.Builder, which refuses at
                // 1024 rather than writing a prefix - and a request whose key will not fit is
                // answered UNCACHED rather than under a shorter key, which would collapse two
                // different requests onto one answer.
                var cache_key_buf: [1024]u8 = undefined;
                var keyed = false;
                var cache_key: []const u8 = &.{};
                if (cache_noargs_responses) {
                    var kb = py.bounds.Builder.init(&cache_key_buf);
                    // bounded: every append goes through the Builder, which
                    // refuses at 1024 rather than writing a prefix.
                    if (buildRequestCacheKey(&kb, method, path, query_string)) {
                        cache_key = kb.written();
                        keyed = true;
                    }
                }
                if (keyed) {
                    if (getCachedResponse(cache_key)) |cached| {
                        sendResponse(stream, cached.status, cached.content_type, cached.body);
                        break :dispatch;
                    }
                    callPythonVectorcallCaching(tstate, entry, query_string, &match.params, stream, cache_key);
                } else {
                    callPythonVectorcall(tstate, entry, query_string, &match.params, stream);
                }
                break :dispatch;
            },
            else => {},
        }

        // ── Full path: body already read in Phase 4. The full header list is
        // NOT re-walked here (Part 2) — only the .enhanced arm needs it, and it
        // consumes the HeaderView array the single scanRequestHead pass filled. ──

        // Pre-GIL multipart detection — Content-Type came from the single header
        // scan; boundary points into st.buf (alive through dispatch).
        var multipart_boundary: ?[]const u8 = null;
        if (body.len > 0 and scan.content_type.len >= "multipart/form-data".len and
            std.ascii.startsWithIgnoreCase(scan.content_type, "multipart/form-data"))
        {
            multipart_boundary = extractBoundaryFromContentType(scan.content_type);
        }

        // Pre-GIL body validation. A route that has a body schema attached gets
        // its body checked here, on the worker thread, with the GIL untouched —
        // so a body that is certainly wrong is answered without ever competing
        // for the interpreter, and the check itself runs in parallel across
        // every worker. A body that passes is handled exactly as an unschema'd
        // one: the schema describes what is CERTAINLY invalid, and Python
        // remains the authority on everything else.
        //
        // The schema pointer came from the unified dispatch entry, so this costs
        // one already-loaded field on routes that have no schema.
        //
        // Only a body Python will read as JSON is checked. A declared body
        // model also accepts a form post (urlencoded or multipart), which
        // Python reads as form fields — judged here as JSON it would be refused
        // as malformed, a 400 for a body the application accepts.
        if (body.len > 0 and !isFormContentType(scan.content_type)) {
            if (schema_ptr) |sp| {
                switch (dhi.validateJson(body, sp)) {
                    .ok => {},
                    .err => |ve| {
                        defer ve.deinit();
                        sendResponse(stream, ve.status_code, "application/json", ve.body);
                        break :dispatch;
                    },
                }
            }
        }

        switch (entry.handler_tag) {
            // unreachable: both tags are dispatched by the branch above this switch, which
            // returns; the switch is reached only for the tags it does not handle.
            .simple_sync_noargs, .simple_sync => unreachable, // handled above
            .body_sync => {
                callPythonHandlerDirect(tstate, entry, query_string, body, &match.params, stream);
            },
            .enhanced => {
                const stream_cl: usize = if (use_streaming) content_length else 0;
                const resp = callPythonHandler(tstate, entry, method, path, query_string, body, headerItems(&hviews, request_head, first_line_end, he), &match.params, multipart_boundary, stream_cl, stream.handle);
                defer resp.deinit();
                if (resp.stream_pull) |pull_fn| {
                    // Chunked/streaming response: drive the Python pull callable
                    // one chunk at a time, writing Transfer-Encoding: chunked
                    // frames. sendChunkedResponse CONSUMES (decrefs) pull_fn and
                    // requires the GIL released (callPythonHandler already did).
                    sendChunkedResponse(stream, tstate, resp.status_code, resp.content_type, resp.extra_headers, pull_fn);
                } else if (resp.extra_headers.len > 0) {
                    sendResponseWithExtraHeaders(stream, resp.status_code, resp.content_type, resp.extra_headers, resp.body);
                } else {
                    sendResponse(stream, resp.status_code, resp.content_type, resp.body);
                }
            },
        }
    }

    // A failed/partial response write means the client never got the full
    // response bytes — the connection is desynced, so close instead of serving
    // the next keep-alive request on a stream at an unknown offset.
    if (_write_failed) return error.ConnectionClosed;

    // An over-large (streamed) body can't be guaranteed byte-exactly drained by
    // every handler type, so never keep-alive after one — close instead of
    // risking a mis-framed follow-up request.
    if (use_streaming) return error.ConnectionClosed;
}

// ── FFI native handler dispatch (no GIL, no Python) ─────────────────────────

fn callNativeHandler(
    entry: NativeHandlerEntry,
    method: []const u8,
    path: []const u8,
    query_string: []const u8,
    body: []const u8,
    headers: []const HeaderPair,
    params: *const router_mod.RouteParams,
) FfiResponse {
    // Header + param parallel arrays now live in fixed stack buffers (mirroring
    // the vectorcall path), so the common case does ZERO per-request heap allocs.
    // A request with more than MAX_FFI_HEADERS headers falls back to a single
    // heap block for the header arrays only; path params are bounded by the
    // router's MAX_ROUTE_PARAMS and always fit on the stack.
    const pentries = params.entries();
    // bounded: RouteParams holds at most router_mod.MAX_ROUTE_PARAMS entries —
    // its own add() refuses past that — and MAX_FFI_PARAMS is that constant, so
    // this @min never actually shortens anything.
    const pcount = @min(pentries.len, MAX_FFI_PARAMS);

    var h_names_stack: [MAX_FFI_HEADERS][*c]const u8 = undefined;
    // checked: the header count is clamped to MAX_FFI_HEADERS before these are filled, and the
    // loop below runs to that clamped count.
    var h_name_lens_stack: [MAX_FFI_HEADERS]usize = undefined;
    var h_values_stack: [MAX_FFI_HEADERS][*c]const u8 = undefined;
    // checked: the same clamped header count.
    var h_value_lens_stack: [MAX_FFI_HEADERS]usize = undefined;

    const hcount = headers.len;
    const over_cap = hcount > MAX_FFI_HEADERS;
    // Heap fallback for the rare over-cap case only; freed on return.
    const heap_names: ?[][*c]const u8 = if (over_cap) allocator.alloc([*c]const u8, hcount) catch return ffiError() else null;
    defer if (heap_names) |s| allocator.free(s);
    const heap_name_lens: ?[]usize = if (over_cap) allocator.alloc(usize, hcount) catch return ffiError() else null;
    defer if (heap_name_lens) |s| allocator.free(s);
    const heap_values: ?[][*c]const u8 = if (over_cap) allocator.alloc([*c]const u8, hcount) catch return ffiError() else null;
    defer if (heap_values) |s| allocator.free(s);
    const heap_value_lens: ?[]usize = if (over_cap) allocator.alloc(usize, hcount) catch return ffiError() else null;
    defer if (heap_value_lens) |s| allocator.free(s);

    const h_names: [][*c]const u8 = heap_names orelse h_names_stack[0..hcount];
    const h_name_lens: []usize = heap_name_lens orelse h_name_lens_stack[0..hcount];
    const h_values: [][*c]const u8 = heap_values orelse h_values_stack[0..hcount];
    const h_value_lens: []usize = heap_value_lens orelse h_value_lens_stack[0..hcount];

    for (headers, 0..) |h, i| {
        h_names[i] = h.name.ptr;
        h_name_lens[i] = h.name.len;
        h_values[i] = h.value.ptr;
        h_value_lens[i] = h.value.len;
    }

    var p_names: [MAX_FFI_PARAMS][*c]const u8 = undefined;
    // checked: pcount is @min(pentries.len, MAX_FFI_PARAMS) above, and the loop below runs to
    // pcount.
    var p_name_lens: [MAX_FFI_PARAMS]usize = undefined;
    var p_values: [MAX_FFI_PARAMS][*c]const u8 = undefined;
    // checked: the same clamped parameter count.
    var p_value_lens: [MAX_FFI_PARAMS]usize = undefined;
    for (pentries[0..pcount], 0..) |pe, i| {
        p_names[i] = pe.key.ptr;
        p_name_lens[i] = pe.key.len;
        p_values[i] = pe.value.ptr;
        p_value_lens[i] = pe.value.len;
    }

    const ffi_req = FfiRequest{
        .method = method.ptr,
        .method_len = method.len,
        .path = path.ptr,
        .path_len = path.len,
        .query_string = query_string.ptr,
        .query_len = query_string.len,
        .body = body.ptr,
        .body_len = body.len,
        .header_names = h_names.ptr,
        .header_name_lens = h_name_lens.ptr,
        .header_values = h_values.ptr,
        .header_value_lens = h_value_lens.ptr,
        .header_count = hcount,
        .param_names = &p_names,
        .param_name_lens = &p_name_lens,
        .param_values = &p_values,
        .param_value_lens = &p_value_lens,
        .param_count = pcount,
    };

    return entry.handler_fn(&ffi_req);
}

const MAX_FFI_HEADERS: usize = 64;
const MAX_FFI_PARAMS: usize = router_mod.MAX_ROUTE_PARAMS;

fn ffiError() FfiResponse {
    const body = "{\"detail\":\"Internal Server Error\",\"status\":500}";
    return .{
        .status_code = 500,
        .content_type = "application/json",
        .content_type_len = 16,
        .body = body,
        .body_len = body.len,
    };
}

// ── Tuple ABI helper ─────────────────────────────────────────────────────────
// Python fast handlers return (status_code, content_type, body_str).
// Unpack and send — no dict key lookups, no hash computation.

/// Convert a Python status object into a validated u16. `PyLong_AsLong` returns
/// -1 with a pending exception on a non-int (and any out-of-range int would be
/// UB through a bare @intCast under ReleaseFast). Clear any pending exception and
/// clamp to the valid HTTP range, falling back to 500 — mirrors the enhanced
/// path's validation so the fast paths can never crash or leak an exception.
/// PyUnicode_AsUTF8 that clears the exception it sets on failure. A non-str
/// content_type/body/header makes AsUTF8 return NULL and set TypeError; a str
/// with lone surrogates sets UnicodeEncodeError. Left uncleared, that stale
/// exception rides the reused per-worker tstate into the NEXT request and
/// corrupts its Vectorcall/Call (same class as the status-code fix). Callers
/// use the returned optional and fall back safely.
fn asUtf8OrClear(obj: ?*c.PyObject) [*c]const u8 {
    const s = c.PyUnicode_AsUTF8(obj);
    if (s == null) c.PyErr_Clear();
    return s;
}

/// Build a Python `str` from raw peer bytes LOSSLESSLY via Latin-1, matching the
/// ASGI path (request.py `from_asgi` decodes header names/values and the query
/// string with `latin-1`). Latin-1 maps every byte 0..=255 to a code point, so
/// this NEVER fails and therefore NEVER leaves a pending exception on the reused
/// per-worker tstate — unlike `py.newString` (PyUnicode_FromStringAndSize),
/// which raises UnicodeDecodeError on any non-UTF-8 byte and, left uncleared,
/// rides into the current Vectorcall and poisons the NEXT request (F1). Use at
/// every wire-bytes→str site so the native path is both leak-free and byte-for-
/// byte ASGI-equivalent. Only returns null on genuine allocation failure.
fn newStrLossless(s: []const u8) ?*c.PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes.
    return c.PyUnicode_DecodeLatin1(@ptrCast(s.ptr), @intCast(s.len), null);
}

/// Decode already-percent-decoded PATH bytes as UTF-8 with the `surrogateescape`
/// error handler. A real ASGI server (uvicorn/hypercorn) exposes `scope["path"]`
/// UTF-8-decoded (ASGI spec: "percent-encoded sequences and UTF-8 byte sequences
/// decoded into characters"), so `request.path` and `path_params` must be UTF-8,
/// NOT Latin-1 — otherwise a non-ASCII path (e.g. `/caf%C3%A9`) would decode to
/// mojibake on the native path only. `surrogateescape` maps any invalid byte to a
/// lone surrogate, so like `newStrLossless` it NEVER raises and never leaves a
/// pending exception (F1). Headers/method/query stay Latin-1 (matching
/// request.py `from_asgi`, which Latin-1-decodes those). Null only on OOM.
/// A path that is not UTF-8 never gets here: dispatch answers it with the
/// unified 404 first (`path_param.decodedIsText`), so the handler never sees
/// a surrogate this decoder would produce.
fn newStrPathUtf8(s: []const u8) ?*c.PyObject {
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes.
    return c.PyUnicode_DecodeUTF8(@ptrCast(s.ptr), @intCast(s.len), "surrogateescape");
}

fn parseStatusCode(sc_obj: *c.PyObject) u16 {
    const code = c.PyLong_AsLong(sc_obj);
    if (code == -1 and c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        return 500;
    }
    // checked: the test on this line admits only a status in 100..599, which fits u16;
    // everything else becomes 500.
    if (code >= 100 and code <= 599) return @intCast(code);
    return 500;
}

/// Read the handler-supplied extra-header block out of response tuple slot 3.
/// The block is a pre-formatted "\r\nKey: Value" string (or None) built by the
/// Python side, which has already sanitized every name and value.
fn tupleExtraHeaders(result: *c.PyObject) []const u8 {
    if (c.PyTuple_Size(result) <= 3) return "";
    const eh_obj = py.PyTuple_GetItem(result, 3) orelse {
        c.PyErr_Clear();
        return "";
    };
    if (py.isNone(eh_obj) or c.PyUnicode_Check(eh_obj) == 0) return "";
    if (asUtf8OrClear(eh_obj)) |cs| return std.mem.span(cs);
    return "";
}

/// Send a response that carries a handler-supplied extra-header block.
/// Content-Type is prefixed here so the header block Zig writes is complete.
///
/// Fails closed: when the block cannot be serialized at all, the response
/// becomes a 500 rather than a success with every extra header silently
/// missing. Dropping headers is not a milder outcome than failing — a login
/// that answers 200 without its Set-Cookie is an invisible auth failure.
fn sendResponseWithExtraHeaders(
    stream: py.NetStream,
    status: u16,
    content_type: []const u8,
    extra_headers: []const u8,
    body: []const u8,
) void {
    // Reject CR/LF in the handler-controlled content_type (injection).
    // bounded: 256 bytes of sanitised content type; a value that needs more
    // after its CR and LF are removed is refused below rather than shortened.
    var ct_buf: [256]u8 = undefined;
    const safe_ct = sanitizeHeaderValue(content_type, &ct_buf) orelse {
        noteDegradedResponse();
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    };
    // bounded: the extra-header block this builds; the bufPrint below refuses
    // rather than writing a prefix, and falls back to the request arena.
    var eh_buf: [4096]u8 = undefined;
    // On stack-buffer overflow, build on the per-request arena so Content-Type is
    // never dropped; if even that fails, fail closed.
    // checked: bufPrint refuses rather than writing a prefix, and the catch builds the same
    // block on the request arena - sized from the input - falling back to the unified 500 only
    // when that fails too.
    const full_eh = std.mem.print(&eh_buf, "\r\nContent-Type: {s}{s}", .{ safe_ct, extra_headers }) catch
        (reqAllocator().print("\r\nContent-Type: {s}{s}", .{ safe_ct, extra_headers }) catch {
            noteDegradedResponse();
            sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
            return;
        });
    sendFullResponse(stream, status, full_eh, body);
}

fn sendTupleResponse(stream: py.NetStream, result: *c.PyObject) void {
    const sc_obj = py.PyTuple_GetItem(result, 0) orelse {
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    };
    const ct_obj = py.PyTuple_GetItem(result, 1) orelse {
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    };
    const body_obj = py.PyTuple_GetItem(result, 2) orelse {
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    };

    const status_code: u16 = parseStatusCode(sc_obj);
    const ct_cstr: [*c]const u8 = asUtf8OrClear(ct_obj) orelse "application/json";
    const content_type = std.mem.span(ct_cstr);
    // Slot 3 carries Set-Cookie and every other handler/middleware header. It was
    // read on the enhanced path only, so a handler dispatched through this fast
    // path shipped without them.
    const extra_headers = tupleExtraHeaders(result);

    var body_slice: []const u8 = "";
    if (c.PyUnicode_Check(body_obj) != 0) {
        body_slice = std.mem.span(asUtf8OrClear(body_obj) orelse {
            sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
            return;
        });
    } else if (c.PyBytes_Check(body_obj) != 0) {
        var size: c.Py_ssize_t = 0;
        var buf: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(body_obj, @ptrCast(&buf), &size) != 0) {
            sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
            return;
        }
        // checked: the pointer and the length came together out of one PyBytes_AsStringAndSize
        // whose failure is handled by the branch this sits in; a Py_ssize_t length is non-
        // negative.
        body_slice = buf[0..@intCast(size)];
    } else {
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    }

    if (extra_headers.len > 0) {
        sendResponseWithExtraHeaders(stream, status_code, content_type, extra_headers, body_slice);
    } else {
        sendResponse(stream, status_code, content_type, body_slice);
    }
}

// ── simple_sync_noargs: PyObject_CallNoArgs — no tuple/dict construction ─────

fn callPythonNoArgs(tstate: ?*py.PyThreadState, entry: HandlerEntry, stream: py.NetStream) void {
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    const result = py.PyObject_CallNoArgs(entry.handler) orelse {
        reportNativeError("native handler");
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(result);
    sendTupleResponse(stream, result);
}

/// Like callPythonNoArgs but caches the pre-rendered response for subsequent calls.
fn callPythonNoArgsCaching(tstate: ?*py.PyThreadState, entry: HandlerEntry, stream: py.NetStream, handler_key: []const u8) void {
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    const result = py.PyObject_CallNoArgs(entry.handler) orelse {
        reportNativeError("native handler");
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(result);

    // Extract tuple (status, content_type, body) and cache pre-rendered response.
    // A malformed tuple must still produce a prompt 500 — returning silently here
    // sends NOTHING, wedging the client until the 30s SO_RCVTIMEO and pinning a
    // worker the whole time (mirror the non-caching sendTupleResponse twin).
    const sc_obj = py.PyTuple_GetItem(result, 0) orelse {
        c.PyErr_Clear();
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    const ct_obj = py.PyTuple_GetItem(result, 1) orelse {
        c.PyErr_Clear();
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    const body_obj = py.PyTuple_GetItem(result, 2) orelse {
        c.PyErr_Clear();
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };

    const status_code: u16 = parseStatusCode(sc_obj);
    const ct_cstr: [*c]const u8 = asUtf8OrClear(ct_obj) orelse "application/json";
    const content_type = std.mem.span(ct_cstr);

    var body_slice: []const u8 = "";
    if (c.PyUnicode_Check(body_obj) != 0) {
        if (asUtf8OrClear(body_obj)) |cs| body_slice = std.mem.span(cs);
    } else if (c.PyBytes_Check(body_obj) != 0) {
        var size: c.Py_ssize_t = 0;
        var buf: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(body_obj, @ptrCast(&buf), &size) == 0) {
            // checked: the pointer and the length came together out of one
            // PyBytes_AsStringAndSize whose failure is handled by the branch this sits in; a
            // Py_ssize_t length is non-negative.
            body_slice = buf[0..@intCast(size)];
        }
    }

    // Slot 3 carries Set-Cookie and any other per-response header.
    const extra_headers = tupleExtraHeaders(result);
    if (extra_headers.len > 0) {
        // Sent, but NEVER cached: a cache hit replays the stored bytes to a
        // different client, and replaying one client's Set-Cookie — or dropping
        // it, as caching the body alone did — is a session bug either way.
        sendResponseWithExtraHeaders(stream, status_code, content_type, extra_headers, body_slice);
        return;
    }

    // Send response now
    sendResponse(stream, status_code, content_type, body_slice);

    // Cache status + content type + body (Date headers are re-stamped per hit).
    const rendered = dupeForCache(status_code, content_type, body_slice) orelse return;
    cacheResponse(handler_key, rendered);
}

/// Fast path for simple_sync handlers with 1+ params.
/// Zig assembles the positional arg vector from path/query params — no Python
/// dict allocation, no parse_qs, no call_kwargs. Calls via PyObject_Vectorcall.
/// Fast path for simple_sync handlers with 1+ params.
/// Zig assembles the positional arg vector from path/query params — no Python
/// dict allocation, no parse_qs, no call_kwargs. Calls via PyObject_Vectorcall.
/// Params with has_default=true that are missing from the request are omitted
/// from the tail of the arg vector, letting Python apply its own defaults.
/// Fast path for simple_sync handlers with 1+ params.
/// Zig assembles the positional arg vector from path/query params — no Python
/// dict allocation, no parse_qs, no call_kwargs. Calls via PyObject_Vectorcall.
/// Params with has_default=true that are missing from the request are omitted
/// from the tail of the arg vector, letting Python apply its own defaults.
/// Answer a typed parameter whose text is not its converter's. From the path it
/// is the unmatched-path 404 (the dispatch gate already answers that before a
/// handler is chosen; this is the same answer should the two ever be reached
/// in the other order). From the query string the route matched and the
/// request named a value the handler's signature rules out, which is the
/// framework's 400.
fn sendTypedParamRefusal(stream: py.NetStream, from_path: bool) void {
    if (from_path) {
        sendResponse(stream, 404, "application/json", "{\"detail\":\"Not Found\",\"status\":404}");
    } else {
        sendResponse(stream, 400, "application/json", "{\"detail\":\"invalid query parameter\",\"status\":400}");
    }
}

fn callPythonVectorcall(
    tstate: ?*py.PyThreadState,
    entry: HandlerEntry,
    query_string: []const u8,
    params: *const router_mod.RouteParams,
    stream: py.NetStream,
) void {
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    const argc = entry.param_count;
    var argv: [MAX_PARAMS]?*c.PyObject = undefined;
    // Track created objects for Py_DecRef after the call.
    var created: [MAX_PARAMS]?*c.PyObject = @splat(null);
    defer for (created[0..argc]) |obj| {
        if (obj) |o| c.Py_DecRef(o);
    };

    // Per-param decode buffer for percent-decoding str query values.
    // bounded: the per-parameter percent-decode scratch; a value that does not fit is passed
    // through still-encoded rather than decoded into a shorter string, and the decoder is given
    // this buffer by its own length.
    var decode_buf: [8192]u8 = undefined;

    if (!fastPathQueryIsText(entry, params, query_string, stream)) return;

    // last_filled: highest index+1 where we have a real value.
    // Trailing optional params with no value are excluded from the vectorcall
    // so Python uses its own default — never passes None for missing optionals.
    var last_filled: usize = 0;

    for (entry.param_meta[0..argc], 0..) |pm, i| {
        // Path params take priority; fall back to query string. Track the source
        // so `+` is decoded to space ONLY for query values, never path (F3).
        const from_path: ?[]const u8 = params.get(pm.name);
        const val_str: ?[]const u8 = from_path orelse queryStringGet(query_string, pm.name);

        if (val_str) |vs| {
            const py_obj: ?*c.PyObject = switch (pm.type_tag) {
                .int, .float, .bool_val, .uuid, .slug => switch (typedParamObject(pm.type_tag, vs, from_path != null)) {
                    .obj => |o| o,
                    .refused => {
                        // `created` is released by the defer above.
                        sendTypedParamRefusal(stream, from_path != null);
                        return;
                    },
                    .failed => null,
                },
                .str => blk: {
                    // Size the decode target to the raw length so a long value is
                    // never silently truncated (decoded len ≤ raw len) — F5. Only
                    // spill to the request arena when it exceeds the stack buffer.
                    const dbuf: []u8 = if (vs.len <= decode_buf.len)
                        decode_buf[0..]
                    else
                        (reqAllocator().alloc(u8, vs.len) catch decode_buf[0..]);
                    // Query values `+`→space; path values keep literal `+` (F3).
                    const decoded = percentDecode(vs, dbuf, from_path == null);
                    // Path values decode as UTF-8 (ASGI parity). A query value is
                    // text only when its octets are UTF-8, as Request.query_params
                    // reads it: otherwise the request is refused with the same 400,
                    // never handed a Latin-1 reading (F1: nothing left pending).
                    if (from_path != null) break :blk newStrPathUtf8(decoded);
                    break :blk string_ops.newStrUtf8Strict(decoded, "query-string value") orelse {
                        // `created` is released by the defer above.
                        if (sendQueryTextRefusal(stream)) return;
                        break :blk null;
                    };
                },
            };
            if (py_obj) |obj| {
                argv[i] = obj;
                created[i] = obj;
                last_filled = i + 1;
            } else {
                // Object creation failed (e.g. OOM). Clear any pending exception
                // so it can't ride into the vectorcall / poison the next request
                // (F1), then substitute None.
                c.PyErr_Clear();
                argv[i] = @ptrCast(&c._Py_NoneStruct);
                if (!pm.has_default) last_filled = i + 1;
            }
        } else {
            // Missing param: if required, pass None; if optional, skip (Python uses default)
            argv[i] = @ptrCast(&c._Py_NoneStruct);
            if (!pm.has_default) last_filled = i + 1;
        }
    }

    const result = py.PyObject_Vectorcall(
        entry.handler,
        @as([*]const ?*c.PyObject, @ptrCast(&argv)),
        last_filled, // excludes trailing missing optionals
        null,
    ) orelse {
        reportNativeError("native handler");
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(result);
    sendTupleResponse(stream, result);
}

/// Like callPythonVectorcall but caches the pre-rendered response keyed by full path.
fn callPythonVectorcallCaching(
    tstate: ?*py.PyThreadState,
    entry: HandlerEntry,
    query_string: []const u8,
    params: *const router_mod.RouteParams,
    stream: py.NetStream,
    cache_key: []const u8,
) void {
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    const argc = entry.param_count;
    var args: [MAX_PARAMS + 1]*c.PyObject = undefined;
    args[0] = entry.handler;
    // bounded: the same per-parameter decode scratch on the caching path; the decoder is given
    // it by its own length.
    var decode_buf: [2048]u8 = undefined;
    var last_filled: usize = 0;

    if (!fastPathQueryIsText(entry, params, query_string, stream)) return;

    for (entry.param_meta[0..argc], 0..) |pm, i| {
        const from_path: ?[]const u8 = params.get(pm.name);
        const val_str: ?[]const u8 = from_path orelse queryStringGet(query_string, pm.name);
        if (val_str) |vs| {
            const py_obj: ?*c.PyObject = switch (pm.type_tag) {
                .int, .float, .bool_val, .uuid, .slug => switch (typedParamObject(pm.type_tag, vs, from_path != null)) {
                    .obj => |o| o,
                    .refused => {
                        sendTypedParamRefusal(stream, from_path != null);
                        for (1..i + 1) |j| c.Py_DecRef(args[j]);
                        return;
                    },
                    .failed => null,
                },
                .str => blk: {
                    // Size to raw length — no silent truncation (F5); spill to the
                    // request arena only past the stack buffer.
                    const dbuf: []u8 = if (vs.len <= decode_buf.len)
                        decode_buf[0..]
                    else
                        (reqAllocator().alloc(u8, vs.len) catch decode_buf[0..]);
                    // `+`→space for query only, never path (F3). Path decodes as
                    // UTF-8 (ASGI parity); a query value only when its octets are
                    // UTF-8, as Request.query_params reads it — otherwise the same
                    // 400, never a Latin-1 reading (F1: nothing left pending).
                    const decoded = percentDecode(vs, dbuf, from_path == null);
                    if (from_path != null) break :blk newStrPathUtf8(decoded);
                    break :blk string_ops.newStrUtf8Strict(decoded, "query-string value") orelse {
                        if (sendQueryTextRefusal(stream)) {
                            for (1..i + 1) |j| c.Py_DecRef(args[j]);
                            return;
                        }
                        break :blk null;
                    };
                },
            };
            if (py_obj) |obj| {
                args[i + 1] = obj;
                last_filled = i + 1;
            } else {
                // Clear any pending exception before sending — a live error here
                // would otherwise ride the reused tstate into the next request (F1).
                c.PyErr_Clear();
                sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
                for (1..i + 1) |j| c.Py_DecRef(args[j]);
                return;
            }
        } else {
            if (pm.has_default) break;
            // A request that omits a parameter the route requires is one the
            // server understood and refused, which is the framework's 400 class.
            // Every rejection reachable from this file answers with the same
            // {"detail","status"} body and the same status for that class, so a
            // client never has to know WHICH layer turned the request away.
            sendResponse(stream, 400, "application/json", "{\"detail\":\"missing required param\",\"status\":400}");
            for (1..i + 1) |j| c.Py_DecRef(args[j]);
            return;
        }
    }
    defer for (1..last_filled + 1) |j| c.Py_DecRef(args[j]);

    const nargs = last_filled;
    const result = py.PyObject_Vectorcall(entry.handler, @ptrCast(&args[1]), nargs, null) orelse {
        reportNativeError("native handler");
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(result);

    // Extract tuple and send + cache. A malformed tuple must still send a prompt
    // 500 — a silent return sends nothing and pins the worker until the client's
    // 30s SO_RCVTIMEO fires (mirror the non-caching sendTupleResponse twin).
    const sc_obj = py.PyTuple_GetItem(result, 0) orelse {
        c.PyErr_Clear();
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    const ct_obj = py.PyTuple_GetItem(result, 1) orelse {
        c.PyErr_Clear();
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    const body_obj = py.PyTuple_GetItem(result, 2) orelse {
        c.PyErr_Clear();
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };

    const status_code: u16 = parseStatusCode(sc_obj);
    const ct_cstr: [*c]const u8 = asUtf8OrClear(ct_obj) orelse "application/json";
    const content_type = std.mem.span(ct_cstr);

    var body_slice: []const u8 = "";
    if (c.PyUnicode_Check(body_obj) != 0) {
        if (asUtf8OrClear(body_obj)) |cs| body_slice = std.mem.span(cs);
    } else if (c.PyBytes_Check(body_obj) != 0) {
        var size: c.Py_ssize_t = 0;
        var buf: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(body_obj, @ptrCast(&buf), &size) == 0) {
            // checked: the pointer and the length came together out of one
            // PyBytes_AsStringAndSize whose failure is handled by the branch this sits in; a
            // Py_ssize_t length is non-negative.
            body_slice = buf[0..@intCast(size)];
        }
    }

    // Slot 3 carries Set-Cookie and any other per-response header (see the
    // no-args caching twin for why such a response is sent but never cached).
    const extra_headers = tupleExtraHeaders(result);
    if (extra_headers.len > 0) {
        sendResponseWithExtraHeaders(stream, status_code, content_type, extra_headers, body_slice);
        return;
    }

    sendResponse(stream, status_code, content_type, body_slice);

    // Cache status + content type + body (Date headers are re-stamped per hit).
    const rendered = dupeForCache(status_code, content_type, body_slice) orelse return;
    cacheResponse(cache_key, rendered);
}

// ── Fast Python handler dispatch (simple_sync/body_sync) ─────────────────────
// Calls Python with kwargs dict, unpacks 3-tuple response — zero extra allocs.

fn callPythonHandlerDirect(tstate: ?*py.PyThreadState, entry: HandlerEntry, query_string: []const u8, body: []const u8, params: *const router_mod.RouteParams, stream: py.NetStream) void {
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    const kwargs = c.PyDict_New() orelse {
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(kwargs);

    // ── path_params dict — typed when param metadata is available ──
    const py_path_params = buildTypedPathParams(&entry, params) orelse {
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(py_path_params);
    // The keyword names are pinned interned names (`names.zig`):
    // `PyDict_SetItemString` interned each of them again on every request,
    // under the interpreter's one intern lock.
    _ = c.PyDict_SetItem(kwargs, pynames.get(.path_params), py_path_params);

    if (query_string.len > 0) {
        // Lossless Latin-1 (F1 + ASGI parity): a non-UTF-8 query string must not
        // fail-and-leak a pending exception into the PyObject_Call below.
        if (newStrLossless(query_string)) |v| {
            _ = c.PyDict_SetItem(kwargs, pynames.get(.query_string), v);
            c.Py_DecRef(v);
        } else c.PyErr_Clear();
    }

    if (body.len > 0) {
        // checked: a Zig slice's length is bounded by the address space, so it is inside the
        // Py_ssize_t this C API takes.
        const py_body = c.PyBytes_FromStringAndSize(@ptrCast(body.ptr), @intCast(body.len)) orelse {
            sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
            return;
        };
        _ = c.PyDict_SetItem(kwargs, pynames.get(.body), py_body);
        c.Py_DecRef(py_body);
    }

    const empty_tuple = c.PyTuple_New(0) orelse {
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(empty_tuple);

    const result = c.PyObject_Call(entry.handler, empty_tuple, kwargs) orelse {
        reportNativeError("native handler");
        sendResponse(stream, 500, "application/json", "{\"detail\":\"Internal Server Error\",\"status\":500}");
        return;
    };
    defer c.Py_DecRef(result);

    // Unpack (status_code, content_type, body_str) 3-tuple
    sendTupleResponse(stream, result);
}

// ── JSON-to-Python conversion (eliminates Python json.loads round-trip) ──────

fn jsonValueToPyObject(val: std.json.Value) ?*c.PyObject {
    return switch (val) {
        .null => py.pyNone(),
        .bool => |b| if (b) py.pyTrue() else py.pyFalse(),
        .integer => |i| py.newInt(i),
        .float => |f| c.PyFloat_FromDouble(f),
        .string => |s| py.newString(s),
        .array => |arr| blk: {
            const list = py.newList(arr.items.len) orelse break :blk null;
            for (arr.items, 0..) |item, idx| {
                const py_item = jsonValueToPyObject(item) orelse {
                    c.Py_DecRef(list);
                    break :blk null;
                };
                // PyList_SetItem steals the reference
                _ = c.PyList_SetItem(list, @intCast(idx), py_item);
            }
            break :blk list;
        },
        .object => |obj| blk: {
            const dict = c.PyDict_New() orelse break :blk null;
            var it = obj.iterator();
            while (it.next()) |entry| {
                const py_key = py.newString(entry.key_ptr.*) orelse {
                    c.Py_DecRef(dict);
                    break :blk null;
                };
                const py_val = jsonValueToPyObject(entry.value_ptr.*) orelse {
                    c.Py_DecRef(py_key);
                    c.Py_DecRef(dict);
                    break :blk null;
                };
                _ = c.PyDict_SetItem(dict, py_key, py_val);
                c.Py_DecRef(py_key);
                c.Py_DecRef(py_val);
            }
            break :blk dict;
        },
        .number_string => |s| blk: {
            // Fallback: try to parse as Python int/float from string
            break :blk py.newString(s);
        },
    };
}

// ── Shared helper: build typed path_params dict ─────────────────────────────
// When entry.param_count > 0, creates typed Python objects (PyLong, PyFloat,
// PyBool) directly from the raw URL byte slices. Otherwise falls back to
// all-string values. Eliminates the Python-side int()/float() round-trip.

/// Percent-decode a URL path-segment value into a request-arena buffer, WITHOUT
/// `+`→space (a path uses `+` literally — F3). Decoded length ≤ raw length. On a
/// (tiny) allocation failure returns the raw slice unchanged — degraded, never
/// wrong-length. The returned bytes are decoded into a fresh str by the caller.
fn percentDecodePathValue(raw: []const u8) []const u8 {
    const buf = reqAllocator().alloc(u8, raw.len) catch return raw;
    return percentDecode(raw, buf, false);
}

const TypedMatch = enum { match, refused, failed };

/// Would the route a probe matched take the request? What `Router.allowedMethods`
/// asks before listing a method in a 405's `Allow`: the same typed-parameter
/// check a dispatch runs (`typedPathParamsMatch`), so a path whose segment no
/// route's converter reads is a 404 for every method, never a 405. Called with
/// the route table held, as the dispatch's own lookup is.
const AllowProbe = struct {
    pub fn accepts(_: AllowProbe, probe: *const router_mod.RouteMatch) bool {
        const entry: ?DispatchEntry = if (probe.data != 0)
            @as(*const DispatchEntry, @ptrFromInt(probe.data)).*
        else
            dispatch_map.?.get(probe.handler_key);
        const de = entry orelse return false;
        return switch (de) {
            .python => |pyd| !pyd.entry.unclaimed and typedPathParamsMatch(pyd.entry, &probe.params) == .match,
            else => true,
        };
    }
};

/// Does every typed parameter the route captured from the PATH read as its
/// declared converter? Judged on the percent-decoded segment (the text an ASGI
/// server hands the Python router). A parameter the path did not capture — a
/// fast route's query parameter — is not the route's to judge here. `failed`
/// only when decoding could not allocate.
fn typedPathParamsMatch(entry: *const HandlerEntry, params: *const router_mod.RouteParams) TypedMatch {
    for (entry.param_meta[0..entry.param_count]) |pm| {
        if (pm.type_tag == .str) continue;
        const raw = params.get(pm.name) orelse continue;
        // bounded: scratch for a decoded segment; decodeSegment takes the request arena
        // for anything longer than this, so its length is never the input's limit.
        var scratch: [64]u8 = undefined;
        const seg = path_param.decodeSegment(raw, &scratch, reqAllocator()) catch return .failed;
        if (path_param.parse(pm.type_tag, seg.text) == null) return .refused;
    }
    return .match;
}

const TypedObject = union(enum) {
    /// The value, a new reference.
    obj: *c.PyObject,
    /// The text is not this converter's.
    refused,
    /// Allocation failed (a Python exception may be pending).
    failed,
};

/// The Python value of a non-`str` typed parameter. Path text is decoded
/// without `+`→space, query text with it; both are then read by the converter's
/// grammar in path_param.zig, and text the grammar refuses is `.refused` —
/// never a zero, a false, or a value the converter could not have produced.
fn typedParamObject(kind: ParamType, raw: []const u8, from_path: bool) TypedObject {
    // bounded: scratch for a decoded path segment; longer ones come from the request arena.
    var scratch: [64]u8 = undefined;
    const text: []const u8 = if (from_path) blk: {
        const seg = path_param.decodeSegment(raw, &scratch, reqAllocator()) catch return .failed;
        break :blk seg.text;
    } else if (std.mem.findAny(u8, raw, "%+") == null) raw else blk: {
        const buf = reqAllocator().alloc(u8, raw.len) catch return .failed;
        break :blk percentDecode(raw, buf, true);
    };
    const parsed = path_param.parse(kind, text) orelse return .refused;
    const obj: ?*c.PyObject = switch (parsed) {
        .int => |n| c.PyLong_FromLongLong(n),
        .float => |f| c.PyFloat_FromDouble(f),
        .boolean => |b| c.PyBool_FromLong(if (b) 1 else 0),
        .text => |s| if (from_path) newStrPathUtf8(s) else newStrLossless(s),
    };
    return if (obj) |o| .{ .obj = o } else .failed;
}

fn buildTypedPathParams(entry: *const HandlerEntry, params: *const router_mod.RouteParams) ?*c.PyObject {
    const py_path_params = c.PyDict_New() orelse return null;

    for (params.entries()) |pe| {
        // Lossless Latin-1 everywhere (F1): a non-UTF-8 key/value must never raise
        // or leave a pending exception. String values are also percent-decoded
        // (no `+`→space) so path_params match the now-decoded request.path and the
        // ASGI scope["path_params"] (F3).
        const pk = newStrLossless(pe.key) orelse continue;

        // Look up type metadata for this param name
        const pv: ?*c.PyObject = if (entry.param_count > 0) blk: {
            for (entry.param_meta[0..entry.param_count]) |pm| {
                if (std.mem.eql(u8, pm.name, pe.key)) {
                    if (pm.type_tag == .str) break :blk newStrPathUtf8(percentDecodePathValue(pe.value));
                    switch (typedParamObject(pm.type_tag, pe.value, true)) {
                        .obj => |o| break :blk o,
                        // The dispatch gate judged this same text before any
                        // handler was chosen, so a refusal here is a broken
                        // invariant: answered as a server fault, never as a
                        // substituted value.
                        .refused, .failed => {
                            c.PyErr_Clear();
                            c.Py_DecRef(pk);
                            c.Py_DecRef(py_path_params);
                            return null;
                        },
                    }
                }
            }
            // No metadata match: fall back to string
            break :blk newStrPathUtf8(percentDecodePathValue(pe.value));
        } else newStrPathUtf8(percentDecodePathValue(pe.value));

        if (pv) |v| {
            _ = c.PyDict_SetItem(py_path_params, pk, v);
            c.Py_DecRef(v);
        } else {
            // Value/key construction failed (OOM). Clear so no exception leaks.
            c.PyErr_Clear();
        }
        c.Py_DecRef(pk);
    }

    return py_path_params;
}

// ── Python handler dispatch (full kwargs — enhanced/model handlers) ──────────

// The handler-coroutine runner (hyperdjango.native._coro.run_handler_coro)
// resolved once and cached for the process lifetime. It replaces the old
// per-request `asyncio.run(coro)` call, which constructed and tore down a
// whole event loop (epoll fd + socketpair + close, ~111 us measured) for
// EVERY async request — and whose per-request fd alloc/free serialized all
// workers on the kernel's process-wide fd-table lock, an accidental scaling
// limiter. The runner drives never-suspending coroutines to completion in one
// send() (~0.4 us) and finishes genuinely-suspending ones on a persistent
// per-worker-thread loop. Callers must hold this thread's Python thread
// state (they do).
//
// Resolved with no lock held and published with a compare-and-swap. The
// resolution imports a module, and an import on the free-threaded build can stop
// at a safe point for a stop-the-world pause (it waits for the import lock, it
// allocates): holding a native mutex across it, a second worker blocked on that
// mutex while attached is a thread the pause waits for, waiting on the thread
// the pause stopped — the whole process stops. Two threads that race here both
// resolve the SAME module attribute, so the loser's reference is to the object
// the winner published, already pinned, and dropping it is a no-op.
var cached_coro_runner: ?*c.PyObject = null;

fn getCoroRunner() ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, &cached_coro_runner, .acquire)) |f| return f;
    const mod = c.PyImport_ImportModule("hyperdjango.native._coro") orelse return null;
    defer c.Py_DecRef(mod);
    // attr-name: once: resolved a single time, pinned and published.
    const run_fn = c.PyObject_GetAttrString(mod, "run_handler_coro") orelse return null;
    // Keep a strong reference for the lifetime of the process (intentional
    // cache), and PIN it: this is read and called once per async request from
    // every worker thread, and on the free-threaded build an ordinary shared
    // callable invoked per request is a reference count those threads take
    // turns on — a thread decref'ing an object another thread owns queues the
    // decref onto the owner's biased-refcount queue behind the owner's mutex.
    // Immortal, it is never counted at all. Pinned BEFORE it is published, so no
    // reader ever counts it.
    lifetime.pin(run_fn);
    if (@cmpxchgStrong(?*c.PyObject, &cached_coro_runner, null, run_fn, .acq_rel, .acquire)) |winner| {
        c.Py_DecRef(run_fn);
        return winner.?;
    }
    return run_fn;
}

// ── Native error / log bridge (task #2) ─────────────────────────────────────
//
// Handler failures on the native path used to `PyErr_Print()` to raw fd 2 and
// then clear the error — no request context, never through Python logging.
// Instead we route them through the framework's own `logging` (the same channel
// the ASGI path uses via `logging.getLogger("hyperdjango.*")`), so the traceback
// reaches configured handlers/formatters with context. No new module-level
// registration is needed: we lazily import stdlib `logging` (mirroring
// getCoroRunner) and cache `logging.getLogger("hyperdjango.native")`. The 500
// response behaviour at every call site is unchanged.
//
// All entry points require the GIL to be held by the caller (every call site is
// already inside a PyEval_AcquireThread region; db.zig's listener thread wraps
// its calls in its own AcquireThread).

//
// Resolved with no lock held and published with a compare-and-swap, for the
// reason `getCoroRunner` gives: the resolution imports and calls Python, which
// can stop at a safe point, and no native mutex may be held across that by a
// thread a waiter could be attached behind. `getLogger` answers the same logger
// object to every caller, so a thread that loses the race drops a reference to
// the pinned object the winner published.
var cached_native_logger: ?*c.PyObject = null;

pub const LogLevel = enum {
    info,
    warning,
    @"error",

    /// The logger method, by its interned name (`names.zig`): a record logged
    /// from a worker never builds the method name from a C string.
    fn methodName(self: LogLevel) *c.PyObject {
        return switch (self) {
            .info => pynames.get(.info),
            .warning => pynames.get(.warning),
            .@"error" => pynames.get(.@"error"),
        };
    }
};

/// Resolve (and cache for process lifetime) `logging.getLogger("hyperdjango.native")`.
/// MUST be called with the GIL held and NO pending exception (import/getattr
/// consult the error indicator). Returns null — clearing any error it raised —
/// if the logger can't be resolved, so callers fall back cleanly.
fn getNativeLogger() ?*c.PyObject {
    if (@atomicLoad(?*c.PyObject, &cached_native_logger, .acquire)) |l| return l;

    const logging = c.PyImport_ImportModule("logging") orelse {
        c.PyErr_Clear();
        return null;
    };
    defer c.Py_DecRef(logging);
    // attr-name: once: the logger is resolved a single time, pinned and published.
    const get_logger = c.PyObject_GetAttrString(logging, "getLogger") orelse {
        c.PyErr_Clear();
        return null;
    };
    defer c.Py_DecRef(get_logger);
    const name = py.newString("hyperdjango.native") orelse return null;
    defer c.Py_DecRef(name);
    const logger = c.PyObject_CallFunctionObjArgs(get_logger, name, @as(?*c.PyObject, null)) orelse {
        c.PyErr_Clear();
        return null;
    };
    // Intentional process-lifetime cache (strong ref, never freed), pinned for
    // the same reason the coroutine runner above is: a logger resolved once and
    // called from every worker thread is a shared reference count per record
    // otherwise, and the records that reach it are the ones a request already
    // went wrong on.
    lifetime.pin(logger);
    if (@cmpxchgStrong(?*c.PyObject, &cached_native_logger, null, logger, .acq_rel, .acquire)) |winner| {
        c.Py_DecRef(logger);
        return winner.?;
    }
    return logger;
}

/// Emit a plain log record (no exception) through the framework logger.
/// GIL MUST be held. Best-effort: any failure inside logging is swallowed
/// (error indicator cleared) so it can never poison the caller's request.
pub fn emitNativeLog(level: LogLevel, message: []const u8) void {
    const logger = getNativeLogger() orelse return;
    const meth = c.PyObject_GetAttr(logger, level.methodName()) orelse {
        c.PyErr_Clear();
        return;
    };
    defer c.Py_DecRef(meth);
    const py_msg = py.newString(message) orelse {
        c.PyErr_Clear();
        return;
    };
    defer c.Py_DecRef(py_msg);
    if (c.PyObject_CallOneArg(meth, py_msg)) |r| {
        c.Py_DecRef(r);
    } else {
        c.PyErr_Clear(); // logging itself raised — never propagate
    }
}

/// Report the CURRENT Python exception (if any) through the framework logger
/// with request `context`, INSTEAD of PyErr_Print. GIL MUST be held. The error
/// indicator is consumed (cleared) exactly as PyErr_Print would leave it. If no
/// logger can be resolved, falls back to the original PyErr_Print behaviour so
/// nothing is ever silently dropped. Pub so other GIL-holding native sites
/// (e.g. db.zig's LISTEN callback dispatch) can reuse the same bridge.
pub fn reportNativeError(context: []const u8) void {
    // Take ownership of the pending exception (NEW refs; clears the indicator so
    // getNativeLogger's import/getattr run on a clean error state).
    var ptype: ?*c.PyObject = null;
    var pvalue: ?*c.PyObject = null;
    var ptb: ?*c.PyObject = null;
    c.PyErr_Fetch(&ptype, &pvalue, &ptb);
    c.PyErr_NormalizeException(&ptype, &pvalue, &ptb);
    if (pvalue) |ev| {
        if (ptb) |tb| _ = c.PyException_SetTraceback(ev, tb); // does not steal tb
    }

    const logger = getNativeLogger() orelse {
        // No framework logger — restore the exception and print it (unchanged
        // legacy behaviour). PyErr_Restore steals our three refs; PyErr_Print
        // then clears the indicator.
        if (ptype != null or pvalue != null or ptb != null) {
            c.PyErr_Restore(ptype, pvalue, ptb);
            c.PyErr_Print();
        }
        return;
    };
    defer {
        if (ptype) |o| c.Py_DecRef(o);
        if (pvalue) |o| c.Py_DecRef(o);
        if (ptb) |o| c.Py_DecRef(o);
    }

    const meth = c.PyObject_GetAttr(logger, pynames.get(.@"error")) orelse {
        c.PyErr_Clear();
        return;
    };
    defer c.Py_DecRef(meth);

    // bounded: a fixed prefix and the request context; bufPrint refuses rather than writing a
    // partial message and the catch reports the context alone.
    var msg_buf: [512]u8 = undefined;
    // bounded: bufPrint refuses rather than overruns, and the catch on this line falls back to
    // the context string itself.
    const msg = std.mem.print(&msg_buf, "native handler error: {s}", .{context}) catch context;
    const py_msg = py.newString(msg) orelse {
        c.PyErr_Clear();
        return;
    };
    defer c.Py_DecRef(py_msg);

    const args = c.PyTuple_Pack(1, py_msg) orelse {
        c.PyErr_Clear();
        return;
    };
    defer c.Py_DecRef(args);

    // logger.error(msg, exc_info=<exc>) — logging accepts an exception instance
    // for exc_info and renders its traceback. When there is no live exception
    // (e.g. a handler returned a non-tuple), omit exc_info and log the message.
    var call_kwargs: ?*c.PyObject = null;
    if (pvalue) |ev| {
        if (c.PyDict_New()) |kw| {
            call_kwargs = kw;
            _ = c.PyDict_SetItem(kw, pynames.get(.exc_info), ev); // increfs ev
        }
    }
    defer if (call_kwargs) |kw| c.Py_DecRef(kw);

    if (c.PyObject_Call(meth, args, call_kwargs)) |r| {
        c.Py_DecRef(r);
    } else {
        c.PyErr_Clear(); // logging raised — swallow, keep the 500 path clean
    }
}

/// Build the `(ip: str, port: int)` tuple for the Python `_peer` hook
/// (app.py `_build_native_scope`), so `client_ip`/`peer_ip` resolve to the real
/// remote address instead of collapsing every production client to 127.0.0.1.
/// GIL MUST be held. Returns a NEW reference (caller owns) or null when the
/// address can't be determined. Shared with the WebSocket handshake path so one
/// policy decides who the peer is on both protocols.
const buildPeerTuple = py.buildPeerTuple;

fn callPythonHandler(tstate: ?*py.PyThreadState, entry: HandlerEntry, method: []const u8, path: []const u8, query_string: []const u8, body: []const u8, headers: []const HeaderPair, params: *const router_mod.RouteParams, multipart_boundary: ?[]const u8, stream_content_length: usize, peer_fd: std.posix.fd_t) PythonResponse {
    const err_body = "{\"detail\":\"Internal Server Error\",\"status\":500}";
    const err_ct = "application/json";

    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    // Request context for the native error bridge — "METHOD /path". Built once
    // and reused at every failure site below (see reportNativeError).
    // bounded: a method and a path; bufPrint refuses rather than writing a partial one, and the
    // catch falls back to the path alone. This is an error label, never a routing or security
    // decision.
    var rctx_buf: [256]u8 = undefined;
    // bounded: bufPrint refuses rather than overruns, and the catch falls back to the path
    // alone.
    const rctx = std.mem.print(&rctx_buf, "{s} {s}", .{ method, path }) catch path;

    // Pre-parse multipart if boundary was detected (post-GIL, needs Python API).
    // A null return means the parser raised (boundary >252B, or a part
    // name/filename/content-type that isn't valid str, or OOM). Left uncleared,
    // that pending exception would ride into the vectorcall below and poison the
    // reused tstate for the NEXT request (F2). Clear it and answer a clean 400
    // (invalid multipart payload) instead of dispatching with a live error.
    var mp_parts: ?*c.PyObject = null;
    if (multipart_boundary) |boundary| {
        mp_parts = multipart.parseMultipartFromBuffer(body, boundary);
        if (mp_parts == null) {
            const reason = multipart.lastStopReason();
            c.PyErr_Clear();
            // A body that is merely too big is not a malformed one, and the
            // caller can only shorten it if told so.
            if (reason == .part_cap) {
                return badRequestResponse("{\"detail\":\"Too many form fields\",\"status\":400}");
            }
            return badRequestResponse("{\"detail\":\"Invalid multipart payload\",\"status\":400}");
        }
    }
    defer if (mp_parts) |mp| c.Py_DecRef(mp);

    // ── Build the POSITIONAL argument vector for PyObject_Vectorcall (Part 5) ──
    // The enhanced wrapper (app.py `_wrap_handler_for_zig.wrapper`) now takes a
    // fixed positional signature instead of **kwargs, so we skip the per-request
    // PyDict_New + ~9 PyDict_SetItemString + empty-tuple, and Python skips the
    // matching `.get()` re-reads. Argument order MUST match the wrapper:
    //   (method, path, body, query_string, headers, path_params,
    //    multipart_parts, stream_content_length, peer, headers_lowercased)
    // We create each object (owned ref) or use immortal None/True as a borrowed
    // placeholder; Vectorcall BORROWS the args (does not steal), so every owned
    // ref is released via its defer after the call.
    // Peer-supplied bytes never raise UnicodeDecodeError and never leave a pending
    // exception on the reused tstate (F1). Method/query/headers use Latin-1
    // (matching request.py from_asgi); the path uses UTF-8+surrogateescape
    // (matching a real ASGI server's already-decoded scope["path"], F3).
    const py_method = newStrLossless(method) orelse return errorResponse(err_ct, err_body);
    defer c.Py_DecRef(py_method);
    // Percent-decode the request path to match ASGI's already-decoded scope["path"]
    // (F3). A URL path uses `+` literally, so `+`→space is disabled here. Decoded
    // length ≤ raw length; decode into a request-arena buffer, falling back to the
    // raw path only if the (tiny) allocation fails.
    const decoded_path: []const u8 = blk: {
        const pbuf = reqAllocator().alloc(u8, path.len) catch break :blk path;
        break :blk percentDecode(path, pbuf, false);
    };
    const py_path = newStrPathUtf8(decoded_path) orelse return errorResponse(err_ct, err_body);
    defer c.Py_DecRef(py_path);
    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes.
    const py_body = c.PyBytes_FromStringAndSize(@ptrCast(body.ptr), @intCast(body.len)) orelse return errorResponse(err_ct, err_body);
    defer c.Py_DecRef(py_body);
    const py_qs = newStrLossless(query_string) orelse return errorResponse(err_ct, err_body);
    defer c.Py_DecRef(py_qs);

    // ── headers dict — keys LOWERCASED here (Part 6) via an ASCII byte op in the
    // request arena, so the Python side adopts the dict directly
    // (CaseInsensitiveDict._adopt_lowercased) instead of re-lowering every key.
    // HTTP field-names are ASCII tokens, so ASCII lowering == Python str.lower().
    const py_headers = c.PyDict_New() orelse return errorResponse(err_ct, err_body);
    defer c.Py_DecRef(py_headers);
    const hdr_arena = reqAllocator();
    for (headers) |h| {
        const lname = asciiLowerName(hdr_arena, h.name);
        // Lossless Latin-1 (F1 + ASGI parity): a non-UTF-8 header name/value must
        // never raise / leak a pending exception into the vectorcall below.
        const hk = newStrLossless(lname) orelse continue;
        const hv = newStrLossless(h.value) orelse {
            c.Py_DecRef(hk);
            continue;
        };
        _ = c.PyDict_SetItem(py_headers, hk, hv);
        c.Py_DecRef(hk);
        c.Py_DecRef(hv);
    }

    // ── path_params dict — typed when param metadata is available ──
    const py_path_params = buildTypedPathParams(&entry, params) orelse return errorResponse(err_ct, err_body);
    defer c.Py_DecRef(py_path_params);

    // ── streaming content length (int) or None ──
    var py_scl: ?*c.PyObject = null;
    if (stream_content_length > 0) {
        // checked: the content length was parsed from the request's own header and refused
        // above MAX_BODY_SIZE, so it is far inside an i64.
        py_scl = c.PyLong_FromLongLong(@intCast(stream_content_length)) orelse return errorResponse(err_ct, err_body);
    }
    defer if (py_scl) |o| c.Py_DecRef(o);

    // ── _peer = (ip, port) or None — the socket peer address for client_ip
    // parity. Best-effort: on any getpeername failure we pass None (Python falls
    // back to 127.0.0.1 exactly as before), so a hiccup never fails the request.
    const py_peer: ?*c.PyObject = buildPeerTuple(peer_fd); // NEW ref or null
    defer if (py_peer) |o| c.Py_DecRef(o);

    var args = [10]?*c.PyObject{
        py_method,
        py_path,
        py_body,
        py_qs,
        py_headers,
        py_path_params,
        mp_parts orelse @as(?*c.PyObject, @ptrCast(&c._Py_NoneStruct)),
        py_scl orelse @as(?*c.PyObject, @ptrCast(&c._Py_NoneStruct)),
        py_peer orelse @as(?*c.PyObject, @ptrCast(&c._Py_NoneStruct)),
        @as(?*c.PyObject, @ptrCast(&c._Py_TrueStruct)), // headers_lowercased = True (trusted native dict)
    };

    var result = py.PyObject_Vectorcall(entry.handler, @as([*]const ?*c.PyObject, @ptrCast(&args)), args.len, null) orelse {
        reportNativeError(rctx);
        return errorResponse(err_ct, err_body);
    };
    defer c.Py_DecRef(result);

    // ── Async handler support: resolve coroutine via the cached runner ──
    if (c.PyCoro_CheckExact(result) != 0) {
        const run_fn = getCoroRunner() orelse {
            reportNativeError(rctx);
            return errorResponse(err_ct, err_body);
        };
        const run_args = c.PyTuple_Pack(1, result) orelse return errorResponse(err_ct, err_body);
        defer c.Py_DecRef(run_args);
        const awaited = c.PyObject_CallObject(run_fn, run_args) orelse {
            reportNativeError(rctx);
            return errorResponse(err_ct, err_body);
        };
        // Replace result with the awaited value
        c.Py_DecRef(result);
        result = awaited;
    }

    // ── Extract response fields from returned tuple ──
    // Contract: (status:int, content_type:str, body:bytes, extra_headers:str|None).
    // Mirrors sendTupleResponse: index access + PyBytes_AsStringAndSize, so the
    // body is read as raw bytes — no decode in Python, no re-encode here.
    if (c.PyTuple_Check(result) == 0) {
        reportNativeError(rctx);
        return errorResponse(err_ct, err_body);
    }
    const tuple_len = c.PyTuple_Size(result);

    // ── Fail closed on a malformed result ──────────────────────────────────
    // The wrapper always produces at least (status, content_type, body). A
    // shorter tuple means the handler result never went through it, so there is
    // no response to send — and a 200 with an empty body would be a plausible-
    // looking success invented out of a bug. Answer 500, exactly as the
    // status-only fast path (parseStatusCode) already does.
    if (tuple_len < 3) {
        noteDegradedResponse();
        return errorResponse(err_ct, err_body);
    }

    // status_code. Clear a pending exception if the object was not a valid int
    // (PyLong_AsLong → -1 + exception) so it can't poison the next Python call on
    // this thread. A non-int or out-of-range status is likewise a 500 rather than
    // the old silent 200 — the two response paths now agree on what a malformed
    // handler result means.
    var status_code: u16 = 500;
    if (c.PyTuple_GetItem(result, 0)) |sc| {
        const code = c.PyLong_AsLong(sc);
        if (code == -1 and c.PyErr_Occurred() != null) {
            c.PyErr_Clear();
            noteDegradedResponse();
            return errorResponse(err_ct, err_body);
        }
        if (code < 100 or code > 599) {
            noteDegradedResponse();
            return errorResponse(err_ct, err_body);
        }
        // checked: the two lines above refuse any code outside 100..599 before this conversion.
        status_code = @intCast(code);
    } else {
        noteDegradedResponse();
        return errorResponse(err_ct, err_body);
    }

    // content_type (default "application/json")
    var ct_slice: []const u8 = "application/json";
    if (c.PyTuple_GetItem(result, 1)) |ct_obj| {
        if (asUtf8OrClear(ct_obj)) |cs| ct_slice = std.mem.span(cs);
    }

    // body — bytes (preferred); str tolerated defensively. A body slot that is
    // neither is unreadable, so it fails closed with the rest.
    var body_slice: []const u8 = "";
    const body_obj = c.PyTuple_GetItem(result, 2) orelse {
        noteDegradedResponse();
        return errorResponse(err_ct, err_body);
    };
    if (c.PyBytes_Check(body_obj) != 0) {
        var size: c.Py_ssize_t = 0;
        var buf: [*c]u8 = undefined;
        if (c.PyBytes_AsStringAndSize(body_obj, @ptrCast(&buf), &size) == 0) {
            // checked: the pointer and the length came together out of one
            // PyBytes_AsStringAndSize whose failure is handled by the branch this sits in; a
            // Py_ssize_t length is non-negative.
            body_slice = buf[0..@intCast(size)];
        }
    } else if (c.PyUnicode_Check(body_obj) != 0) {
        if (asUtf8OrClear(body_obj)) |cs| body_slice = std.mem.span(cs);
    } else if (!py.isNone(body_obj)) {
        noteDegradedResponse();
        return errorResponse(err_ct, err_body);
    }

    // extra_headers — pre-formatted "\r\nKey: Value" string, or None.
    var eh_slice: []const u8 = "";
    if (tuple_len > 3) {
        if (c.PyTuple_GetItem(result, 3)) |eh_obj| {
            if (!py.isNone(eh_obj) and c.PyUnicode_Check(eh_obj) != 0) {
                if (asUtf8OrClear(eh_obj)) |cs| eh_slice = std.mem.span(cs);
            }
        }
    }

    // ── Streaming detection ──
    // The wrapper returns a 5-tuple (status, ct, b"", extra_headers, pull) for a
    // chunked/streaming Response (Response.stream / .sse / large file). The 5th
    // slot is a no-arg callable that yields the next chunk one step at a time.
    // We take an OWNED reference to it (survives the `result` decref below) and
    // hand it to the dispatch site, which drives sendChunkedResponse. body stays
    // empty; Content-Length is never framed for a stream (Transfer-Encoding:
    // chunked is emitted instead).
    var stream_pull: ?*c.PyObject = null;
    if (tuple_len >= 5) {
        if (c.PyTuple_GetItem(result, 4)) |pull_obj| {
            if (!py.isNone(pull_obj) and c.PyCallable_Check(pull_obj) != 0) {
                c.Py_IncRef(pull_obj);
                stream_pull = pull_obj;
            }
        }
    }

    // ── Return PythonResponse with owned copies ──
    const owned_ct = allocator.dupe(u8, ct_slice) catch {
        if (stream_pull) |sp| c.Py_DecRef(sp);
        return errorResponse(err_ct, err_body);
    };
    // A streaming response carries no buffered body — skip the (empty) dupe.
    //
    // ── Why the body is COPIED here, and why that is not worth "fixing" ──────
    // `body_slice` points INTO the PyBytes owned by `result`, and `result` is
    // decref'd by this function's `defer` — which runs BEFORE the deferred
    // `PyEval_ReleaseThread`, i.e. while the GIL is still held. The caller then
    // sends and calls `resp.deinit()` with the GIL RELEASED, so the response
    // bytes must outlive every Python object in this frame. Hence an owned copy.
    // Keeping the PyObject alive instead would mean either re-acquiring the GIL
    // after the send purely to decref (a second attach/detach per request), or
    // staying attached across the socket write (serialising all Python work in
    // the process behind one thread's write) — both cost more than the copy.
    //
    // MEASURED (bench box: 2x EPYC 7702, glibc 2.43, performance governor,
    // node0-pinned, reactor W=16 — reproduce with `zig/bench/bench_body_alloc.zig`
    // for the component and `scripts/bench_body_dupe_budget.py` for the budget):
    //   * the malloc/free pair alone (what a per-thread retained buffer would
    //     remove, mirroring main.zig's `json_scratch`) costs 27 ns/request at
    //     64 KiB, 57 ns/request with realistic allocator churn — FLAT in body
    //     size (32 ns at 256 KiB, 27 ns at 1 MiB) and NOT contended: it holds
    //     ~30 ns from 1 to 16 threads. Unlike jsonWriteString's 6x
    //     over-reservation, this block never crosses glibc's mmap threshold, so
    //     there is no mmap/munmap-per-request signature to recover.
    //   * a whole 64 KiB request costs 140.7 us of server CPU (128.3 us on
    //     /jsoncached; 618.8 us at 256 KiB), measured as utime+stime per served
    //     request, not inferred from rps.
    //   => removing the allocator half is worth <=0.04% of a request. Removing
    //      the copy ENTIRELY (the memcpy is 1.26 us at 64 KiB) would be worth
    //      ~0.9% — still under the +-4 percentage-point noise floor of the
    //      64 KiB wire cell, and only reachable via the GIL round-trip above.
    // Separating 0.04% from that floor would take ~10^5 interleaved wire rounds
    // per arm (weeks of machine time). This is closed: do not re-open it without
    // a NEW load shape in which the per-request budget is orders of magnitude
    // smaller than 140 us, which is where a flat ~30 ns could ever matter.
    const owned_body = if (stream_pull != null) @as([]const u8, "") else allocator.dupe(u8, body_slice) catch {
        allocator.free(owned_ct);
        return errorResponse(err_ct, err_body);
    };
    const owned_eh = if (eh_slice.len > 0) allocator.dupe(u8, eh_slice) catch "" else @as([]const u8, "");

    return PythonResponse{
        .status_code = status_code,
        .content_type = owned_ct,
        .body = owned_body,
        .extra_headers = owned_eh,
        .stream_pull = stream_pull,
    };
}

fn errorResponse(ct: []const u8, body_str: []const u8) PythonResponse {
    const owned_ct = allocator.dupe(u8, ct) catch return PythonResponse{
        .status_code = 500,
        .content_type = &.{},
        .body = &.{},
    };
    const owned_body = allocator.dupe(u8, body_str) catch {
        allocator.free(owned_ct);
        return PythonResponse{
            .status_code = 500,
            .content_type = &.{},
            .body = &.{},
        };
    };
    return PythonResponse{
        .status_code = 500,
        .content_type = owned_ct,
        .body = owned_body,
    };
}

/// Owned 400 response with a JSON body and application/json content-type. Mirrors
/// errorResponse's allocation discipline (dupe both, free on partial failure) but
/// with a 400 status — used for peer-invalid payloads (e.g. bad multipart, F2).
fn badRequestResponse(body_str: []const u8) PythonResponse {
    const owned_ct = allocator.dupe(u8, "application/json") catch return PythonResponse{
        .status_code = 400,
        .content_type = &.{},
        .body = &.{},
    };
    const owned_body = allocator.dupe(u8, body_str) catch {
        allocator.free(owned_ct);
        return PythonResponse{
            .status_code = 400,
            .content_type = &.{},
            .body = &.{},
        };
    };
    return PythonResponse{
        .status_code = 400,
        .content_type = owned_ct,
        .body = owned_body,
    };
}

/// Whether Python reads a body of this Content-Type as form fields rather than
/// JSON. The same test `Request.form()` and the body-model reader
/// (`hyperdjango.body.is_form_content_type`) make — a substring match on the two
/// form media types — so the native pre-validation skips exactly the bodies
/// Python will not parse as JSON.
fn isFormContentType(ct: []const u8) bool {
    return std.mem.find(u8, ct, "application/x-www-form-urlencoded") != null or
        std.mem.find(u8, ct, "multipart/form-data") != null;
}

test "resolveIdleTimeoutMs: `none` is no limit, 0 is refused, a number is clamped" {
    try std.testing.expectEqual(@as(?u64, DEFAULT_IDLE_TIMEOUT_MS), resolveIdleTimeoutMs(null));
    try std.testing.expectEqual(@as(?u64, null), resolveIdleTimeoutMs("none"));
    try std.testing.expectEqual(@as(?u64, DEFAULT_IDLE_TIMEOUT_MS), resolveIdleTimeoutMs("0"));
    try std.testing.expectEqual(@as(?u64, 1500), resolveIdleTimeoutMs("1500"));
    try std.testing.expectEqual(@as(?u64, MAX_IDLE_TIMEOUT_MS), resolveIdleTimeoutMs("999999999999999999999999"));
    try std.testing.expectEqual(@as(?u64, DEFAULT_IDLE_TIMEOUT_MS), resolveIdleTimeoutMs("None"));
    try std.testing.expectEqual(@as(?u64, DEFAULT_IDLE_TIMEOUT_MS), resolveIdleTimeoutMs(""));
    try std.testing.expectEqual(@as(?u64, DEFAULT_IDLE_TIMEOUT_MS), resolveIdleTimeoutMs("-1"));
}

test "isFormContentType: the two form media types, and nothing else" {
    try std.testing.expect(isFormContentType("application/x-www-form-urlencoded"));
    try std.testing.expect(isFormContentType("application/x-www-form-urlencoded; charset=utf-8"));
    try std.testing.expect(isFormContentType("multipart/form-data; boundary=x"));
    try std.testing.expect(!isFormContentType("application/json"));
    try std.testing.expect(!isFormContentType(""));
    try std.testing.expect(!isFormContentType("text/plain"));
}

/// Extract boundary value from Content-Type header.
/// Handles both `boundary=value` and `boundary="value"` (quoted).
/// Returns a slice into the input — no allocation.
fn extractBoundaryFromContentType(ct: []const u8) ?[]const u8 {
    // Scan for "boundary=" (case-insensitive)
    var pos: usize = 0;
    while (pos + 9 <= ct.len) : (pos += 1) {
        if (std.ascii.eqlIgnoreCase(ct[pos..][0..9], "boundary=")) {
            var start = pos + 9;
            // Quoted: boundary="..."
            if (start < ct.len and ct[start] == '"') {
                start += 1;
                const end = std.mem.findScalarPos(u8, ct, start, '"') orelse ct.len;
                return ct[start..end];
            }
            // Unquoted: boundary ends at ; or end of string
            const end = std.mem.findScalarPos(u8, ct, start, ';') orelse ct.len;
            return std.mem.trim(u8, ct[start..end], " \t");
        }
    }
    return null;
}

/// The reason phrase for every native status line. One table, in
/// `http_status.zig`, kept equal to the registry Python's `http.HTTPStatus`
/// publishes — so the phrase this server writes and the phrase the ASGI path
/// writes for the same status are the same words.
fn statusText(status: u16) []const u8 {
    return http_status.phrase(status);
}

/// _status_reason(status: int) -> str
///
/// The reason phrase this server writes for `status`. Exposed so a test can
/// walk the whole table against the registry Python's `http.HTTPStatus`
/// publishes — a phrase only checkable by reading a response off the wire can
/// only ever be checked for the handful of statuses a fixture can produce, and
/// the eight that shipped as "Unknown" were all outside that handful.
pub fn status_reason(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var status_raw: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &status_raw) == 0) return null;
    if (status_raw < 0 or status_raw > 65535) {
        py.setValueError("status {d} is outside the range a status line can carry", .{status_raw});
        return null;
    }
    // checked: the branch above refuses anything outside 0..65535, which is the u16's range.
    const text = statusText(@intCast(status_raw));
    return py.newString(text);
}

/// Zero-alloc response writer.  Header + body are concatenated into a stack
/// buffer for a single write syscall (most API responses are <4KB).
/// Falls back to two writes only for large responses.
pub fn sendResponse(stream: py.NetStream, status: u16, content_type: []const u8, body: []const u8) void {
    sendResponseWithExtra(stream, status, content_type, body, "");
}

/// The one framework response writer. `extra` is an already-rendered
/// "\r\nName: Value" run spliced after the security-header block — the channel
/// a short-circuit response with per-request headers (a db route's CORS answer)
/// uses, so there is still exactly one place that frames a native response.
fn sendResponseWithExtra(stream: py.NetStream, status: u16, content_type: []const u8, body: []const u8, extra: []const u8) void {
    // Native server metrics — one atomic increment per response (~35 ns).
    // The counter is null when metrics haven't been initialized (WSGI mode
    // or before the first request triggers initServerMetrics).
    if (loadCounter(&_srv_responses_counter)) |cnt| cnt.inc(1);
    bumpStatusClass(status);

    // TFB requires Server + Date headers. Date is served from the 1-second cache.
    // bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is a fixed-
    // width grammar, and httpDate fills precisely that many bytes.
    var date_buf: [HTTP_DATE_LEN]u8 = undefined;
    httpDate(&date_buf);

    // Reject CR/LF in the handler-controlled content_type (header injection).
    // bounded: 256 bytes of sanitised content type; a value that needs more
    // after its CR and LF are removed is refused below rather than shortened.
    var ct_buf: [256]u8 = undefined;
    const safe_ct = sanitizeHeaderValue(content_type, &ct_buf) orelse {
        noteDegradedResponse();
        sendResponseWithExtra(stream, 500, DEGRADED_CT, DEGRADED_BODY, "");
        return;
    };

    // 1xx/204/304 carry no body and no Content-Length; HEAD keeps the
    // Content-Length a GET would send but no body bytes.
    const bodyless = statusForbidsBody(status);
    const suppress_body = bodyless or _req_is_head;

    // Built segment-by-segment so an empty content_type omits the header entirely
    // (a bare "Content-Type:" line is malformed — hit by the CORS 204 preflight)
    // and bodyless statuses omit Content-Length.
    // bounded: 512 bytes of status line, Date, content type, Content-Length and
    // Connection. The content type is the only part a caller chooses, and a
    // block that does not fit is answered with the unified 500 below rather
    // than with silence: `catch return` sent NOTHING AT ALL, so a client saw a
    // connection that took its request and then said nothing until its own
    // timeout expired.
    var header_buf: [512]u8 = undefined;
    var hlen: usize = 0;
    hlen += (std.mem.print(
        header_buf[hlen..],
        "HTTP/1.1 {d} {s}\r\nServer: HyperDjango\r\nDate: {s}",
        .{ status, statusText(status), date_buf[0..] },
    ) catch return degradedHeaderBlock(stream)).len;
    if (safe_ct.len > 0) {
        // checked: bufPrint refuses rather than writing a prefix, and the catch answers with
        // the unified 500 rather than with silence.
        hlen += (std.mem.print(header_buf[hlen..], "\r\nContent-Type: {s}", .{safe_ct}) catch
            return degradedHeaderBlock(stream)).len;
    }
    if (!bodyless) {
        // checked: bufPrint refuses rather than writing a prefix, and the catch answers with
        // the unified 500 rather than with silence.
        hlen += (std.mem.print(header_buf[hlen..], "\r\nContent-Length: {d}", .{body.len}) catch
            return degradedHeaderBlock(stream)).len;
    }
    // checked: bufPrint refuses rather than writing a prefix, and the catch answers with the
    // unified 500 rather than with silence.
    hlen += (std.mem.print(header_buf[hlen..], "\r\nConnection: {s}", .{connectionHeaderValue()}) catch
        return degradedHeaderBlock(stream)).len;
    const header = header_buf[0..hlen];

    // Single writev: [header][security][extra][trailer][body] — no body copy,
    // one syscall.
    const out_body: []const u8 = if (suppress_body) "" else body;
    stream.writeAllVectored(&.{ header, security_headers, extra, "\r\n\r\n", out_body }) catch {
        noteWriteFailure();
    };
}

/// Render the unified error body into `buf`, or null when it does not fit.
/// `detail` is JSON-escaped, so a status text or an operator-visible message can
/// never produce a body a client cannot parse.
fn renderErrorBody(buf: []u8, status: u16, detail: []const u8) ?[]const u8 {
    const prefix = "{\"detail\":\"";
    if (prefix.len > buf.len) return null;
    @memcpy(buf[0..prefix.len], prefix);
    var n: usize = prefix.len;
    for (detail) |ch| {
        switch (ch) {
            '"', '\\' => {
                if (n + 2 > buf.len) return null;
                buf[n] = '\\';
                buf[n + 1] = ch;
                n += 2;
            },
            '\n', '\r', '\t' => {
                if (n + 2 > buf.len) return null;
                buf[n] = '\\';
                buf[n + 1] = switch (ch) {
                    '\n' => 'n',
                    '\r' => 'r',
                    else => 't',
                };
                n += 2;
            },
            else => {
                if (ch < 0x20) {
                    // A control character has no literal JSON spelling.
                    const esc = std.mem.print(buf[n..], "\\u{x:0>4}", .{ch}) catch return null;
                    n += esc.len;
                } else {
                    if (n + 1 > buf.len) return null;
                    buf[n] = ch;
                    n += 1;
                }
            },
        }
    }
    const tail = std.mem.print(buf[n..], "\",\"status\":{d}}}", .{status}) catch return null;
    return buf[0 .. n + tail.len];
}

/// The unified error body for `status`, built into `buf`.
///
/// An empty `detail` means "say only what the status line already says" — the
/// reason phrase. That is what a status-only refusal wants: it reflects nothing
/// back to an unauthenticated peer beyond the status it is already being sent.
/// A detail too long for `buf` degrades to the reason phrase, which always
/// fits, so an over-long message can never turn into no body at all.
fn errorBody(buf: []u8, status: u16, detail: []const u8) []const u8 {
    const text = if (detail.len > 0) detail else statusText(status);
    if (renderErrorBody(buf, status, text)) |body| return body;
    return renderErrorBody(buf, status, statusText(status)) orelse DEGRADED_BODY;
}

/// The ONE native 4xx/5xx writer. Every error the native server originates —
/// a missing static file, a header block too large, every rung of the WebSocket
/// pre-upgrade ladder, a Django bridge failure — goes through here, so the first
/// shape a client sees is the same {"detail","status"} JSON the Python layer
/// produces. Nineteen of these sites used to answer text/plain and one answered
/// with no body at all, so the same server described one 404 as JSON and another
/// as prose and a client could not parse errors uniformly, which is the whole
/// reason the contract exists.
pub fn sendErrorResponse(stream: py.NetStream, status: u16, detail: []const u8) void {
    // bounded: the unified error body; errorBody refuses to write past it and falls back to the
    // detail-free form.
    var body_buf: [512]u8 = undefined;
    sendResponse(stream, status, "application/json", errorBody(&body_buf, status, detail));
}

/// The same body, for an error that must also carry headers of its own — a 426
/// advertising the WebSocket version it speaks, a 416 carrying Content-Range.
/// `extra_headers` is a pre-formatted "\r\nKey: Value" block.
pub fn sendErrorResponseWithHeaders(
    stream: py.NetStream,
    status: u16,
    extra_headers: []const u8,
    detail: []const u8,
) void {
    // bounded: the unified error body; errorBody refuses to write past it and falls back to the
    // detail-free form.
    var body_buf: [512]u8 = undefined;
    sendResponseWithExtraHeaders(
        stream,
        status,
        "application/json",
        extra_headers,
        errorBody(&body_buf, status, detail),
    );
}

/// Send an HTTP response with arbitrary headers (for Django full middleware responses).
/// headers_str is pre-formatted "\r\nKey: Value\r\nKey: Value" string.
pub fn sendFullResponse(stream: py.NetStream, status: u16, extra_headers: []const u8, body: []const u8) void {
    // Count full responses too (previously only sendResponse + the static path
    // bumped the total, undercounting Django/extra-header responses).
    if (loadCounter(&_srv_responses_counter)) |cnt| cnt.inc(1);
    bumpStatusClass(status);

    // bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is a fixed-
    // width grammar, and httpDate fills precisely that many bytes.
    var date_buf: [HTTP_DATE_LEN]u8 = undefined;
    httpDate(&date_buf);

    // Guard the handler-provided header block against response splitting (a blank
    // line embedded in it would terminate the headers early and inject a body).
    const safe_headers = sanitizeHeaderBlock(extra_headers);

    // 1xx/204/304 carry no body and no Content-Length; HEAD keeps the
    // Content-Length a GET would send but no body bytes.
    const bodyless = statusForbidsBody(status);
    const suppress_body = bodyless or _req_is_head;

    // Status line + Server + Date + (Content-Length) + Connection. Zig owns
    // framing — handler.py strips Django's own Content-Length/Connection so these
    // are the only copies on the wire. Connection is emitted here too (previously
    // omitted), so HTTP/1.0 keep-alive is echoed and `close` is advertised.
    // bounded: a status line, the fixed Server and Date headers, one decimal body length and a
    // Connection value - no caller-chosen text reaches this buffer, and 256 covers every
    // combination of the fixed pieces.
    var status_buf: [256]u8 = undefined;
    var slen: usize = 0;
    slen += (std.mem.print(
        status_buf[slen..],
        "HTTP/1.1 {d} {s}\r\nServer: HyperDjango\r\nDate: {s}",
        .{ status, statusText(status), date_buf[0..] },
    ) catch return).len;
    if (!bodyless) {
        // bounded: a decimal length of at most twenty digits into a buffer that has already
        // been shown to hold the status line and date.
        slen += (std.mem.print(status_buf[slen..], "\r\nContent-Length: {d}", .{body.len}) catch return).len;
    }
    // bounded: one of two fixed Connection values into the same buffer.
    slen += (std.mem.print(status_buf[slen..], "\r\nConnection: {s}", .{connectionHeaderValue()}) catch return).len;
    const status_line = status_buf[0..slen];

    // Single writev: [status_line][extra_headers][trailer][body] — no body copy,
    // no heap allocation, one syscall regardless of size. Empty extra_headers is
    // skipped by writeAllVectored.
    const out_body: []const u8 = if (suppress_body) "" else body;
    stream.writeAllVectored(&.{ status_line, safe_headers, "\r\n\r\n", out_body }) catch {
        noteWriteFailure();
    };
}

/// The chunk loop is done with a streamed response's pull: call its `close()`,
/// then drop the loop's reference. Every pull the loop is handed has a
/// `close()` (`hyperdjango.app._NativeStreamPull`,
/// `hyperdjango.serving.handler._DjangoStreamPull`) and every one is idempotent,
/// so the loop calls it on EVERY way out — exhausted, failed, refused, a HEAD,
/// and the one only this loop can see: a write to the client failed, so the
/// client went away and the stream was abandoned before its end. The close is
/// what runs the stream's own cleanup (an upstream connection closed, a cancel
/// recorded) promptly and on this worker's thread; nothing waits for the
/// collector. A close that raises is reported like a mid-stream error and
/// never stops the release. Called with the GIL held.
fn releaseStreamPull(pull_fn: *c.PyObject) void {
    const closed = c.PyObject_CallMethodNoArgs(pull_fn, pynames.get(.close));
    if (closed) |r| {
        c.Py_DecRef(r);
    } else {
        reportNativeError("native stream close");
    }
    c.Py_DecRef(pull_fn);
}

/// Send a `Transfer-Encoding: chunked` streaming response, driving a Python pull
/// callable ONE CHUNK AT A TIME. This is the real chunked-send path that replaced
/// the old "materialize the whole stream into a buffer" hack — an infinite SSE /
/// heartbeat stream is now memory-bounded and incremental (first bytes reach the
/// client immediately) instead of draining a worker forever or OOMing on a large
/// finite stream.
///
/// GIL discipline (the crux): the caller MUST NOT hold the GIL. The GIL is
/// acquired ONLY to step the generator (`pull_fn()`), and RELEASED across every
/// socket write — so a slow/stalled client back-pressures the generator (the
/// write blocks, or times out via SO_SNDTIMEO → WriteFailed → we close) and other
/// workers keep running Python. A Python bytes chunk's buffer is used directly
/// while the GIL is released by KEEPING its reference alive across the write
/// (bytes are immutable and never relocate), avoiding a per-chunk copy.
///
/// `content_type` "" means Content-Type is already carried inside `extra_headers`
/// (the Django path). `pull_fn` is an OWNED reference that this function CONSUMES
/// (closes and decrefs before returning — `releaseStreamPull`). `pull_fn()`
/// returns the next chunk as `bytes` (empty bytes are skipped — NOT a stream
/// terminator), or None (StopAsyncIteration → end of stream); a raised exception
/// aborts the response and closes.
fn sendChunkedResponse(
    stream: py.NetStream,
    tstate: ?*py.PyThreadState,
    status: u16,
    content_type: []const u8,
    extra_headers: []const u8,
    pull_fn: *c.PyObject,
) void {
    if (loadCounter(&_srv_responses_counter)) |cnt| cnt.inc(1);
    bumpStatusClass(status);

    // bounded: HTTP_DATE_LEN is the exact width of an RFC 7231 Date value, which is a fixed-
    // width grammar, and httpDate fills precisely that many bytes.
    var date_buf: [HTTP_DATE_LEN]u8 = undefined;
    httpDate(&date_buf);

    const safe_headers = sanitizeHeaderBlock(extra_headers);
    // bounded: 256 bytes of sanitised content type; a value that needs more
    // after its CR and LF are removed is refused below rather than shortened.
    var ct_buf: [256]u8 = undefined;
    const safe_ct = sanitizeHeaderValue(content_type, &ct_buf) orelse {
        noteDegradedResponse();
        sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
        return;
    };

    // ── Header block: status line + Server + Date + [Content-Type] ──
    // bounded: the status line, Date and content type; a content type that does not fit refuses
    // the stream with the unified 500 below rather than sending one with no Content-Type, which
    // the client would sniff for itself.
    var head_buf: [512]u8 = undefined;
    var hlen: usize = 0;
    hlen += (std.mem.print(
        head_buf[hlen..],
        "HTTP/1.1 {d} {s}\r\nServer: HyperDjango\r\nDate: {s}",
        .{ status, statusText(status), date_buf[0..] },
    ) catch {
        // Even the fixed prefix didn't fit (impossible) — release pull + bail.
        py.PyEval_AcquireThread(tstate);
        releaseStreamPull(pull_fn);
        py.PyEval_ReleaseThread(tstate);
        noteWriteFailure();
        return;
    }).len;
    if (safe_ct.len > 0) {
        // checked: bufPrint refuses rather than writing a prefix, and the else arm refuses the
        // whole stream rather than dropping the header.
        if (std.mem.print(head_buf[hlen..], "\r\nContent-Type: {s}", .{safe_ct})) |w| {
            hlen += w.len;
        } else |_| {
            // A content type that will not fit used to be DROPPED here, and a
            // streamed response with no Content-Type is a response the client
            // sniffs for itself - which is a different answer than the one the
            // handler gave. Refuse the stream instead.
            py.PyEval_AcquireThread(tstate);
            releaseStreamPull(pull_fn);
            py.PyEval_ReleaseThread(tstate);
            noteDegradedResponse();
            sendResponse(stream, 500, DEGRADED_CT, DEGRADED_BODY);
            return;
        }
    }
    const head_prefix = head_buf[0..hlen];
    // Trailer carries the framing headers Zig owns for a stream.
    // bounded: two fixed headers and one of two fixed Connection values; the catch supplies a
    // complete fallback trailer.
    var trailer_buf: [128]u8 = undefined;
    const trailer = std.mem.print(
        trailer_buf[0..],
        "\r\nTransfer-Encoding: chunked\r\nConnection: {s}\r\n\r\n",
        .{connectionHeaderValue()},
    ) catch "\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n";

    stream.writeAllVectored(&.{ head_prefix, safe_headers, trailer }) catch {
        noteWriteFailure();
        py.PyEval_AcquireThread(tstate);
        releaseStreamPull(pull_fn);
        py.PyEval_ReleaseThread(tstate);
        return;
    };

    // HEAD: identical headers, ZERO body — never advance the generator.
    if (_req_is_head) {
        py.PyEval_AcquireThread(tstate);
        releaseStreamPull(pull_fn);
        py.PyEval_ReleaseThread(tstate);
        return;
    }

    // ── Chunk loop ──  (GIL held only during pull; released across writes)
    var prev_chunk: ?*c.PyObject = null;
    while (true) {
        py.PyEval_AcquireThread(tstate);
        // Release the previous chunk (its buffer was used by the prior write,
        // now complete) before pulling the next.
        if (prev_chunk) |pc| {
            c.Py_DecRef(pc);
            prev_chunk = null;
        }
        const chunk = c.PyObject_CallNoArgs(pull_fn);
        if (chunk == null) {
            // Generator raised mid-stream — report and abort WITHOUT a 0-length
            // terminator so the client sees a truncated (closed) response, not a
            // clean end. noteWriteFailure forces the connection closed.
            reportNativeError("native stream");
            py.PyEval_ReleaseThread(tstate);
            noteWriteFailure();
            break;
        }
        if (py.isNone(chunk.?)) {
            c.Py_DecRef(chunk.?);
            py.PyEval_ReleaseThread(tstate);
            // Normal end of stream → terminating zero-length chunk.
            stream.writeAll("0\r\n\r\n") catch noteWriteFailure();
            break;
        }
        // Extract the bytes buffer. Keep the reference across the write.
        var size: c.Py_ssize_t = 0;
        var bufp: [*c]u8 = undefined;
        if (c.PyBytes_Check(chunk.?) == 0 or
            c.PyBytes_AsStringAndSize(chunk.?, @ptrCast(&bufp), &size) != 0)
        {
            // Not bytes (pull contract violated) — clear any error, abort.
            c.PyErr_Clear();
            c.Py_DecRef(chunk.?);
            py.PyEval_ReleaseThread(tstate);
            noteWriteFailure();
            break;
        }
        prev_chunk = chunk; // hold the ref alive while the GIL is released
        py.PyEval_ReleaseThread(tstate);

        const dlen: usize = @intCast(size);
        if (dlen == 0) continue; // empty chunk: skip (a 0-frame would end the stream)

        // bounded: a chunk length in hexadecimal - at most sixteen digits for a usize - plus
        // the CRLF.
        var size_line: [24]u8 = undefined;
        // bounded: sixteen hex digits and a CRLF, inside 24 bytes; bufPrint refuses rather than
        // overruns and the catch ends the stream.
        const sl = std.mem.print(&size_line, "{x}\r\n", .{dlen}) catch {
            noteWriteFailure();
            break;
        };
        // checked: bufp and dlen came together out of one PyBytes_AsStringAndSize, whose
        // failure is handled above, and the zero case is skipped on the line before.
        stream.writeAllVectored(&.{ sl, bufp[0..dlen], "\r\n" }) catch {
            noteWriteFailure();
            break;
        };
    }

    // Cleanup under the GIL: release the last held chunk (if any), then close and
    // release the pull — the stream's end, or its abandonment when a write to
    // the client failed above.
    py.PyEval_AcquireThread(tstate);
    if (prev_chunk) |pc| c.Py_DecRef(pc);
    releaseStreamPull(pull_fn);
    py.PyEval_ReleaseThread(tstate);
}

// ── Django handler: receive full request, call Python WSGI handler, send full response ──

/// _server_set_django_handler(handler) — register a Python callable as the Django WSGI dispatcher.
/// The handler receives (method, path, headers_dict, body_bytes, query_string)
/// and returns (status_code, headers_str, body_bytes).
/// headers_str is pre-formatted: "\r\nContent-Type: text/html\r\nSet-Cookie: ..."
///
/// Workers read it on every unmatched request, so it is set before the server
/// runs and refused while it runs: replacing it under live workers would drop
/// the reference to a handler a worker may be calling. It is published with a
/// release store and read with an acquire load (`djangoHandler`), so a worker
/// sees null or a handler whose reference is already taken.
var django_handler: ?*c.PyObject = null;

inline fn djangoHandler() ?*c.PyObject {
    return @atomicLoad(?*c.PyObject, &django_handler, .acquire);
}

pub fn server_set_django_handler(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handler_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &handler_obj) == 0) return null;
    if (server_running.load(.acquire) != 0) {
        py.setError("server already running — set the Django handler before the server starts", .{});
        return null;
    }

    c.Py_IncRef(handler_obj.?);
    // Release the one it replaces, if any; no worker is running to hold it.
    if (@atomicRmw(?*c.PyObject, &django_handler, .Xchg, handler_obj, .acq_rel)) |old| {
        c.Py_DecRef(old);
    }

    return py.pyNone();
}

/// _server_set_worker_start(fn) — a callable every worker thread runs once, on
/// its own thread state, after it is created and before it takes any work.
///
/// What a worker would otherwise build on its first request — its event loop,
/// the database connection pinned to it, anything else the application keeps
/// per thread — is built here instead, so the first requests after a boot are
/// not the ones that pay for it (measured on HyperNews `/`: first request
/// ~140x the steady state, the first ten ~4x). Same publication rules as the
/// Django handler: set before the server runs, refused while it runs.
var worker_start: ?*c.PyObject = null;

/// Workers that have run their start hook (with or without one set). The accept
/// loop starts once every started worker has (see server_run): "answering"
/// then means "warm". Reset by server_run before any worker starts.
var workers_warmed = std.atomic.Value(usize).init(0);

pub fn server_set_worker_start(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var hook_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &hook_obj) == 0) return null;
    if (server_running.load(.acquire) != 0) {
        py.setError("server already running — set the worker start hook before the server starts", .{});
        return null;
    }
    c.Py_IncRef(hook_obj.?);
    if (@atomicRmw(?*c.PyObject, &worker_start, .Xchg, hook_obj, .acq_rel)) |old| {
        c.Py_DecRef(old);
    }
    return py.pyNone();
}

/// Run the worker start hook on this worker's thread state, if one is set. A
/// hook that raises is reported (unraisable) and the worker serves anyway —
/// what it did not build is built lazily by the first request, as before.
fn runWorkerStart(tstate: ?*py.PyThreadState) void {
    defer _ = workers_warmed.fetchAdd(1, .release);
    const hook = @atomicLoad(?*c.PyObject, &worker_start, .acquire) orelse return;
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);
    const result = c.PyObject_CallNoArgs(hook) orelse {
        c.PyErr_WriteUnraisable(hook);
        return;
    };
    c.Py_DecRef(result);
}

/// _server_set_shutdown_begin(fn) — a callable the server runs once per shutdown,
/// on the thread that called server_run, after it stops accepting and before it
/// waits for in-flight requests to drain.
///
/// The drain waits up to DRAIN_TIMEOUT_S for every request in flight, and a
/// request that never finishes by itself — a Server-Sent Events stream —
/// would hold it to that bound on every deploy and restart. The hook is how
/// the application tells those requests to end first (hyperdjango.shutdown).
/// Same publication rules as the worker start hook: set before the server
/// runs, refused while it runs.
var shutdown_begin: ?*c.PyObject = null;

pub fn server_set_shutdown_begin(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var hook_obj: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O", &hook_obj) == 0) return null;
    if (server_running.load(.acquire) != 0) {
        py.setError("server already running — set the shutdown hook before the server starts", .{});
        return null;
    }
    c.Py_IncRef(hook_obj.?);
    if (@atomicRmw(?*c.PyObject, &shutdown_begin, .Xchg, hook_obj, .acq_rel)) |old| {
        c.Py_DecRef(old);
    }
    return py.pyNone();
}

/// Run the shutdown hook on the serving thread's state, if one is set. A hook
/// that raises is reported (unraisable) and the drain proceeds as it would
/// without one.
fn runShutdownBegin(tstate: ?*py.PyThreadState) void {
    const hook = @atomicLoad(?*c.PyObject, &shutdown_begin, .acquire) orelse return;
    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);
    const result = c.PyObject_CallNoArgs(hook) orelse {
        c.PyErr_WriteUnraisable(hook);
        return;
    };
    c.Py_DecRef(result);
}

/// Called from handleOneRequest when no route matches and django_handler is set.
/// This is the Django catch-all: every unmatched request goes through Django's middleware chain.
fn dispatchDjango(stream: py.NetStream, tstate: ?*py.PyThreadState, method: []const u8, path: []const u8, query_string: []const u8, body: []const u8, headers: []const HeaderPair) void {
    const handler = djangoHandler() orelse {
        // Unified {"detail","status"} contract (see the no-route fast path).
        sendResponse(stream, 404, "application/json", "{\"detail\":\"Not Found\",\"status\":404}");
        return;
    };

    py.PyEval_AcquireThread(tstate);
    defer py.PyEval_ReleaseThread(tstate);

    // Build args: (method, path, headers_dict, body_bytes, query_string).
    // Every wire-derived string uses lossless Latin-1 (newStrLossless): a
    // non-UTF-8 method/path/header/query must never raise UnicodeDecodeError and
    // leave a pending exception riding into the handler call — the same F1 leak
    // fixed on the native handler path — and Latin-1 matches the Django/WSGI/ASGI
    // header decoding convention.
    const py_method = newStrLossless(method) orelse {
        c.PyErr_Clear();
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(py_method);

    const py_path = newStrLossless(path) orelse {
        c.PyErr_Clear();
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(py_path);

    const py_headers = c.PyDict_New() orelse {
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(py_headers);
    for (headers) |h| {
        const hk = newStrLossless(h.name) orelse {
            c.PyErr_Clear();
            continue;
        };
        const hv = newStrLossless(h.value) orelse {
            c.Py_DecRef(hk);
            c.PyErr_Clear();
            continue;
        };
        _ = c.PyDict_SetItem(py_headers, hk, hv);
        c.Py_DecRef(hk);
        c.Py_DecRef(hv);
    }

    // checked: a Zig slice's length is bounded by the address space, so it is inside the
    // Py_ssize_t this C API takes.
    const py_body = c.PyBytes_FromStringAndSize(@ptrCast(body.ptr), @intCast(body.len)) orelse {
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(py_body);

    const py_qs = newStrLossless(query_string) orelse {
        c.PyErr_Clear();
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(py_qs);

    // Call handler(method, path, headers, body, query_string)
    const call_args = c.PyTuple_Pack(5, py_method, py_path, py_headers, py_body, py_qs) orelse {
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(call_args);

    const result = c.PyObject_CallObject(handler, call_args) orelse {
        // bounded: a fixed prefix, a method and a path; bufPrint refuses rather than writing a
        // partial label and the catch supplies a fixed one.
        var dctx_buf: [256]u8 = undefined;
        // bounded: bufPrint refuses rather than overruns, and the catch supplies the fixed
        // label on the same line.
        const dctx = std.mem.print(&dctx_buf, "django {s} {s}", .{ method, path }) catch "django handler";
        reportNativeError(dctx);
        sendErrorResponse(stream, 500, "");
        return;
    };
    defer c.Py_DecRef(result);

    // Unpack (status_code, headers_str, body_bytes) OR the streaming variant
    // (status_code, headers_str, b"", pull) — a 4-tuple whose 4th slot is a no-arg
    // callable yielding the next chunk (StreamingHttpResponse / FileResponse).
    const tsize = if (c.PyTuple_Check(result) != 0) c.PyTuple_Size(result) else -1;
    if (tsize != 3 and tsize != 4) {
        sendErrorResponse(stream, 500, "Django handler must return (status, headers_str, body_bytes)");
        return;
    }

    const py_status = c.PyTuple_GetItem(result, 0);
    const py_resp_headers = c.PyTuple_GetItem(result, 1);

    // headers_str is pre-formatted "\r\nKey: Value\r\nKey: Value"
    var dj_headers_slice: []const u8 = "";
    if (c.PyUnicode_Check(py_resp_headers) != 0) {
        if (asUtf8OrClear(py_resp_headers)) |cs| dj_headers_slice = std.mem.span(cs);
    }
    const dj_status: u16 = blk: {
        const code = c.PyLong_AsLong(py_status);
        // checked: the test on this line admits only a status in 100..599, which fits u16.
        if (code >= 100 and code <= 599) break :blk @intCast(code);
        break :blk 200;
    };

    // ── Streaming Django response → chunked send ──
    if (tsize == 4) {
        const py_pull = c.PyTuple_GetItem(result, 3);
        if (py_pull != null and !py.isNone(py_pull.?) and c.PyCallable_Check(py_pull.?) != 0) {
            c.Py_IncRef(py_pull.?);
            // Content-Type is already inside dj_headers_slice (format_response
            // includes it), so pass "" for content_type. sendChunkedResponse
            // self-manages the GIL per pull and requires it RELEASED on entry, so
            // release here and reacquire after so the top-level defer balances.
            // dj_headers_slice stays valid: we hold `result` (deferred decref).
            py.PyEval_ReleaseThread(tstate);
            sendChunkedResponse(stream, tstate, dj_status, "", dj_headers_slice, py_pull.?);
            py.PyEval_AcquireThread(tstate);
            return;
        }
        sendErrorResponse(stream, 500, "Django streaming tuple: 4th element must be callable");
        return;
    }

    const py_resp_body = c.PyTuple_GetItem(result, 2);

    // body is bytes
    var resp_body_slice: []const u8 = "";
    if (c.PyBytes_Check(py_resp_body) != 0) {
        const bptr = c.PyBytes_AsString(py_resp_body);
        // checked: the branch this sits in has already confirmed the object is a bytes, and a
        // bytes object's size is non-negative.
        const blen: usize = @intCast(c.PyBytes_Size(py_resp_body));
        if (bptr != null) {
            resp_body_slice = @as([*]const u8, @ptrCast(bptr))[0..blen];
        }
    } else if (c.PyUnicode_Check(py_resp_body) != 0) {
        if (asUtf8OrClear(py_resp_body)) |cs| {
            resp_body_slice = std.mem.span(cs);
        }
    }

    sendFullResponse(stream, dj_status, dj_headers_slice, resp_body_slice);
}

// ── Fuzz tests ───────────────────────────────────────────────────────────────
// Run: zig build fuzz-http  (then execute the binary with --fuzz)
//
// These tests exercise the parsing functions used by handleOneRequest.
// The invariants are: no panics, no out-of-bounds access, bounded output.

const fuzzInput = @import("fuzz_input.zig").fuzzInput;

fn fuzz_percentDecode(_: void, smith: *std.testing.Smith) anyerror!void {
    // bounded: the fuzz harness's own input buffer; the generator fills at most this many bytes
    // and returns the prefix it wrote.
    var in_buf: [4096]u8 = undefined;
    const input = fuzzInput(smith, &in_buf);
    // bounded: the fuzz harness's own input buffer; the generator fills at most this many bytes
    // and returns the prefix it wrote.
    var buf: [4096]u8 = undefined;
    const out = percentDecode(input, &buf, true);
    // Decoded output is never longer than percent-encoded input
    try std.testing.expect(out.len <= input.len);
    // Output must fit in buffer
    try std.testing.expect(out.len <= buf.len);
    // Output must be a subslice of buf
    const buf_start = @intFromPtr(&buf);
    const buf_end = buf_start + buf.len;
    const out_start = @intFromPtr(out.ptr);
    try std.testing.expect(out_start >= buf_start and out_start <= buf_end);
}

test "fuzz: percentDecode — output bounded, no OOB" {
    try std.testing.fuzz({}, fuzz_percentDecode, .{
        .corpus = &.{
            "%00", // null byte
            "%GG", // invalid hex digits
            "%", // bare percent at end of input
            "%2", // truncated percent sequence
            "hello+world", // plus → space
            "a%20b%20c", // spaces
            "%FF%FE%FD", // high bytes
            repeat("%", 200), // 200 bare percents
            "%2F%2F..%2F..%2Fetc%2Fpasswd", // path traversal
            "%00%00%00", // three null bytes
        },
    });
}

fn fuzz_queryStringGet(_: void, smith: *std.testing.Smith) anyerror!void {
    // bounded: the fuzz harness's own input buffer; the generator fills at most this many bytes
    // and returns the prefix it wrote.
    var in_buf: [4096]u8 = undefined;
    const input = fuzzInput(smith, &in_buf);
    // Split: first 16 bytes = key, remainder = query string
    const split = @min(input.len, 16);
    const key = input[0..split];
    const qs = if (split < input.len) input[split..] else "";

    const result = queryStringGet(qs, key);
    if (result) |v| {
        // Returned slice must be within the query string buffer
        const qs_start = @intFromPtr(qs.ptr);
        const qs_end = qs_start + qs.len;
        const v_start = @intFromPtr(v.ptr);
        try std.testing.expect(v_start >= qs_start and v_start <= qs_end);
    }
}

test "fuzz: queryStringGet — result is within input, no panic" {
    try std.testing.fuzz({}, fuzz_queryStringGet, .{
        .corpus = &.{
            "key" ++ "key=value",
            "x" ++ "x=1&y=2&z=3",
            "a" ++ "a=&b=c",
            "k" ++ "k",
            "" ++ "=value",
            "foo" ++ "foo=bar&foo=baz", // duplicate key
            "q" ++ "q=" ++ repeat("A", 2000), // very long value
            "k" ++ "k=\x00\xFF", // binary values
            "k" ++ "&&&&&", // no values, only separators
        },
    });
}

fn fuzz_requestLineParsing(_: void, smith: *std.testing.Smith) anyerror!void {
    // bounded: the fuzz harness's own input buffer; the generator fills at most this many bytes
    // and returns the prefix it wrote.
    var in_buf: [8192]u8 = undefined;
    const input = fuzzInput(smith, &in_buf);
    if (input.len == 0) return;

    // The parser searches for \r\n\r\n to delimit headers from body.
    // If absent → server returns 431 and stops. We mirror that.
    const he = std.mem.find(u8, input, "\r\n\r\n") orelse return;

    // Parse the first line (request line).
    const first_line_end = std.mem.find(u8, input[0..he], "\r\n") orelse return;
    const first_line = input[0..first_line_end];

    var parts = std.mem.splitScalar(u8, first_line, ' ');
    const method = parts.next() orelse return;
    const raw_path = parts.next() orelse return;
    _ = method;

    // Split path from query string at '?'
    const q_idx = std.mem.find(u8, raw_path, "?");
    const path = if (q_idx) |i| raw_path[0..i] else raw_path;
    const query_string = if (q_idx) |i| raw_path[i + 1 ..] else "";
    _ = path;
    _ = query_string;

    // Parse headers — real function, same file
    const request_head = input[0 .. he + 4];
    var headers = parseHeaders(allocator, request_head, first_line_end, he);
    defer headers.deinit(allocator);

    // Validate Content-Length parsing on adversarial values
    for (headers.items) |h| {
        if (std.ascii.eqlIgnoreCase(h.name, "content-length")) {
            const cl = std.fmt.parseInt(usize, h.value, 10) catch 0;
            _ = @min(cl, server_max_body_size);
        }
    }
}

test "fuzz: HTTP request-line and header parsing — no panic on malformed input" {
    try std.testing.fuzz({}, fuzz_requestLineParsing, .{
        .corpus = &.{
            // Minimal valid GET
            "GET / HTTP/1.1\r\nHost: localhost\r\n\r\n",
            // Valid POST with body
            "POST /items HTTP/1.1\r\nContent-Type: application/json\r\nContent-Length: 2\r\n\r\n{}",
            // Missing HTTP version token
            "GET /\r\n\r\n",
            // Empty method
            " / HTTP/1.1\r\n\r\n",
            // Huge Content-Length (parser must cap it)
            "POST / HTTP/1.1\r\nContent-Length: 99999999999999999999\r\n\r\n",
            // Negative Content-Length (parseInt → error → 0)
            "POST / HTTP/1.1\r\nContent-Length: -1\r\n\r\n",
            // CRLF injection attempt in header value
            "GET / HTTP/1.1\r\nX-Header: value\r\nInjected: header\r\n\r\n",
            // Header with no colon (should be skipped)
            "GET / HTTP/1.1\r\nMalformedHeaderLine\r\n\r\n",
            // Null byte in path
            "GET /\x00secret HTTP/1.1\r\n\r\n",
            // Very long path (> 8KB header buffer)
            "GET /" ++ repeat("a", 7000) ++ " HTTP/1.1\r\n\r\n",
            // Very long header value
            "GET / HTTP/1.1\r\nX-Custom: " ++ repeat("B", 7000) ++ "\r\n\r\n",
            // Bare \n instead of \r\n
            "GET / HTTP/1.1\nHost: x\n\n",
            // No path at all
            "GET HTTP/1.1\r\n\r\n",
            // Method with no space
            "GETHTTP/1.1\r\n\r\n",
            // Percent-encoded path
            "GET /users%2F42 HTTP/1.1\r\n\r\n",
            // Query string with adversarial chars
            "GET /search?q=%00&limit=-1&page=\xFF HTTP/1.1\r\n\r\n",
        },
    });
}

// ── Unit tests: single-pass request-head scan ───────────────────────────────
// These lock in the folded scan (framing + WebSocket + content-type + range)
// that replaced scanFraming + isWebSocketUpgrade + the per-route re-scans.

fn scanFixture(comptime head: []const u8) RequestScan {
    const fle = std.mem.find(u8, head, "\r\n").?;
    const he = std.mem.find(u8, head, "\r\n\r\n").?;
    // scanRequestHead fills a caller-owned HeaderViews (added in the #37 redesign);
    // the fixture only asserts on framing/upgrade/content-type/range, so a throwaway
    // local suffices.
    var views: HeaderViews = .{};
    return scanRequestHead(head, fle, he, &views);
}

test "scanRequestHead: plain GET has no body, no upgrade" {
    const s = scanFixture("GET /x HTTP/1.1\r\nHost: a\r\n\r\n");
    try std.testing.expect(s.framing == .ok and s.framing.ok == 0);
    try std.testing.expect(!s.is_ws_upgrade);
    try std.testing.expectEqualStrings("", s.range);
}

test "scanRequestHead: Content-Length parsed, Content-Type + Range captured" {
    const s = scanFixture("POST /x HTTP/1.1\r\nContent-Length: 5\r\nContent-Type: application/json\r\nRange: bytes=0-9\r\n\r\n");
    try std.testing.expect(s.framing == .ok and s.framing.ok == 5);
    try std.testing.expectEqualStrings("application/json", s.content_type);
    try std.testing.expectEqualStrings("bytes=0-9", s.range);
}

test "scanRequestHead: duplicate Content-Length rejected 400" {
    const s = scanFixture("POST /x HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\n\r\n");
    try std.testing.expect(s.framing == .reject and s.framing.reject.status == 400);
}

test "scanRequestHead: Transfer-Encoding rejected 501" {
    const s = scanFixture("POST /x HTTP/1.1\r\nTransfer-Encoding: chunked\r\n\r\n");
    try std.testing.expect(s.framing == .reject and s.framing.reject.status == 501);
}

test "scanRequestHead: TE + CL rejected 400 (smuggling)" {
    const s = scanFixture("POST /x HTTP/1.1\r\nTransfer-Encoding: chunked\r\nContent-Length: 3\r\n\r\n");
    try std.testing.expect(s.framing == .reject and s.framing.reject.status == 400);
}

test "scanRequestHead: WebSocket upgrade detected (comma-separated Connection)" {
    const s = scanFixture("GET /ws HTTP/1.1\r\nConnection: keep-alive, Upgrade\r\nUpgrade: websocket\r\n\r\n");
    try std.testing.expect(s.is_ws_upgrade);
}

test "scanRequestHead: upgrade detection is complete even past a framing reject" {
    // Duplicate CL comes before the upgrade headers; upgrade must still be seen
    // (the caller branches on is_ws_upgrade before acting on the framing reject).
    const s = scanFixture("GET /ws HTTP/1.1\r\nContent-Length: 1\r\nContent-Length: 2\r\nConnection: Upgrade\r\nUpgrade: websocket\r\n\r\n");
    try std.testing.expect(s.is_ws_upgrade);
    try std.testing.expect(s.framing == .reject);
}

test "scanRequestHead: Content-Length must be 1*DIGIT — rejects _, +, - (smuggling)" {
    // Zig parseInt accepts '_' separators and a leading sign; RFC 7230 does not.
    inline for (.{ "1_0", "+5", "-0", "5 5" }) |bad| {
        const s = scanFixture("POST /x HTTP/1.1\r\nContent-Length: " ++ bad ++ "\r\n\r\n");
        try std.testing.expect(s.framing == .reject and s.framing.reject.status == 400);
    }
    // Plain digits (incl. leading zeros, and OWS the parser trims) stay valid.
    const ok = scanFixture("POST /x HTTP/1.1\r\nContent-Length: 007\r\n\r\n");
    try std.testing.expect(ok.framing == .ok and ok.framing.ok == 7);
    const ows = scanFixture("POST /x HTTP/1.1\r\nContent-Length:  5 \r\n\r\n");
    try std.testing.expect(ows.framing == .ok and ows.framing.ok == 5);
}

test "scanRequestHead: whitespace before colon rejected 400 (smuggling)" {
    const s = scanFixture("POST /x HTTP/1.1\r\nContent-Length : 5\r\n\r\n");
    try std.testing.expect(s.framing == .reject and s.framing.reject.status == 400);
}

test "scanRequestHead: obs-fold continuation line rejected 400" {
    // A header line beginning with SP/HT is an obs-fold; we reject rather than
    // silently drop it.
    const s = scanFixture("POST /x HTTP/1.1\r\nX-Test: a\r\n\tfolded\r\nContent-Length: 0\r\n\r\n");
    try std.testing.expect(s.framing == .reject and s.framing.reject.status == 400);
}

// ── Native-serving-path parity helpers (native-wave) ────────────────────────

/// The Location header line of an APPEND_SLASH redirect that keeps the query:
/// `\r\nLocation: <path>/?<query>`, with every query octet that is not
/// printable ASCII percent-encoded. Header text is ASCII (RFC 9110 keeps
/// other octets only as obsolete text), and the ASGI path writes the same
/// line, so a raw UTF-8 query redirects as the same octets on both. Null when
/// the line does not fit — the caller then serves the request instead of
/// sending a redirect to a truncated target.
// bounded: every write goes through a length check against `out`, and a line
// that would not fit is refused whole.
fn appendSlashLocation(out: *[2048]u8, path: []const u8, query: []const u8) ?[]const u8 {
    const prefix = "\r\nLocation: ";
    var n: usize = 0;
    if (prefix.len + path.len + 2 > out.len) return null;
    @memcpy(out[0..prefix.len], prefix);
    n = prefix.len;
    @memcpy(out[n..][0..path.len], path);
    n += path.len;
    @memcpy(out[n..][0..2], "/?");
    n += 2;
    const hex = "0123456789ABCDEF";
    for (query) |b| {
        if (b > 0x20 and b < 0x7F) {
            if (n + 1 > out.len) return null;
            out[n] = b;
            n += 1;
        } else {
            if (n + 3 > out.len) return null;
            out[n] = '%';
            out[n + 1] = hex[b >> 4];
            out[n + 2] = hex[b & 0x0F];
            n += 3;
        }
    }
    return out[0..n];
}

test "appendSlashLocation: non-ASCII query octets are percent-encoded, escapes kept" {
    var buf: [2048]u8 = undefined;
    const got = appendSlashLocation(&buf, "/slash", "q=\xc3\xbf&r=%26").?;
    try std.testing.expectEqualStrings("\r\nLocation: /slash/?q=%C3%BF&r=%26", got);
    var small: [2048]u8 = undefined;
    const long: [1000]u8 = @splat(0xff);
    try std.testing.expectEqual(@as(?[]const u8, null), appendSlashLocation(&small, "/p", &long));
}

test "needsAppendSlashRedirect: request without slash, pattern with slash → redirect" {
    // handler_key is "METHOD /pattern"; a trailing '/' means the route pattern had one.
    try std.testing.expect(needsAppendSlashRedirect("/posts", "GET /posts/"));
    try std.testing.expect(needsAppendSlashRedirect("/a/b", "GET /a/b/"));
}

test "needsAppendSlashRedirect: no redirect when path already ends in slash" {
    // Zig collapses the trailing slash, so /posts/ matches "GET /posts/" — but the
    // request path already has the slash, so ASGI serves directly (no 301).
    try std.testing.expect(!needsAppendSlashRedirect("/posts/", "GET /posts/"));
}

test "needsAppendSlashRedirect: no redirect when pattern has no trailing slash" {
    try std.testing.expect(!needsAppendSlashRedirect("/posts", "GET /posts"));
    try std.testing.expect(!needsAppendSlashRedirect("/posts/", "GET /posts"));
}

test "needsAppendSlashRedirect: HEAD-aliased match uses the GET pattern key" {
    // A HEAD request that fell through to the GET route carries handler_key
    // "GET /posts/", so the append-slash decision is identical to a GET.
    try std.testing.expect(needsAppendSlashRedirect("/posts", "GET /posts/"));
}

test "needsAppendSlashRedirect: root and empty edge cases never redirect" {
    try std.testing.expect(!needsAppendSlashRedirect("/", "GET /"));
    try std.testing.expect(!needsAppendSlashRedirect("", "GET /"));
    try std.testing.expect(!needsAppendSlashRedirect("/x", ""));
}

test "bumpStatusClass: increments only the matching class counter" {
    // Route each class through a freshly-registered set of counters and assert
    // exactly one bumped. Uses the real registration + inc path.
    _srv_resp_2xx_counter = registerDynCounter("test_native_responses_2xx_total", "");
    _srv_resp_3xx_counter = registerDynCounter("test_native_responses_3xx_total", "");
    _srv_resp_4xx_counter = registerDynCounter("test_native_responses_4xx_total", "");
    _srv_resp_5xx_counter = registerDynCounter("test_native_responses_5xx_total", "");
    // Skip if the registry is full (registration returns null) — nothing to assert.
    if (_srv_resp_2xx_counter == null or _srv_resp_4xx_counter == null) return;

    const c2 = _srv_resp_2xx_counter.?;
    const c4 = _srv_resp_4xx_counter.?;
    const before2 = c2.read();
    const before4 = c4.read();
    bumpStatusClass(200);
    bumpStatusClass(201);
    bumpStatusClass(404);
    try std.testing.expectEqual(before2 + 2, c2.read());
    try std.testing.expectEqual(before4 + 1, c4.read());
    // A 1xx status is not tallied in any class bucket.
    bumpStatusClass(100);
    try std.testing.expectEqual(before2 + 2, c2.read());
}

test "autoWorkers: preserves the historic default on small machines, scales up on big ones" {
    // At or below the historic default (24), auto never sizes DOWN — small
    // machines are byte-for-byte unchanged.
    try std.testing.expectEqual(@as(usize, 24), autoWorkers(1));
    try std.testing.expectEqual(@as(usize, 24), autoWorkers(12));
    try std.testing.expectEqual(@as(usize, 24), autoWorkers(24));
    // Above the default, workers track the budget…
    try std.testing.expectEqual(@as(usize, 64), autoWorkers(64));
    try std.testing.expectEqual(@as(usize, 128), autoWorkers(128));
    try std.testing.expectEqual(@as(usize, 512), autoWorkers(512));
    // …up to the auto ceiling (override to exceed).
    try std.testing.expectEqual(@as(usize, WORKER_AUTO_CEILING), autoWorkers(1024));
}

test "autoReactors: 1 shard through the single-queue knee, then one queue per WORKERS_PER_REACTOR" {
    // Every currently-validated config (workers ≤ 32) stays on ONE reactor —
    // the historic default — so this change cannot regress them.
    try std.testing.expectEqual(@as(usize, 1), autoReactors(1));
    try std.testing.expectEqual(@as(usize, 1), autoReactors(24));
    try std.testing.expectEqual(@as(usize, 1), autoReactors(32));
    // Past the knee, shards scale with workers so no single queue serves more
    // than WORKERS_PER_REACTOR workers.
    try std.testing.expectEqual(@as(usize, 2), autoReactors(64));
    try std.testing.expectEqual(@as(usize, 4), autoReactors(128));
    try std.testing.expectEqual(@as(usize, 16), autoReactors(512));
    // Capped at MAX_REACTOR_COUNT.
    try std.testing.expectEqual(@as(usize, MAX_REACTOR_COUNT), autoReactors(WORKERS_PER_REACTOR * MAX_REACTOR_COUNT * 4));
}

test "scaleCores: only finite fractions in (0,1] scale; garbage falls back to all cores" {
    try std.testing.expectEqual(@as(usize, 64), scaleCores(128, 0.5));
    try std.testing.expectEqual(@as(usize, 128), scaleCores(128, 1.0));
    try std.testing.expectEqual(@as(usize, 1), scaleCores(128, 0.001)); // floored at 1
    // Out-of-range / nonsense → all cores (never 0, never NaN via @intFromFloat).
    try std.testing.expectEqual(@as(usize, 128), scaleCores(128, 0));
    try std.testing.expectEqual(@as(usize, 128), scaleCores(128, 2.0));
    try std.testing.expectEqual(@as(usize, 128), scaleCores(128, -0.5));
}

test "in-flight cells: per-worker deltas sum to the total, and never report negative" {
    var cells: [4]InflightCell = @splat(.{});
    inflight_cells = &cells;
    defer inflight_cells = &.{};

    inflightAdd(0, 1);
    inflightAdd(2, 1);
    inflightAdd(3, 1);
    try std.testing.expectEqual(@as(u64, 3), activeRequests());
    inflightAdd(0, -1);
    inflightAdd(2, -1);
    try std.testing.expectEqual(@as(u64, 1), activeRequests());
    inflightAdd(3, -1);
    try std.testing.expectEqual(@as(u64, 0), activeRequests());
    // A transient cross-cell negative (a decrement observed before its paired
    // increment) clamps to 0 rather than underflowing.
    inflightAdd(1, -1);
    try std.testing.expectEqual(@as(u64, 0), activeRequests());
}

const IdleReadOutcome = struct {
    ended: bool = false,
    got: usize = 0,
};

fn idleReadTestWorker(cell: *InflightCell, fd: std.posix.fd_t, out: *IdleReadOutcome) void {
    _worker_cell = cell;
    defer _worker_cell = null;
    // bounded: a scratch buffer the read is handed by its own length.
    var buf: [64]u8 = undefined;
    if (readIdle(.{ .handle = fd }, &buf)) |n| {
        out.got = n;
    } else |_| {
        out.ended = true;
    }
}

test "idle reads: shutdown ends a parked idle read; one begun after it never blocks; bytes are still read" {
    var cells: [2]InflightCell = @splat(.{});
    inflight_cells = &cells;
    defer inflight_cells = &.{};
    shutdown_flag.store(false, .seq_cst);
    defer shutdown_flag.store(false, .seq_cst);

    // bounded: the two ends of one socketpair.
    var sv: [2]c_int = undefined;
    try std.testing.expect(std.c.socketpair(1, 1, 0, &sv) == 0);
    defer {
        _ = std.c.close(sv[0]);
        _ = std.c.close(sv[1]);
    }

    // A request's bytes that are there are read, not ended.
    // bounded: the four bytes written.
    const req = "GET ";
    try std.testing.expect(std.c.write(sv[1], req, req.len) == req.len);
    var with_bytes: IdleReadOutcome = .{};
    idleReadTestWorker(&cells[0], sv[0], &with_bytes);
    try std.testing.expect(!with_bytes.ended);
    try std.testing.expectEqual(req.len, with_bytes.got);
    try std.testing.expectEqual(IDLE_NONE, cells[0].idle_fd.load(.acquire));

    // A worker parked on an idle connection is woken by the shutdown.
    var parked: IdleReadOutcome = .{};
    const t = try std.Thread.spawn(.{}, idleReadTestWorker, .{ &cells[1], sv[0], &parked });
    while (cells[1].idle_fd.load(.acquire) != sv[0]) py.sleep(std.time.ns_per_ms);
    try std.testing.expectEqual(@as(usize, 1), closeIdleConnections());
    t.join();
    try std.testing.expect(parked.ended);
    try std.testing.expectEqual(IDLE_NONE, cells[1].idle_fd.load(.acquire));

    // A worker reaching an idle read after the shutdown began does not read.
    var late: IdleReadOutcome = .{};
    idleReadTestWorker(&cells[0], sv[1], &late);
    try std.testing.expect(late.ended);
    try std.testing.expectEqual(@as(usize, 0), closeIdleConnections());
}

test "parked connections: shutdown shuts each one, keeps it registered for the post-drain close, and a worker's release waits out the claim" {
    // bounded: one slot per descriptor a socketpair can be given in a test process.
    var table: [1024]std.atomic.Value(i64) = @splat(std.atomic.Value(i64).init(0));
    parked_at = &table;
    defer parked_at = &.{};
    parked_high_water.store(0, .seq_cst);
    defer parked_high_water.store(0, .seq_cst);
    shutdown_flag.store(false, .seq_cst);
    defer shutdown_flag.store(false, .seq_cst);

    // bounded: the two ends of one socketpair.
    var sv: [2]c_int = undefined;
    try std.testing.expect(std.c.socketpair(1, 1, 0, &sv) == 0);
    defer {
        _ = std.c.close(sv[0]);
        _ = std.c.close(sv[1]);
    }
    try std.testing.expect(sv[0] >= 0 and sv[0] < table.len);
    // checked: the line above holds the descriptor inside the table.
    const slot = &table[@intCast(sv[0])];

    markParked(sv[0]);
    const stamp = slot.load(.acquire);
    try std.testing.expect(stamp > 0);

    try std.testing.expectEqual(@as(usize, 1), shutParkedConnections());
    try std.testing.expect(shutdown_flag.load(.seq_cst));
    // The client's end reads end-of-stream at once.
    // bounded: a scratch buffer the read is handed by its own length.
    var buf: [8]u8 = undefined;
    try std.testing.expectEqual(@as(isize, 0), std.c.read(sv[1], &buf, buf.len));
    // Still registered with its stamp: the post-drain close finds it.
    try std.testing.expectEqual(stamp, slot.load(.acquire));

    // A worker releasing an entry the shutdown holds waits for the claim.
    slot.store(PARKED_CLAIMED, .seq_cst);
    const t = try std.Thread.spawn(.{}, releaseParked, .{sv[0]});
    py.sleep(std.time.ns_per_ms);
    try std.testing.expectEqual(PARKED_CLAIMED, slot.load(.acquire));
    slot.store(stamp, .release);
    t.join();
    try std.testing.expectEqual(@as(i64, 0), slot.load(.acquire));

    // Nothing parked: nothing shut.
    try std.testing.expectEqual(@as(usize, 0), shutParkedConnections());
}

const BalanceTestGroup = struct { work: ConnectionPool.Queue };

fn balanceTestGroups(comptime n: usize) [n]BalanceTestGroup {
    var gs: [n]BalanceTestGroup = undefined;
    for (&gs) |*g| g.* = .{ .work = ConnectionPool.Queue.init() };
    return gs;
}

fn freeBalanceTestGroups(gs: []BalanceTestGroup) void {
    for (gs) |*g| allocator.free(g.work.items);
}

/// Stand-in for `k` workers parked in pop() on `q` — the count balancing reads.
fn parkForTest(q: *ConnectionPool.Queue, k: usize) void {
    q.mutex.lock();
    defer q.mutex.unlock();
    q.waiters = k;
    q.publish();
}

fn queueTestStreams(q: *ConnectionPool.Queue, first: usize, n: usize) void {
    var i: usize = 0;
    while (i < n) : (i += 1) {
        // checked: a small test index, far inside a descriptor's type.
        q.pushBatch(&[_]py.NetStream{.{ .handle = @intCast(first + i) }});
    }
}

test "offerSurplus: work a shard cannot start goes to the sibling with parked workers, no more" {
    var gs = balanceTestGroups(3);
    defer freeBalanceTestGroups(gs[0..]);
    // Shard 0: 5 queued, no free worker. Shard 1: busy, nothing queued. Shard 2: 2 parked.
    queueTestStreams(&gs[0].work, 0, 5);
    parkForTest(&gs[2].work, 2);
    try std.testing.expectEqual(@as(usize, 2), offerSurplus(BalanceTestGroup, gs[0..], 0));
    try std.testing.expectEqual(@as(usize, 3), gs[0].work.count);
    try std.testing.expectEqual(@as(usize, 0), gs[1].work.count);
    try std.testing.expectEqual(@as(usize, 2), gs[2].work.count);
    // FIFO: the oldest queued requests are the ones that moved.
    try std.testing.expectEqual(@as(std.posix.fd_t, 0), gs[2].work.items[gs[2].work.head].handle);
    // Every parked worker now has its request: nothing more moves.
    try std.testing.expectEqual(@as(usize, 0), offerSurplus(BalanceTestGroup, gs[0..], 0));
    try std.testing.expectEqual(@as(i64, 3), gs[0].work.surplus.load(.seq_cst));
    try std.testing.expectEqual(@as(i64, 0), gs[2].work.surplus.load(.seq_cst));
}

test "offerSurplus: balanced shards move nothing" {
    var gs = balanceTestGroups(4);
    defer freeBalanceTestGroups(gs[0..]);
    // Uniform saturation: every shard has queued work and no free worker.
    for (&gs, 0..) |*g, i| queueTestStreams(&g.work, i * 10, 3);
    for (0..gs.len) |i| try std.testing.expectEqual(@as(usize, 0), offerSurplus(BalanceTestGroup, gs[0..], i));
    for (&gs) |*g| try std.testing.expectEqual(@as(usize, 3), g.work.count);
    // Light load: parked workers everywhere and nothing queued beyond them.
    var light = balanceTestGroups(4);
    defer freeBalanceTestGroups(light[0..]);
    for (&light) |*g| parkForTest(&g.work, 2);
    queueTestStreams(&light[1].work, 0, 2);
    try std.testing.expectEqual(@as(usize, 0), offerSurplus(BalanceTestGroup, light[0..], 1));
    try std.testing.expectEqual(@as(usize, 2), light[1].work.count);
}

test "pullSurplus: a parked worker takes only what the sibling's own workers cannot start" {
    var gs = balanceTestGroups(3);
    defer freeBalanceTestGroups(gs[0..]);
    // Shard 1: 4 queued, 3 of its own workers parked for them → 1 surplus.
    queueTestStreams(&gs[1].work, 0, 4);
    parkForTest(&gs[1].work, 3);
    parkForTest(&gs[0].work, 2);
    try std.testing.expectEqual(@as(usize, 1), pullSurplus(BalanceTestGroup, gs[0..], 0));
    try std.testing.expectEqual(@as(usize, 3), gs[1].work.count);
    try std.testing.expectEqual(@as(usize, 1), gs[0].work.count);
}

test "a single shard never balances" {
    var gs = balanceTestGroups(1);
    defer freeBalanceTestGroups(gs[0..]);
    queueTestStreams(&gs[0].work, 0, 3);
    try std.testing.expectEqual(@as(usize, 0), offerSurplus(BalanceTestGroup, gs[0..], 0));
    try std.testing.expectEqual(@as(usize, 0), pullSurplus(BalanceTestGroup, gs[0..], 0));
}

test "popShared: every request dispatched to a shard with no free worker reaches the parked worker of another" {
    // Shard 0 has no workers at all (a burst whose descriptors all fell on its
    // residue); shard 1 has one worker. Each request is dispatched onto shard 0
    // and offered, exactly as the reactor does; the worker takes every one. A
    // request left in shard 0 is the lost handshake between the dispatcher's
    // offer and the worker's pull — the worker would then sleep beside it.
    const N: usize = 5000;
    var gs = balanceTestGroups(2);
    defer freeBalanceTestGroups(gs[0..]);
    var got = std.atomic.Value(usize).init(0);
    const Worker = struct {
        fn run(groups: []BalanceTestGroup, taken: *std.atomic.Value(usize), n: usize) void {
            var i: usize = 0;
            while (i < n) : (i += 1) {
                _ = popShared(BalanceTestGroup, groups, 1) orelse return;
                _ = taken.fetchAdd(1, .monotonic);
            }
        }
    };
    const th = try std.Thread.spawn(.{}, Worker.run, .{ gs[0..], &got, N });
    var i: usize = 0;
    while (i < N) : (i += 1) {
        queueTestStreams(&gs[0].work, i, 1);
        _ = offerSurplus(BalanceTestGroup, gs[0..], 0);
    }
    // Bounded wait for the condition; on failure release the worker by handing
    // it the rest directly, so the test fails by name instead of hanging.
    var waited_ms: usize = 0;
    while (got.load(.monotonic) < N and waited_ms < 20_000) : (waited_ms += 1) py.sleep(std.time.ns_per_ms);
    const taken = got.load(.monotonic);
    if (taken < N) queueTestStreams(&gs[1].work, 0, N - taken);
    th.join();
    try std.testing.expectEqual(N, taken);
    try std.testing.expectEqual(@as(usize, 0), gs[0].work.count);
}

test "InflightCell is cache-line sized so per-worker cells never false-share" {
    try std.testing.expectEqual(CACHE_LINE, @sizeOf(InflightCell));
    try std.testing.expectEqual(CACHE_LINE, @alignOf(InflightCell));
}

test "sanitizeHeaderValue refuses rather than returning a prefix" {
    // The value is the handler's, so its length is not this process's to
    // choose. Stopping at the buffer and returning what fit sent a DIFFERENT
    // content type than the one asked for, on a 200, with nothing recording
    // that it had been changed.
    var buf: [8]u8 = undefined;
    // No CR or LF: returned untouched, whatever its length — the buffer is only
    // needed when bytes have to be removed.
    const long = "text/" ++ repeat("x", 200);
    try std.testing.expectEqualStrings(long, sanitizeHeaderValue(long, &buf).?);
    // Removable and it fits.
    try std.testing.expectEqualStrings("abc", sanitizeHeaderValue("a\r\nbc", &buf).?);
    // Exactly the buffer.
    try std.testing.expectEqualStrings("abcdefgh", sanitizeHeaderValue("abcd\refgh", &buf).?);
    // One byte past it: null, not "abcdefgh".
    try std.testing.expect(sanitizeHeaderValue("abcd\refghi", &buf) == null);
}
