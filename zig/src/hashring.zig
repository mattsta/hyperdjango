// hashring.zig — Native consistent hash ring with ketama-compatible hashing.
//
// High-performance consistent hash ring for distributed cache routing.
// Ketama-compatible MD5-based 32-bit hashing with weighted virtual nodes.
//
// Performance optimizations vs uhashring (Python):
//   - Split arrays: hashes[] separate from node_indices[] for cache-friendly binary search
//   - SIMD linear scan for small rings (≤64 points) using @Vector(8, u32)
//   - Batch sort O(N log N) instead of insort per point O(N²)
//   - Prefetch on binary search for large rings
//   - Zero Python dict lookups on hot path — direct array index
//
// Architecture:
//   - hashes[]: sorted u32 array (THE hot path data — tight cache lines)
//   - node_indices[]: parallel u16 array (only touched after search completes)
//   - MD5 from Zig stdlib — extracts 4x 32-bit hashes per digest (ketama replicas)
//   - @byteSwap for little-endian extraction (single instruction on ARM/x86)

const std = @import("std");
const py = @import("py.zig");
const c = py.c;
const Md5 = std.crypto.hash.Md5;

// ---------------------------------------------------------------------------
// Core data structures — split arrays for cache-friendly access
// ---------------------------------------------------------------------------

const NodeInfo = struct {
    /// The node's name, owned by the ring's allocator and freed the moment the
    /// node leaves it. It is per-node storage rather than an offset into one
    /// shared buffer because a ring's lifetime is unbounded and its membership
    /// is not: churn is what a consistent hash ring is FOR, and a shared buffer
    /// with a bump pointer nothing reclaims walks forward for as long as the
    /// process lives.
    name: []u8,
    weight: u16,
    vnodes: u16,
    instance: ?*c.PyObject,
};

const MAX_NODES = 1024;

/// What `removeNode` found: whether the node was in the ring, and the instance
/// reference it owned, now the caller's to drop.
const Removed = struct {
    found: bool,
    instance: ?*c.PyObject,
};

/// The longest node name `addNode` accepts.
///
/// Every ring key `buildRing` formats is this name, a separator and a replica
/// index, so this constant is what makes `RING_KEY_MAX_LEN` a provable bound
/// rather than an assumed one.
const MAX_NODE_NAME_LEN: usize = 63;

/// The most decimal digits a `u32` replica index can occupy.
const U32_MAX_DIGITS: usize = 10;

/// The longest ring key `formatKey` can produce: a node name, one separator
/// byte and the replica index.
const RING_KEY_MAX_LEN: usize = MAX_NODE_NAME_LEN + 1 + U32_MAX_DIGITS;
const MAX_POINTS = 1024 * 1024;
const DEFAULT_VNODES: u16 = 40;

/// How many ketama points one MD5 digest yields, and therefore the most
/// replicas a ring can be asked for.
///
/// This is not a policy number. A point is four bytes of the digest and a
/// digest is sixteen, so the fourth point is the last one there is: asking for
/// a fifth reads `digest[16..19]`, past the end of a stack array, which traps
/// on a checked build and on a release build hashes whatever follows it.
const MD5_KETAMA_REPLICAS: u8 = 4;

/// Bytes of the MD5 digest one ketama point is extracted from.
const KETAMA_POINT_BYTES: usize = 4;

const DEFAULT_REPLICAS: u8 = MD5_KETAMA_REPLICAS;

/// The most virtual nodes and the most weight a caller may name.
///
/// Both land in a `u16` field, and both multiply into the ring's point count,
/// so the ceiling is the field's width and the refusal happens where the number
/// arrives rather than at the cast that would wrap it.
const MAX_VNODES: c_int = std.math.maxInt(u16);
const MAX_WEIGHT: c_int = std.math.maxInt(u16);

/// Why `addNode` refused a node.
const AddNodeError = error{ TooManyNodes, NameTooLong, OutOfMemory };

