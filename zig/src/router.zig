// Optimized radix trie router with parameterized path matching.
//
// Supports static segments, parameterized segments ({id}), and wildcard (*path).
// Zero-allocation lookups (except wildcard join).
//
// Optimizations over previous HashMap-based implementation:
//   1. Sorted StaticChild array replaces StringHashMap for children (no hash overhead)
//   2. Fixed [METHOD_COUNT] array replaces StringHashMap for handlers (O(1) method lookup)
//   3. Path compression: single-child static chains merged into one node
//   4. @prefetch on child node during walk to hide memory latency
//   5. Linear scan for small fan-out (≤6), binary search for larger

const std = @import("std");
const repeat = @import("repeat").repeat;
const route_epoch = @import("route_epoch.zig");

const Allocator = std.mem.Allocator;

// ── Public types ────────────────────────────────────────────────────────────

/// How a handler key displaced by a re-registration is given back.
///
/// `free` is the plain answer and the default: nobody else is looking at the
/// key, so it goes back to the allocator immediately.
///
/// `retire` is for the trie behind the HTTP dispatch path. A worker resolves a
/// route and keeps the matched key for the rest of the request — it names the
/// response-cache entry and it is what an error report prints — so freeing the
/// key the moment a re-registration displaces it would pull the bytes out from
/// under a live request. Retirement holds them until every request that could be
/// pointing at them has finished.
pub const KeyRelease = enum { free, retire };

fn releaseKey(alloc: Allocator, mode: KeyRelease, key: []const u8) void {
    switch (mode) {
        .free => alloc.free(key),
        .retire => route_epoch.retireBytes(alloc, key),
    }
}

pub const MAX_ROUTE_PARAMS = 16;

pub const RouteParam = struct {
    key: []const u8,
    value: []const u8,
};

/// Zero-alloc route params — fixed-size stack array instead of HashMap.
pub const RouteParams = struct {
    // bounded: MAX_ROUTE_PARAMS captures, which Router.addRoute refuses to exceed at
    // registration - so a match can never produce more of them than this holds.
    items_buf: [MAX_ROUTE_PARAMS]RouteParam = undefined,
    len: usize = 0,

    pub fn get(self: *const RouteParams, key: []const u8) ?[]const u8 {
        for (self.items_buf[0..self.len]) |p| {
            if (std.mem.eql(u8, p.key, key)) return p.value;
        }
        return null;
    }

    pub fn put(self: *RouteParams, key: []const u8, value: []const u8) void {
        // bounded: Router.addRoute counts a pattern's parameters at
        // REGISTRATION and refuses one that declares more than
        // MAX_ROUTE_PARAMS, so a match can never produce more than this array
        // holds. The test is kept because it is what makes that a bound rather
        // than an assumption; what is gone is the stderr warning that used to
        // accompany a silently dropped parameter, because a route whose tail
        // vanished at match time is not a warning, it is a handler reading a
        // parameter its caller sent and this process discarded.
        if (self.len < MAX_ROUTE_PARAMS) {
            self.items_buf[self.len] = .{ .key = key, .value = value };
            self.len += 1;
        }
    }

    pub fn removeLast(self: *RouteParams) void {
        if (self.len > 0) self.len -= 1;
    }

    pub fn entries(self: *const RouteParams) []const RouteParam {
        return self.items_buf[0..self.len];
    }
};

/// What a registration binds to a trie node: the key that names the handler,
/// and the opaque payload the registrar wants a match to hand straight back.
///
/// The payload exists so that a caller who already knows everything about a
/// route at registration does not have to look that knowledge up again, by
/// name, on every match. The HTTP server stamps a `*DispatchEntry` into it
/// after startup (`forEachHandler`); the Python bridge stamps the index of the
/// record it will return. Both read it out of `RouteMatch.data`. It is the
/// registrar's number and the trie never interprets it.
pub const HandlerRef = struct {
    key: []const u8,
    data: usize = 0,
};

/// What one handler slot is bound to: the registrar's `HandlerRef` and the
/// parameter names of the pattern it was registered under.
///
/// The names belong to the ROUTE, not to the trie. A parameter node is shared
/// by every pattern that reaches it — `/authors/{id}` and
/// `/authors/{author_id}/books` walk the same node — and a node holds one name,
/// the first one registered. A match that keyed its captures by the node's name
/// handed the second route `id` for the value its pattern calls `author_id`,
/// and a handler reading `author_id` read nothing. So each slot keeps its own
/// pattern's names, `/`-joined in declaration order (a name cannot contain a
/// `/`: patterns are split on it), and a hit relabels its captures with them.
const Binding = struct {
    ref: HandlerRef,
    names: []const u8,
};

/// The `/`-joined parameter names a parsed pattern declares, in order; empty
/// for a pattern with none. Caller owns the result.
fn joinParamNames(alloc: Allocator, segments: []const Segment) Allocator.Error![]const u8 {
    var total: usize = 0;
    var count: usize = 0;
    for (segments) |seg| switch (seg) {
        .static => {},
        .param, .wildcard => |name| {
            total += name.len;
            count += 1;
        },
    };
    if (count == 0) return "";
    const out = try alloc.alloc(u8, total + count - 1);
    var pos: usize = 0;
    for (segments) |seg| switch (seg) {
        .static => {},
        .param, .wildcard => |name| {
            if (pos > 0) {
                out[pos] = '/';
                pos += 1;
            }
            @memcpy(out[pos..][0..name.len], name);
            pos += name.len;
        },
    };
    return out;
}

/// How many values a match against this pattern would capture: one per
/// `{name}` segment, plus one for a `*name` wildcard.
fn countPatternParams(path: []const u8) usize {
    var n: usize = 0;
    var it = std.mem.splitScalar(u8, path, '/');
    while (it.next()) |seg| {
        if (seg.len == 0) continue;
        if (seg[0] == '{' or seg[0] == '*') n += 1;
    }
    return n;
}

pub const RouteMatch = struct {
    handler_key: []const u8,
    params: RouteParams = .{},
    /// Heap-allocated values that this match owns (e.g. joined wildcard paths)
    owned_values: std.ArrayList([]const u8) = .empty,
    alloc: Allocator,
    /// Opaque dispatch pointer embedded in the matched trie node (Part 3): the
    /// integer value of a `*DispatchEntry` that the server eagerly stamps into
    /// the node at startup (see `forEachHandler`). 0 when unpopulated, in which
    /// case the caller falls back to its dispatch map. Lets the hot path resolve
    /// the handler kind WITHOUT re-hashing `handler_key` through a second map.
    data: usize = 0,

    pub fn deinit(self: *RouteMatch) void {
        for (self.owned_values.items) |v| {
            self.alloc.free(v);
        }
        self.owned_values.deinit(self.alloc);
    }
};

/// Result of a successful handler lookup: the registered handler key plus the
/// opaque dispatch pointer embedded in the owning trie node (Part 3).
pub const HandlerHit = struct {
    key: []const u8,
    data: usize,
    /// The matched route's own parameter names, `/`-joined (see `Binding`).
    names: []const u8 = "",
};

// ── HTTP Method enum for O(1) handler lookup ─────────────────────────────

pub const Method = enum(u4) {
    GET = 0,
    HEAD = 1,
    POST = 2,
    PUT = 3,
    DELETE = 4,
    PATCH = 5,
    OPTIONS = 6,
    CONNECT = 7,
    TRACE = 8,

    pub const COUNT = 9;

    pub fn fromString(s: []const u8) ?Method {
        return switch (s.len) {
            3 => switch (s[0]) {
                'G' => if (s[1] == 'E' and s[2] == 'T') .GET else null,
                'P' => if (s[1] == 'U' and s[2] == 'T') .PUT else null,
                else => null,
            },
            4 => switch (s[0]) {
                'H' => if (std.mem.eql(u8, s, "HEAD")) .HEAD else null,
                'P' => if (std.mem.eql(u8, s, "POST")) .POST else null,
                else => null,
            },
            5 => switch (s[0]) {
                'P' => if (std.mem.eql(u8, s, "PATCH")) .PATCH else null,
                'T' => if (std.mem.eql(u8, s, "TRACE")) .TRACE else null,
                else => null,
            },
            6 => if (std.mem.eql(u8, s, "DELETE")) .DELETE else null,
            7 => switch (s[0]) {
                'O' => if (std.mem.eql(u8, s, "OPTIONS")) .OPTIONS else null,
                'C' => if (std.mem.eql(u8, s, "CONNECT")) .CONNECT else null,
                else => null,
            },
            else => null,
        };
    }
};

/// Every standard method, in `Method` order.
// bounded: Method.COUNT entries written out at compile time; the comptime
// assertion below holds the two equal.
pub const ALL_METHODS = [_]Method{ .GET, .HEAD, .POST, .PUT, .DELETE, .PATCH, .OPTIONS, .CONNECT, .TRACE };

comptime {
    std.debug.assert(ALL_METHODS.len == Method.COUNT);
}

/// The longest `Allow` value: every standard method, comma-separated.
pub const ALLOW_MAX = "GET, HEAD, POST, PUT, DELETE, PATCH, OPTIONS, CONNECT, TRACE".len;

/// `methods` as an `Allow` header value (`GET, HEAD, POST`), written into
/// `buf`. ALLOW_MAX holds every standard method once, so it always fits.
// bounded: ALLOW_MAX — each write is checked against buf.len before it is made.
pub fn formatAllow(methods: []const Method, buf: *[ALLOW_MAX]u8) []const u8 {
    var len: usize = 0;
    for (methods, 0..) |m, i| {
        const name = @tagName(m);
        const sep: usize = if (i > 0) 2 else 0;
        // bounded: ALLOW_MAX holds each standard method once; a list naming one
        // twice stops here rather than writing past the buffer.
        if (len + sep + name.len > buf.len) break;
        if (sep > 0) {
            @memcpy(buf[len..][0..2], ", ");
            len += 2;
        }
        @memcpy(buf[len..][0..name.len], name);
        len += name.len;
    }
    return buf[0..len];
}

// ── Route Node ──────────────────────────────────────────────────────────────

const StaticChild = struct {
    segment: []const u8,
    node: *RouteNode,
};

/// Overflow handler for non-standard HTTP methods (WebDAV, etc.)
const CustomHandler = struct {
    method: []const u8,
    handler_key: []const u8,
    /// Embedded dispatch pointer (see RouteNode.handler_data) for this custom
    /// method's handler. Stamped once at startup; read-only while serving.
    data: usize = 0,
    /// This handler's route parameter names (see `Binding`); "" when none.
    names: []const u8 = "",
};

