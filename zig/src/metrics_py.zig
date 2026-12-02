// Runtime-dynamic metric registry for Python FFI.
//
// The existing `zig/src/metrics/` module uses comptime-generic types
// (`Counter(u32)`, `CounterVec(u64, struct { method: []const u8 })`)
// which is perfect for Zig callers that know their metric types at
// compile time — but Python is a runtime caller and can't interact
// with comptime-generic types directly.
//
// This module provides a parallel runtime-dynamic registry:
//
//   - `DynCounter` / `DynGauge` / `DynHistogram` / `DynCounterVec` /
//     `DynHistogramVec` — each holds atomics + a preamble string
//   - A global registry: a fixed, pointer-stable slot array of atomic
//     `*MetricEntry` published by an atomic count, indexed by u32 handle
//   - Python calls pass handles (indices) to inc/observe/set
//   - Hot path is atomic RMW only — zero locks after registration
//   - Registration takes a mutex but happens once at process startup
//
// Design notes:
//
//   - Counters and histogram buckets use u64 atomics (monotonic RMW)
//   - Gauges use i64 (can go up and down) plus a separate f64 store
//     for floating-point values
//   - Histogram sum uses a CAS loop on the bits of f64 (no native f64
//     atomic RMW in std.atomic, but load+CAS is correct and fast
//     enough for the histogram observe path)
//   - Labels in Vec variants are joined into a single string key for
//     the hash map, wrapped in a fine-grained RwLock for the per-metric
//     map but NEVER the global registry
//   - Prometheus text output streams to an std.Io.Writer, one counter
//     at a time; no intermediate list-of-strings allocation
//
// No protobuf. No OTLP. Everything is Prometheus text or Python tuples
// returned by `_metric_registry_snapshot()` for in-memory test sinks.

const std = @import("std");
pub const py = @import("py.zig");
const c = py.c;
const pynames = @import("names.zig");

// Debug tracing for metric registry operations.
// Enabled in Debug builds, compiled out in Release. Matches the
// pattern used by zig/src/db.zig so the whole native extension
// shares a single tracing discipline — no ad-hoc stderr prints.
const TRACE = @import("builtin").optimize == .debug;

fn trace(comptime fmt: []const u8, args: anytype) void {
    if (TRACE) {
        std.debug.print("[METRIC] " ++ fmt ++ "\n", args);
    }
}

// ── Global state ────────────────────────────────────────────────────────────

const MetricKind = enum(u8) {
    counter = 0,
    gauge = 1,
    histogram = 2,
    counter_vec = 3,
    histogram_vec = 4,
    gauge_vec = 5,
};

pub const MetricEntry = struct {
    kind: MetricKind,
    name: []const u8, // owned, lives for process lifetime
    help: []const u8, // owned, may be empty
    impl: *anyopaque, // points to one of Dyn{Counter,Gauge,...}
};

// Registry storage — a FIXED, pointer-stable slot array + atomic publish.
// This mirrors the lock-free query registry in db.zig so the read path
// (getEntry, on EVERY counter/gauge/histogram inc) is a pair of atomic
// loads with zero locking, and concurrent registration is race-free.
//
// Invariants (see db.zig "Lock-free query registry"):
//   * The slot array never reallocates → indexing is race-free; a slot is
//     only reachable after registerEntry publishes the new count.
//   * Registration serializes on `_registry_mutex` (cold — process startup).
//     It writes the slot (release) BEFORE publishing the incremented count
//     (release). A reader loads count (acquire) — which gates every use —
//     then the slot (acquire); the acquire/release pairing guarantees a
//     reader that observes handle < count also observes the fully-written
//     MetricEntry pointer (never a half-published slot).
//   * MetricEntry values are heap-allocated and never freed, so an entry
//     pointer, once published, stays valid for process lifetime.
const MAX_METRICS: usize = 4096;
// bounded: MAX_METRICS entries; registration refuses past that count rather than growing this
// table, and every read goes through getEntry, which checks the index against the published
// count.
var _registry: [MAX_METRICS]std.atomic.Value(?*MetricEntry) =
    @splat(std.atomic.Value(?*MetricEntry).init(null));
var _registry_count: std.atomic.Value(u32) = std.atomic.Value(u32).init(0);
var _registry_mutex: py.Mutex = .{};

// Use the C allocator (malloc/free) for metric storage. Page
// allocator calls `mmap` for every small allocation which is ~1μs
// per call — unacceptable for labeled-metric lookup paths where we
// build a joined key per inc(). Malloc is ~20ns for small sizes.
// Metrics live for process lifetime, so we never call free on the
// registry itself, but the Vec label map needs dynamic allocation
// for new slot inserts + key buffers.
const _alloc = std.heap.c_allocator;

// ── Sharded counting cells (mechanical sympathy for hot counters) ───────────
//
// A single atomic counter bumped by every worker on every request is one
// cache line ping-ponging between every core that serves traffic: at ~580k
// responses/sec across 64 workers that is >1M contended RMWs per second on
// one line — the same pattern whose removal from the in-flight gauge was the
// dominant threaded-mode win. The distributed shape: each THREAD claims one
// fixed cache-line-isolated cell (round-robin at first touch, one threadlocal
// read afterwards); `add()` RMWs only the caller's own cell (atomic because
// round-robin can map two threads to one cell once thread count exceeds
// COUNT_CELLS — uncontended-exclusive in the common case, which is the whole
// point); `total()` gathers the sum and runs only on scrape/stats reads
// (~1/sec). Scatter on write, gather on read.

const CACHE_LINE = 64;
// Power of two (cheap masking) and >= the worker counts that matter: with the
// 512-worker auto ceiling, at most 4 threads share a cell. 8 KiB per counter.
const COUNT_CELLS = 128;

const PaddedCell = struct {
    v: std.atomic.Value(u64) align(CACHE_LINE) = std.atomic.Value(u64).init(0),
};

comptime {
    // The padding IS the mechanism: one cell per cache line, no false sharing.
    if (@sizeOf(PaddedCell) != CACHE_LINE) @compileError("PaddedCell must be exactly one cache line");
}

const NO_CELL_SLOT: u32 = 0xFFFF_FFFF;
var _cell_seq = std.atomic.Value(u32).init(0);
threadlocal var _cell_slot: u32 = NO_CELL_SLOT;

inline fn cellSlot() u32 {
    if (_cell_slot == NO_CELL_SLOT) {
        _cell_slot = _cell_seq.fetchAdd(1, .monotonic) & (COUNT_CELLS - 1);
    }
    return _cell_slot;
}

pub const ShardedCount = struct {
    cells: [COUNT_CELLS]PaddedCell align(CACHE_LINE) =
        @splat(.{}),

    pub inline fn add(self: *ShardedCount, amount: u64) void {
        _ = self.cells[cellSlot()].v.fetchAdd(amount, .monotonic);
    }

    pub fn total(self: *const ShardedCount) u64 {
        var t: u64 = 0;
        for (&self.cells) |*cell| t += cell.v.load(.monotonic);
        return t;
    }

    /// Zero every cell. Stats-reset paths only; concurrent add()s during a
    /// reset land before or after it non-deterministically — identical
    /// semantics to resetting the old single shared atomic.
    pub fn reset(self: *ShardedCount) void {
        for (&self.cells) |*cell| cell.v.store(0, .monotonic);
    }
};

// ── DynCounter ──────────────────────────────────────────────────────────────

pub const DynCounter = struct {
    // Sharded interior (see ShardedCount above): inc() writes only the
    // calling thread's cache-line-isolated cell, read() gathers on scrape.
    // Every counter in the registry gets this shape — the hot always-on
    // server counters (responses_total, per-status-class, static hits) are
    // bumped by every worker on every response, and a single shared value
    // there is a guaranteed cross-core cache-line ping-pong.
    count: ShardedCount,

    pub fn init() !*DynCounter {
        const p = try _alloc.create(DynCounter);
        p.* = .{ .count = .{} };
        return p;
    }

    pub fn inc(self: *DynCounter, amount: u64) void {
        self.count.add(amount);
    }

    /// Gather the sharded cells into the counter's total. Public so a test (or
    /// any in-process reader) can assert on a counter through its own accessor
    /// instead of reaching past the sharded representation into the cells.
    pub fn read(self: *const DynCounter) u64 {
        return self.count.total();
    }
};

// ── DynGauge ────────────────────────────────────────────────────────────────

pub const DynGauge = struct {
    // A gauge is ONE cell, deliberately not sharded. Its contract is
    // last-writer-wins: `set(v)` makes the value v, whatever any other thread
    // added before it. Shards summed at scrape cannot keep that — a set would
    // have to zero every other thread's cell in the same instant — so a gauge
    // written from many threads at request rate is a shared cache line by
    // definition. None is: gauges are published by samplers once per drain
    // tick, or moved on a connection's open and close. A per-request
    // in-flight count belongs in per-thread cells reconciled into the gauge
    // periodically (server.zig `maybeReconcileInflightGauge`), or in a pair of
    // counters, never in `add()` per request.
    value: std.atomic.Value(i64),

    pub fn init() !*DynGauge {
        const p = try _alloc.create(DynGauge);
        p.* = .{ .value = std.atomic.Value(i64).init(0) };
        return p;
    }

    pub fn set(self: *DynGauge, v: i64) void {
        self.value.store(v, .monotonic);
    }

    pub fn add(self: *DynGauge, delta: i64) void {
        _ = self.value.fetchAdd(delta, .monotonic);
    }

    fn read(self: *const DynGauge) i64 {
        return self.value.load(.monotonic);
    }
};

// ── DynHistogram ────────────────────────────────────────────────────────────
//
// Prometheus-style histogram: fixed upper bounds, a count per bucket, a total
// count and a float sum. The storage is sharded the way `ShardedCount` is:
// each thread writes only its own shard — a run of cache lines holding
// `[count, sum bits, bucket 0 .. bucket n-1]` — and a scrape sums the shards.
//
// Why: an observation used to be three RMWs on lines every worker shares (the
// count, a CAS loop on the sum, the bucket), and at 24 threads that measured
// 4–5 % of the machine's control — the CAS loop retrying under contention on
// top of the ping-pong. A shard is exclusive to its thread in the common case,
// so the same three RMWs are uncontended; they stay atomic because two
// threads can share a slot once the thread count passes COUNT_CELLS.
//
// Shards are allocated on a thread's first observation, not up front: a
// histogram vector can hold thousands of series and each is touched by a few
// threads, so eager shards would cost COUNT_CELLS × buckets per series. The
// slot table is 1 KiB; a shard is `ceil((2 + buckets) / 8)` cache lines. A
// shard is published with a compare-and-swap and never freed — a thread's
// slot lives for the serve. If the allocation fails, the observation goes to
// the `fallback` shard every histogram carries from registration, so an
// observation is never lost to memory pressure.
//
// Ordering: an observation bumps its shard's count, then the sum, then — with
// release — its bucket. A scrape loads a shard's buckets with acquire and its
// count after them, so the count it prints is never below the buckets it
// printed, and the `+Inf` bucket (the count) stays at or above the last
// finite one, which is the invariant a Prometheus histogram must hold.