const HashRing = struct {
    // bounded: MAX_NODES entries, and addNode refuses a node past that count rather than
    // growing this array.
    nodes: [MAX_NODES]NodeInfo = undefined,
    node_count: u16 = 0,

    // Split arrays: hashes separate from indices for cache-friendly binary search
    hashes: []u32 = &.{},
    node_indices: []u16 = &.{},
    point_count: u32 = 0,
    hashes_heap: ?[]u32 = null,
    indices_heap: ?[]u16 = null,

    replicas: u8 = DEFAULT_REPLICAS,
    default_vnodes: u16 = DEFAULT_VNODES,

    // Per-ring reader/writer lock. Lookups (getNode*/get_stats) read hashes[]/
    // node_indices[]/nodes[] under lockShared(); mutators (addNode/removeNode/
    // buildRing) take lock() while they mutate node state and free+realloc the
    // split arrays. Without this, a serving thread's get_node racing a
    // rebalancing thread's add_node/remove_node is a UAF/OOB under free-threaded
    // CPython (no GIL to serialize the two C calls). The ring OBJECT itself
    // cannot be freed mid-lookup: freeRing runs only from __del__ at refcount 0,
    // which Python's refcounting withholds while a caller holds it to look up.
    lock: py.RwLock = .{},

    allocator: std.mem.Allocator,

    fn init(allocator: std.mem.Allocator, replicas: u8, default_vnodes: u16) HashRing {
        return HashRing{
            .allocator = allocator,
            .replicas = replicas,
            .default_vnodes = default_vnodes,
        };
    }

    /// Free the ring's native storage. The node instances are NOT released
    /// here: `freeRing` drops them once no native lock is held, because a last
    /// reference runs a finalizer.
    fn deinit(self: *HashRing) void {
        if (self.hashes_heap) |h| self.allocator.free(h);
        if (self.indices_heap) |h| self.allocator.free(h);
        self.hashes_heap = null;
        self.indices_heap = null;
        for (self.nodes[0..self.node_count]) |*node| {
            self.allocator.free(node.name);
        }
        self.node_count = 0;
        self.point_count = 0;
    }

    // --- Node management ---

    fn addNode(self: *HashRing, name: []const u8, weight: u16, vnodes: u16, instance: ?*c.PyObject) AddNodeError!u16 {
        if (self.node_count >= MAX_NODES) return error.TooManyNodes;
        if (name.len > MAX_NODE_NAME_LEN) return error.NameTooLong;

        const idx = self.node_count;
        // The name outlives this call — `nodes` keeps it until the node is
        // removed — and the bytes belong to the caller's Python string, so the
        // ring takes its own copy and owns it from here.
        const owned = try self.allocator.dupe(u8, name);

        // The reference `instance` carries is the caller's, taken before the
        // ring's lock; on success the ring owns it from here.
        self.nodes[idx] = NodeInfo{
            .name = owned,
            .weight = weight,
            .vnodes = vnodes,
            .instance = instance,
        };
        self.node_count += 1;
        return idx;
    }

    /// Take `name` out of the ring. The answer says whether it was there and
    /// hands back the instance reference the node owned, for the caller to drop
    /// once the ring's lock is released: dropping a last reference runs a
    /// finalizer, which is Python and must not run under a native lock.
    fn removeNode(self: *HashRing, name: []const u8) Removed {
        var found_idx: ?u16 = null;
        for (self.nodes[0..self.node_count], 0..) |node, i| {
            if (std.mem.eql(u8, node.name, name)) {
                // checked: the loop runs over nodes[0..node_count], and node_count is bounded by MAX_NODES,
                // which is what the u16 index holds.
                found_idx = @intCast(i);
                break;
            }
        }
        if (found_idx == null) return .{ .found = false, .instance = null };
        const idx = found_idx.?;

        const instance = self.nodes[idx].instance;
        // The name's storage goes back the moment the node does. This is the
        // half a bump pointer cannot do, and its absence is what made ordinary
        // add/remove churn overflow the ring.
        self.allocator.free(self.nodes[idx].name);

        if (idx < self.node_count - 1) {
            for (idx..self.node_count - 1) |i| {
                self.nodes[i] = self.nodes[i + 1];
            }
        }
        self.node_count -= 1;
        return .{ .found = true, .instance = instance };
    }

    // --- Ring building ---

    fn buildRing(self: *HashRing) !void {
        if (self.node_count == 0) {
            self.point_count = 0;
            return;
        }

        // Calculate total points
        var weight_sum: u32 = 0;
        for (self.nodes[0..self.node_count]) |node| weight_sum += node.weight;
        if (weight_sum == 0) weight_sum = 1;

        // Counted in u64 and refused against MAX_POINTS before anything is cast
        // down. vnodes, node_count and weight are three caller-chosen numbers
        // multiplied together; at their declared widths the product passes a
        // u32 by three orders of magnitude, and a wrapped total is an array
        // shorter than the loop that fills it.
        var total_wide: u64 = 0;
        for (self.nodes[0..self.node_count]) |node| {
            total_wide += pointsFor(node, self.node_count, weight_sum) * self.replicas;
        }
        if (total_wide > MAX_POINTS) return error.TooManyPoints;
        // checked: the line above refuses anything past MAX_POINTS, which is far inside a u32.
        const total_points: u32 = @intCast(total_wide);

        // Free old allocations
        if (self.hashes_heap) |old| self.allocator.free(old);
        if (self.indices_heap) |old| self.allocator.free(old);

        // Allocate split arrays
        const hash_buf = try self.allocator.alloc(u32, total_points);
        const idx_buf = try self.allocator.alloc(u16, total_points);
        self.hashes_heap = hash_buf;
        self.indices_heap = idx_buf;

        // Generate all points
        var pos: u32 = 0;
        // bounded: RING_KEY_MAX_LEN is one formatted ring key at its widest - a name addNode
        // refuses above MAX_NODE_NAME_LEN, one separator byte and a u32's U32_MAX_DIGITS
        // decimal digits - and formatKey refuses rather than writing past it.
        var name_buf: [RING_KEY_MAX_LEN]u8 = undefined;
        for (self.nodes[0..self.node_count], 0..) |node, node_idx| {
            const node_name = node.name;
            const ks = pointsFor(node, self.node_count, weight_sum);

            var w: u32 = 0;
            // checked: ks summed over every node is at most MAX_POINTS, refused above, so each
            // node's own share is inside a u32 and the replica index below fits one too.
            const ks_here: u32 = @intCast(ks);
            while (w < ks_here) : (w += 1) {
                const key = try formatKey(&name_buf, node_name, w);
                // bounded: exactly the sixteen bytes an MD5 digest occupies.
                var digest: [16]u8 = undefined;
                Md5.hash(key, &digest, .{});

                // Extract the ketama points from the 16-byte MD5 digest.
                // Use @as + shifts (compiler optimizes to single load on LE architectures)
                var r: u8 = 0;
                // bounded: hashring_new refuses a replica count above MD5_KETAMA_REPLICAS, and
                // that many points of KETAMA_POINT_BYTES each is exactly the digest.
                while (r < self.replicas and pos < total_points) : (r += 1) {
                    const rd: usize = @as(usize, r) * KETAMA_POINT_BYTES;
                    const h: u32 = @as(u32, digest[3 + rd]) << 24 |
                        @as(u32, digest[2 + rd]) << 16 |
                        @as(u32, digest[1 + rd]) << 8 |
                        @as(u32, digest[0 + rd]);

                    hash_buf[pos] = h;
                    // checked: node_idx indexes nodes[0..node_count] and node_count is bounded by MAX_NODES,
                    // which is what this index array's element type holds.
                    idx_buf[pos] = @intCast(node_idx);
                    pos += 1;
                }
            }
        }

        self.point_count = pos;
        self.hashes = hash_buf[0..pos];
        self.node_indices = idx_buf[0..pos];

        // Co-sort: sort hashes and permute node_indices in parallel
        coSort(self.hashes, self.node_indices);
    }

    // --- Lookup (THE hot path) ---

    fn getNodeIndex(self: *const HashRing, key_hash: u32) ?u16 {
        const count = self.point_count;
        if (count == 0) return null;

        // SIMD linear scan for small rings (≤64 points)
        // 8 hashes fit in a 256-bit vector — scan in chunks
        if (count <= 64) {
            return self.simdScan(key_hash);
        }

        // Binary search with prefetch for large rings
        return self.binarySearch(key_hash);
    }

    fn simdScan(self: *const HashRing, key_hash: u32) ?u16 {
        const count = self.point_count;
        const hashes_ptr = self.hashes.ptr;
        const splat: @Vector(8, u32) = @splat(key_hash);

        var i: u32 = 0;
        while (i + 8 <= count) : (i += 8) {
            const chunk: @Vector(8, u32) = hashes_ptr[i..][0..8].*;
            // Compare: which hashes >= key_hash?
            const ge = chunk >= splat;
            // Find first true (ge bit set)
            const mask: u8 = @bitCast(ge);
            if (mask != 0) {
                const first_set = @ctz(mask);
                return self.node_indices[i + first_set];
            }
        }
        // Remainder
        while (i < count) : (i += 1) {
            if (hashes_ptr[i] >= key_hash) {
                return self.node_indices[i];
            }
        }
        // Wrap around
        return self.node_indices[0];
    }

    fn binarySearch(self: *const HashRing, key_hash: u32) ?u16 {
        const count = self.point_count;
        var lo: u32 = 0;
        var hi: u32 = count;

        while (lo < hi) {
            const mid = lo + (hi - lo) / 2;
            // Prefetch next likely access points for binary search
            if (hi - lo > 16) {
                const next_lo = mid + 1 + (hi - mid - 1) / 2;
                const next_hi = lo + (mid - lo) / 2;
                if (next_lo < count) @prefetch(self.hashes.ptr + next_lo, .{ .rw = .read, .locality = 1 });
                if (next_hi < count) @prefetch(self.hashes.ptr + next_hi, .{ .rw = .read, .locality = 1 });
            }
            if (self.hashes[mid] < key_hash) {
                lo = mid + 1;
            } else {
                hi = mid;
            }
        }
        const idx = if (lo < count) lo else 0;
        return self.node_indices[idx];
    }

    fn getNodeName(self: *const HashRing, key_hash: u32) ?[]const u8 {
        const node_idx = self.getNodeIndex(key_hash) orelse return null;
        const node = &self.nodes[node_idx];
        return node.name;
    }

    fn getNodeInstance(self: *const HashRing, key_hash: u32) ?*c.PyObject {
        const node_idx = self.getNodeIndex(key_hash) orelse return null;
        return self.nodes[node_idx].instance;
    }

    // --- Hash key ---

    fn hashKey(key: []const u8) u32 {
        // bounded: exactly the sixteen bytes an MD5 digest occupies.
        var digest: [16]u8 = undefined;
        Md5.hash(key, &digest, .{});
        return @as(u32, digest[3]) << 24 |
            @as(u32, digest[2]) << 16 |
            @as(u32, digest[1]) << 8 |
            @as(u32, digest[0]);
    }
};