const RouteNode = struct {
    // Handlers: fixed array indexed by Method enum — O(1) lookup
    handlers: [Method.COUNT]?[]const u8 = @splat(null),
    // Embedded dispatch pointers, parallel to `handlers` (Part 3). Each slot
    // holds the integer value of a `*DispatchEntry` stamped once at server
    // startup (forEachHandler) so the hot path resolves the handler kind from
    // the trie node directly, WITHOUT a second hash-map probe. 0 = unpopulated
    // (caller falls back to its dispatch map). Written once before any worker
    // runs, then read-only for the serving lifetime — no per-request mutation,
    // no data race under free-threading.
    handler_data: [Method.COUNT]usize = @splat(0),
    // Each handler's own route parameter names, parallel to `handlers` (see
    // `Binding`). "" for a route with none; owned otherwise.
    handler_names: [Method.COUNT][]const u8 = @splat(""),
    // Overflow for non-standard methods
    custom_handlers: ?[]CustomHandler = null,

    // Static children: sorted by segment for binary/linear search
    static_children: []StaticChild = &.{},

    // Dynamic children
    param_child: ?*RouteNode = null,
    wildcard_child: ?*RouteNode = null,
    param_name: ?[]const u8 = null,

    // Path compression: chains of single static children with no handlers/param/wildcard
    // Stores slash-separated compressed segments (e.g., "api/v1/users")
    compressed_prefix: ?[]const u8 = null,
    compressed_depth: u8 = 0, // number of segments in compressed prefix
    compressed_child: ?*RouteNode = null, // child at end of compressed path

    fn getHandler(self: *const RouteNode, method: []const u8) ?[]const u8 {
        if (Method.fromString(method)) |m| {
            return self.handlers[@backingInt(m)];
        }
        // Non-standard method: linear scan overflow
        if (self.custom_handlers) |customs| {
            for (customs) |ch| {
                if (std.mem.eql(u8, ch.method, method)) return ch.handler_key;
            }
        }
        return null;
    }

    /// Like getHandler but also surfaces the node's embedded dispatch pointer
    /// (Part 3), so a lookup returns both the handler key and the resolved
    /// `*DispatchEntry` value in one shot.
    fn getHandlerHit(self: *const RouteNode, method: []const u8) ?HandlerHit {
        if (Method.fromString(method)) |m| {
            const idx = @backingInt(m);
            if (self.handlers[idx]) |k| return .{ .key = k, .data = self.handler_data[idx], .names = self.handler_names[idx] };
            return null;
        }
        if (self.custom_handlers) |customs| {
            for (customs) |ch| {
                if (std.mem.eql(u8, ch.method, method)) return .{ .key = ch.handler_key, .data = ch.data, .names = ch.names };
            }
        }
        return null;
    }

    /// Bind `ref` to `method` on this node. `key_release` decides how the key
    /// this displaces is given back — see `KeyRelease`.
    ///
    /// The payload travels with the key and replaces whatever the slot held: a
    /// re-registration binds a DIFFERENT handler, so a number the previous
    /// registrar stamped beside the old key describes something that is no
    /// longer there. A registrar that stamps after the fact — the server, which
    /// walks the finished trie — writes its payload again; one that stamps at
    /// registration — the Python bridge — has just written it.
    ///
    /// The duplicated key (and, for a non-standard method, the duplicated method
    /// name) stays frame-owned until the exact statement that publishes it into
    /// the node. Every fallible step in between is guarded by an ownership flag +
    /// `errdefer`, so a failed bind frees what it allocated and leaves the node
    /// exactly as it found it. `errdefer` fires only on an error return; the
    /// success paths clear the flag as they hand ownership over.
    fn setHandler(self: *RouteNode, alloc: Allocator, key_release: KeyRelease, method: []const u8, bind: Binding) !void {
        const ref = bind.ref;
        const owned_key = try alloc.dupe(u8, ref.key);
        var key_owned = true;
        errdefer if (key_owned) alloc.free(owned_key);

        // The route's names travel with its key and are given back the same
        // way: a request that matched the displaced registration may still be
        // reading its captures by these names.
        const owned_names: []const u8 = if (bind.names.len == 0) "" else try alloc.dupe(u8, bind.names);
        var names_owned = owned_names.len > 0;
        errdefer if (names_owned) alloc.free(owned_names);

        if (Method.fromString(method)) |m| {
            const idx = @backingInt(m);
            if (self.handlers[idx]) |old| releaseKey(alloc, key_release, old);
            if (self.handler_names[idx].len > 0) releaseKey(alloc, key_release, self.handler_names[idx]);
            self.handlers[idx] = owned_key;
            self.handler_data[idx] = ref.data;
            self.handler_names[idx] = owned_names;
            key_owned = false;
            names_owned = false;
        } else {
            // Non-standard method: append to custom_handlers
            const owned_method = try alloc.dupe(u8, method);
            var method_owned = true;
            errdefer if (method_owned) alloc.free(owned_method);

            if (self.custom_handlers) |old| {
                // Check if exists
                for (old) |*ch| {
                    if (std.mem.eql(u8, ch.method, method)) {
                        releaseKey(alloc, key_release, ch.handler_key);
                        if (ch.names.len > 0) releaseKey(alloc, key_release, ch.names);
                        ch.handler_key = owned_key;
                        ch.data = ref.data;
                        ch.names = owned_names;
                        key_owned = false;
                        names_owned = false;
                        alloc.free(owned_method);
                        method_owned = false;
                        return;
                    }
                }
                const new = try alloc.alloc(CustomHandler, old.len + 1);
                @memcpy(new[0..old.len], old);
                new[old.len] = .{ .method = owned_method, .handler_key = owned_key, .data = ref.data, .names = owned_names };
                alloc.free(old);
                self.custom_handlers = new;
            } else {
                const new = try alloc.alloc(CustomHandler, 1);
                new[0] = .{ .method = owned_method, .handler_key = owned_key, .data = ref.data, .names = owned_names };
                self.custom_handlers = new;
            }
            key_owned = false;
            names_owned = false;
            method_owned = false;
        }
    }

    fn hasAnyHandler(self: *const RouteNode) bool {
        for (self.handlers) |h| {
            if (h != null) return true;
        }
        return self.custom_handlers != null;
    }

    /// Find a static child by segment name.
    /// Uses linear scan for ≤6 children, binary search for >6.
    fn findStaticChild(self: *const RouteNode, segment: []const u8) ?*RouteNode {
        const children = self.static_children;
        if (children.len == 0) return null;

        if (children.len <= 6) {
            // Linear scan — fits in 1-2 cache lines, no branch misprediction
            for (children) |child| {
                if (std.mem.eql(u8, child.segment, segment)) return child.node;
            }
            return null;
        }

        // Binary search on sorted children
        var lo: usize = 0;
        var hi: usize = children.len;
        while (lo < hi) {
            const mid = lo + (hi - lo) / 2;
            const cmp = std.mem.order(u8, children[mid].segment, segment);
            switch (cmp) {
                .eq => return children[mid].node,
                .lt => lo = mid + 1,
                .gt => hi = mid,
            }
        }
        return null;
    }

    /// A fully-built-but-unpublished static-children array.
    ///
    /// Splitting the insert into `prepareStaticChild` (allocates, can fail) and
    /// `commitStaticChild` (pure pointer swap, cannot fail) is what lets the
    /// callers below order their work as "do everything fallible first, then
    /// publish". Without it, growing a node's child array is a fallible step that
    /// has to run AFTER the node has already been mutated, which is exactly the
    /// window in which a failure leaves a half-rewritten trie.
    const PendingStaticChild = struct {
        owned_seg: []const u8,
        new_children: []StaticChild,
        old_children: []StaticChild,

        /// Release a prepared-but-never-committed insert. The child node itself
        /// is NOT touched — it is still owned by whoever created it.
        fn abort(self: PendingStaticChild, alloc: Allocator) void {
            alloc.free(self.owned_seg);
            alloc.free(self.new_children);
        }
    };

    /// Build the grown, still-sorted static-children array for `segment` →
    /// `child` without touching the node. Every allocation this insert needs
    /// happens here, so the matching commit is infallible.
    fn prepareStaticChild(
        self: *const RouteNode,
        alloc: Allocator,
        segment: []const u8,
        child: *RouteNode,
    ) !PendingStaticChild {
        const owned_seg = try alloc.dupe(u8, segment);
        errdefer alloc.free(owned_seg);

        const old = self.static_children;
        const new = try alloc.alloc(StaticChild, old.len + 1);

        // Find insertion position (maintain sorted order)
        var insert_pos: usize = 0;
        for (old, 0..) |c, i| {
            if (std.mem.order(u8, c.segment, owned_seg) != .lt) break;
            new[i] = c;
            insert_pos = i + 1;
        }
        new[insert_pos] = .{ .segment = owned_seg, .node = child };
        if (insert_pos < old.len) {
            @memcpy(new[insert_pos + 1 ..][0 .. old.len - insert_pos], old[insert_pos..]);
        }

        return .{ .owned_seg = owned_seg, .new_children = new, .old_children = old };
    }

    /// Publish a prepared insert. Pointer swap + free of the superseded array —
    /// no allocation, so this can never fail and never leaves a torn node.
    fn commitStaticChild(self: *RouteNode, alloc: Allocator, pending: PendingStaticChild) void {
        if (pending.old_children.len > 0) alloc.free(pending.old_children);
        self.static_children = pending.new_children;
    }

    /// Insert a static child in sorted position.
    fn addStaticChild(self: *RouteNode, alloc: Allocator, segment: []const u8, child: *RouteNode) !void {
        const pending = try self.prepareStaticChild(alloc, segment, child);
        self.commitStaticChild(alloc, pending);
    }

    fn deinit(self: *RouteNode, alloc: Allocator) void {
        // Free static children
        for (self.static_children) |child| {
            child.node.deinit(alloc);
            alloc.destroy(child.node);
            alloc.free(child.segment);
        }
        if (self.static_children.len > 0) alloc.free(self.static_children);

        // Free param child
        if (self.param_child) |pc| {
            pc.deinit(alloc);
            alloc.destroy(pc);
        }

        // Free wildcard child
        if (self.wildcard_child) |wc| {
            wc.deinit(alloc);
            alloc.destroy(wc);
        }

        // Free compressed child
        if (self.compressed_child) |cc| {
            cc.deinit(alloc);
            alloc.destroy(cc);
        }

        // Free owned strings
        if (self.param_name) |pn| alloc.free(pn);
        if (self.compressed_prefix) |cp| alloc.free(cp);
        for (self.handlers) |h| {
            if (h) |hk| alloc.free(hk);
        }
        for (self.handler_names) |names| {
            if (names.len > 0) alloc.free(names);
        }
        if (self.custom_handlers) |customs| {
            for (customs) |ch| {
                alloc.free(ch.method);
                alloc.free(ch.handler_key);
                if (ch.names.len > 0) alloc.free(ch.names);
            }
            alloc.free(customs);
        }
    }
};