/// One cache line of shard words. The type carries the alignment, so a slice
/// of these is a shard that shares no line with any other allocation.
const HistLine = struct {
    w: [CACHE_LINE / 8]std.atomic.Value(u64) align(CACHE_LINE) =
        @splat(std.atomic.Value(u64).init(0)),
};

comptime {
    if (@sizeOf(HistLine) != CACHE_LINE) @compileError("HistLine must be exactly one cache line");
}

const HIST_COUNT = 0;
const HIST_SUM = 1;
const HIST_BUCKET0 = 2;

const Shard = [*]std.atomic.Value(u64);

pub const HistogramSnapshot = struct {
    count: u64,
    sum: f64,
};

const DynHistogram = struct {
    upper_bounds: []const f64, // lives for the process: owned, or the vector's
    words: usize, // 2 + upper_bounds.len
    fallback: Shard,
    shards: [COUNT_CELLS]std.atomic.Value(?Shard),

    fn lineCount(words: usize) usize {
        return (words + (CACHE_LINE / 8) - 1) / (CACHE_LINE / 8);
    }

    fn allocShard(words: usize) !Shard {
        const lines = try _alloc.alloc(HistLine, lineCount(words));
        for (lines) |*line| line.* = .{};
        return @ptrCast(&lines[0].w[0]);
    }

    fn freeShard(w: Shard, words: usize) void {
        const lines: [*]HistLine = @ptrCast(@alignCast(w));
        // checked: w came from allocShard(words) for this same histogram, whose word count is
        // fixed at registration, so this rebuilds exactly the slice that call allocated.
        _alloc.free(lines[0..lineCount(words)]);
    }

    /// A histogram over `bounds`, which must outlive it — the caller passes a
    /// copy it owns for the process (`initOwned`) or a vector's own bounds.
    fn init(bounds: []const f64) !*DynHistogram {
        const words = HIST_BUCKET0 + bounds.len;
        const p = try _alloc.create(DynHistogram);
        errdefer _alloc.destroy(p);
        p.* = .{
            .upper_bounds = bounds,
            .words = words,
            .fallback = try allocShard(words),
            .shards = @splat(std.atomic.Value(?Shard).init(null)),
        };
        return p;
    }

    fn initOwned(buckets: []const f64) !*DynHistogram {
        const owned_bounds = try _alloc.alloc(f64, buckets.len);
        errdefer _alloc.free(owned_bounds);
        @memcpy(owned_bounds, buckets);
        return init(owned_bounds);
    }

    /// Release a histogram no reader has seen (a failed insertion only).
    fn destroyUnpublished(self: *DynHistogram) void {
        for (&self.shards) |*slot| {
            if (slot.load(.monotonic)) |w| freeShard(w, self.words);
        }
        freeShard(self.fallback, self.words);
        _alloc.destroy(self);
    }

    inline fn ownShard(self: *DynHistogram) Shard {
        const slot = cellSlot();
        if (self.shards[slot].load(.acquire)) |mine| return mine;
        return self.claimShard(slot);
    }

    noinline fn claimShard(self: *DynHistogram, slot: u32) Shard {
        const fresh = allocShard(self.words) catch return self.fallback;
        if (self.shards[slot].cmpxchgStrong(null, fresh, .acq_rel, .acquire)) |winner| {
            // Another thread mapped to this slot published first; use its shard.
            freeShard(fresh, self.words);
            return winner.?;
        }
        return fresh;
    }

    fn observe(self: *DynHistogram, value: f64) void {
        const w = self.ownShard();
        _ = w[HIST_COUNT].fetchAdd(1, .monotonic);
        // CAS loop to add `value` to the sum stored as bits of f64. On a shard
        // only its own thread writes, it succeeds first time.
        var old_bits = w[HIST_SUM].load(.monotonic);
        while (true) {
            const old_f: f64 = @bitCast(old_bits);
            const new_bits: u64 = @bitCast(old_f + value);
            old_bits = w[HIST_SUM].cmpxchgWeak(old_bits, new_bits, .monotonic, .monotonic) orelse break;
        }
        // First bucket whose upper bound is >= value. Above every bound only
        // the count moves: the +Inf bucket is the count, derived at scrape.
        for (self.upper_bounds, 0..) |upper, idx| {
            if (value <= upper) {
                _ = w[HIST_BUCKET0 + idx].fetchAdd(1, .release);
                return;
            }
        }
    }

    fn addShard(w: Shard, nb: usize, buckets: []u64, total: *HistogramSnapshot) void {
        // Buckets before the count: see the ordering note above.
        for (0..nb) |i| buckets[i] += w[HIST_BUCKET0 + i].load(.acquire);
        total.count += w[HIST_COUNT].load(.monotonic);
        total.sum += @as(f64, @bitCast(w[HIST_SUM].load(.monotonic)));
    }

    /// Gather every shard: per-bucket (non-cumulative) counts into `buckets`,
    /// and the total count and sum. Scrape-time only.
    fn snapshot(self: *const DynHistogram, buckets: []u64) HistogramSnapshot {
        std.debug.assert(buckets.len == self.upper_bounds.len);
        @memset(buckets, 0);
        var total: HistogramSnapshot = .{ .count = 0, .sum = 0 };
        const nb = self.upper_bounds.len;
        for (&self.shards) |*slot| {
            if (slot.load(.acquire)) |w| addShard(w, nb, buckets, &total);
        }
        addShard(self.fallback, nb, buckets, &total);
        return total;
    }
};

// ── Labelled series map ─────────────────────────────────────────────────────
//
// Every vector (counter, gauge, histogram) resolves its joined label key to a
// series through one of these. The hit — an existing label set, which is every
// call after the first for a combination — takes NO lock and writes nothing
// shared: it loads the published table, probes it, and returns the series.
//
// Why: the map used to sit behind a reader/writer lock taken shared on every
// increment. A shared acquisition is still a write — the reader count lives in
// the lock — so every worker bumping any labelled metric wrote one line, and
// `CounterVec.inc_tuple` measured 5–6 % of the machine's control at 24
// threads, below even the single contended counter it was built to avoid.
//
// The shape is an insert-only open-addressing table: series are never removed
// (a vector never forgets a combination; the cap below bounds how many), so a
// probe that reaches an empty slot has proved the key absent. Writers — a new
// combination, rare after warm-up — serialize on `mutex`, fill a slot and
// publish it with release; a reader that misses re-checks under the mutex, so
// a reader holding a table from before a growth only ever takes the slow path,
// never a wrong answer. The table keeps load at or below one half and doubles
// by building a fresh one; the old tables are never freed, since a reader may
// still be probing one, and a doubling sequence leaves less garbage behind
// than the final table's own size. `order` is the insertion order, read by the
// scrape under the mutex so the exposition lists series as they appeared.

/// Most distinct label combinations one vector may hold.
///
/// A label vector allocates a key and a metric per combination and never
/// evicts, so an unbounded label is an unbounded allocator — and a label taken
/// from a request is attacker-chosen unless the call site interns it. This is
/// the backstop for the call site that forgets: past the cap, further
/// combinations are folded into one overflow series instead of allocating.
///
/// Sized well above any legitimate vector (methods x statuses is ~100) and far
/// below what makes an exposition unscrapeable.
const MAX_SERIES_PER_VEC: usize = 2048;

/// The label value every combination past the cap is folded into.
const OVERFLOW_KEY: []const u8 = "\x00__overflow__";

const MIN_SERIES_TABLE: usize = 16;

fn hashKey(key: []const u8) u64 {
    return std.hash.Wyhash.hash(0, key);
}

fn SeriesMap(comptime V: type) type {
    return struct {
        const Self = @This();

        pub const Entry = struct {
            hash: u64,
            key: []const u8, // owned, lives for the process
            metric: *V,
        };

        const Table = struct {
            mask: u64,
            slots: []std.atomic.Value(?*const Entry),
        };

        table: std.atomic.Value(?*const Table) = std.atomic.Value(?*const Table).init(null),
        count: std.atomic.Value(usize) = std.atomic.Value(usize).init(0),
        overflow: std.atomic.Value(?*V) = std.atomic.Value(?*V).init(null),
        mutex: py.Mutex = .{},
        order: std.ArrayList(*const Entry) = .empty,

        /// The series for `key` if it exists. Lock-free, writes nothing.
        pub fn find(self: *const Self, hash: u64, key: []const u8) ?*V {
            const table = self.table.load(.acquire) orelse return null;
            var i = hash & table.mask;
            while (true) : (i = (i + 1) & table.mask) {
                // checked: i is masked by table.mask, which is slots.len - 1 for a power-of-two length.
                const e = table.slots[@intCast(i)].load(.acquire) orelse return null;
                if (e.hash == hash and std.mem.eql(u8, e.key, key)) return e.metric;
            }
        }

        /// The series for `key`, created by `maker.make()` when absent — or,
        /// once the vector holds MAX_SERIES_PER_VEC combinations, the one
        /// overflow series every further combination is folded into.
        pub fn resolve(self: *Self, key: []const u8, maker: anytype) !*V {
            const hash = hashKey(key);
            if (self.find(hash, key)) |m| return m;
            if (self.count.load(.acquire) >= MAX_SERIES_PER_VEC) {
                if (self.overflow.load(.acquire)) |m| return m;
            }
            return self.insertSlow(hash, key, maker);
        }

        noinline fn insertSlow(self: *Self, hash: u64, key: []const u8, maker: anytype) !*V {
            self.mutex.lock();
            defer self.mutex.unlock();
            if (self.find(hash, key)) |m| return m;

            var ins_key = key;
            var ins_hash = hash;
            const at_cap = self.order.items.len >= MAX_SERIES_PER_VEC;
            if (at_cap) {
                if (self.overflow.load(.monotonic)) |m| return m;
                ins_key = OVERFLOW_KEY;
                ins_hash = hashKey(OVERFLOW_KEY);
            }

            const owned_key = try _alloc.dupe(u8, ins_key);
            errdefer _alloc.free(owned_key);
            const entry = try _alloc.create(Entry);
            errdefer _alloc.destroy(entry);
            const metric = try maker.make();
            errdefer maker.destroy(metric);
            entry.* = .{ .hash = ins_hash, .key = owned_key, .metric = metric };

            try self.order.append(_alloc, entry);
            errdefer _ = self.order.pop();
            const n = self.order.items.len;
            const current = self.table.load(.monotonic);
            if (current != null and n * 2 <= current.?.slots.len) {
                place(current.?, entry);
            } else {
                // Grow (or create): a fresh table holding every series, published
                // whole. The old one stays valid for readers still probing it.
                const cap = @max(MIN_SERIES_TABLE, try std.math.ceilPowerOfTwo(usize, n * 2));
                const slots = try _alloc.alloc(std.atomic.Value(?*const Entry), cap);
                errdefer _alloc.free(slots);
                for (slots) |*s| s.* = std.atomic.Value(?*const Entry).init(null);
                const fresh = try _alloc.create(Table);
                fresh.* = .{ .mask = cap - 1, .slots = slots };
                for (self.order.items) |e| place(fresh, e);
                self.table.store(fresh, .release);
            }
            self.count.store(n, .release);
            if (at_cap) self.overflow.store(metric, .release);
            return metric;
        }

        fn place(table: *const Table, entry: *const Entry) void {
            var i = entry.hash & table.mask;
            // checked: i is masked by table.mask, which is slots.len - 1 for a power-of-two length.
            while (table.slots[@intCast(i)].load(.monotonic) != null) : (i = (i + 1) & table.mask) {}
            // checked: as above.
            table.slots[@intCast(i)].store(entry, .release);
        }
    };
}