// ---------------------------------------------------------------------------
// Co-sort: sort hashes[] and permute node_indices[] in parallel
// Uses insertion sort for small N, std sort for large
// ---------------------------------------------------------------------------

fn coSort(hashes: []u32, indices: []u16) void {
    const n = hashes.len;
    if (n <= 1) return;

    if (n <= 64) {
        // Insertion sort for small arrays (cache-friendly, low overhead)
        var i: usize = 1;
        while (i < n) : (i += 1) {
            const kh = hashes[i];
            const ki = indices[i];
            var j: usize = i;
            while (j > 0 and hashes[j - 1] > kh) : (j -= 1) {
                hashes[j] = hashes[j - 1];
                indices[j] = indices[j - 1];
            }
            hashes[j] = kh;
            indices[j] = ki;
        }
        return;
    }

    // For large arrays: build permutation index, sort, apply
    // Use std.mem.sort on a paired struct view
    const PairContext = struct {
        h: []u32,
        idx: []u16,
    };
    _ = PairContext;

    // Pack into sortable pairs, sort, unpack
    // (Direct in-place co-sort using temp buffer)
    const allocator = std.heap.c_allocator;
    const tmp_h = allocator.alloc(u32, n) catch {
        // Fallback: simple insertion sort
        var i: usize = 1;
        while (i < n) : (i += 1) {
            const kh = hashes[i];
            const ki = indices[i];
            var j: usize = i;
            while (j > 0 and hashes[j - 1] > kh) : (j -= 1) {
                hashes[j] = hashes[j - 1];
                indices[j] = indices[j - 1];
            }
            hashes[j] = kh;
            indices[j] = ki;
        }
        return;
    };
    defer allocator.free(tmp_h);
    const tmp_i = allocator.alloc(u16, n) catch return;
    defer allocator.free(tmp_i);

    // Build index array
    const perm = allocator.alloc(u32, n) catch return;
    defer allocator.free(perm);
    for (perm, 0..) |*p, idx| p.* = @intCast(idx);

    // Sort perm by hashes[perm[i]]
    const SortCtx = struct {
        h: []const u32,
        fn lessThan(ctx: @This(), a: u32, b: u32) bool {
            return ctx.h[a] < ctx.h[b];
        }
    };
    std.mem.sort(u32, perm, SortCtx{ .h = hashes }, SortCtx.lessThan);

    // Apply permutation
    for (perm, 0..) |p, i| {
        tmp_h[i] = hashes[p];
        tmp_i[i] = indices[p];
    }
    @memcpy(hashes, tmp_h);
    @memcpy(indices, tmp_i);
}