// ── Router ──────────────────────────────────────────────────────────────────

pub const Router = struct {
    root: *RouteNode,
    alloc: Allocator,
    /// How a handler key displaced by a re-registration is given back. Defaults
    /// to freeing it outright, which is right for a router nothing reads
    /// concurrently; the server's trie sets `.retire`.
    key_release: KeyRelease = .free,

    /// A router with an empty root, or `error.OutOfMemory` when the root
    /// cannot be allocated — returned to the caller, which refuses what it was
    /// doing by name, rather than aborting the process: routers are made at
    /// run time too (`_router_new`, the first WebSocket route), not only at
    /// startup.
    pub fn init(alloc: Allocator) error{OutOfMemory}!Router {
        const root = try alloc.create(RouteNode);
        root.* = .{};
        return .{ .root = root, .alloc = alloc };
    }

    pub fn deinit(self: *Router) void {
        self.root.deinit(self.alloc);
        self.alloc.destroy(self.root);
    }

    /// Add a route pattern. `handler_key` is stored as-is, with no payload
    /// beside it — the registrar stamps one later or not at all.
    pub fn addRoute(self: *Router, method: []const u8, path: []const u8, handler_key: []const u8) AddRouteError!void {
        return self.addRouteBound(method, path, .{ .key = handler_key });
    }

    /// Add a route pattern and the payload a match should hand back with it.
    ///
    /// Either the route is fully registered, or the router is left resolving
    /// exactly the routes it resolved before the call with nothing leaked — see
    /// `insertRoute` and `splitCompressed` for how each step is unwound.
    ///
    /// The guarantee is about BEHAVIOUR, not about shape. A failed call leaves a
    /// router that answers every lookup exactly as it did before; it does not
    /// promise a byte-identical trie. `splitCompressed` is where the two part
    /// company — see the invariant stated there.
    pub fn addRouteBound(self: *Router, method: []const u8, path: []const u8, ref: HandlerRef) AddRouteError!void {
        if (path.len == 0 or path[0] != '/') return error.InvalidPath;

        // A match writes its captures into a fixed RouteParams array, and
        // anything past MAX_ROUTE_PARAMS can only be dropped. Dropping it at
        // MATCH time means every request to that route silently loses its tail
        // and the handler reads a parameter that is not there. The pattern is a
        // startup fact, so the answer belongs at registration, once, loudly.
        const declared = countPatternParams(path);
        if (declared > MAX_ROUTE_PARAMS) return error.TooManyParams;

        const segments = try parsePath(self.alloc, path);
        defer self.alloc.free(segments);

        const names = try joinParamNames(self.alloc, segments);
        defer if (names.len > 0) self.alloc.free(names);

        try self.insertRoute(self.root, segments, method, .{ .ref = ref, .names = names });
    }

    /// Fill a caller-provided `*RouteMatch` in place (Part 4) and return whether
    /// a route matched. Zero-alloc for static and parameterized routes (only a
    /// wildcard join allocates). Filling `out` in place — writing only
    /// `out.params.items_buf[0..len]` — eliminates the unconditional ~512-byte
    /// by-value copy of the fixed `RouteParams` buffer that returning a
    /// `RouteMatch` by value incurred on EVERY request.
    ///
    /// `out` is fully (re)initialized here: on a miss it is left with an empty,
    /// safe-to-`deinit` `owned_values` and touches no other field the caller
    /// reads; on a hit every field is set. The caller owns `out.deinit()`.
    pub fn findRouteInto(self: *const Router, method: []const u8, path: []const u8, out: *RouteMatch) bool {
        out.params.len = 0;
        out.owned_values = .empty;
        out.alloc = self.alloc;
        out.data = 0;

        const trimmed = if (path.len > 0 and path[0] == '/') path[1..] else path;

        var segments_buf: [64][]const u8 = undefined;
        var seg_count: usize = 0;

        if (trimmed.len > 0) {
            var it = std.mem.splitScalar(u8, trimmed, '/');
            while (it.next()) |seg| {
                if (seg.len == 0) continue; // collapse sequential slashes
                if (seg_count >= segments_buf.len) return false;
                segments_buf[seg_count] = seg;
                seg_count += 1;
            }
        }
        const segments = segments_buf[0..seg_count];

        if (self.findHandler(self.root, segments, 0, method, &out.params, &out.owned_values)) |hit| {
            out.handler_key = hit.key;
            out.data = hit.data;
            // Captures arrive in the order the pattern declares its parameters,
            // one per parameter node walked; the walk labelled each with the
            // SHARED node's name, which is the first registrant's. Relabel them
            // with the matched route's own (see `Binding`).
            var names = std.mem.splitScalar(u8, hit.names, '/');
            for (out.params.items_buf[0..out.params.len]) |*p| {
                p.key = names.next() orelse break;
            }
            return true;
        }
        // No wildcard join can have been appended on a miss (findHandler only
        // appends immediately before returning a hit), so owned_values is empty.
        return false;
    }

    /// The standard methods some route serves `path` with, in `Method` order,
    /// with HEAD where GET serves it (a HEAD is answered by the GET route).
    /// What a 405's `Allow` names when `path` exists but not for the request's
    /// method. Each method is the same backtracking search a request runs —
    /// `GET /a/{x}` and `POST /a/b` may match on different branches — so this
    /// is asked only on the miss path, never for a request that matched.
    ///
    /// A trie match is only the path's SHAPE: `ctx.accepts(&match)` says
    /// whether that method's route would take the request — the caller's own
    /// typed-parameter check, so `/items/abc` on `{id:int}` is served by no
    /// method and stays a 404. A route registered only under a non-standard
    /// method is not listed: the router keeps no inventory of those.
    pub fn allowedMethods(self: *const Router, path: []const u8, out: *[Method.COUNT]Method, ctx: anytype) usize {
        var count: usize = 0;
        for (ALL_METHODS) |m| {
            var probe: RouteMatch = undefined;
            if (self.findRouteInto(@tagName(m), path, &probe)) {
                const takes = ctx.accepts(&probe);
                probe.deinit();
                if (takes) {
                    var listed = false;
                    for (out[0..count]) |seen| {
                        if (seen == m) listed = true;
                    }
                    if (!listed) {
                        out[count] = m;
                        count += 1;
                    }
                    if (m == .GET) {
                        // HEAD is answered by the GET route; HEAD comes after
                        // GET in `Method`, so nothing is listed twice.
                        out[count] = .HEAD;
                        count += 1;
                    }
                }
            }
        }
        return count;
    }

    /// Value-returning convenience wrapper over `findRouteInto`. Retained for
    /// tests and non-hot-path callers; the per-request server hot path uses
    /// `findRouteInto` to avoid the by-value `RouteMatch` copy.
    pub fn findRoute(self: *const Router, method: []const u8, path: []const u8) ?RouteMatch {
        var m: RouteMatch = undefined;
        m.owned_values = .empty;
        if (self.findRouteInto(method, path, &m)) return m;
        return null;
    }

    // ── Internal ────────────────────────────────────────────────────────

    /// Insert one route into the trie.
    ///
    /// Transactional discipline: a brand-new child node is built COMPLETELY while
    /// still detached from the trie and is linked in only as the last step. If any
    /// part of building it fails, the child is torn down and the parent has never
    /// seen it — so a failed registration adds nothing, strands nothing, and
    /// leaves the set of resolvable routes exactly as it was. Building a fresh
    /// child before linking is safe because the branch is only taken when the
    /// parent has no child for that segment yet: nothing else can be inserted
    /// under it concurrently, and `rest` cannot collide with existing siblings.
    fn insertRoute(self: *Router, node: *RouteNode, segments: []const Segment, method: []const u8, bind: Binding) Allocator.Error!void {
        if (segments.len == 0) {
            try node.setHandler(self.alloc, self.key_release, method, bind);
            return;
        }

        const seg = segments[0];
        const rest = segments[1..];

        switch (seg) {
            .static => |name| {
                // Check if this node has a compressed prefix
                if (node.compressed_prefix != null) {
                    try self.splitCompressed(node, name, rest, method, bind);
                    return;
                }

                if (node.findStaticChild(name)) |child| {
                    try self.insertRoute(child, rest, method, bind);
                } else {
                    const child = try self.alloc.create(RouteNode);
                    child.* = .{};
                    var child_owned = true;
                    errdefer if (child_owned) {
                        child.deinit(self.alloc);
                        self.alloc.destroy(child);
                    };
                    try self.insertRoute(child, rest, method, bind);
                    try node.addStaticChild(self.alloc, name, child);
                    child_owned = false;
                }
            },
            .param => |param_name| {
                if (node.param_child) |existing| {
                    try self.insertRoute(existing, rest, method, bind);
                } else {
                    const child = try self.alloc.create(RouteNode);
                    child.* = .{};
                    var child_owned = true;
                    errdefer if (child_owned) {
                        child.deinit(self.alloc);
                        self.alloc.destroy(child);
                    };
                    child.param_name = try self.alloc.dupe(u8, param_name);
                    try self.insertRoute(child, rest, method, bind);
                    node.param_child = child;
                    child_owned = false;
                }
            },
            .wildcard => |param_name| {
                if (node.wildcard_child) |wc| {
                    try wc.setHandler(self.alloc, self.key_release, method, bind);
                } else {
                    const child = try self.alloc.create(RouteNode);
                    child.* = .{};
                    var child_owned = true;
                    errdefer if (child_owned) {
                        child.deinit(self.alloc);
                        self.alloc.destroy(child);
                    };
                    child.param_name = try self.alloc.dupe(u8, param_name);
                    try child.setHandler(self.alloc, self.key_release, method, bind);
                    node.wildcard_child = child;
                    child_owned = false;
                }
            },
        }
    }

    /// Handle insertion when a node has a compressed prefix that may need splitting.
    ///
    /// Transactional discipline, in three phases:
    ///   1. allocate everything the rewrite needs while `node` is still untouched;
    ///   2. apply the rewrite with pointer swaps and frees only — infallible;
    ///   3. insert the new route below the split point (itself transactional).
    /// Phase 2 never changes WHICH routes resolve — it only replaces a compressed
    /// chain with the equivalent explicit nodes — so a failure in phase 1 or 3
    /// leaves the router answering exactly as it did before the call, with
    /// nothing stranded and nothing half-linked.
    ///
    /// The invariant is EQUIVALENCE, not identity, and the difference is worth
    /// stating plainly. A failure in phase 3 unwinds its own work but does not
    /// undo phase 2, so the node it was inserting under is left explicit where
    /// it had been compressed. Every route still resolves, to the same handler
    /// key, binding the same parameters; the set of resolvable paths is
    /// unchanged; nothing is leaked. What differs is the shape of the trie —
    /// one branch of it walks a node at a time instead of matching a compressed
    /// prefix in one step, which costs a little lookup speed on that branch and
    /// a little memory, and nothing else.
    ///
    /// Restoring the shape as well was considered and rejected. Undoing phase 2
    /// means putting back the compressed prefix string that phase 2 freed, which
    /// is an allocation — on the path that is unwinding BECAUSE an allocation
    /// failed. Making it reliable would mean duplicating that prefix up front on
    /// every split, so every successful registration would pay for a rollback
    /// that only an out-of-memory registration can use, to restore a property
    /// no caller can observe. Equivalence is the property that matters and it
    /// already holds unconditionally.
    ///
    /// `a split interrupted by allocation failure leaves an equivalent trie`
    /// asserts this directly rather than leaving it as a claim.
    fn splitCompressed(self: *Router, node: *RouteNode, first_seg: []const u8, rest: []const Segment, method: []const u8, bind: Binding) Allocator.Error!void {
        const prefix = node.compressed_prefix.?;
        var prefix_it = std.mem.splitScalar(u8, prefix, '/');

        // Compare the first compressed segment with the new segment
        const first_compressed = prefix_it.next().?;

        if (std.mem.eql(u8, first_compressed, first_seg)) {
            // First segment matches — need to check deeper
            // Collect remaining compressed segments
            var remaining_parts: [64][]const u8 = undefined;
            var remaining_count: usize = 0;
            while (prefix_it.next()) |part| {
                // Defensive bound: compressed_depth is a u8 and routes are
                // inserted with at most segments_buf.len segments, so this
                // never truncates in valid operation, but guard the fixed
                // buffer so a malformed/oversized prefix can't overflow it.
                if (remaining_count >= remaining_parts.len) break;
                remaining_parts[remaining_count] = part;
                remaining_count += 1;
            }

            if (remaining_count == 0) {
                // Entire compressed prefix matched — continue into compressed child
                if (node.compressed_child) |cc| {
                    // Build full segment list: rest
                    try self.insertRoute(cc, rest, method, bind);
                    return;
                }
                // Create the compressed child, fill it, and link it only once it
                // is complete — a failure mid-build must not leave an empty node
                // hanging off the compressed chain.
                const cc = try self.alloc.create(RouteNode);
                cc.* = .{};
                var cc_owned = true;
                errdefer if (cc_owned) {
                    cc.deinit(self.alloc);
                    self.alloc.destroy(cc);
                };
                try self.insertRoute(cc, rest, method, bind);
                node.compressed_child = cc;
                cc_owned = false;
                return;
            }

            // Partial match — split at the divergence point.
            const old_child = node.compressed_child;

            // ── Phase 1: allocate; publish nothing ──────────────────────────
            const new_mid = try self.alloc.create(RouteNode);
            new_mid.* = .{};
            var mid_owned = true;
            errdefer if (mid_owned) {
                // `new_mid` has adopted nothing yet (phase 2 does the adopting),
                // so tearing it down here can never free the still-live old_child.
                new_mid.deinit(self.alloc);
                self.alloc.destroy(new_mid);
            };

            // Endpoint node for the tail of the old compressed chain. Allocated
            // only when the old chain had no endpoint of its own, and tracked
            // separately from `new_mid` because it is not yet reachable from it.
            var fresh_tail: ?*RouteNode = null;
            errdefer if (fresh_tail) |n| {
                n.deinit(self.alloc);
                self.alloc.destroy(n);
            };
            var pending_tail: ?RouteNode.PendingStaticChild = null;
            errdefer if (pending_tail) |p| p.abort(self.alloc);
            var remain_str: ?[]u8 = null;
            errdefer if (remain_str) |s| self.alloc.free(s);

            if (remaining_count == 1) {
                // Single remaining segment — it becomes a static child of new_mid
                const tail = old_child orelse blk: {
                    const n = try self.alloc.create(RouteNode);
                    n.* = .{};
                    fresh_tail = n;
                    break :blk n;
                };
                pending_tail = try new_mid.prepareStaticChild(self.alloc, remaining_parts[0], tail);
            } else {
                // Multiple remaining — new_mid keeps them as its own compressed prefix
                var remain_len: usize = 0;
                for (remaining_parts[0..remaining_count], 0..) |p, i| {
                    if (i > 0) remain_len += 1;
                    remain_len += p.len;
                }
                const buf = try self.alloc.alloc(u8, remain_len);
                remain_str = buf;
                var pos: usize = 0;
                for (remaining_parts[0..remaining_count], 0..) |p, i| {
                    if (i > 0) {
                        buf[pos] = '/';
                        pos += 1;
                    }
                    @memcpy(buf[pos..][0..p.len], p);
                    pos += p.len;
                }
            }

            const pending_mid = try node.prepareStaticChild(self.alloc, first_seg, new_mid);

            // ── Phase 2: publish — pointer swaps and frees only ─────────────
            if (pending_tail) |p| {
                new_mid.commitStaticChild(self.alloc, p);
                pending_tail = null;
                fresh_tail = null; // now owned by new_mid
            } else {
                new_mid.compressed_prefix = remain_str.?;
                new_mid.compressed_depth = @intCast(remaining_count);
                new_mid.compressed_child = old_child;
                remain_str = null;
            }
            self.alloc.free(node.compressed_prefix.?);
            node.compressed_prefix = null;
            node.compressed_depth = 0;
            node.compressed_child = null; // ownership moved into new_mid
            node.commitStaticChild(self.alloc, pending_mid);
            mid_owned = false;

            // ── Phase 3: add the new route below the split point ────────────
            try self.insertRoute(new_mid, rest, method, bind);
            return;
        }

        // First segment doesn't match — decompress this node entirely.
        //
        // ── Phase 1: allocate; publish nothing ──────────────────────────────
        const compressed_node = try self.alloc.create(RouteNode);
        compressed_node.* = .{};
        var compressed_owned = true;
        errdefer if (compressed_owned) {
            // Still empty at this point (phase 2 does the adopting), so this
            // cannot free anything the trie still references.
            compressed_node.deinit(self.alloc);
            self.alloc.destroy(compressed_node);
        };

        // Collect remaining compressed segments for the old path
        var old_parts: [64][]const u8 = undefined;
        var old_count: usize = 0;
        while (prefix_it.next()) |part| {
            // Defensive bound (see splitCompressed's other fill): guard the
            // fixed buffer so an oversized compressed prefix cannot overflow.
            if (old_count >= old_parts.len) break;
            old_parts[old_count] = part;
            old_count += 1;
        }

        var old_remain_str: ?[]u8 = null;
        errdefer if (old_remain_str) |s| self.alloc.free(s);
        if (old_count > 0) {
            // Rebuild remaining compressed path
            var remain_len: usize = 0;
            for (old_parts[0..old_count], 0..) |p, i| {
                if (i > 0) remain_len += 1;
                remain_len += p.len;
            }
            const buf = try self.alloc.alloc(u8, remain_len);
            old_remain_str = buf;
            var pos: usize = 0;
            for (old_parts[0..old_count], 0..) |p, i| {
                if (i > 0) {
                    buf[pos] = '/';
                    pos += 1;
                }
                @memcpy(buf[pos..][0..p.len], p);
                pos += p.len;
            }
        }

        const pending_old = try node.prepareStaticChild(self.alloc, first_compressed, compressed_node);

        // ── Phase 2: publish — pointer swaps and frees only ─────────────────
        if (old_remain_str) |s| {
            compressed_node.compressed_prefix = s;
            compressed_node.compressed_depth = @intCast(old_count);
            compressed_node.compressed_child = node.compressed_child;
            old_remain_str = null;
        } else if (node.compressed_child) |cc| {
            // first_compressed was the only segment — compressed_child is the endpoint
            compressed_node.* = cc.*;
            // Don't recursively deinit cc since we moved its data
            self.alloc.destroy(cc);
        }

        // Clear compression from current node
        self.alloc.free(node.compressed_prefix.?);
        node.compressed_prefix = null;
        node.compressed_depth = 0;
        node.compressed_child = null;
        node.commitStaticChild(self.alloc, pending_old);
        compressed_owned = false;

        // ── Phase 3: the node is now an ordinary static node — insert normally.
        // Reuse an existing static child for `first_seg` rather than adding a
        // second one with the same segment (which would shadow the first and
        // leak it on teardown).
        if (node.findStaticChild(first_seg)) |existing| {
            try self.insertRoute(existing, rest, method, bind);
            return;
        }
        const new_child = try self.alloc.create(RouteNode);
        new_child.* = .{};
        var new_child_owned = true;
        errdefer if (new_child_owned) {
            new_child.deinit(self.alloc);
            self.alloc.destroy(new_child);
        };
        try self.insertRoute(new_child, rest, method, bind);
        try node.addStaticChild(self.alloc, first_seg, new_child);
        new_child_owned = false;
    }

    fn findHandler(
        self: *const Router,
        node: *const RouteNode,
        segments: []const []const u8,
        index: usize,
        method: []const u8,
        params: *RouteParams,
        owned: *std.ArrayList([]const u8),
    ) ?HandlerHit {
        // Handle compressed prefix: match multiple segments at once
        if (node.compressed_prefix) |prefix| {
            var prefix_it = std.mem.splitScalar(u8, prefix, '/');
            var idx = index;
            while (prefix_it.next()) |expected| {
                if (idx >= segments.len) return null;
                if (!std.mem.eql(u8, segments[idx], expected)) return null;
                idx += 1;
            }
            // All compressed segments matched — continue into compressed child
            if (node.compressed_child) |cc| {
                // Prefetch the child node
                @prefetch(cc, .{ .rw = .read, .locality = 3 });
                return self.findHandler(cc, segments, idx, method, params, owned);
            }
            // No child but all segments consumed — check handlers on this node
            if (idx >= segments.len) {
                return node.getHandlerHit(method);
            }
            return null;
        }

        if (index >= segments.len) {
            return node.getHandlerHit(method);
        }

        const segment = segments[index];

        // 1. Try static match first (highest priority)
        if (node.findStaticChild(segment)) |child| {
            // Prefetch child's static_children array for next iteration
            if (child.static_children.len > 0) {
                @prefetch(child.static_children.ptr, .{ .rw = .read, .locality = 3 });
            }
            if (self.findHandler(child, segments, index + 1, method, params, owned)) |h| {
                return h;
            }
        }

        // 2. Try parameter match
        if (node.param_child) |param_child| {
            if (param_child.param_name) |pname| {
                params.put(pname, segment);
                if (self.findHandler(param_child, segments, index + 1, method, params, owned)) |h| {
                    return h;
                }
                params.removeLast();
            }
        }

        // 3. Try wildcard match (matches rest of path)
        if (node.wildcard_child) |wc| {
            if (wc.param_name) |pname| {
                if (wc.getHandlerHit(method)) |wc_hit| {
                    // Reject path traversal — literal and percent-encoded variants
                    for (segments[index..]) |s| {
                        if (s.len == 0) return null; // empty segment (double slash)
                        if (std.mem.eql(u8, s, "..") or std.mem.eql(u8, s, ".")) return null;
                        // Percent-encoded: %2e = '.', %2E = '.'
                        if (std.mem.eql(u8, s, "%2e%2e") or std.mem.eql(u8, s, "%2E%2E") or
                            std.mem.eql(u8, s, "%2e%2E") or std.mem.eql(u8, s, "%2E%2e")) return null;
                        if (std.mem.eql(u8, s, "%2e") or std.mem.eql(u8, s, "%2E")) return null;
                        // Mixed: .%2e, %2e., .%2E, %2E.
                        if (std.mem.eql(u8, s, ".%2e") or std.mem.eql(u8, s, ".%2E") or
                            std.mem.eql(u8, s, "%2e.") or std.mem.eql(u8, s, "%2E.")) return null;
                        // Reject null bytes
                        if (std.mem.findScalar(u8, s, 0) != null) return null;
                    }
                    // Join remaining segments with '/'
                    var total_len: usize = 0;
                    for (segments[index..]) |s| {
                        if (total_len > 0) total_len += 1;
                        total_len += s.len;
                    }
                    const joined = self.alloc.alloc(u8, total_len) catch return null;
                    var pos: usize = 0;
                    for (segments[index..]) |s| {
                        if (pos > 0) {
                            joined[pos] = '/';
                            pos += 1;
                        }
                        @memcpy(joined[pos..][0..s.len], s);
                        pos += s.len;
                    }
                    params.put(pname, joined);
                    // NB: findHandler returns ?HandlerHit (not an error union), so
                    // an `errdefer` would NOT fire on `return null` — free `joined`
                    // explicitly if it can't be tracked in `owned`. On this miss
                    // `params`/`owned` are never read (see findRouteInto), so the
                    // now-dangling params entry is harmless.
                    owned.append(self.alloc, joined) catch {
                        self.alloc.free(joined);
                        return null;
                    };
                    return wc_hit;
                }
            }
        }

        return null;
    }

    /// Visit every registered handler in the trie exactly once, invoking `cb`
    /// with the handler key and a pointer to that handler's embedded dispatch
    /// slot (Part 3). Called once at server startup so the owner can stamp each
    /// slot with its resolved `*DispatchEntry`; the slots are then read-only for
    /// the serving lifetime.
    pub fn forEachHandler(self: *Router, cb: *const fn (key: []const u8, slot: *usize) void) void {
        walkHandlers(self.root, cb);
    }

    fn walkHandlers(node: *RouteNode, cb: *const fn (key: []const u8, slot: *usize) void) void {
        for (0..Method.COUNT) |i| {
            if (node.handlers[i]) |k| cb(k, &node.handler_data[i]);
        }
        if (node.custom_handlers) |customs| {
            for (customs) |*ch| cb(ch.handler_key, &ch.data);
        }
        for (node.static_children) |child| walkHandlers(child.node, cb);
        if (node.param_child) |pc| walkHandlers(pc, cb);
        if (node.wildcard_child) |wc| walkHandlers(wc, cb);
        if (node.compressed_child) |cc| walkHandlers(cc, cb);
    }

    /// Refused because the trie is one that requests may be walking right now.
    pub const FinalizeError = error{RouterIsLive};

    /// Post-registration optimization: compress chains of single static children.
    ///
    /// This is the one operation on the trie that is NOT safe to perform while
    /// requests are resolving through it. Registration is careful: it publishes
    /// by pointer swap, and a handler key it displaces is handed to the caller's
    /// release policy rather than freed, so a reader holding the old one stays
    /// valid until every reader has finished with it. Compression is the
    /// opposite shape — it frees a child's compressed prefix, frees a segment
    /// string, destroys a whole child node and frees the static-children array,
    /// all in place. A reader part-way down that chain is left holding pointers
    /// into memory that no longer exists.
    ///
    /// So it refuses on a trie whose keys are RETIRED rather than freed. That
    /// setting is not a coincidence to be kept in sync: it is the statement that
    /// this trie has concurrent readers, and it is made by exactly the one owner
    /// that has them. A trie nothing reads concurrently — the standalone routers
    /// behind the router handles, and the unit tests — frees its keys outright
    /// and compresses as before.
    ///
    /// Making compression safe under traffic would need node-level copy-on-write
    /// and a retire step per freed node, which is a different design from the
    /// one that makes registration safe; refusing is what keeps a future caller
    /// from reaching the hazard by accident rather than a comment asking it not
    /// to.
    pub fn finalize(self: *Router) FinalizeError!void {
        if (self.key_release == .retire) return error.RouterIsLive;
        self.compressNode(self.root);
    }

    fn compressNode(self: *Router, node: *RouteNode) void {
        // Recursively finalize children first
        for (node.static_children) |child| {
            self.compressNode(child.node);
        }
        if (node.param_child) |pc| self.compressNode(pc);
        if (node.wildcard_child) |wc| self.compressNode(wc);
        if (node.compressed_child) |cc| self.compressNode(cc);

        // Try to compress: if this node has exactly 1 static child,
        // no handlers, no param_child, no wildcard_child, and no compressed_prefix already
        if (node.static_children.len == 1 and
            !node.hasAnyHandler() and
            node.param_child == null and
            node.wildcard_child == null and
            node.compressed_prefix == null)
        {
            const child_entry = node.static_children[0];
            const child = child_entry.node;

            // Check if child can also be absorbed (chain compression)
            if (child.compressed_prefix) |child_prefix| {
                // Child already compressed — merge: "seg/child_prefix"
                const seg = child_entry.segment;
                const total = seg.len + 1 + child_prefix.len;
                const merged = self.alloc.alloc(u8, total) catch return;
                @memcpy(merged[0..seg.len], seg);
                merged[seg.len] = '/';
                @memcpy(merged[seg.len + 1 ..][0..child_prefix.len], child_prefix);

                node.compressed_prefix = merged;
                node.compressed_depth = child.compressed_depth + 1;
                node.compressed_child = child.compressed_child;

                // Move child's non-compressed state up if needed
                // (child shouldn't have handlers/param/wildcard since it was compressible)

                // Free child's compressed prefix and the child node itself
                self.alloc.free(child_prefix);
                child.compressed_prefix = null;
                child.compressed_child = null;
                self.alloc.free(child_entry.segment);
                self.alloc.destroy(child);
            } else {
                // Simple compression: single segment
                node.compressed_prefix = child_entry.segment; // take ownership
                node.compressed_depth = 1;
                node.compressed_child = child;
                // Don't free child_entry.segment — transferred to compressed_prefix
            }

            // Free the static_children array (now empty)
            self.alloc.free(node.static_children);
            node.static_children = &.{};
        }
    }
};