const CounterMaker = struct {
    fn make(_: CounterMaker) !*DynCounter {
        return DynCounter.init();
    }
    fn destroy(_: CounterMaker, m: *DynCounter) void {
        _alloc.destroy(m);
    }
};

const GaugeMaker = struct {
    fn make(_: GaugeMaker) !*DynGauge {
        return DynGauge.init();
    }
    fn destroy(_: GaugeMaker, m: *DynGauge) void {
        _alloc.destroy(m);
    }
};

const HistogramMaker = struct {
    bounds: []const f64,
    fn make(self: HistogramMaker) !*DynHistogram {
        return DynHistogram.init(self.bounds);
    }
    fn destroy(_: HistogramMaker, m: *DynHistogram) void {
        m.destroyUnpublished();
    }
};

/// Join label values into a single NUL-separated key, writing to the provided
/// buffer. Returns the used slice, or error.BufferTooSmall rather than a
/// prefix — a truncated key would make two different label combinations one
/// series, which is the metric equivalent of serving one caller's row to
/// another.
fn joinLabelsInto(values: []const []const u8, buf: []u8) ![]u8 {
    var pos: usize = 0;
    for (values) |v| {
        if (pos + v.len + 1 > buf.len) return error.BufferTooSmall;
        @memcpy(buf[pos .. pos + v.len], v);
        pos += v.len;
        buf[pos] = 0;
        pos += 1;
    }
    return buf[0..pos];
}

fn ownLabelNames(label_names: []const []const u8) ![][]const u8 {
    const owned_names = try _alloc.alloc([]const u8, label_names.len);
    for (label_names, 0..) |n, i| {
        owned_names[i] = try _alloc.dupe(u8, n);
    }
    return owned_names;
}

// ── DynCounterVec ───────────────────────────────────────────────────────────

const DynCounterVec = struct {
    label_names: [][]const u8, // owned
    series: SeriesMap(DynCounter),

    fn init(label_names: []const []const u8) !*DynCounterVec {
        const p = try _alloc.create(DynCounterVec);
        p.* = .{ .label_names = try ownLabelNames(label_names), .series = .{} };
        return p;
    }

    fn inc(self: *DynCounterVec, label_values: []const []const u8, amount: u64) !void {
        if (label_values.len != self.label_names.len) return error.LabelMismatch;
        // bounded: 256 bytes of joined label values, and joinLabelsInto returns
        // error.BufferTooSmall rather than writing a prefix.
        var stack_buf: [256]u8 = undefined;
        const key = try joinLabelsInto(label_values, &stack_buf);
        const counter = try self.series.resolve(key, CounterMaker{});
        counter.inc(amount);
    }

    /// Current count for one combination, or null when it was never incremented.
    ///
    /// The vector could be written and scraped but not READ back, so a test
    /// asserting that a labelled counter moved had to scrape the whole registry
    /// and parse the exposition text for the series it wanted — which meant
    /// every such test carried its own Prometheus parser, and one that got the
    /// label ORDER wrong found no series and read that as "never incremented"
    /// rather than as its own mistake. `DynGaugeVec` has had this read since it
    /// was added; this is the same read, on the same key.
    fn read(self: *DynCounterVec, label_values: []const []const u8) !?u64 {
        if (label_values.len != self.label_names.len) return error.LabelMismatch;
        // bounded: 256 bytes of joined label values, and joinLabelsInto returns
        // error.BufferTooSmall rather than writing a prefix.
        var stack_buf: [256]u8 = undefined;
        const key = try joinLabelsInto(label_values, &stack_buf);
        if (self.series.find(hashKey(key), key)) |counter| return counter.read();
        return null;
    }
};

// ── DynGaugeVec ─────────────────────────────────────────────────────────────

/// A gauge per label combination, written as one `# TYPE <name> gauge` line
/// followed by one labelled sample per combination.
///
/// The registry carried counter and histogram vectors from the start; a
/// dimension that needed a labelled *gauge* had to fold its value into the
/// metric name instead, because a gauge was written from its bare registered
/// name. That made `sum by (...)` impossible and produced a separate family
/// per dimension member. This is the same shape as `DynCounterVec` — the
/// joined NUL-separated key, the lock-free series map, the series cap with an
/// overflow fold — over `DynGauge` instead of `DynCounter`.
///
/// Only `set` is exposed: every gauge vector the platform ships is written by
/// a sampler that reads authoritative state and publishes it whole, so a
/// read-modify-write across the FFI would be a race with no caller.
const DynGaugeVec = struct {
    label_names: [][]const u8, // owned
    series: SeriesMap(DynGauge),

    fn init(label_names: []const []const u8) !*DynGaugeVec {
        const p = try _alloc.create(DynGaugeVec);
        p.* = .{ .label_names = try ownLabelNames(label_names), .series = .{} };
        return p;
    }

    fn set(self: *DynGaugeVec, label_values: []const []const u8, value: i64) !void {
        if (label_values.len != self.label_names.len) return error.LabelMismatch;
        // bounded: 256 bytes of joined label values, and joinLabelsInto returns
        // error.BufferTooSmall rather than writing a prefix.
        var stack_buf: [256]u8 = undefined;
        const key = try joinLabelsInto(label_values, &stack_buf);
        const gauge = try self.series.resolve(key, GaugeMaker{});
        gauge.set(value);
    }

    /// Current value for one combination, or null when it was never set.
    fn read(self: *DynGaugeVec, label_values: []const []const u8) !?i64 {
        if (label_values.len != self.label_names.len) return error.LabelMismatch;
        // bounded: 256 bytes of joined label values, and joinLabelsInto returns
        // error.BufferTooSmall rather than writing a prefix.
        var stack_buf: [256]u8 = undefined;
        const key = try joinLabelsInto(label_values, &stack_buf);
        if (self.series.find(hashKey(key), key)) |gauge| return gauge.read();
        return null;
    }
};

// ── DynHistogramVec ─────────────────────────────────────────────────────────

const DynHistogramVec = struct {
    label_names: [][]const u8, // owned
    upper_bounds: []const f64, // owned; every series observes against these
    series: SeriesMap(DynHistogram),

    fn init(label_names: []const []const u8, buckets: []const f64) !*DynHistogramVec {
        const p = try _alloc.create(DynHistogramVec);
        const owned_bounds = try _alloc.alloc(f64, buckets.len);
        @memcpy(owned_bounds, buckets);
        p.* = .{
            .label_names = try ownLabelNames(label_names),
            .upper_bounds = owned_bounds,
            .series = .{},
        };
        return p;
    }

    fn observe(self: *DynHistogramVec, label_values: []const []const u8, value: f64) !void {
        if (label_values.len != self.label_names.len) return error.LabelMismatch;
        // bounded: 256 bytes of joined label values, and joinLabelsInto returns
        // error.BufferTooSmall rather than writing a prefix.
        var stack_buf: [256]u8 = undefined;
        const key = try joinLabelsInto(label_values, &stack_buf);
        // The cap matters most here: a histogram combination costs a slot
        // table and shards as well as a key, so this is the vector that makes
        // an exposition unscrapeable first.
        const hist = try self.series.resolve(key, HistogramMaker{ .bounds = self.upper_bounds });
        hist.observe(value);
    }
};

// ── Registry helpers ────────────────────────────────────────────────────────

pub fn registerEntry(entry: *MetricEntry) !u32 {
    _registry_mutex.lock();
    defer _registry_mutex.unlock();
    const idx = _registry_count.load(.monotonic);
    if (idx >= MAX_METRICS) return error.RegistryFull;
    // Write the slot first, then publish the incremented count with a
    // release store — a reader that observes the new count (acquire) is
    // guaranteed to see this fully-written slot.
    _registry[idx].store(entry, .release);
    _registry_count.store(idx + 1, .release);
    return @intCast(idx);
}

/// Register one plain counter under `name`, or null if any step of the
/// registration could not be completed (metrics are observability, never a
/// reason to fail the caller). Name and help are copied, so literals are fine.
pub fn registerCounter(name: []const u8, help: []const u8) ?*DynCounter {
    const counter = DynCounter.init() catch return null;
    const entry = _alloc.create(MetricEntry) catch return null;
    entry.* = .{
        .kind = .counter,
        .name = _alloc.dupe(u8, name) catch return null,
        .help = _alloc.dupe(u8, help) catch return null,
        .impl = counter,
    };
    _ = registerEntry(entry) catch return null;
    return counter;
}

/// The gauge twin of `registerCounter`.
pub fn registerGauge(name: []const u8, help: []const u8) ?*DynGauge {
    const gauge = DynGauge.init() catch return null;
    const entry = _alloc.create(MetricEntry) catch return null;
    entry.* = .{
        .kind = .gauge,
        .name = _alloc.dupe(u8, name) catch return null,
        .help = _alloc.dupe(u8, help) catch return null,
        .impl = gauge,
    };
    _ = registerEntry(entry) catch return null;
    return gauge;
}

/// A registration that runs once, and that no caller can observe half done.
///
/// The shape it replaces claimed a flag by compare-and-swap and let every
/// thread that LOST the swap return at once. The winner was still allocating
/// and registering, so a loser went straight on to read the metric's pointer,
/// found it still null and dropped its count — and where the winner stored the
/// pointer with a plain write that the loser read plainly, that was a data race
/// as well as a lost count. Here a caller returns only once the registration
/// has finished: the first one runs it under the lock, any that arrive
/// meanwhile wait on the lock, and `done` is published with release after the
/// body has stored every pointer, so a caller that sees it set with acquire
/// sees every pointer the body wrote.
///
/// Once done, `run` is one acquire load and a branch. The body runs no Python
/// (it allocates and takes the registry's own lock), so the lock is never held
/// across a safe point; a waiter still lets go of its thread state while it
/// waits, as every lock a Python thread can block on does here. A body that
/// fails part-way still marks the registration done: what it could not
/// register stays null, which every reader already reads as "not counted".
///
/// The metric pointers themselves are published with `@atomicStore(.release)`
/// and read with `@atomicLoad(.acquire)` by every reader, whether or not that
/// reader called `run` first — a reader on a path that never registers (a scrape
/// helper, a thread that reached the bump before any registration) then sees
/// null or a fully built metric, never a torn or unordered pointer.
pub const Once = struct {
    done: std.atomic.Value(u8) = std.atomic.Value(u8).init(0),
    registering: py.Mutex = .{},

    pub inline fn run(self: *Once, comptime body: fn () void) void {
        if (self.done.load(.acquire) != 0) return;
        self.runSlow(body);
    }

    fn runSlow(self: *Once, comptime body: fn () void) void {
        self.registering.lockDetaching();
        defer self.registering.unlock();
        if (self.done.load(.monotonic) != 0) return;
        body();
        self.done.store(1, .release);
    }
};