/// How many ring positions one node earns, in u64.
///
/// Three caller-chosen numbers multiplied together — the node's virtual-node
/// count, the ring's node count and the node's weight — so the product is
/// computed at a width none of them can pass and the ceiling is applied to the
/// SUM by the caller.
fn pointsFor(node: NodeInfo, node_count: u16, weight_sum: u32) u64 {
    return (@as(u64, node.vnodes) * @as(u64, node_count) * @as(u64, node.weight)) /
        @as(u64, weight_sum);
}

/// The ketama ring key for one replica of one node: `<name>-<index>`.
///
/// Written through `bounds.Builder`, so a name and index that do not fit the
/// caller's buffer are REFUSED. A truncated ring key is not a shorter key, it
/// is a DIFFERENT one — it hashes somewhere else, and every key the ring routes
/// through that point goes to a node nobody chose.
fn formatKey(buf: []u8, name: []const u8, w: u32) py.bounds.BoundError![]const u8 {
    var out = py.bounds.Builder.init(buf);
    try out.append(name);
    try out.appendByte('-');
    // bounded: U32_MAX_DIGITS is the widest a u32 is written in decimal, and formatU32
    // terminates when the value reaches zero.
    var digits: [U32_MAX_DIGITS]u8 = undefined;
    const num_len = formatU32(&digits, w);
    try out.append(digits[0..num_len]);
    return out.written();
}