// ── Path parsing ────────────────────────────────────────────────────────────

const Segment = union(enum) {
    static: []const u8,
    param: []const u8,
    wildcard: []const u8,
};

/// The converter annotation that makes a `{name:…}` parameter span segments.
///
/// Every other converter — `int`, `slug`, `uuid`, `str` — describes a value
/// inside ONE segment, and the trie matches those with a parameter node whose
/// converter it does not need to know: the caller applies it to the string
/// that comes back. `path` is the one that says "and the rest", which is a
/// wildcard here and nothing else. Recognising it is the trie's business
/// rather than a rewrite in front of it, because a pattern reaches this parser
/// from four directions — the Python router, the native server's own route,
/// static-file and database route registration, and the WebSocket router —
/// and a rewrite in one of them is a rule the other three do not follow.
const PATH_CONVERTER = "path";

/// Registration-time rejections for a route pattern the trie cannot represent.
/// Distinct members (rather than one catch-all) so the Python-facing bridge can
/// name the exact typo in the raised exception.
pub const PatternError = error{
    /// Pattern is empty or does not start with `/`.
    InvalidPath,
    /// The pattern declares more parameters than one match can carry, so some
    /// of them could only ever be dropped: `/{a}/{b}/…` past MAX_ROUTE_PARAMS.
    TooManyParams,
    /// A segment opens with `{` but never closes: `/a/{b`.
    UnclosedParam,
    /// A segment has no parameter name: `/{}` or `/{:int}`.
    EmptyParamName,
    /// A brace appears somewhere a parameter cannot: `/a{b}c`, `/{a{b}}`.
    MalformedParam,
    /// A wildcard with no capture name: `/*`.
    UnnamedWildcard,
    /// A wildcard — `*name`, or the `{name:path}` that means the same thing —
    /// somewhere other than the last segment: `/docs/{rest:path}/edit`. It
    /// takes every remaining segment, so nothing written after it could ever
    /// match, and a pattern that says otherwise is a mistake about what it
    /// registered rather than a route with an unreachable tail.
    WildcardNotLast,
};