fn getEntry(handle: u32) ?*MetricEntry {
    // Lock-free: load the published count (acquire), bounds-check the
    // handle against it, then load the pointer-stable slot (acquire).
    // The slot array never reallocates and entries never free, so this
    // is race-free without any lock — the hot path for every inc/observe.
    const count = _registry_count.load(.acquire);
    if (handle >= count) return null;
    return _registry[handle].load(.acquire);
}

/// The registry lookup as the FFI sees it: a caller-supplied SIGNED handle.
///
/// The FFI used to parse the handle as an unsigned int, so a caller passing -1
/// had it reinterpreted as 4294967295 before anything looked at it, and the
/// refusal named a number the caller had never written. It arrives signed now,
/// and anything outside the registry's index range — negative included — simply
/// names no entry.
fn entryFor(handle: i64) ?*MetricEntry {
    if (handle < 0 or handle > std.math.maxInt(u32)) return null;
    // checked: the line above refuses a handle that is negative or past maxInt(u32).
    return getEntry(@intCast(handle));
}

// ── Hot-write argument parsing (METH_FASTCALL) ──────────────────────────────
//
// The writes a request makes (`inc`, `set`, `add`, `observe`, and their vector
// forms) take their arguments straight from the vector call: no argument
// tuple is built and no format string is interpreted per call. Each helper
// converts exactly as the `PyArg_ParseTuple` code it replaces did — `l` is
// PyLong_AsLong, `L` PyLong_AsLongLong, `K` the unchecked
// PyLong_AsUnsignedLongLongMask, `d` PyFloat_AsDouble — so what a caller may
// pass, and the exception a wrong value raises, are unchanged.

inline fn argCount(comptime name: []const u8, nargs: c.Py_ssize_t, comptime want: c.Py_ssize_t) bool {
    if (nargs == want) return true;
    py.setTypeError(name ++ "() takes exactly {d} arguments ({d} given)", .{ want, nargs });
    return false;
}

inline fn argLong(obj: ?*c.PyObject) ?c_long {
    const v = c.PyLong_AsLong(obj);
    if (v == -1 and c.PyErr_Occurred() != null) return null;
    return v;
}

inline fn argLongLong(obj: ?*c.PyObject) ?c_longlong {
    const v = c.PyLong_AsLongLong(obj);
    if (v == -1 and c.PyErr_Occurred() != null) return null;
    return v;
}

inline fn argULongLongMask(obj: ?*c.PyObject) ?c_ulonglong {
    const v = c.PyLong_AsUnsignedLongLongMask(obj);
    if (v == std.math.maxInt(c_ulonglong) and c.PyErr_Occurred() != null) return null;
    return v;
}

inline fn argDouble(obj: ?*c.PyObject) ?f64 {
    const v = c.PyFloat_AsDouble(obj);
    if (v == -1.0 and c.PyErr_Occurred() != null) return null;
    return v;
}

// ── Python FFI — Counter ────────────────────────────────────────────────────

/// _metric_counter_register(name: str, help: str) -> int (handle)
pub fn py_metric_counter_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var help_ptr: [*c]const u8 = undefined;
    var help_len: c.Py_ssize_t = undefined;
    if (c.PyArg_ParseTuple(args, "s#s#", &name_ptr, &name_len, &help_ptr, &help_len) == 0) {
        return null;
    }
    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; a Py_ssize_t length is non-negative.
    const name_slice = name_ptr[0..@as(usize, @intCast(name_len))];
    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; a Py_ssize_t length is non-negative.
    const help_slice = help_ptr[0..@as(usize, @intCast(help_len))];

    const counter = DynCounter.init() catch {
        py.setError("metric_counter_register: out of memory", .{});
        return null;
    };
    const entry = _alloc.create(MetricEntry) catch {
        py.setError("metric_counter_register: out of memory", .{});
        return null;
    };
    entry.* = .{
        .kind = .counter,
        .name = _alloc.dupe(u8, name_slice) catch {
            py.setError("metric_counter_register: out of memory", .{});
            return null;
        },
        .help = _alloc.dupe(u8, help_slice) catch {
            py.setError("metric_counter_register: out of memory", .{});
            return null;
        },
        .impl = counter,
    };
    const handle = registerEntry(entry) catch {
        py.setError("metric_counter_register: registry append failed", .{});
        return null;
    };
    return c.PyLong_FromUnsignedLong(handle);
}

/// _metric_counter_inc(handle: int, amount: int) -> None
pub fn py_metric_counter_inc(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_counter_inc", nargs, 2)) return null;
    const handle = argLong(args[0]) orelse return null;
    const amount = argULongLongMask(args[1]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .counter) {
        py.setValueError("metric: handle {d} is not a counter", .{handle});
        return null;
    }
    const counter: *DynCounter = @ptrCast(@alignCast(entry.impl));
    counter.inc(amount);
    return py.pyNone();
}

/// _metric_counter_read(handle: int) -> int  (test helper)
pub fn py_metric_counter_read(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .counter) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const counter: *const DynCounter = @ptrCast(@alignCast(entry.impl));
    return c.PyLong_FromUnsignedLongLong(counter.read());
}

// ── Python FFI — Gauge ──────────────────────────────────────────────────────

/// _metric_gauge_register(name: str, help: str) -> int (handle)
pub fn py_metric_gauge_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var help_ptr: [*c]const u8 = undefined;
    var help_len: c.Py_ssize_t = undefined;
    if (c.PyArg_ParseTuple(args, "s#s#", &name_ptr, &name_len, &help_ptr, &help_len) == 0) {
        return null;
    }
    const gauge = DynGauge.init() catch {
        py.setError("gauge_register: oom", .{});
        return null;
    };
    const entry = _alloc.create(MetricEntry) catch {
        py.setError("gauge_register: oom", .{});
        return null;
    };
    entry.* = .{
        .kind = .gauge,
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .name = _alloc.dupe(u8, name_ptr[0..@as(usize, @intCast(name_len))]) catch {
            py.setError("gauge_register: oom", .{});
            return null;
        },
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .help = _alloc.dupe(u8, help_ptr[0..@as(usize, @intCast(help_len))]) catch {
            py.setError("gauge_register: oom", .{});
            return null;
        },
        .impl = gauge,
    };
    const handle = registerEntry(entry) catch {
        py.setError("gauge_register: registry append failed", .{});
        return null;
    };
    return c.PyLong_FromUnsignedLong(handle);
}

/// _metric_gauge_set(handle: int, value: int) -> None
pub fn py_metric_gauge_set(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_gauge_set", nargs, 2)) return null;
    const handle = argLong(args[0]) orelse return null;
    const value = argLongLong(args[1]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .gauge) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const gauge: *DynGauge = @ptrCast(@alignCast(entry.impl));
    gauge.set(value);
    return py.pyNone();
}

/// _metric_gauge_add(handle: int, delta: int) -> None
pub fn py_metric_gauge_add(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_gauge_add", nargs, 2)) return null;
    const handle = argLong(args[0]) orelse return null;
    const delta = argLongLong(args[1]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .gauge) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const gauge: *DynGauge = @ptrCast(@alignCast(entry.impl));
    gauge.add(delta);
    return py.pyNone();
}

/// _metric_gauge_read(handle: int) -> int  (test helper)
pub fn py_metric_gauge_read(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = undefined;
    if (c.PyArg_ParseTuple(args, "l", &handle) == 0) return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .gauge) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const gauge: *const DynGauge = @ptrCast(@alignCast(entry.impl));
    return c.PyLong_FromLongLong(gauge.read());
}

// ── Python FFI — Histogram ──────────────────────────────────────────────────

/// _metric_histogram_register(name: str, help: str, buckets: tuple[float, ...]) -> int
pub fn py_metric_histogram_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var help_ptr: [*c]const u8 = undefined;
    var help_len: c.Py_ssize_t = undefined;
    var buckets_obj: ?*c.PyObject = undefined;
    if (c.PyArg_ParseTuple(args, "s#s#O", &name_ptr, &name_len, &help_ptr, &help_len, &buckets_obj) == 0) {
        return null;
    }
    const bseq = buckets_obj orelse return null;
    const blen = c.PySequence_Size(bseq);
    if (blen < 0) {
        py.setError("histogram_register: buckets must be a sequence", .{});
        return null;
    }
    // checked: the next line refuses a bucket list longer than 64 with a message saying so,
    // rather than filling this buffer with the first 64.
    var buckets_buf: [64]f64 = undefined;
    if (blen > 64) {
        py.setError("histogram_register: at most 64 buckets supported", .{});
        return null;
    }
    const buckets = buckets_buf[0..@as(usize, @intCast(blen))];
    var i: c.Py_ssize_t = 0;
    while (i < blen) : (i += 1) {
        const item = c.PySequence_GetItem(bseq, i) orelse return null;
        defer c.Py_DecRef(item);
        const f = c.PyFloat_AsDouble(item);
        if (f == -1.0 and c.PyErr_Occurred() != null) return null;
        buckets[@intCast(i)] = f;
    }

    const hist = DynHistogram.initOwned(buckets) catch {
        py.setError("histogram_register: oom", .{});
        return null;
    };
    const entry = _alloc.create(MetricEntry) catch {
        py.setError("histogram_register: oom", .{});
        return null;
    };
    entry.* = .{
        .kind = .histogram,
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .name = _alloc.dupe(u8, name_ptr[0..@as(usize, @intCast(name_len))]) catch {
            py.setError("oom", .{});
            return null;
        },
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .help = _alloc.dupe(u8, help_ptr[0..@as(usize, @intCast(help_len))]) catch {
            py.setError("oom", .{});
            return null;
        },
        .impl = hist,
    };
    const handle = registerEntry(entry) catch {
        py.setError("histogram_register: registry append failed", .{});
        return null;
    };
    return c.PyLong_FromUnsignedLong(handle);
}

/// _metric_histogram_observe(handle: int, value: float) -> None
pub fn py_metric_histogram_observe(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_histogram_observe", nargs, 2)) return null;
    const handle = argLong(args[0]) orelse return null;
    const value = argDouble(args[1]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .histogram) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const hist: *DynHistogram = @ptrCast(@alignCast(entry.impl));
    hist.observe(value);
    return py.pyNone();
}

// ── Python FFI — CounterVec ─────────────────────────────────────────────────

/// The label strings a `parseLabelList` call read out of a LIST, each held by
/// a strong reference until `release` — the slices it returned point into
/// their UTF-8 buffers. A tuple's items need none: a tuple cannot drop them.
const LabelRefs = struct {
    // bounded: MAX_LABEL_REFS entries; parseLabelList refuses a longer list
    // before it writes one.
    items: [MAX_LABEL_REFS]*c.PyObject = undefined,
    n: usize = 0,

    fn release(self: *LabelRefs) void {
        for (self.items[0..self.n]) |obj| c.Py_DecRef(obj);
        self.n = 0;
    }
};

/// The most label values one call takes, which is every caller's `label_buf`.
const MAX_LABEL_REFS: usize = 16;