fn formatU32(buf: []u8, val: u32) usize {
    if (val == 0) {
        buf[0] = '0';
        return 1;
    }
    var v = val;
    var len: usize = 0;
    // bounded: a u32 in decimal is at most ten digits, and the loop below terminates when the
    // value reaches zero.
    var tmp: [10]u8 = undefined;
    while (v > 0) {
        // checked: a remainder modulo ten plus '0' is in '0'..'9', inside a u8.
        tmp[len] = @intCast(v % 10 + '0');
        v /= 10;
        len += 1;
    }
    for (0..len) |i| buf[i] = tmp[len - 1 - i];
    return len;
}

// ---------------------------------------------------------------------------
// Global ring storage
// ---------------------------------------------------------------------------

const MAX_RINGS = 64;
var rings: [MAX_RINGS]?*HashRing = @splat(null);
var ring_mutex: py.Mutex = .{};

fn allocRing(replicas: u8, vnodes: u16) ?usize {
    ring_mutex.lock();
    defer ring_mutex.unlock();
    for (&rings, 0..) |*slot, i| {
        if (slot.* == null) {
            const allocator = std.heap.c_allocator;
            const ring = allocator.create(HashRing) catch return null;
            ring.* = HashRing.init(allocator, replicas, vnodes);
            slot.* = ring;
            return i;
        }
    }
    return null;
}

fn getRing(handle: usize) ?*HashRing {
    if (handle >= MAX_RINGS) return null;
    return rings[handle];
}

/// Release the ring behind `handle`. False when the handle names none, which
/// the FFI turns into the platform's invalid-handle refusal.
///
/// The slot is emptied under `ring_mutex` and the ring torn down after it is
/// released: the teardown drops the node instances' references, and a last
/// reference runs a finalizer — Python, which must not run under a native lock
/// an attached thread could be waiting on.
fn freeRing(handle: usize) bool {
    if (handle >= MAX_RINGS) return false;
    const ring = blk: {
        ring_mutex.lock();
        defer ring_mutex.unlock();
        const r = rings[handle] orelse return false;
        rings[handle] = null;
        break :blk r;
    };
    // bounded: a ring holds at most MAX_NODES nodes (addNode refuses past it), so this is the
    // same compile-time size as the ring's own node array.
    var instances: [MAX_NODES]?*c.PyObject = undefined;
    const n = ring.node_count;
    for (ring.nodes[0..n], 0..) |node, i| instances[i] = node.instance;
    ring.deinit();
    ring.allocator.destroy(ring);
    for (instances[0..n]) |inst| {
        if (inst) |o| c.Py_DECREF(o);
    }
    return true;
}