/// Everything `Router.addRoute` can fail with: a refused pattern or a failed
/// allocation. Named so callers can switch exhaustively over it.
pub const AddRouteError = PatternError || Allocator.Error;

/// Reject a route pattern whose shape the trie cannot represent as written.
///
/// A pattern is a registration-time input under the application's control, so a
/// malformed one must surface as an error at registration rather than being
/// silently reinterpreted as something else. Both reinterpretations this guards
/// against were silent and invisible at runtime: an unclosed `{` registered as a
/// LITERAL segment (so `/a/{b` only ever matched the literal text `{b` and the
/// intended parameter route was simply absent), and a bare `*` registered a
/// wildcard whose captured value appeared under the invented name `wildcard`.
fn validateSegment(seg: []const u8) PatternError!void {
    if (seg[0] == '{') {
        if (seg[seg.len - 1] != '}') return error.UnclosedParam;
        const inner = seg[1 .. seg.len - 1];
        if (std.mem.findAny(u8, inner, "{}") != null) return error.MalformedParam;
        // `{id:int}` — the converter annotation is stripped, the name is required.
        const name = if (std.mem.findScalar(u8, inner, ':')) |colon_pos| inner[0..colon_pos] else inner;
        if (name.len == 0) return error.EmptyParamName;
        return;
    }
    // A brace anywhere other than a well-formed leading `{...}` is a typo, not a
    // literal path segment anyone meant to register.
    if (std.mem.findAny(u8, seg, "{}") != null) return error.MalformedParam;
    if (seg[0] == '*' and seg.len == 1) return error.UnnamedWildcard;
}