fn parseLabelList(obj: *c.PyObject, buf: []?[]const u8, refs: *LabelRefs) ![]const []const u8 {
    // Require a list or tuple. The returned UTF-8 slices point into each
    // item's internal buffer and stay valid only while the item is alive. A
    // tuple keeps its items for as long as the caller holds it; a LIST does
    // not — it is the caller's, another thread may replace an item the moment
    // after it is read — so a list's items are read as strong references into
    // `refs`, which the caller releases once it is done with the slices. A
    // generic PySequence whose __getitem__ returns a fresh str per call would
    // need the same and is not accepted.
    const is_list = c.PyList_Check(obj) != 0;
    const is_tuple = c.PyTuple_Check(obj) != 0;
    if (!is_list and !is_tuple) return error.NotASequence;
    const len = if (is_list) c.PyList_Size(obj) else c.PyTuple_Size(obj);
    if (len < 0) return error.NotASequence;
    if (len > buf.len or len > refs.items.len) return error.TooManyLabels;
    var i: c.Py_ssize_t = 0;
    while (i < len) : (i += 1) {
        const item = if (is_list) blk: {
            const held = py.listGetRef(obj, i) catch {
                c.PyErr_Clear();
                return error.ItemGetFailed;
            };
            // checked: len was refused above unless it is at most refs.items.len,
            // and refs.n counts the items of this list read so far.
            refs.items[refs.n] = held;
            refs.n += 1;
            break :blk held;
        } else c.PyTuple_GetItem(obj, i) orelse return error.ItemGetFailed;
        if (c.PyUnicode_Check(item) == 0) return error.NotAString;
        var item_len: c.Py_ssize_t = undefined;
        const s = c.PyUnicode_AsUTF8AndSize(item, &item_len) orelse return error.Utf8Failed;
        // bounded: i runs 0..len-1 and len was refused above when it exceeds
        // buf.len; item_len comes back from a PyUnicode_AsUTF8AndSize that the
        // `orelse` already turned into an error when it failed, so it is a
        // non-negative byte count.
        buf[@intCast(i)] = s[0..@as(usize, @intCast(item_len))];
    }
    // There used to be a `var out_buf: [16][]const u8` here, filled with
    // `out_buf[k] = buf[k].?` for k up to `len` and then discarded — the value
    // was never read. Dead, and worse than dead: `len` is bounded by `buf.len`,
    // which is the CALLER's array, and every caller happens to pass sixteen. A
    // seventeenth would have written past a stack array whose size had no
    // relationship to the bound being checked, and nothing in the function said
    // so. The bound that matters is the one already enforced above.
    //
    // The real ownership stays in each PyUnicode's own buffer: these slices are
    // valid for the duration of this call, and the caller must copy them into a
    // hash key before returning.
    //
    // checked: `len` was refused above unless it is at most buf.len, so the
    // slice below covers only entries this function wrote. The cast is sound
    // because an optional slice is null-pointer-optimised: `?[]const u8` has the
    // same layout as `[]const u8`, and every entry below `len` was just set to a
    // non-null one.
    const result_ptr: [*]const []const u8 = @ptrCast(buf.ptr);
    // checked: len was refused above unless it is at most buf.len, and every entry below it was
    // written by the loop above.
    return result_ptr[0..@as(usize, @intCast(len))];
}

/// _metric_counter_vec_register(name: str, help: str, label_names: list[str]) -> int
pub fn py_metric_counter_vec_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var help_ptr: [*c]const u8 = undefined;
    var help_len: c.Py_ssize_t = undefined;
    var label_obj: ?*c.PyObject = undefined;
    if (c.PyArg_ParseTuple(args, "s#s#O", &name_ptr, &name_len, &help_ptr, &help_len, &label_obj) == 0) {
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const labels = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("counter_vec_register: label_names must be list[str] (max 16)", .{});
        return null;
    };

    const vec = DynCounterVec.init(labels) catch {
        py.setError("counter_vec_register: oom", .{});
        return null;
    };
    const entry = _alloc.create(MetricEntry) catch {
        py.setError("oom", .{});
        return null;
    };
    entry.* = .{
        .kind = .counter_vec,
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .name = _alloc.dupe(u8, name_ptr[0..@as(usize, @intCast(name_len))]) catch {
            py.setError("oom", .{});
            return null;
        },
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .help = _alloc.dupe(u8, help_ptr[0..@as(usize, @intCast(help_len))]) catch {
            py.setError("oom", .{});
            return null;
        },
        .impl = vec,
    };
    const handle = registerEntry(entry) catch {
        py.setError("counter_vec_register: registry append failed", .{});
        return null;
    };
    return c.PyLong_FromUnsignedLong(handle);
}

/// _metric_counter_vec_inc(handle: int, label_values: list[str], amount: int) -> None
pub fn py_metric_counter_vec_inc(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_counter_vec_inc", nargs, 3)) return null;
    const handle = argLong(args[0]) orelse return null;
    const label_obj = args[1];
    const amount = argULongLongMask(args[2]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .counter_vec) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const label_values = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("counter_vec_inc: label_values must be list[str]", .{});
        return null;
    };
    const vec: *DynCounterVec = @ptrCast(@alignCast(entry.impl));
    vec.inc(label_values, amount) catch {
        py.setError("counter_vec_inc: inc failed (label count mismatch?)", .{});
        return null;
    };
    return py.pyNone();
}

/// _metric_counter_vec_read(handle: int, label_values: list[str]) -> int | None
///
/// Test helper: None when that combination has never been incremented.
pub fn py_metric_counter_vec_read(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = undefined;
    var label_obj: ?*c.PyObject = undefined;
    if (c.PyArg_ParseTuple(args, "lO", &handle, &label_obj) == 0) return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .counter_vec) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const label_values = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("counter_vec_read: label_values must be list[str]", .{});
        return null;
    };
    const vec: *DynCounterVec = @ptrCast(@alignCast(entry.impl));
    const found = vec.read(label_values) catch {
        py.setError("counter_vec_read: read failed (label count mismatch?)", .{});
        return null;
    };
    if (found) |v| return c.PyLong_FromUnsignedLongLong(v);
    return py.pyNone();
}

// ── Python FFI — GaugeVec ───────────────────────────────────────────────────

/// _metric_gauge_vec_register(name: str, help: str, label_names: list[str]) -> int
pub fn py_metric_gauge_vec_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var help_ptr: [*c]const u8 = undefined;
    var help_len: c.Py_ssize_t = undefined;
    var label_obj: ?*c.PyObject = undefined;
    if (c.PyArg_ParseTuple(args, "s#s#O", &name_ptr, &name_len, &help_ptr, &help_len, &label_obj) == 0) {
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const labels = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("gauge_vec_register: label_names must be list[str] (max 16)", .{});
        return null;
    };

    const vec = DynGaugeVec.init(labels) catch {
        py.setError("gauge_vec_register: oom", .{});
        return null;
    };
    const entry = _alloc.create(MetricEntry) catch {
        py.setError("gauge_vec_register: oom", .{});
        return null;
    };
    entry.* = .{
        .kind = .gauge_vec,
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .name = _alloc.dupe(u8, name_ptr[0..@as(usize, @intCast(name_len))]) catch {
            py.setError("gauge_vec_register: oom", .{});
            return null;
        },
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .help = _alloc.dupe(u8, help_ptr[0..@as(usize, @intCast(help_len))]) catch {
            py.setError("gauge_vec_register: oom", .{});
            return null;
        },
        .impl = vec,
    };
    const handle = registerEntry(entry) catch {
        py.setError("gauge_vec_register: registry append failed", .{});
        return null;
    };
    return c.PyLong_FromUnsignedLong(handle);
}

/// _metric_gauge_vec_set(handle: int, label_values: list[str], value: int) -> None
pub fn py_metric_gauge_vec_set(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_gauge_vec_set", nargs, 3)) return null;
    const handle = argLong(args[0]) orelse return null;
    const label_obj = args[1];
    const value = argLongLong(args[2]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .gauge_vec) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const label_values = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("gauge_vec_set: label_values must be list[str]", .{});
        return null;
    };
    const vec: *DynGaugeVec = @ptrCast(@alignCast(entry.impl));
    vec.set(label_values, value) catch {
        py.setError("gauge_vec_set: set failed (label count mismatch?)", .{});
        return null;
    };
    return py.pyNone();
}

/// _metric_gauge_vec_read(handle: int, label_values: list[str]) -> int | None
///
/// Test helper: None when that combination has never been set.
pub fn py_metric_gauge_vec_read(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_long = undefined;
    var label_obj: ?*c.PyObject = undefined;
    if (c.PyArg_ParseTuple(args, "lO", &handle, &label_obj) == 0) return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .gauge_vec) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const label_values = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("gauge_vec_read: label_values must be list[str]", .{});
        return null;
    };
    const vec: *DynGaugeVec = @ptrCast(@alignCast(entry.impl));
    const found = vec.read(label_values) catch {
        py.setError("gauge_vec_read: read failed (label count mismatch?)", .{});
        return null;
    };
    if (found) |v| return c.PyLong_FromLongLong(v);
    return py.pyNone();
}

// ── Python FFI — HistogramVec ───────────────────────────────────────────────

/// _metric_histogram_vec_register(name, help, label_names, buckets) -> int
pub fn py_metric_histogram_vec_register(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var help_ptr: [*c]const u8 = undefined;
    var help_len: c.Py_ssize_t = undefined;
    var label_obj: ?*c.PyObject = undefined;
    var buckets_obj: ?*c.PyObject = undefined;
    if (c.PyArg_ParseTuple(args, "s#s#OO", &name_ptr, &name_len, &help_ptr, &help_len, &label_obj, &buckets_obj) == 0) {
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const labels = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("histogram_vec_register: label_names must be list[str]", .{});
        return null;
    };

    const bseq = buckets_obj orelse return null;
    const blen = c.PySequence_Size(bseq);
    if (blen < 0 or blen > 64) {
        py.setError("histogram_vec_register: buckets must be a sequence (max 64)", .{});
        return null;
    }
    // checked: the branch above refuses a bucket list longer than 64 with a message saying so,
    // rather than filling this buffer with the first 64.
    var buckets_buf: [64]f64 = undefined;
    const buckets = buckets_buf[0..@as(usize, @intCast(blen))];
    var i: c.Py_ssize_t = 0;
    while (i < blen) : (i += 1) {
        const item = c.PySequence_GetItem(bseq, i) orelse return null;
        defer c.Py_DecRef(item);
        const f = c.PyFloat_AsDouble(item);
        // Surface a non-float bucket as an error instead of leaving the pending
        // exception to corrupt a later C-API call (mirrors the non-vec path).
        if (f == -1.0 and c.PyErr_Occurred() != null) return null;
        buckets[@intCast(i)] = f;
    }

    const vec = DynHistogramVec.init(labels, buckets) catch {
        py.setError("histogram_vec_register: oom", .{});
        return null;
    };
    const entry = _alloc.create(MetricEntry) catch {
        py.setError("oom", .{});
        return null;
    };
    entry.* = .{
        .kind = .histogram_vec,
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .name = _alloc.dupe(u8, name_ptr[0..@as(usize, @intCast(name_len))]) catch {
            py.setError("oom", .{});
            return null;
        },
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        .help = _alloc.dupe(u8, help_ptr[0..@as(usize, @intCast(help_len))]) catch {
            py.setError("oom", .{});
            return null;
        },
        .impl = vec,
    };
    const handle = registerEntry(entry) catch {
        py.setError("histogram_vec_register: registry append failed", .{});
        return null;
    };
    return c.PyLong_FromUnsignedLong(handle);
}