// ---------------------------------------------------------------------------
// Python C API bridge
// ---------------------------------------------------------------------------

pub fn hashring_new(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var replicas: c_int = DEFAULT_REPLICAS;
    var vnodes: c_int = DEFAULT_VNODES;
    if (c.PyArg_ParseTuple(args, "|ii", &replicas, &vnodes) == 0) return null;

    // Both numbers are refused HERE, where they arrive, rather than at the cast
    // two lines down that would wrap them or the digest index that would read
    // past its array.
    if (replicas < 1 or replicas > MD5_KETAMA_REPLICAS) {
        py.setValueError(
            "hashring_new: {d} replicas is outside 1..{d}; a ketama point is " ++
                "{d} bytes of one MD5 digest, so that many is all a digest holds",
            .{ replicas, MD5_KETAMA_REPLICAS, KETAMA_POINT_BYTES },
        );
        return null;
    }
    if (vnodes < 1 or vnodes > MAX_VNODES) {
        py.setValueError(
            "hashring_new: {d} virtual nodes is outside 1..{d}",
            .{ vnodes, MAX_VNODES },
        );
        return null;
    }

    // checked: the two refusals above leave replicas in 1..MD5_KETAMA_REPLICAS and vnodes in
    // 1..MAX_VNODES, which are a u8 and a u16.
    const handle = allocRing(@intCast(replicas), @intCast(vnodes)) orelse {
        c.PyErr_SetString(c.PyExc_RuntimeError, "Too many hash rings");
        return null;
    };
    return c.PyLong_FromLong(@intCast(handle));
}

pub fn hashring_free(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;
    // Freeing is not exempt from the handle rule: a free that accepted anything
    // made a double-free and a typo'd handle both look like success, and left
    // the ring the caller meant to release alive with nobody holding it.
    if (!freeRing(@intCast(handle))) {
        py.setInvalidHandle("hashring", handle);
        return null;
    }
    return py.pyNone();
}

pub fn hashring_add_node(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = 0;
    var weight: c_int = 1;
    var vnodes: c_int = 0;
    var instance: ?*c.PyObject = null;

    if (c.PyArg_ParseTuple(args, "ls#|iiO", &handle, &name_ptr, &name_len, &weight, &vnodes, &instance) == 0) return null;

    const ring = getRing(@intCast(handle)) orelse {
        py.setInvalidHandle("hashring", handle);
        return null;
    };

    if (weight < 0 or weight > MAX_WEIGHT) {
        py.setValueError(
            "hashring_add_node: a weight of {d} is outside 0..{d}",
            .{ weight, MAX_WEIGHT },
        );
        return null;
    }
    if (vnodes < 0 or vnodes > MAX_VNODES) {
        py.setValueError(
            "hashring_add_node: {d} virtual nodes is outside 0..{d} (0 means the ring's default)",
            .{ vnodes, MAX_VNODES },
        );
        return null;
    }

    // checked: the refusal above leaves vnodes in 0..MAX_VNODES, which is a u16.
    const actual_vnodes: u16 = if (vnodes > 0) @intCast(vnodes) else ring.default_vnodes;
    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const name = name_ptr[0..@intCast(name_len)];

    // The ring's reference to the instance is taken BEFORE its lock, so nothing
    // Python-facing happens while the lock is held; a refused add drops it
    // again after the lock is released. The refusal is decided under the lock
    // and raised after it, for the same reason: raising allocates, and an
    // allocation can stop at a safe point for a stop-the-world pause.
    if (instance) |inst| c.Py_INCREF(inst);
    const refused: ?AddNodeError = blk: {
        ring.lock.lock();
        defer ring.lock.unlock();
        // checked: the refusal above leaves weight in 0..MAX_WEIGHT, which is a u16.
        _ = ring.addNode(name, @intCast(weight), actual_vnodes, instance) catch |err| break :blk err;
        break :blk null;
    };
    if (refused) |err| {
        if (instance) |inst| c.Py_DECREF(inst);
        switch (err) {
            error.TooManyNodes => py.setError(
                "hashring_add_node: the ring already holds {d} nodes, which is the limit",
                .{MAX_NODES},
            ),
            error.NameTooLong => py.setError(
                "hashring_add_node: a node name of {d} bytes exceeds the {d}-byte limit",
                .{ name.len, MAX_NODE_NAME_LEN },
            ),
            error.OutOfMemory => py.setError(
                "hashring_add_node: out of memory storing a {d}-byte node name",
                .{name.len},
            ),
        }
        return null;
    }

    return py.pyNone();
}