fn parsePath(alloc: Allocator, path: []const u8) ![]const Segment {
    const trimmed = if (path.len > 0 and path[0] == '/') path[1..] else path;

    if (trimmed.len == 0) {
        return try alloc.alloc(Segment, 0);
    }

    // Count non-empty segments (consistent with findRoute which skips empties).
    // Validation runs in this first pass, BEFORE anything is allocated, so a
    // malformed pattern costs nothing and has nothing to unwind.
    var count: usize = 0;
    var count_it = std.mem.splitScalar(u8, trimmed, '/');
    while (count_it.next()) |seg| {
        if (seg.len == 0) continue;
        try validateSegment(seg);
        count += 1;
    }

    const segs = try alloc.alloc(Segment, count);
    errdefer alloc.free(segs);
    var i: usize = 0;
    var it = std.mem.splitScalar(u8, trimmed, '/');
    while (it.next()) |seg| {
        if (seg.len == 0) continue; // collapse sequential/trailing slashes
        if (seg.len >= 2 and seg[0] == '{' and seg[seg.len - 1] == '}') {
            // Strip the :type annotation — `{id:int}` is the parameter `id`.
            // `{name:path}` is the one annotation that changes the SHAPE of the
            // match rather than only how the caller reads it: its value spans
            // segments, which is this trie's wildcard.
            const inner = seg[1 .. seg.len - 1];
            if (std.mem.findScalar(u8, inner, ':')) |colon_pos| {
                const param_name = inner[0..colon_pos];
                if (std.mem.eql(u8, inner[colon_pos + 1 ..], PATH_CONVERTER)) {
                    if (i + 1 != count) return error.WildcardNotLast;
                    segs[i] = .{ .wildcard = param_name };
                } else {
                    segs[i] = .{ .param = param_name };
                }
            } else {
                segs[i] = .{ .param = inner };
            }
        } else if (seg.len >= 1 and seg[0] == '*') {
            if (i + 1 != count) return error.WildcardNotLast;
            const name = if (seg.len > 1) seg[1..] else "wildcard";
            segs[i] = .{ .wildcard = name };
        } else {
            segs[i] = .{ .static = seg };
        }
        i += 1;
    }

    return segs;
}

// ── Tests ───────────────────────────────────────────────────────────────────

test "static routes" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/users", "GET /users");

    var m1 = r.findRoute("GET", "/users").?;
    defer m1.deinit();
    try std.testing.expectEqualStrings("GET /users", m1.handler_key);
}

test "multiple methods on same path" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/items", "GET /items");
    try r.addRoute("POST", "/items", "POST /items");

    var m1 = r.findRoute("GET", "/items").?;
    defer m1.deinit();
    try std.testing.expectEqualStrings("GET /items", m1.handler_key);

    var m2 = r.findRoute("POST", "/items").?;
    defer m2.deinit();
    try std.testing.expectEqualStrings("POST /items", m2.handler_key);

    const m3 = r.findRoute("DELETE", "/items");
    try std.testing.expect(m3 == null);
}

test "parameterized routes" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/users/{id}", "GET /users/{id}");

    var m = r.findRoute("GET", "/users/123").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("GET /users/{id}", m.handler_key);
    try std.testing.expectEqualStrings("123", m.params.get("id").?);
}

test "multi-param routes" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/api/v1/users/{id}/posts/{post_id}", "GET /api/v1/users/{id}/posts/{post_id}");

    var m = r.findRoute("GET", "/api/v1/users/42/posts/7").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("42", m.params.get("id").?);
    try std.testing.expectEqualStrings("7", m.params.get("post_id").?);
}

test "a shared parameter node hands each route its OWN parameter names" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    // `/authors/{id}` registers the parameter node first; the nested route
    // walks that same node and must still read its value as `author_id`.
    try r.addRoute("GET", "/authors/{id:int}", "detail");
    try r.addRoute("GET", "/authors/{author_id:int}/books/", "nested-list");
    try r.addRoute("GET", "/authors/{author_id:int}/books/{book:int}", "nested-detail");
    try r.addRoute("POST", "/authors/{pk}", "post-detail");
    try r.addRoute("WEBSOCKET", "/authors/{who}/live", "ws");
    try r.addRoute("GET", "/files/{root}/*rest", "files");
    try r.addRoute("PUT", "/files/{bucket}/*key", "files-put");

    var detail = r.findRoute("GET", "/authors/1").?;
    defer detail.deinit();
    try std.testing.expectEqualStrings("1", detail.params.get("id").?);

    var nested = r.findRoute("GET", "/authors/1/books/").?;
    defer nested.deinit();
    try std.testing.expectEqualStrings("nested-list", nested.handler_key);
    try std.testing.expect(nested.params.len == 1);
    try std.testing.expectEqualStrings("1", nested.params.get("author_id").?);
    try std.testing.expect(nested.params.get("id") == null);

    var nd = r.findRoute("GET", "/authors/3/books/9").?;
    defer nd.deinit();
    try std.testing.expectEqualStrings("3", nd.params.get("author_id").?);
    try std.testing.expectEqualStrings("9", nd.params.get("book").?);

    // Another method on the SAME terminal node, registered under a different
    // pattern, keeps its own name too.
    var post = r.findRoute("POST", "/authors/5").?;
    defer post.deinit();
    try std.testing.expectEqualStrings("5", post.params.get("pk").?);
    var get = r.findRoute("GET", "/authors/5").?;
    defer get.deinit();
    try std.testing.expectEqualStrings("5", get.params.get("id").?);

    // A non-standard method's slot keeps its names as well.
    var ws = r.findRoute("WEBSOCKET", "/authors/ann/live").?;
    defer ws.deinit();
    try std.testing.expectEqualStrings("ann", ws.params.get("who").?);

    // A shared wildcard node, too.
    var put = r.findRoute("PUT", "/files/b1/a/b").?;
    defer put.deinit();
    try std.testing.expectEqualStrings("b1", put.params.get("bucket").?);
    try std.testing.expectEqualStrings("a/b", put.params.get("key").?);

    // Re-registering a slot under a different pattern replaces its names.
    try r.addRoute("GET", "/authors/{slug}", "detail-again");
    var again = r.findRoute("GET", "/authors/x").?;
    defer again.deinit();
    try std.testing.expectEqualStrings("x", again.params.get("slug").?);
}