/// _metric_histogram_vec_observe(handle, label_values, value) -> None
pub fn py_metric_histogram_vec_observe(_: ?*c.PyObject, args: [*]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (!argCount("_metric_histogram_vec_observe", nargs, 3)) return null;
    const handle = argLong(args[0]) orelse return null;
    const label_obj = args[1];
    const value = argDouble(args[2]) orelse return null;
    const entry = entryFor(handle) orelse {
        py.setInvalidHandle("metric", handle);
        return null;
    };
    if (entry.kind != .histogram_vec) {
        py.setValueError("metric: handle {d} is the wrong kind of metric", .{handle});
        return null;
    }
    const lseq = label_obj orelse return null;
    var label_buf: [16]?[]const u8 = undefined;
    var label_refs: LabelRefs = .{};
    defer label_refs.release();
    const label_values = parseLabelList(lseq, &label_buf, &label_refs) catch {
        py.setError("histogram_vec_observe: label_values must be list[str]", .{});
        return null;
    };
    const vec: *DynHistogramVec = @ptrCast(@alignCast(entry.impl));
    vec.observe(label_values, value) catch {
        py.setError("histogram_vec_observe: observe failed", .{});
        return null;
    };
    return py.pyNone();
}

// ── Python FFI — Prometheus text export ─────────────────────────────────────

/// _metric_registry_write_prometheus() -> bytes
///
/// Streams all registered metrics into a single Prometheus text
/// exposition blob. Called once per scrape — typical rate is 1 per
/// 15 seconds — so this path can allocate freely.
pub fn py_metric_registry_write_prometheus(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var buf: std.ArrayList(u8) = .empty;
    defer buf.deinit(_alloc);

    // Snapshot the published count (acquire) and iterate the pointer-stable
    // slots lock-free. A registration racing this scrape simply lands beyond
    // `count` and is picked up by the next scrape — never a torn read.
    const count = _registry_count.load(.acquire);
    var i: u32 = 0;
    while (i < count) : (i += 1) {
        const entry = _registry[i].load(.acquire) orelse continue;
        writeEntry(&buf, entry) catch |err| {
            // Surface the real Zig error name so callers can
            // distinguish genuine OOM from formatting/encoding bugs.
            py.setError(
                "write_prometheus: failed on metric '{s}': {s}",
                .{ entry.name, @errorName(err) },
            );
            return null;
        };
    }

    return c.PyBytes_FromStringAndSize(
        @ptrCast(buf.items.ptr),
        @intCast(buf.items.len),
    );
}

fn writeEntry(buf: *std.ArrayList(u8), entry: *MetricEntry) !void {
    // HELP line (if help provided)
    if (entry.help.len > 0) {
        try buf.appendSlice(_alloc, "# HELP ");
        try buf.appendSlice(_alloc, entry.name);
        try buf.append(_alloc, ' ');
        try buf.appendSlice(_alloc, entry.help);
        try buf.append(_alloc, '\n');
    }
    // TYPE line
    try buf.appendSlice(_alloc, "# TYPE ");
    try buf.appendSlice(_alloc, entry.name);
    try buf.append(_alloc, ' ');
    switch (entry.kind) {
        .counter, .counter_vec => try buf.appendSlice(_alloc, "counter\n"),
        .gauge, .gauge_vec => try buf.appendSlice(_alloc, "gauge\n"),
        .histogram, .histogram_vec => try buf.appendSlice(_alloc, "histogram\n"),
    }

    switch (entry.kind) {
        .counter => {
            const cnt: *const DynCounter = @ptrCast(@alignCast(entry.impl));
            try buf.appendSlice(_alloc, entry.name);
            try buf.append(_alloc, ' ');
            try formatUint(buf, cnt.read());
            try buf.append(_alloc, '\n');
        },
        .gauge => {
            const g: *const DynGauge = @ptrCast(@alignCast(entry.impl));
            try buf.appendSlice(_alloc, entry.name);
            try buf.append(_alloc, ' ');
            try formatInt(buf, g.read());
            try buf.append(_alloc, '\n');
        },
        .histogram => {
            const h: *const DynHistogram = @ptrCast(@alignCast(entry.impl));
            try writeHistogram(buf, entry.name, "", h);
        },
        .counter_vec => {
            const vec: *DynCounterVec = @ptrCast(@alignCast(entry.impl));
            vec.series.mutex.lock();
            defer vec.series.mutex.unlock();
            for (vec.series.order.items) |s| {
                try buf.appendSlice(_alloc, entry.name);
                try writeLabelSuffix(buf, vec.label_names, s.key);
                try buf.append(_alloc, ' ');
                try formatUint(buf, s.metric.read());
                try buf.append(_alloc, '\n');
            }
        },
        .gauge_vec => {
            const vec: *DynGaugeVec = @ptrCast(@alignCast(entry.impl));
            vec.series.mutex.lock();
            defer vec.series.mutex.unlock();
            for (vec.series.order.items) |s| {
                try buf.appendSlice(_alloc, entry.name);
                try writeLabelSuffix(buf, vec.label_names, s.key);
                try buf.append(_alloc, ' ');
                try formatInt(buf, s.metric.read());
                try buf.append(_alloc, '\n');
            }
        },
        .histogram_vec => {
            const vec: *DynHistogramVec = @ptrCast(@alignCast(entry.impl));
            vec.series.mutex.lock();
            defer vec.series.mutex.unlock();
            for (vec.series.order.items) |s| {
                var label_suffix_buf: std.ArrayList(u8) = .empty;
                defer label_suffix_buf.deinit(_alloc);
                try writeLabelSuffix(&label_suffix_buf, vec.label_names, s.key);
                try writeHistogram(buf, entry.name, label_suffix_buf.items, s.metric);
            }
        },
    }
}

fn writeHistogram(buf: *std.ArrayList(u8), name: []const u8, label_suffix: []const u8, h: *const DynHistogram) !void {
    var cumulative: u64 = 0;
    // bounded: one count per bucket, and registration refuses a histogram with more than 64
    // buckets - so h.upper_bounds.len is at most this size.
    var bucket_counts_buf: [64]u64 = undefined;
    const counts = bucket_counts_buf[0..h.upper_bounds.len];
    const total = h.snapshot(counts);
    for (h.upper_bounds, 0..) |upper, idx| {
        cumulative += counts[idx];
        try buf.appendSlice(_alloc, name);
        try buf.appendSlice(_alloc, "_bucket{le=\"");
        try formatFloat(buf, upper);
        try buf.append(_alloc, '"');
        if (label_suffix.len > 0) {
            try buf.append(_alloc, ',');
            try buf.appendSlice(_alloc, label_suffix[1 .. label_suffix.len - 1]);
        }
        try buf.appendSlice(_alloc, "} ");
        try formatUint(buf, cumulative);
        try buf.append(_alloc, '\n');
    }
    // +Inf bucket
    try buf.appendSlice(_alloc, name);
    try buf.appendSlice(_alloc, "_bucket{le=\"+Inf\"");
    if (label_suffix.len > 0) {
        try buf.append(_alloc, ',');
        try buf.appendSlice(_alloc, label_suffix[1 .. label_suffix.len - 1]);
    }
    try buf.appendSlice(_alloc, "} ");
    try formatUint(buf, total.count);
    try buf.append(_alloc, '\n');
    // sum
    try buf.appendSlice(_alloc, name);
    try buf.appendSlice(_alloc, "_sum");
    try buf.appendSlice(_alloc, label_suffix);
    try buf.append(_alloc, ' ');
    try formatFloat(buf, total.sum);
    try buf.append(_alloc, '\n');
    // count
    try buf.appendSlice(_alloc, name);
    try buf.appendSlice(_alloc, "_count");
    try buf.appendSlice(_alloc, label_suffix);
    try buf.append(_alloc, ' ');
    try formatUint(buf, total.count);
    try buf.append(_alloc, '\n');
}

fn writeLabelSuffix(buf: *std.ArrayList(u8), label_names: []const []const u8, joined_key: []const u8) !void {
    try buf.append(_alloc, '{');
    // Split joined_key on NUL bytes to recover individual label values
    var start: usize = 0;
    var label_idx: usize = 0;
    for (joined_key, 0..) |b, i| {
        if (b == 0) {
            if (label_idx > 0) try buf.append(_alloc, ',');
            try buf.appendSlice(_alloc, label_names[label_idx]);
            try buf.appendSlice(_alloc, "=\"");
            try buf.appendSlice(_alloc, joined_key[start..i]);
            try buf.append(_alloc, '"');
            label_idx += 1;
            start = i + 1;
        }
    }
    try buf.append(_alloc, '}');
}

fn formatUint(buf: *std.ArrayList(u8), n: u64) !void {
    // bounded: 32 bytes covers the decimal form of any 64-bit integer, and bufPrint refuses
    // rather than writing a partial number.
    var tmp: [32]u8 = undefined;
    // bounded: 32 bytes covers the decimal form of any 64-bit integer, and bufPrint refuses
    // rather than writing a partial number.
    const s = try std.mem.print(&tmp, "{d}", .{n});
    try buf.appendSlice(_alloc, s);
}

fn formatInt(buf: *std.ArrayList(u8), n: i64) !void {
    // bounded: 32 bytes covers the decimal form of any 64-bit integer, and bufPrint refuses
    // rather than writing a partial number.
    var tmp: [32]u8 = undefined;
    // bounded: 32 bytes covers the decimal form of any 64-bit integer, and bufPrint refuses
    // rather than writing a partial number.
    const s = try std.mem.print(&tmp, "{d}", .{n});
    try buf.appendSlice(_alloc, s);
}

fn formatFloat(buf: *std.ArrayList(u8), f: f64) !void {
    // Use explicit precision (6 decimal places) — this matches the
    // Prometheus text exposition convention and gives deterministic
    // bounded output. The bare `{d}` specifier on f64 in Zig 0.15
    // dumps FULL precision which can produce hundreds of chars for
    // subnormal or full-mantissa values, blowing any fixed buffer.
    //
    // After bufPrint we strip trailing zeros + a dangling decimal
    // point so `0.100000` renders as `0.1` and `1.000000` as `1` —
    // the canonical Prometheus convention for bucket upper bounds.
    // bounded: 64 bytes covers an f64 at six fraction digits including the widest exponent
    // form, and bufPrint refuses rather than writing a partial number.
    var tmp: [64]u8 = undefined;
    // bounded: 64 bytes covers an f64 at six fraction digits including the widest exponent
    // form, and bufPrint refuses rather than writing a partial number.
    const raw = std.mem.print(&tmp, "{d:.6}", .{f}) catch |err| {
        trace("formatFloat failed: bits=0x{x} err={s}", .{ @as(u64, @bitCast(f)), @errorName(err) });
        return err;
    };
    const trimmed = trimFloatString(raw);
    try buf.appendSlice(_alloc, trimmed);
}