pub fn hashring_remove_node(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "ls#", &handle, &name_ptr, &name_len) == 0) return null;

    const ring = getRing(@intCast(handle)) orelse {
        py.setInvalidHandle("hashring", handle);
        return null;
    };

    // Decided under the lock, answered after it: the removed node's instance
    // reference is dropped, and any refusal raised, with no native lock held.
    var rebuilt = true;
    const removed = blk: {
        ring.lock.lock();
        defer ring.lock.unlock();
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
        const r = ring.removeNode(name_ptr[0..@intCast(name_len)]);
        if (r.found) ring.buildRing() catch {
            rebuilt = false;
        };
        break :blk r;
    };
    if (removed.instance) |inst| c.Py_DECREF(inst);
    if (!rebuilt) {
        c.PyErr_SetString(c.PyExc_RuntimeError, "Failed to rebuild ring");
        return null;
    }

    return c.PyBool_FromLong(if (removed.found) 1 else 0);
}

pub fn hashring_build(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;

    const ring = getRing(@intCast(handle)) orelse {
        py.setInvalidHandle("hashring", handle);
        return null;
    };

    const points: ?u32 = blk: {
        ring.lock.lock();
        defer ring.lock.unlock();
        ring.buildRing() catch break :blk null;
        break :blk ring.point_count;
    };
    const count = points orelse {
        c.PyErr_SetString(c.PyExc_RuntimeError, "Failed to build ring");
        return null;
    };

    return c.PyLong_FromLong(@intCast(count));
}

pub fn hashring_get_node(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    var key_ptr: [*c]const u8 = undefined;
    var key_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "ls#", &handle, &key_ptr, &key_len) == 0) return null;

    const ring = getRing(@intCast(handle)) orelse {
        py.setInvalidHandle("hashring", handle);
        return null;
    };

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const key_hash = HashRing.hashKey(key_ptr[0..@intCast(key_len)]);

    // Read lock spans the lookup AND the copy out of the node's name, so a
    // concurrent removeNode/buildRing can't shift or free the bytes mid-read.
    // The copy is native, into this frame; the string is built after the lock
    // is released, because building it allocates and an allocation can stop at
    // a safe point for a stop-the-world pause.
    // bounded: addNode refuses a name past MAX_NODE_NAME_LEN, so every name the ring holds fits.
    var name_buf: [MAX_NODE_NAME_LEN]u8 = undefined;
    const copied: ?usize = blk: {
        ring.lock.lockShared();
        defer ring.lock.unlockShared();
        const name = ring.getNodeName(key_hash) orelse break :blk null;
        // bounded: a name the ring holds passed addNode's MAX_NODE_NAME_LEN refusal, the
        // buffer's size.
        @memcpy(name_buf[0..name.len], name);
        break :blk name.len;
    };
    const n = copied orelse return py.pyNone();
    // checked: n is a node name's length, at most MAX_NODE_NAME_LEN.
    return c.PyUnicode_FromStringAndSize(&name_buf, @intCast(n));
}

pub fn hashring_get_node_instance(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    var key_ptr: [*c]const u8 = undefined;
    var key_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "ls#", &handle, &key_ptr, &key_len) == 0) return null;

    const ring = getRing(@intCast(handle)) orelse {
        py.setInvalidHandle("hashring", handle);
        return null;
    };

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const key_hash = HashRing.hashKey(key_ptr[0..@intCast(key_len)]);

    // Read lock spans the lookup AND the Py_INCREF so a concurrent removeNode
    // can't Py_DECREF the instance to zero between our read and our incref.
    // An incref runs nothing and cannot stop at a safe point, so it is the one
    // Python-object operation that belongs under the lock.
    const instance: ?*c.PyObject = blk: {
        ring.lock.lockShared();
        defer ring.lock.unlockShared();
        const inst = ring.getNodeInstance(key_hash) orelse break :blk null;
        c.Py_INCREF(inst);
        break :blk inst;
    };
    return instance orelse py.pyNone();
}