test "wildcard routes" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/files/*path", "GET /files/*path");

    var m = r.findRoute("GET", "/files/docs/readme.txt").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("GET /files/*path", m.handler_key);
    try std.testing.expectEqualStrings("docs/readme.txt", m.params.get("path").?);
}

test "a :path converter is the wildcard that spans segments" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    // The spelling the Python router registers for a static tree. It has to
    // mean the same thing as `*filepath`, because it is the same match: every
    // remaining segment, joined.
    try r.addRoute("GET", "/static/{filepath:path}", "GET /static/{filepath:path}");
    try r.addRoute("GET", "/one/{segment}", "GET /one/{segment}");
    try r.addRoute("GET", "/two/{id:int}", "GET /two/{id:int}");

    var nested = r.findRoute("GET", "/static/css/vendor/site.css").?;
    defer nested.deinit();
    try std.testing.expectEqualStrings("GET /static/{filepath:path}", nested.handler_key);
    try std.testing.expectEqualStrings("css/vendor/site.css", nested.params.get("filepath").?);

    var single = r.findRoute("GET", "/static/site.css").?;
    defer single.deinit();
    try std.testing.expectEqualStrings("site.css", single.params.get("filepath").?);

    // Every other converter still matches exactly one segment, which is the
    // half a greedy rewrite would have broken.
    var one = r.findRoute("GET", "/one/a").?;
    defer one.deinit();
    try std.testing.expectEqualStrings("a", one.params.get("segment").?);
    try std.testing.expect(r.findRoute("GET", "/one/a/b") == null);

    var two = r.findRoute("GET", "/two/42").?;
    defer two.deinit();
    try std.testing.expectEqualStrings("42", two.params.get("id").?);
    try std.testing.expect(r.findRoute("GET", "/two/42/extra") == null);

    // A parameter NAMED path, with no converter, is not a wildcard.
    try r.addRoute("GET", "/named/{path}", "GET /named/{path}");
    var named = r.findRoute("GET", "/named/a").?;
    defer named.deinit();
    try std.testing.expectEqualStrings("a", named.params.get("path").?);
    try std.testing.expect(r.findRoute("GET", "/named/a/b") == null);

    // The traversal guard the wildcard arm already carried applies to this
    // spelling too, because it is the same node.
    try std.testing.expect(r.findRoute("GET", "/static/../secret") == null);
    try std.testing.expect(r.findRoute("GET", "/static/css/%2e%2e/secret") == null);
}

test "a wildcard anywhere but the end is refused" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    // It takes every remaining segment, so a segment written after it could
    // never match and the pattern does not say what it looks like it says.
    try std.testing.expectError(
        error.WildcardNotLast,
        r.addRoute("GET", "/docs/{rest:path}/edit", "k"),
    );
    try std.testing.expectError(
        error.WildcardNotLast,
        r.addRoute("GET", "/docs/*rest/edit", "k"),
    );
    try std.testing.expectError(
        error.WildcardNotLast,
        r.addRoute("GET", "/docs/{a:path}/{b:path}", "k"),
    );

    // A refused pattern registers nothing at all — not even the prefix it
    // shares with a route that would have been legal.
    try std.testing.expect(r.findRoute("GET", "/docs/a/edit") == null);
    try std.testing.expect(r.findRoute("GET", "/docs/a") == null);

    // A trailing slash is not a segment, so it does not make a wildcard
    // non-final.
    try r.addRoute("GET", "/docs/{rest:path}/", "GET /docs/{rest:path}/");
    var m = r.findRoute("GET", "/docs/a/b").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("a/b", m.params.get("rest").?);
}
test "static takes priority over param" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/users/me", "GET /users/me");
    try r.addRoute("GET", "/users/{id}", "GET /users/{id}");

    var m1 = r.findRoute("GET", "/users/me").?;
    defer m1.deinit();
    try std.testing.expectEqualStrings("GET /users/me", m1.handler_key);

    var m2 = r.findRoute("GET", "/users/123").?;
    defer m2.deinit();
    try std.testing.expectEqualStrings("GET /users/{id}", m2.handler_key);
}

test "method mismatch returns null" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/users", "GET /users");

    const m = r.findRoute("DELETE", "/users");
    try std.testing.expect(m == null);
}

test "no match returns null" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/users", "GET /users");

    const m = r.findRoute("GET", "/posts");
    try std.testing.expect(m == null);
}

test "root route" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/", "GET /");

    var m = r.findRoute("GET", "/").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("GET /", m.handler_key);
}

test "malformed patterns are rejected at registration" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try std.testing.expectError(error.UnclosedParam, r.addRoute("GET", "/a/{b", "k"));
    try std.testing.expectError(error.EmptyParamName, r.addRoute("GET", "/{}", "k"));
    try std.testing.expectError(error.EmptyParamName, r.addRoute("GET", "/{:int}", "k"));
    try std.testing.expectError(error.MalformedParam, r.addRoute("GET", "/a{b}c", "k"));
    try std.testing.expectError(error.MalformedParam, r.addRoute("GET", "/{a{b}}", "k"));
    try std.testing.expectError(error.MalformedParam, r.addRoute("GET", "/a}b", "k"));
    try std.testing.expectError(error.UnnamedWildcard, r.addRoute("GET", "/*", "k"));
    try std.testing.expectError(error.InvalidPath, r.addRoute("GET", "users", "k"));
    try std.testing.expectError(error.InvalidPath, r.addRoute("GET", "", "k"));

    // A rejected pattern registers nothing at all.
    try std.testing.expect(r.findRoute("GET", "/a/{b") == null);
    try std.testing.expect(r.findRoute("GET", "/") == null);

    // Well-formed patterns in the same shapes still register.
    try r.addRoute("GET", "/a/{b}", "k1");
    try r.addRoute("GET", "/c/{id:int}", "k2");
    try r.addRoute("GET", "/files/*path", "k3");
    var m = r.findRoute("GET", "/a/7").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("k1", m.handler_key);
}

test "a failed registration leaves the route set unchanged and leaks nothing" {
    // Every allocation index in turn is forced to fail. At each one the router
    // must still resolve exactly the routes whose addRoute reported success, must
    // NOT resolve the one that failed, and must free everything on deinit (the
    // backing std.testing.allocator fails the test otherwise).
    const patterns = [_][]const u8{
        "/",
        "/users",
        "/users/{id}",
        "/api/v1/items",
        "/api/v1/items/{id}",
        "/api/v1/orders",
        "/api/v2/items",
    };
    const probes = [_][]const u8{
        "/",
        "/users",
        "/users/7",
        "/api/v1/items",
        "/api/v1/items/7",
        "/api/v1/orders",
        "/api/v2/items",
    };

    var fail_at: usize = 1; // index 0 is Router.init's root node
    while (fail_at < 200) : (fail_at += 1) {
        var failing = std.testing.FailingAllocator.init(std.testing.allocator, .{ .fail_index = fail_at });
        const alloc = failing.allocator();
        var r = try Router.init(alloc);
        defer r.deinit();

        var added: usize = 0;
        for (patterns) |p| {
            r.addRoute("GET", p, p) catch break;
            added += 1;
            // Interleave a finalize-shaped workload so the compressed-prefix
            // split paths are exercised under induced failure too.
        }
        if (added == patterns.len) break; // budget exceeded — nothing left to fail

        // Everything that reported success still resolves (these lookups are
        // allocation-free, so they work even with the allocator exhausted).
        for (probes[0..added]) |probe| {
            var m = r.findRoute("GET", probe) orelse return error.RegisteredRouteVanished;
            defer m.deinit();
        }
        // The route that failed registered nothing.
        try std.testing.expect(r.findRoute("GET", probes[added]) == null);
    }
}

test "a failed registration after finalize leaves compressed chains intact" {
    // Same invariant, but every insert now has to split an already-compressed
    // prefix — the path with the most in-place mutation.
    var fail_at: usize = 1;
    while (fail_at < 200) : (fail_at += 1) {
        var failing = std.testing.FailingAllocator.init(std.testing.allocator, .{ .fail_index = fail_at });
        const alloc = failing.allocator();
        var r = try Router.init(alloc);
        defer r.deinit();

        r.addRoute("GET", "/api/v1/deep/items", "items") catch continue;
        try r.finalize();
        // These force splitCompressed down both branches (shared first segment
        // and diverging first segment).
        r.addRoute("GET", "/api/v1/deep/orders", "orders") catch {
            var m = r.findRoute("GET", "/api/v1/deep/items") orelse return error.RegisteredRouteVanished;
            defer m.deinit();
            try std.testing.expectEqualStrings("items", m.handler_key);
            continue;
        };
        r.addRoute("GET", "/other/v1/thing", "thing") catch {
            var m = r.findRoute("GET", "/api/v1/deep/items") orelse return error.RegisteredRouteVanished;
            defer m.deinit();
            var m2 = r.findRoute("GET", "/api/v1/deep/orders") orelse return error.RegisteredRouteVanished;
            defer m2.deinit();
            continue;
        };
    }
}

test "a split interrupted by allocation failure leaves an equivalent trie" {
    // Splitting a compressed prefix publishes in an infallible middle phase and
    // then inserts the new route under the split point, which can still fail.
    // The publish is not rolled back, so the trie that survives a failure here
    // may be EXPLICIT where it had been COMPRESSED. That is the documented
    // latitude; everything a caller can observe has to be untouched.
    //
    // "Untouched" is asserted field by field rather than by the weaker "the
    // route still resolves": the same handler key, the same bound parameter
    // value, no path that did not resolve before resolving now, and the router
    // still accepting registrations once memory is available again. Shape is
    // deliberately NOT asserted — that is exactly the part allowed to differ.
    const survivors = [_]struct { path: []const u8, key: []const u8 }{
        .{ .path = "/api/v1/deep/items", .key = "items" },
        .{ .path = "/api/v1/deep/items/42", .key = "item" },
        .{ .path = "/api/v1/deep/reports/q3", .key = "report" },
    };

    var observed_a_failure = false;
    var fail_at: usize = 1;
    while (fail_at < 220) : (fail_at += 1) {
        var failing = std.testing.FailingAllocator.init(std.testing.allocator, .{ .fail_index = fail_at });
        const alloc = failing.allocator();
        var r = try Router.init(alloc);
        defer r.deinit();

        // Build and compress the starting trie. Once the failure point falls
        // inside this setup there is no split left to interrupt, so skip.
        r.addRoute("GET", "/api/v1/deep/items", "items") catch continue;
        r.addRoute("GET", "/api/v1/deep/items/{id}", "item") catch continue;
        r.addRoute("GET", "/api/v1/deep/reports/{quarter}", "report") catch continue;
        r.finalize() catch continue;

        // The split under test: a new route that diverges inside the compressed
        // prefix, forcing it to be broken apart.
        r.addRoute("GET", "/api/v1/shallow/thing", "thing") catch {
            observed_a_failure = true;

            for (survivors) |s| {
                var m = r.findRoute("GET", s.path) orelse return error.RegisteredRouteVanished;
                defer m.deinit();
                try std.testing.expectEqualStrings(s.key, m.handler_key);
            }
            // Parameters still bind to the same values through the rewritten
            // section of the trie.
            var mp = r.findRoute("GET", "/api/v1/deep/items/42") orelse return error.RegisteredRouteVanished;
            defer mp.deinit();
            try std.testing.expectEqualStrings("42", mp.params.get("id").?);

            // The route that failed registered nothing, and the split did not
            // make some intermediate prefix resolvable on its own.
            try std.testing.expect(r.findRoute("GET", "/api/v1/shallow/thing") == null);
            try std.testing.expect(r.findRoute("GET", "/api/v1") == null);
            try std.testing.expect(r.findRoute("GET", "/api/v1/deep") == null);

            // Give the allocator back and the trie is still a working trie: it
            // accepts the route that just failed, and everything that survived
            // still resolves alongside it.
            failing.fail_index = std.math.maxInt(usize);
            try r.addRoute("GET", "/api/v1/shallow/thing", "thing");
            var mt = r.findRoute("GET", "/api/v1/shallow/thing") orelse return error.RegisteredRouteVanished;
            defer mt.deinit();
            try std.testing.expectEqualStrings("thing", mt.handler_key);
            for (survivors) |s| {
                var m = r.findRoute("GET", s.path) orelse return error.RegisteredRouteVanished;
                defer m.deinit();
                try std.testing.expectEqualStrings(s.key, m.handler_key);
            }
            continue;
        };
    }
    // The sweep must actually have interrupted a split somewhere, or every
    // iteration above was a silent skip.
    try std.testing.expect(observed_a_failure);
}

test "path compression via finalize" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/api/v1/users", "GET /api/v1/users");
    try r.finalize();

    var m = r.findRoute("GET", "/api/v1/users").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("GET /api/v1/users", m.handler_key);

    // Verify compression happened: root should have compressed_prefix
    try std.testing.expect(r.root.compressed_prefix != null);
}

test "compression with branching" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/api/v1/users", "GET /api/v1/users");
    try r.addRoute("GET", "/api/v1/posts", "GET /api/v1/posts");
    try r.finalize();

    var m1 = r.findRoute("GET", "/api/v1/users").?;
    defer m1.deinit();
    try std.testing.expectEqualStrings("GET /api/v1/users", m1.handler_key);

    var m2 = r.findRoute("GET", "/api/v1/posts").?;
    defer m2.deinit();
    try std.testing.expectEqualStrings("GET /api/v1/posts", m2.handler_key);
}

test "a trie with concurrent readers refuses to be compressed, and is untouched by the refusal" {
    // Compression frees a child's compressed prefix, frees a segment string,
    // destroys a whole child node and frees the static-children array, all in
    // place. A request part-way down that chain would be left holding pointers
    // into memory that no longer exists — which is why the trie the HTTP
    // workers walk must never be compressed while it is serving.
    //
    // `key_release = .retire` is the statement that this trie has concurrent
    // readers, and it is set by the one owner that has them. finalize refuses
    // on exactly that, so the hazard is unreachable rather than merely asked
    // for politely.
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();
    r.key_release = .retire;

    try r.addRoute("GET", "/api/v1/deep/items", "items");
    try r.addRoute("GET", "/api/v1/deep/items/{id}", "item");

    try std.testing.expectError(error.RouterIsLive, r.finalize());

    // Refused means refused: nothing compressed, nothing freed, every route
    // still resolving to exactly what it resolved to before.
    try std.testing.expect(r.root.compressed_prefix == null);
    var m = r.findRoute("GET", "/api/v1/deep/items") orelse return error.RegisteredRouteVanished;
    defer m.deinit();
    try std.testing.expectEqualStrings("items", m.handler_key);
    var m2 = r.findRoute("GET", "/api/v1/deep/items/42") orelse return error.RegisteredRouteVanished;
    defer m2.deinit();
    try std.testing.expectEqualStrings("item", m2.handler_key);
    try std.testing.expectEqualStrings("42", m2.params.get("id").?);

    // And it stays a working trie afterwards — a refusal is not a poisoning.
    try r.addRoute("GET", "/api/v1/deep/orders", "orders");
    var m3 = r.findRoute("GET", "/api/v1/deep/orders") orelse return error.RegisteredRouteVanished;
    defer m3.deinit();
    try std.testing.expectEqualStrings("orders", m3.handler_key);
}

test "a trie nobody else reads still compresses" {
    // The other half of the same rule: the default release policy says no reader
    // can be part-way through this trie, so compression is allowed and happens.
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/api/v1/deep/items", "items");
    try r.finalize();
    try std.testing.expect(r.root.compressed_prefix != null);
}

test "method enum parsing" {
    try std.testing.expect(Method.fromString("GET") == .GET);
    try std.testing.expect(Method.fromString("POST") == .POST);
    try std.testing.expect(Method.fromString("PUT") == .PUT);
    try std.testing.expect(Method.fromString("DELETE") == .DELETE);
    try std.testing.expect(Method.fromString("PATCH") == .PATCH);
    try std.testing.expect(Method.fromString("HEAD") == .HEAD);
    try std.testing.expect(Method.fromString("OPTIONS") == .OPTIONS);
    try std.testing.expect(Method.fromString("CONNECT") == .CONNECT);
    try std.testing.expect(Method.fromString("TRACE") == .TRACE);
    try std.testing.expect(Method.fromString("CUSTOM") == null);
    try std.testing.expect(Method.fromString("") == null);
}

// A synthetic, non-HTTP method is how a second protocol's route table shares
// this trie: `Method.fromString` refuses the name, so the handler lands in the
// per-node custom-method overflow where no HTTP verb can ever reach it. The
// WebSocket route table registers its patterns this way, which is what gives
// WebSocket routes the same parameter, wildcard and priority semantics HTTP
// routes have.

test "synthetic method: parameterized patterns resolve and capture" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("WEBSOCKET", "/ws/chat/{room}", "/ws/chat/{room}");
    try r.addRoute("WEBSOCKET", "/ws/room/{rid:int}", "/ws/room/{rid:int}");
    try r.addRoute("WEBSOCKET", "/ws/echo", "/ws/echo");

    var m1 = r.findRoute("WEBSOCKET", "/ws/chat/lobby").?;
    defer m1.deinit();
    try std.testing.expectEqualStrings("/ws/chat/{room}", m1.handler_key);
    try std.testing.expectEqualStrings("lobby", m1.params.get("room").?);

    // The `:converter` annotation is stripped from the param NAME but kept in
    // the handler key, so the owner can still read the declared type back.
    var m2 = r.findRoute("WEBSOCKET", "/ws/room/7").?;
    defer m2.deinit();
    try std.testing.expectEqualStrings("/ws/room/{rid:int}", m2.handler_key);
    try std.testing.expectEqualStrings("7", m2.params.get("rid").?);

    // A static sibling still wins over the parameter child.
    var m3 = r.findRoute("WEBSOCKET", "/ws/echo").?;
    defer m3.deinit();
    try std.testing.expectEqualStrings("/ws/echo", m3.handler_key);
    try std.testing.expect(m3.params.len == 0);
}

test "synthetic method: HTTP verbs and WEBSOCKET never see each other's routes" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("GET", "/ws/chat/{room}", "GET /ws/chat/{room}");
    try r.addRoute("WEBSOCKET", "/ws/chat/{room}", "WS /ws/chat/{room}");

    var ws_match = r.findRoute("WEBSOCKET", "/ws/chat/lobby").?;
    defer ws_match.deinit();
    try std.testing.expectEqualStrings("WS /ws/chat/{room}", ws_match.handler_key);

    var http = r.findRoute("GET", "/ws/chat/lobby").?;
    defer http.deinit();
    try std.testing.expectEqualStrings("GET /ws/chat/{room}", http.handler_key);

    // A verb with no handler at that node resolves to nothing rather than
    // falling through to the other protocol's entry.
    try std.testing.expect(r.findRoute("POST", "/ws/chat/lobby") == null);
    try std.testing.expect(r.findRoute("WEBSOCKET", "/ws/other/lobby") == null);
}

test "synthetic method: re-registering a pattern replaces its handler key" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("WEBSOCKET", "/ws/churn", "first");
    try r.addRoute("WEBSOCKET", "/ws/churn", "second");

    var m = r.findRoute("WEBSOCKET", "/ws/churn").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("second", m.handler_key);
}

test "a registration's payload comes back with the match that finds it" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRouteBound("GET", "/health", .{ .key = "GET /health", .data = 7 });
    try r.addRouteBound("GET", "/books/{id}", .{ .key = "GET /books/{id}", .data = 9 });
    // A non-standard method takes the overflow list, which carries its own copy
    // of the payload — the branch a standard method never reaches.
    try r.addRouteBound("WEBSOCKET", "/ws/live", .{ .key = "WS /ws/live", .data = 11 });
    // Registered WITHOUT a payload: zero is what "nothing bound" reads as, and
    // the server's trie relies on that to fall back to its dispatch map.
    try r.addRoute("GET", "/plain", "GET /plain");

    var static = r.findRoute("GET", "/health").?;
    defer static.deinit();
    try std.testing.expectEqual(@as(usize, 7), static.data);

    var parameterised = r.findRoute("GET", "/books/4271").?;
    defer parameterised.deinit();
    try std.testing.expectEqual(@as(usize, 9), parameterised.data);
    try std.testing.expectEqualStrings("4271", parameterised.params.get("id").?);

    var custom = r.findRoute("WEBSOCKET", "/ws/live").?;
    defer custom.deinit();
    try std.testing.expectEqual(@as(usize, 11), custom.data);

    var plain = r.findRoute("GET", "/plain").?;
    defer plain.deinit();
    try std.testing.expectEqual(@as(usize, 0), plain.data);
}

test "re-registering a route replaces the payload as well as the key" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    // A payload describes the handler it was registered beside. A
    // re-registration binds a DIFFERENT handler, so leaving the old number in
    // place would hand a match a description of something that is no longer
    // there — which is what a development hot reload produces.
    try r.addRouteBound("GET", "/reload", .{ .key = "first", .data = 1 });
    try r.addRouteBound("GET", "/reload", .{ .key = "second", .data = 2 });
    var m = r.findRoute("GET", "/reload").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("second", m.handler_key);
    try std.testing.expectEqual(@as(usize, 2), m.data);

    try r.addRouteBound("WEBSOCKET", "/ws/reload", .{ .key = "first", .data = 3 });
    try r.addRouteBound("WEBSOCKET", "/ws/reload", .{ .key = "second", .data = 4 });
    var custom = r.findRoute("WEBSOCKET", "/ws/reload").?;
    defer custom.deinit();
    try std.testing.expectEqualStrings("second", custom.handler_key);
    try std.testing.expectEqual(@as(usize, 4), custom.data);
}

test "synthetic method: a wildcard pattern captures the remainder" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("WEBSOCKET", "/ws/tail/*rest", "/ws/tail/*rest");

    var m = r.findRoute("WEBSOCKET", "/ws/tail/a/b/c").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("a/b/c", m.params.get("rest").?);
}

test "synthetic method: a malformed pattern is refused and changes nothing" {
    const alloc = std.testing.allocator;
    var r = try Router.init(alloc);
    defer r.deinit();

    try r.addRoute("WEBSOCKET", "/ws/chat/{room}", "/ws/chat/{room}");
    try std.testing.expectError(error.UnclosedParam, r.addRoute("WEBSOCKET", "/ws/chat/{room", "bad"));
    try std.testing.expectError(error.EmptyParamName, r.addRoute("WEBSOCKET", "/ws/{}", "bad"));

    var m = r.findRoute("WEBSOCKET", "/ws/chat/lobby").?;
    defer m.deinit();
    try std.testing.expectEqualStrings("/ws/chat/{room}", m.handler_key);
    // The refused patterns added no node of their own: `/ws/{}` would have
    // introduced a parameter child one level up, so a two-segment path still
    // resolves to nothing.
    try std.testing.expect(r.findRoute("WEBSOCKET", "/ws/anything") == null);
}

// ── Fuzz tests ───────────────────────────────────────────────────────────────

const fuzzInput = @import("fuzz_input.zig").fuzzInput;

fn fuzz_findRoute(_: void, smith: *std.testing.Smith) anyerror!void {
    var in_buf: [4096]u8 = undefined;
    const input = fuzzInput(smith, &in_buf);
    if (input.len == 0) return;

    const methods = [_][]const u8{ "GET", "POST", "PUT", "DELETE", "PATCH", "" };
    const method = methods[input[0] % methods.len];
    const path = if (input.len > 1) input[1..] else "/";

    var r = Router.init(std.heap.c_allocator) catch return;
    defer r.deinit();

    r.addRoute("GET", "/", "GET /") catch return;
    r.addRoute("GET", "/users", "GET /users") catch return;
    r.addRoute("GET", "/users/{id}", "GET /users/{id}") catch return;
    r.addRoute("POST", "/users", "POST /users") catch return;
    r.addRoute("PUT", "/users/{id}", "PUT /users/{id}") catch return;
    r.addRoute("DELETE", "/users/{id}", "DELETE /users/{id}") catch return;
    r.addRoute("GET", "/items/{cat}/{id}", "GET /items/{cat}/{id}") catch return;
    r.addRoute("GET", "/files/*rest", "GET /files/*rest") catch return;
    r.addRoute("GET", "/health", "GET /health") catch return;
    try r.finalize();

    if (r.findRoute(method, path)) |match_c| {
        var match = match_c;
        defer match.deinit();
        try std.testing.expect(match.handler_key.len > 0);
    }
}

test "fuzz: router findRoute — never panics, no OOB on any path" {
    try std.testing.fuzz({}, fuzz_findRoute, .{ .corpus = &.{
        "\x00/",
        "\x00/users/42",
        "\x01/users",
        "\x00/users/",
        "\x00/items/books/99",
        "\x00/health",
        "\x00/files/deep/nested/path",
        "\x00" ++ "/" ++ repeat("a/", 70),
        "\x00/\x00secret",
        "\x00/" ++ repeat("a", 4096),
        "\x00/%2F%2F/../admin",
        "\x00/users/%00/profile",
        "\x00//double//slash//path",
        "\x00/users/{injected}",
        "\x00/\xFF\xFE\xFD",
        "\x05/anything",
        "\x00",
    } });
}