/// Trim trailing zeros after a decimal point, plus a dangling `.`.
/// Examples: "0.100000" → "0.1", "1.000000" → "1", "0" → "0".
/// Doesn't touch strings without a decimal point.
fn trimFloatString(s: []const u8) []const u8 {
    const dot = std.mem.findScalar(u8, s, '.') orelse return s;
    var end: usize = s.len;
    while (end > dot + 1 and s[end - 1] == '0') : (end -= 1) {}
    if (end == dot + 1) end = dot; // strip trailing '.'
    return s[0..end];
}

// ── Python FFI — test helpers ───────────────────────────────────────────────

/// _metric_registry_size() -> int  (test helper)
pub fn py_metric_registry_size(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromUnsignedLong(@intCast(_registry_count.load(.acquire)));
}

// ═══════════════════════════════════════════════════════════════════════════
// Span ring FFI — Phase 3 (task #226)
// ═══════════════════════════════════════════════════════════════════════════

const span_ring = @import("metrics/span_ring.zig");

/// _span_start(trace_id_high, trace_id_low, parent_id, name, sampled) -> int
///
/// Returns an opaque u64 handle. Pass it back to `_span_set_attr_*`,
/// `_span_set_status`, and `_span_end`. Handle 0 is the sentinel for
/// unsampled or dropped spans — all subsequent ops on it no-op.
pub fn py_span_start(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var trace_high: c_ulonglong = undefined;
    var trace_low: c_ulonglong = undefined;
    var parent_id: c_ulonglong = undefined;
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    var sampled_int: c_int = undefined;
    if (c.PyArg_ParseTuple(
        args,
        "KKKs#p",
        &trace_high,
        &trace_low,
        &parent_id,
        &name_ptr,
        &name_len,
        &sampled_int,
    ) == 0) return null;
    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; a Py_ssize_t length is non-negative.
    const name_slice = name_ptr[0..@as(usize, @intCast(name_len))];
    const handle = span_ring.start(
        @intCast(trace_high),
        @intCast(trace_low),
        @intCast(parent_id),
        name_slice,
        sampled_int != 0,
    );
    return c.PyLong_FromUnsignedLongLong(handle);
}

/// _span_set_attr_str(handle, key, value) -> None
pub fn py_span_set_attr_str(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_ulonglong = undefined;
    var key_ptr: [*c]const u8 = undefined;
    var key_len: c.Py_ssize_t = undefined;
    var val_ptr: [*c]const u8 = undefined;
    var val_len: c.Py_ssize_t = undefined;
    if (c.PyArg_ParseTuple(args, "Ks#s#", &handle, &key_ptr, &key_len, &val_ptr, &val_len) == 0) {
        return null;
    }
    if (span_ring.namesNoSlot(@intCast(handle))) {
        py.setInvalidHandle("span", handle);
        return null;
    }
    span_ring.setAttr(
        @intCast(handle),
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        key_ptr[0..@as(usize, @intCast(key_len))],
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        val_ptr[0..@as(usize, @intCast(val_len))],
    );
    return py.pyNone();
}

/// _span_set_attr_int(handle, key, value) -> None  (value formatted as decimal)
pub fn py_span_set_attr_int(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_ulonglong = undefined;
    var key_ptr: [*c]const u8 = undefined;
    var key_len: c.Py_ssize_t = undefined;
    var value: c_longlong = undefined;
    if (c.PyArg_ParseTuple(args, "Ks#L", &handle, &key_ptr, &key_len, &value) == 0) return null;
    if (span_ring.namesNoSlot(@intCast(handle))) {
        py.setInvalidHandle("span", handle);
        return null;
    }
    // Format value into a local buffer then push through the same
    // byte-level setAttr path. 24 bytes covers any int64.
    // bounded: the decimal form of an i64 is at most twenty digits and a sign, and bufPrint
    // refuses rather than writing a partial number.
    var tmp: [24]u8 = undefined;
    // bounded: 32 bytes covers the decimal form of any 64-bit integer, and bufPrint refuses
    // rather than writing a partial number.
    const s = std.mem.print(&tmp, "{d}", .{value}) catch return py.pyNone();
    span_ring.setAttr(
        @intCast(handle),
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        key_ptr[0..@as(usize, @intCast(key_len))],
        s,
    );
    return py.pyNone();
}

/// _span_set_attr_float(handle, key, value) -> None
pub fn py_span_set_attr_float(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_ulonglong = undefined;
    var key_ptr: [*c]const u8 = undefined;
    var key_len: c.Py_ssize_t = undefined;
    var value: f64 = undefined;
    if (c.PyArg_ParseTuple(args, "Ks#d", &handle, &key_ptr, &key_len, &value) == 0) return null;
    if (span_ring.namesNoSlot(@intCast(handle))) {
        py.setInvalidHandle("span", handle);
        return null;
    }
    // bounded: 64 bytes covers an f64 at six fraction digits including the widest exponent
    // form, and bufPrint refuses rather than writing a partial number.
    var tmp: [64]u8 = undefined;
    // bounded: 64 bytes covers an f64 at six fraction digits including the widest exponent
    // form, and bufPrint refuses rather than writing a partial number.
    const raw = std.mem.print(&tmp, "{d:.6}", .{value}) catch return py.pyNone();
    const trimmed = trimFloatString(raw);
    span_ring.setAttr(
        @intCast(handle),
        // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
        // conversion, which fails the call rather than returning a pointer that does not cover
        // its length; a Py_ssize_t length is non-negative.
        key_ptr[0..@as(usize, @intCast(key_len))],
        trimmed,
    );
    return py.pyNone();
}

/// _span_set_status(handle, code) -> None
pub fn py_span_set_status(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_ulonglong = undefined;
    var code: c_int = undefined;
    if (c.PyArg_ParseTuple(args, "Ki", &handle, &code) == 0) return null;
    if (span_ring.namesNoSlot(@intCast(handle))) {
        py.setInvalidHandle("span", handle);
        return null;
    }
    span_ring.setStatus(@intCast(handle), @intCast(@max(0, @min(code, 255))));
    return py.pyNone();
}

/// _span_end(handle) -> None
pub fn py_span_end(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_ulonglong = undefined;
    if (c.PyArg_ParseTuple(args, "K", &handle) == 0) return null;
    if (span_ring.namesNoSlot(@intCast(handle))) {
        py.setInvalidHandle("span", handle);
        return null;
    }
    span_ring.end(@intCast(handle));
    return py.pyNone();
}

/// _span_add_event(handle, name) -> None
/// Adds a timestamped event to the recording span. The timestamp is
/// captured at call time (not when the event is drained). Events are
/// packed into the slot's 128-byte event arena; overflow is silent.
pub fn py_span_add_event(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var handle: c_ulonglong = undefined;
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = undefined;
    if (c.PyArg_ParseTuple(args, "Ks#", &handle, &name_ptr, &name_len) == 0) return null;
    if (span_ring.namesNoSlot(@intCast(handle))) {
        py.setInvalidHandle("span", handle);
        return null;
    }
    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; a Py_ssize_t length is non-negative.
    const name = name_ptr[0..@as(usize, @intCast(name_len))];
    span_ring.addEvent(@intCast(handle), name);
    return py.pyNone();
}

/// Context struct threaded through drain()'s emit callback so we can
/// build a Python list from inside the Zig loop.
const DrainCtx = extern struct {
    py_list: ?*c.PyObject,
    failed: u8,
};