/// What `hashring_get_stats` reads from a ring, copied out under its read lock.
/// Heap-allocated per call (about 70 KB): the stats are an operator surface,
/// not a per-request one.
const StatsSnapshot = struct {
    node_count: u16,
    point_count: u32,
    replicas: u8,
    default_vnodes: u16,
    // bounded: one counter per ring node, and every index that reaches it is a node index the
    // ring itself assigned - which addNode caps at MAX_NODES.
    counts: [MAX_NODES]u32,
    // bounded: one name per ring node (addNode caps the count at MAX_NODES), each at most
    // MAX_NODE_NAME_LEN bytes (addNode refuses a longer one).
    names: [MAX_NODES][MAX_NODE_NAME_LEN]u8,
    // bounded: one length per ring node, the same MAX_NODES cap.
    name_lens: [MAX_NODES]u8,
};

pub fn hashring_get_stats(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = 0;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;

    const ring = getRing(@intCast(handle)) orelse {
        py.setInvalidHandle("hashring", handle);
        return null;
    };

    // Read lock: get_stats reads node_indices[]/nodes[]/point_count, which a
    // concurrent add_node/remove_node/build mutates and frees. Everything the
    // answer needs is copied out natively under it and the Python objects are
    // built after it is released: building them allocates, and an allocation
    // can stop at a safe point for a stop-the-world pause.
    const snap = std.heap.c_allocator.create(StatsSnapshot) catch {
        py.setError("hashring_get_stats: out of memory taking a snapshot", .{});
        return null;
    };
    defer std.heap.c_allocator.destroy(snap);
    {
        ring.lock.lockShared();
        defer ring.lock.unlockShared();
        snap.node_count = ring.node_count;
        snap.point_count = ring.point_count;
        snap.replicas = ring.replicas;
        snap.default_vnodes = ring.default_vnodes;
        snap.counts = @splat(0);
        for (ring.node_indices[0..ring.point_count]) |idx| snap.counts[idx] += 1;
        for (ring.nodes[0..ring.node_count], 0..) |node, i| {
            @memcpy(snap.names[i][0..node.name.len], node.name);
            // checked: addNode refuses a name past MAX_NODE_NAME_LEN (63), which is a u8.
            snap.name_lens[i] = @intCast(node.name.len);
        }
    }

    const dict = c.PyDict_New() orelse return null;

    // PyDict_SetItem takes its own reference: each new int goes through
    // dictSetStringOwned, which drops ours.
    if (!py.dictSetStringOwned(dict, "node_count", c.PyLong_FromLong(@intCast(snap.node_count))) or
        !py.dictSetStringOwned(dict, "point_count", c.PyLong_FromLong(@intCast(snap.point_count))) or
        !py.dictSetStringOwned(dict, "replicas", c.PyLong_FromLong(@intCast(snap.replicas))) or
        !py.dictSetStringOwned(dict, "default_vnodes", c.PyLong_FromLong(@intCast(snap.default_vnodes))))
    {
        c.Py_DECREF(dict);
        return null;
    }

    const dist = c.PyDict_New() orelse return dict;
    for (0..snap.node_count) |i| {
        const name = c.PyUnicode_FromStringAndSize(&snap.names[i], @intCast(snap.name_lens[i])) orelse continue;
        _ = py.dictSetOwned(dist, name, c.PyLong_FromLong(@intCast(snap.counts[i])));
        c.Py_DECREF(name);
    }
    _ = py.dictSetCStr(dict, "distribution", dist);
    c.Py_DECREF(dist);

    return dict;
}

pub fn hashring_hash_key(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var key_ptr: [*c]const u8 = undefined;
    var key_len: c.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "s#", &key_ptr, &key_len) == 0) return null;
    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const h = HashRing.hashKey(key_ptr[0..@intCast(key_len)]);
    return c.PyLong_FromUnsignedLong(h);
}