fn drainEmit(ctx_raw: *anyopaque, ds: *const span_ring.DrainedSpan) void {
    const ctx: *DrainCtx = @ptrCast(@alignCast(ctx_raw));
    if (ctx.failed != 0) return;
    const list = ctx.py_list orelse return;

    // Build a dict per span — OpenTelemetry JSON schema shape
    // (trace_id/span_id as hex strings, times in unix nanos,
    // attributes as a dict of string → string, status as a small
    // sub-dict). No protobuf.
    const span_dict = c.PyDict_New() orelse {
        ctx.failed = 1;
        return;
    };
    defer c.Py_DecRef(span_dict);

    // trace_id as 32-char hex
    // bounded: thirty-three bytes - thirty-two hex characters of a 128-bit trace id plus the
    // NUL printSentinel writes.
    var trace_hex_buf: [33]u8 = undefined;
    const trace_hex = std.mem.printSentinel(
        &trace_hex_buf,
        "{x:0>16}{x:0>16}",
        .{ ds.trace_id_high, ds.trace_id_low },
        0,
    ) catch {
        ctx.failed = 1;
        return;
    };
    _ = dictSetStrSteal(span_dict, .trace_id, c.PyUnicode_FromStringAndSize(trace_hex.ptr, @intCast(trace_hex.len)));

    // span_id as 16-char hex
    // bounded: seventeen bytes - sixteen hex characters of a 64-bit id plus the NUL printSentinel
    // writes - and printSentinel refuses rather than writing a partial id, which the catch on this
    // line reports as a failed drain.
    var span_hex_buf: [17]u8 = undefined;
    // bounded: seventeen bytes - sixteen hex characters of a 64-bit id plus the NUL printSentinel
    // writes - and printSentinel refuses rather than writing a partial id, which the catch on this
    // line reports as a failed drain.
    const span_hex = std.mem.printSentinel(&span_hex_buf, "{x:0>16}", .{ds.span_id}, 0) catch {
        ctx.failed = 1;
        return;
    };
    // checked: span_hex is what printSentinel wrote into the seventeen-byte buffer above.
    _ = dictSetStrSteal(span_dict, .span_id, c.PyUnicode_FromStringAndSize(span_hex.ptr, @intCast(span_hex.len)));

    // parent_id — empty string for root spans
    if (ds.parent_id != 0) {
        // bounded: seventeen bytes - sixteen hex characters of a 64-bit id plus the NUL
        // printSentinel writes - and printSentinel refuses rather than writing a partial id, which the
        // catch on this line reports as a failed drain.
        var parent_hex_buf: [17]u8 = undefined;
        // bounded: seventeen bytes - sixteen hex characters of a 64-bit id plus the NUL
        // printSentinel writes - and printSentinel refuses rather than writing a partial id, which the
        // catch on this line reports as a failed drain.
        const parent_hex = std.mem.printSentinel(&parent_hex_buf, "{x:0>16}", .{ds.parent_id}, 0) catch {
            ctx.failed = 1;
            return;
        };
        // checked: parent_hex is what printSentinel wrote into the seventeen-byte buffer above.
        _ = dictSetStrSteal(span_dict, .parent_id, c.PyUnicode_FromStringAndSize(parent_hex.ptr, @intCast(parent_hex.len)));
    } else {
        _ = dictSetStrSteal(span_dict, .parent_id, c.PyUnicode_FromStringAndSize("", 0));
    }

    // name
    _ = dictSetStrSteal(
        span_dict,
        .name,
        // checked: ds.name is the span slot's name field, whose length the ring records in a u8
        // and caps at NAME_MAX.
        c.PyUnicode_FromStringAndSize(@ptrCast(ds.name.ptr), @intCast(ds.name.len)),
    );

    // times in unix nanos
    _ = dictSetStrSteal(span_dict, .start_time_unix_nano, c.PyLong_FromLongLong(ds.start_ns));
    _ = dictSetStrSteal(span_dict, .end_time_unix_nano, c.PyLong_FromLongLong(ds.end_ns));

    // status as {"code": int, "message": ""}
    const status_dict = c.PyDict_New() orelse {
        ctx.failed = 1;
        return;
    };
    // checked: status_code is the span's small enumerated status, set only by this module.
    _ = dictSetStrSteal(status_dict, .code, c.PyLong_FromLong(@intCast(ds.status_code)));
    _ = dictSetStrSteal(status_dict, .message, c.PyUnicode_FromStringAndSize("", 0));
    _ = dictSetStrSteal(span_dict, .status, status_dict);

    // attributes — unpack the packed KV buffer into a Python dict
    const attrs_dict = c.PyDict_New() orelse {
        ctx.failed = 1;
        return;
    };
    var off: usize = 0;
    while (off + 2 <= ds.attrs_raw.len) {
        const key_len: usize = ds.attrs_raw[off];
        const val_len: usize = ds.attrs_raw[off + 1];
        off += 2;
        if (off + key_len + val_len > ds.attrs_raw.len) break;
        const key = ds.attrs_raw[off .. off + key_len];
        off += key_len;
        const val = ds.attrs_raw[off .. off + val_len];
        off += val_len;
        // checked: the slice is taken out of the span slot's own fixed arena at offsets the
        // unpacking loop keeps inside it, so its length is at most that arena's size.
        const py_val = c.PyUnicode_FromStringAndSize(@ptrCast(val.ptr), @intCast(val.len)) orelse {
            // Invalid UTF-8 attribute value — clear the pending exception so the
            // rest of the drain (and the caller) isn't corrupted by it.
            c.PyErr_Clear();
            continue;
        };
        defer c.Py_DecRef(py_val);
        // The key is built from its own length, un-interned, and set with the
        // object form. `PyDict_SetItemString` interned it — the interpreter's
        // one intern lock, per attribute of every drained span, contended with
        // every request thread — and read it as a C string, so an attribute
        // name holding a NUL byte was stored cut short, under a different name.
        // A key that is not UTF-8 is skipped with its error cleared, as a value
        // that is not is: `PyDict_SetItemString` left that error pending.
        // checked: the slice is taken out of the span slot's own fixed arena at offsets the
        // unpacking loop keeps inside it, so its length is at most that arena's size.
        const py_key = c.PyUnicode_FromStringAndSize(@ptrCast(key.ptr), @intCast(key.len)) orelse {
            c.PyErr_Clear();
            continue;
        };
        defer c.Py_DecRef(py_key);
        if (c.PyDict_SetItem(attrs_dict, py_key, py_val) != 0) {
            ctx.failed = 1;
            c.Py_DecRef(attrs_dict);
            return;
        }
    }
    _ = dictSetStrSteal(span_dict, .attributes, attrs_dict);

    // events — unpack the packed event buffer into a Python list of dicts.
    // Each event is: [timestamp_ns i64 LE (8 bytes)][name_len u8 (1 byte)][name bytes]
    // The output format matches the OpenTelemetry JSON event schema:
    //   {"name": str, "time_unix_nano": int}
    if (ds.event_count > 0) {
        const events_list = c.PyList_New(0) orelse {
            ctx.failed = 1;
            return;
        };
        var ev_off: usize = 0;
        while (ev_off + 9 <= ds.events_raw.len) {
            // Read timestamp (i64, little-endian packed)
            // checked: the loop condition above is ev_off + 9 <= events_raw.len, so the eight
            // timestamp bytes and the length byte after them are both present.
            const ts_bytes: *const [8]u8 = @ptrCast(ds.events_raw[ev_off .. ev_off + 8]);
            const ts: i64 = @bitCast(ts_bytes.*);
            ev_off += 8;
            const ev_name_len: usize = ds.events_raw[ev_off];
            ev_off += 1;
            if (ev_off + ev_name_len > ds.events_raw.len) break;
            const ev_name = ds.events_raw[ev_off .. ev_off + ev_name_len];
            ev_off += ev_name_len;

            const ev_dict = c.PyDict_New() orelse continue;
            // checked: the slice is taken out of the span slot's own fixed arena at offsets the
            // unpacking loop keeps inside it, so its length is at most that arena's size.
            _ = dictSetStrSteal(ev_dict, .name, c.PyUnicode_FromStringAndSize(@ptrCast(ev_name.ptr), @intCast(ev_name.len)));
            _ = dictSetStrSteal(ev_dict, .time_unix_nano, c.PyLong_FromLongLong(ts));
            // PyDict_New gave us the only reference (rc=1). PyList_Append takes
            // its own reference, so release ours afterwards — net: owned by list.
            _ = c.PyList_Append(events_list, ev_dict);
            c.Py_DecRef(ev_dict);
        }
        _ = dictSetStrSteal(span_dict, .events, events_list);
    }

    // Append span_dict to the output list. The create reference (rc=1) is
    // released by the `defer c.Py_DecRef(span_dict)` above; PyList_Append takes
    // its own reference on success, so we must NOT add an extra one here (doing
    // so leaked one reference per drained span).
    if (c.PyList_Append(list, span_dict) != 0) {
        ctx.failed = 1;
    }
}

/// `dict[key] = value` under a pinned interned name (`names.zig`), taking
/// ownership of (stealing) the new reference passed in, matching the pattern
/// used across the drainEmit function. Returns true on success.
///
/// The key is never built from a C string here: `PyDict_SetItemString`
/// interned it on every call, a dozen times per drained span, each under the
/// interpreter's one intern lock.
fn dictSetStrSteal(dict: ?*c.PyObject, key: pynames.Name, value: ?*c.PyObject) bool {
    const v = value orelse return false;
    defer c.Py_DecRef(v);
    return c.PyDict_SetItem(dict, pynames.get(key), v) == 0;
}

/// _span_drain() -> list[dict]
pub fn py_span_drain(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const list = c.PyList_New(0) orelse return null;
    var ctx = DrainCtx{ .py_list = list, .failed = 0 };
    _ = span_ring.drain(&ctx, drainEmit);
    if (ctx.failed != 0) {
        c.Py_DecRef(list);
        py.setError("span_drain: failed to build span records", .{});
        return null;
    }
    return list;
}

/// _span_dropped_count() -> int
///
/// Spans the ring was asked to keep and did not. Unsampled spans are not in
/// it — the sampler declining is policy, and adding the two together buries
/// the loss signal under the sample ratio.
pub fn py_span_dropped_count(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromUnsignedLongLong(span_ring.droppedCount());
}

/// _span_configure(capacity: int) -> None
///
/// Set the span ring capacity BEFORE the first span is recorded. Must
/// be a power of 2 between MIN_RING_CAPACITY (256) and MAX_RING_CAPACITY
/// (16777216). Raises ValueError on bad input or RuntimeError if the
/// ring has already been initialized (no live reconfiguration — that
/// would dangle in-flight span handles).
///
/// Default capacity is 16384 slots × 256 bytes = 4 MB. Production apps
/// can tune via this FFI or via the higher-level
/// `HYPER_TELEMETRY_SPAN_RING_CAPACITY` setting.
pub fn py_span_configure(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var capacity_raw: c_ulonglong = undefined;
    if (c.PyArg_ParseTuple(args, "K", &capacity_raw) == 0) return null;
    const capacity: usize = @intCast(capacity_raw);
    span_ring.configure(capacity) catch |err| {
        switch (err) {
            error.AlreadyInitialized => {
                // State-machine error → RuntimeError (the ring exists,
                // we just can't change its size).
                py.setError("span ring already initialized; configure must be called before first span", .{});
                return null;
            },
            error.CapacityNotPowerOfTwo => {
                // Input-validation error → ValueError so callers can
                // `except ValueError:` idiomatically.
                py.setValueError("span ring capacity {d} must be a power of 2", .{capacity});
                return null;
            },
            error.CapacityOutOfRange => {
                py.setValueError(
                    "span ring capacity {d} out of range [{d}, {d}]",
                    .{ capacity, span_ring.MIN_RING_CAPACITY, span_ring.MAX_RING_CAPACITY },
                );
                return null;
            },
            error.OutOfMemory => {
                py.setError("span ring configure: out of memory", .{});
                return null;
            },
        }
    };
    return py.pyNone();
}

/// _span_capacity() -> int
///
/// Return the live ring capacity (after successful init) or the
/// configured/intended capacity (before init OR after failed init).
/// Use `_span_is_operational()` to disambiguate the two.
pub fn py_span_capacity(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromUnsignedLongLong(@intCast(span_ring.capacity()));
}

/// _span_max_capacity() -> int
///
/// The largest ring the native layer can address. The handle's slot field is
/// sized from this constant, so it is also the largest capacity `configure`
/// accepts. `hyperdjango/conf.py`'s `SPAN_RING_MAX_CAPACITY` mirrors it and a
/// test compares the two — without this export the mirror is a comment that
/// nothing checks, which is how the settings layer came to validate a capacity
/// twice what a handle could name.
pub fn py_span_max_capacity(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromUnsignedLongLong(@intCast(span_ring.MAX_RING_CAPACITY));
}

/// _span_min_capacity() -> int
///
/// The smallest ring the native layer accepts; the other half of the range
/// `hyperdjango/conf.py` mirrors.
pub fn py_span_min_capacity(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return c.PyLong_FromUnsignedLongLong(@intCast(span_ring.MIN_RING_CAPACITY));
}

/// _span_is_operational() -> bool
///
/// True if the ring has been allocated and is recording spans. False
/// before first use OR after a failed init (e.g. OOM on a huge
/// configured capacity). Producers fall back to dropping every span
/// when this is False.
pub fn py_span_is_operational(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    if (span_ring.isOperational()) {
        return py.pyTrue();
    }
    return py.pyFalse();
}

/// _span_reset_for_tests() -> None
pub fn py_span_reset_for_tests(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    span_ring.resetForTests();
    return py.pyNone();
}

// ── Trace-id minting ────────────────────────────────────────────────────────

const trace_id = @import("metrics/trace_id.zig");

/// _trace_id_next() -> (high, low)
///
/// A fresh 128-bit trace id as two unsigned 64-bit halves, minted from THIS
/// thread's own generator. The Python side used to keep a per-thread byte pool
/// in a module-level dict, which meant every mint read a shared container and
/// touched its reference count — the shape that does not scale on the
/// free-threaded build. There is nothing shared behind this call.
///
/// Raises if the operating system would not seed this thread's generator,
/// which is the one case where an id cannot be produced. Minting a predictable
/// one instead would be worse than failing: the id travels in `traceparent`
/// to other services.
pub fn py_trace_id_next(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const id = trace_id.next() orelse {
        py.setError("trace id: the operating system provided no entropy for this thread", .{});
        return null;
    };
    const high = c.PyLong_FromUnsignedLongLong(id.high) orelse return null;
    const low = c.PyLong_FromUnsignedLongLong(id.low) orelse {
        c.Py_DecRef(high);
        return null;
    };
    const tup = c.PyTuple_New(2) orelse {
        c.Py_DecRef(high);
        c.Py_DecRef(low);
        return null;
    };
    // PyTuple_SetItem STEALS both references — no decref of high/low after.
    _ = c.PyTuple_SetItem(tup, 0, high);
    _ = c.PyTuple_SetItem(tup, 1, low);
    return tup;
}
