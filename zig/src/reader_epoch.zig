//! One reader-epoch scheme, instantiated once per table that needs it.
//!
//! Two tables in this extension are read without a lock by every serving thread
//! and mutated in place by registration: the server's route table
//! (`route_epoch.zig`) and the Python-facing router registry
//! (`router_bridge.zig`). Both solved it the same way — a per-thread slot the
//! reader announces itself in, a one-word barrier the writer raises, a
//! retirement list for memory a reader may still be pointing at — and both
//! carried their own copy of it. Two copies of a lock-free protocol are two
//! chances to fix a subtlety in one place and not the other, which is exactly
//! what happened: one copy grew writer exclusion inside its claim and the other
//! kept relying on an unstated expectation about what its callers held.
//!
//! So the scheme lives here once, parameterised at compile time by the three
//! things the two tables genuinely disagree about, and each instantiation owns
//! its own statics — its own slot pool, its own barrier, its own writers' mutex,
//! its own retirement list. Nothing is shared between them, and nothing needs to
//! be: a Python `Router` freed by the garbage collector must not wait on an HTTP
//! stream, and an HTTP route registration must not park a thread resolving an
//! unrelated `Router`.
//!
//! ## What a reader does
//!
//! `enter(slot())` opens a window; `leave` closes it. Inside the window the
//! table cannot be mutated and nothing it points at can be freed, so a trie walk
//! and the loads that follow it are safe. The window costs one read-modify-write
//! on a cache line no other thread writes plus one load of a read-mostly
//! barrier word — no lock, and nothing another core has to be handed.
//!
//! A reader that arrives while the barrier is up steps back out and waits, so a
//! steady stream of readers cannot starve a writer.
//!
//! ## What a writer does
//!
//! `beginExclusive` raises the barrier and waits for every window to drain; on
//! success the caller owns the table until `endExclusive`. A claim that waits
//! out `EXCLUSIVE_TIMEOUT_NS` gives up, lowers the barrier, releases the mutex
//! and answers `false` — a caller answered `false` holds NOTHING and must not
//! call `endExclusive`. Refusing the registration is better than mutating under
//! a live reader, and leaving the barrier up would shut dispatch out for the
//! life of the process.
//!
//! **Writers exclude each other HERE.** The barrier is one word, and one word
//! cannot tell two writers apart: two that both raised it would both believe
//! they owned the table, and the first to finish would lower it while the second
//! was still rebuilding. `beginExclusive` therefore takes `writers_mutex` before
//! it raises the barrier and `endExclusive` releases it after lowering it. That
//! is a property of this type rather than an expectation about the caller —
//! every call site in both tables happens to hold a registry lock of its own
//! first, but that is a fact about those files, and the next caller from
//! anywhere else would have broken the guarantee silently. There is no caller
//! precondition. The mutex is not recursive: one exclusive window at a time per
//! thread, and a caller that already holds this type's exclusive window must not
//! ask for it again.
//!
//! The lock order where a caller has a registry lock of its own is registry then
//! writers, and it is the only order there is: nothing in this file reaches back
//! into a caller's locks.
//!
//! ## What retirement is for
//!
//! Memory a reader may still be pointing at AFTER its window closes cannot be
//! freed by a writer that only drained the windows. `retire` records, per slot,
//! the quiesce generation that must be reached before the memory can go, and
//! `reclaim` — driven from registration, never from the read path — frees it
//! once every slot that had a borrower has been seen empty again.
//!
//! Retirement waits on the GENERATION rather than on a count of completions,
//! because a slot two threads share takes two overlapping borrows and then one
//! thread's completion would satisfy a target recorded for the other's still
//! live one. A generation advances only when the slot is observed EMPTY, and an
//! empty slot means every borrow taken on it before that moment has ended.
//!
//! ## The three knobs
//!
//! `slots` — how many reader lines the pool holds. Sized above the process's
//! dispatching thread count so that in a normal process every thread has a line
//! of its own; a process that has seen more thread LIFETIMES than this recycles,
//! and sharing is correct however it happens because of the census above.
//!
//! `detach_for_wait` — whether the Python thread state is released around the
//! claim's wait. The router bridge must: a resolve allocates Python objects, so
//! a reader can be inside a garbage collection, a collection stops the world by
//! waiting for every ATTACHED thread, and the collection can be what called in
//! here in the first place through `Router.__del__`. A registration waiting
//! attached would then be a thread the collector waits for, waiting for a thread
//! the collector has stopped. The server's route table must NOT: its claims run
//! on threads whose Python state is not this file's to touch, and its tests run
//! with no interpreter at all.
//!
//! `borrow_outlives_window` — whether anything the reader takes out of the table
//! survives the window. The server's dispatch hands a streamed response the
//! handler key and the entry box and keeps using them for as long as the stream
//! lives, so it needs two counters: a window count the writer drains, and a
//! separate borrow census retirement waits on. The bridge copies everything it
//! answers with before the window closes, so its window IS its borrow, and one
//! packed word carries both — which is the whole point, because its per-resolve
//! cost is a single read-modify-write on its own cache line and a second counter
//! would be a second one.

const std = @import("std");
const py = @import("py.zig");

const allocator = @import("heap.zig").gpa;

const CACHE_LINE: usize = std.atomic.cache_line;

/// How long a writer waits for the read windows to drain before giving up. A
/// window is a table walk and the copying that follows it, so anything near this
/// means a thread is wedged.
const EXCLUSIVE_TIMEOUT_NS: i128 = 5 * std.time.ns_per_s;

/// What one instantiation is.
///
/// `name` is not a knob — it is identity. Zig memoises a generic instantiation
/// by its arguments, so two tables that happened to agree on all three knobs
/// would silently become ONE type sharing ONE slot pool, one barrier and one
/// retirement list. The name makes each instantiation its own type whatever the
/// knobs say, and gives a compile error somewhere to point at.
pub const Config = struct {
    name: []const u8,
    slots: usize,
    detach_for_wait: bool,
    borrow_outlives_window: bool,
};

/// The server's route table: read on every dispatch, borrowed past the window by
/// streamed responses, claimed by threads this file must not detach.
pub const route_table_config: Config = .{
    .name = "route table",
    .slots = 512,
    .detach_for_wait = false,
    .borrow_outlives_window = true,
};

/// The Python router registry: read on every resolve, answered entirely inside
/// the window, claimed from Python with the thread state released.
pub const router_bridge_config: Config = .{
    .name = "router bridge",
    .slots = 512,
    .detach_for_wait = true,
    .borrow_outlives_window = false,
};

pub fn ReaderEpoch(comptime config: Config) type {
    return struct {
        pub const SLOTS: usize = config.slots;

        /// The window counter, when it is not the census's own low half.
        const WindowCount = if (config.borrow_outlives_window) u32 else void;
        const window_zero: WindowCount = if (config.borrow_outlives_window) @as(u32, 0) else {};

        /// One thread's view of the table. Padded to its own cache line so the
        /// per-read stores never invalidate another thread's line.
        pub const Slot = struct {
            /// Packed census: low 32 bits = borrows live on this slot right now,
            /// high 32 bits = the number of times that count has returned to
            /// zero — the slot's quiesce generation. When borrows do not outlive
            /// the window the low half IS the window count.
            census: u64 align(CACHE_LINE) = 0,
            /// Open read windows on this slot, when they are counted apart from
            /// the borrows. Zero-sized otherwise, so the packed word above is the
            /// only thing a read touches.
            in_window: WindowCount = window_zero,
            _pad: [CACHE_LINE - @sizeOf(u64) - @sizeOf(WindowCount)]u8 = undefined,
        };

        // bounded: config.slots slots, a compile-time constant; a thread that cannot have one
        // of its own shares one, which the census makes safe.
        var slot_pool: [config.slots]Slot = @splat(.{});

        /// How many threads have ever claimed a slot. Not a live count: there is
        /// no thread-exit hook here and none is wanted, so a slot a departed
        /// thread used is simply quiet, and quiet is what `claimSlot` looks for.
        var slot_cursor: usize = 0;

        /// Claims that ran past the end of the pool and had to reuse a slot, and
        /// the subset of those that found no quiet slot and shared a live one.
        /// The second is the one thing here that lengthens a retirement's wait
        /// and is otherwise invisible.
        var slot_recycles: u64 = 0;
        var slot_busy_shares: u64 = 0;

        threadlocal var my_slot: ?*Slot = null;

        /// This thread's slot, claimed on its first read and kept for its life.
        pub fn slot() *Slot {
            if (my_slot) |s| return s;
            const s = claimSlot();
            my_slot = s;
            return s;
        }

        /// Pick a slot for a thread that has never read before.
        ///
        /// Runs once per thread, off the per-read path entirely, which is what
        /// lets it scan. While the pool has never-claimed slots this is one
        /// uncontended add and the next line of the array. Past that the cursor
        /// WRAPS and the slot is recycled, and the rule for recycling is that
        /// the slot reads empty: a departed thread's slot reads empty forever
        /// and is what this finds; a live thread mid-read is stepped over. Blind
        /// modulo instead handed out the wrapped index whatever was happening on
        /// it, and a slot carrying two threads' overlapping borrows can stay
        /// non-empty indefinitely, which holds back every allocation retired
        /// while it was busy.
        ///
        /// If every slot is busy the wrapped index is shared anyway. That is
        /// correct — the census is what makes sharing safe — and it is counted,
        /// because it is the condition under which a retirement waits on more
        /// than one reader.
        fn claimSlot() *Slot {
            const seq = @atomicRmw(usize, &slot_cursor, .Add, 1, .monotonic);
            // bounded: config.slots — the pool's own length, and the branch is taken only
            // below it.
            if (seq < config.slots) return &slot_pool[seq];

            _ = @atomicRmw(u64, &slot_recycles, .Add, 1, .monotonic);
            const base = seq % config.slots;
            const chosen = chose: {
                var i: usize = 0;
                while (i < config.slots) : (i += 1) {
                    // bounded: config.slots — the index is a modulo of the pool's length.
                    const s = &slot_pool[(base + i) % config.slots];
                    if (slotIsQuiet(s)) break :chose s;
                }
                // Every slot has a live reader: share the wrapped index.
                // bounded: config.slots — `base` is a modulo of the pool's length.
                break :chose &slot_pool[base];
            };
            // Accounted AFTER the choice and independent of it, so the number
            // answers "was this thread dropped on a live reader" whatever rule
            // picked the slot — including a rule that stopped stepping over busy
            // ones.
            if (!slotIsQuiet(chosen)) _ = @atomicRmw(u64, &slot_busy_shares, .Add, 1, .monotonic);
            return chosen;
        }

        /// Nothing is borrowing on this slot and nobody is inside its read
        /// window — so handing it to another thread adds no overlap.
        fn slotIsQuiet(s: *Slot) bool {
            if (borrowingOf(@atomicLoad(u64, &s.census, .acquire)) != 0) return false;
            if (config.borrow_outlives_window) return @atomicLoad(u32, &s.in_window, .acquire) == 0;
            return true;
        }

        /// How slot assignment has gone over the life of the process.
        pub const SlotClaims = struct {
            /// Threads that have ever claimed a slot.
            claimed: u64,
            /// Of those, the ones that ran past the end of the pool.
            recycled: u64,
            /// Of those, the ones that found no quiet slot and shared a live
            /// one. Above zero means some retirement waited on two threads'
            /// reads rather than one; it is not an error, and it is the number
            /// to look at if reclamation is lagging.
            busy_shares: u64,
        };

        pub fn slotClaims() SlotClaims {
            return .{
                .claimed = @atomicLoad(usize, &slot_cursor, .monotonic),
                .recycled = @atomicLoad(u64, &slot_recycles, .monotonic),
                .busy_shares = @atomicLoad(u64, &slot_busy_shares, .monotonic),
            };
        }

        /// The census packs two u32 counters into one u64 so both move
        /// atomically. Splitting them back out is a deliberate narrowing, not a
        /// lossy one: each half IS a u32, and the shift picks which half.
        fn quiesceOf(census: u64) u32 {
            // bounded: the high half of a u64 is exactly 32 bits, so the truncation discards
            // nothing — it selects.
            return @truncate(census >> 32);
        }

        fn borrowingOf(census: u64) u32 {
            // bounded: the low half of a u64 is exactly 32 bits, by the packing above.
            return @truncate(census);
        }

        /// Raised while a writer wants the table to itself. Read once per read
        /// window, written only by registration, so it lives in a shared-clean
        /// line every core can hold a copy of.
        var table_barrier: u32 = 0;

        /// The window count a writer drains — the separate counter when borrows
        /// outlive the window, the census's low half when they do not.
        fn windowCount(s: *Slot) u32 {
            if (config.borrow_outlives_window) return @atomicLoad(u32, &s.in_window, .seq_cst);
            return borrowingOf(@atomicLoad(u64, &s.census, .seq_cst));
        }

        /// Enter the read window. Returns with the window held; if a writer has
        /// the barrier up this parks until the writer is done rather than
        /// reading a table that is being rebuilt.
        pub fn enter(s: *Slot) void {
            while (true) {
                // Sequentially consistent on both sides: the writer stores the
                // barrier then loads the slots, we store the slot then load the
                // barrier. One of the two must observe the other, so no reader
                // can slip into a window the writer already believes is empty.
                if (config.borrow_outlives_window) {
                    _ = @atomicRmw(u32, &s.in_window, .Add, 1, .seq_cst);
                } else {
                    // bounded: the low half of the census counts the windows open on this
                    // slot, at most one per live thread — never near the 2^32 at which the
                    // add would carry into the generation.
                    _ = @atomicRmw(u64, &s.census, .Add, 1, .seq_cst);
                }
                if (@atomicLoad(u32, &table_barrier, .seq_cst) == 0) return;
                leave(s);
                while (@atomicLoad(u32, &table_barrier, .acquire) != 0) {
                    std.Thread.yield() catch {};
                }
            }
        }

        /// Close the read window.
        pub fn leave(s: *Slot) void {
            if (config.borrow_outlives_window) {
                _ = @atomicRmw(u32, &s.in_window, .Sub, 1, .release);
            } else {
                closeCensus(s);
            }
        }

        /// Mark the start of a borrow that outlives the read window — an entry
        /// box, a handler key, a Python callable a streamed response keeps using
        /// after the table walk that found it is over.
        pub fn beginBorrow(s: *Slot) void {
            if (!config.borrow_outlives_window) {
                @compileError(config.name ++ ": nothing outlives the window here — enter/leave IS the borrow");
            }
            _ = @atomicRmw(u64, &s.census, .Add, 1, .acq_rel);
        }

        /// End such a borrow.
        pub fn endBorrow(s: *Slot) void {
            if (!config.borrow_outlives_window) {
                @compileError(config.name ++ ": nothing outlives the window here — enter/leave IS the borrow");
            }
            closeCensus(s);
        }

        /// One fewer borrower, and one more quiesce generation when that was the
        /// last one on this slot. The two have to move together — a retirement
        /// that saw a borrower here is waiting for the generation, and the
        /// generation may only advance on an observably empty slot — so this is
        /// a compare-exchange rather than the fetch-add the entry side uses.
        /// Uncontended, which is every slot with one owner, it is the same
        /// single read-modify-write; it retries only while another thread is
        /// moving the same slot.
        fn closeCensus(s: *Slot) void {
            var cur = @atomicLoad(u64, &s.census, .monotonic);
            while (true) {
                const remaining = borrowingOf(cur) -% 1;
                const gen = quiesceOf(cur);
                const next: u64 = if (remaining == 0)
                    @as(u64, gen +% 1) << 32
                else
                    (@as(u64, gen) << 32) | remaining;
                if (@cmpxchgWeak(u64, &s.census, cur, next, .acq_rel, .monotonic)) |actual| {
                    cur = actual;
                    continue;
                }
                return;
            }
        }

        /// Serialises writers against each other. See the header: the barrier is
        /// one word, and one word cannot tell two writers apart.
        var writers_mutex: py.Mutex = .{};

        /// Writers that had to wait for another writer, and writers that gave up
        /// waiting for the read windows to drain. The first says the exclusion
        /// is doing something; the second is the only thing here that turns into
        /// a refused registration.
        var exclusive_writer_waits: u64 = 0;
        var exclusive_timeouts: u64 = 0;

        /// The deadline the drain loop reads. It is `EXCLUSIVE_TIMEOUT_NS` in
        /// every build; it is a variable so that this file's own tests can drive
        /// the refusal path in milliseconds instead of waiting out five seconds
        /// to watch what a give-up leaves behind.
        var exclusive_timeout_ns: i128 = EXCLUSIVE_TIMEOUT_NS;

        /// What the exclusive window has had to do. A snapshot, for a stats
        /// surface.
        pub const ExclusiveStats = struct {
            writer_waits: u64,
            timeouts: u64,
        };

        pub fn exclusiveStats() ExclusiveStats {
            return .{
                .writer_waits = @atomicLoad(u64, &exclusive_writer_waits, .monotonic),
                .timeouts = @atomicLoad(u64, &exclusive_timeouts, .monotonic),
            };
        }

        /// Take the table exclusively. On success the caller owns it until
        /// `endExclusive`; on failure nothing has been changed, the barrier is
        /// down and the writers' mutex is released — so a caller answered
        /// `false` holds NOTHING and must not call `endExclusive`.
        pub fn beginExclusive() bool {
            if (!config.detach_for_wait) return claimExclusive();
            const saved = py.PyEval_SaveThread();
            const got = claimExclusive();
            py.PyEval_RestoreThread(saved);
            return got;
        }

        /// The claim itself, with no Python in it. Separate from
        /// `beginExclusive` so that this file's tests can drive the exclusion of
        /// a detaching instantiation without an interpreter to detach from; the
        /// detach around it is three lines with no state of its own, and the
        /// bridge's threaded Python test is what exercises it.
        fn claimExclusive() bool {
            if (!writers_mutex.tryLock()) {
                _ = @atomicRmw(u64, &exclusive_writer_waits, .Add, 1, .monotonic);
                // The owner of the exclusive window runs Python inside it (a
                // registration raises its refusal, stores references), so a
                // writer that waits here must not be attached: the owner can be
                // stopped at a safe point for a pause, and the pause would then
                // wait on this thread. A detaching instantiation arrives here
                // already detached, and a thread with no thread state waits as a
                // plain lock would.
                writers_mutex.lockDetaching();
            }
            @atomicStore(u32, &table_barrier, 1, .seq_cst);
            const start = py.nanoTimestamp();
            for (&slot_pool) |*s| {
                while (windowCount(s) != 0) {
                    if (py.nanoTimestamp() - start > exclusive_timeout_ns) {
                        @atomicStore(u32, &table_barrier, 0, .release);
                        _ = @atomicRmw(u64, &exclusive_timeouts, .Add, 1, .monotonic);
                        writers_mutex.unlock();
                        return false;
                    }
                    std.Thread.yield() catch {};
                }
            }
            return true;
        }

        /// Lower the barrier and let the next writer in. Only ever called after
        /// a `beginExclusive` that answered `true`.
        pub fn endExclusive() void {
            @atomicStore(u32, &table_barrier, 0, .release);
            writers_mutex.unlock();
        }

        /// A displaced allocation plus the census reading that says when letting
        /// go of it is safe. `free_fn` runs exactly once, with `ctx`, from a
        /// registration call — so a free that touches Python always runs on a
        /// thread that has an attached thread state.
        const Retired = struct {
            ctx: *anyopaque,
            free_fn: *const fn (ctx: *anyopaque) void,
            /// Per-slot quiesce generation that must be reached before `ctx` can
            /// go.
            targets: *[config.slots]u32,
        };

        var retire_mutex: py.Mutex = .{};
        var retired: std.ArrayList(Retired) = .empty;

        /// Hand `ctx` over to be freed once every reader that could be inside it
        /// has finished. Must be called AFTER the replacement is published, so
        /// that no reader starting later can reach `ctx`.
        ///
        /// A retirement that cannot record its census (out of memory) returns
        /// false and frees nothing — the caller keeps the allocation rather than
        /// risking a live reader, which strands memory but never corrupts a
        /// read.
        pub fn retire(ctx: *anyopaque, free_fn: *const fn (ctx: *anyopaque) void) bool {
            // bounded: one census value per slot in the fixed pool above, so this is the same
            // compile-time size and the loop that fills it walks slot_pool itself.
            const targets = allocator.create([config.slots]u32) catch return false;
            for (&slot_pool, 0..) |*s, i| {
                const census = @atomicLoad(u64, &s.census, .seq_cst);
                // A slot with nothing borrowing is already past this retirement,
                // whoever else may later borrow on it — a later reader can only
                // find the replacement. A slot with a borrower has to be seen
                // empty once more, and the generation is how that is observed
                // after the fact rather than caught in the act.
                targets[i] = quiesceOf(census) +% @intFromBool(borrowingOf(census) != 0);
            }
            retire_mutex.lock();
            defer retire_mutex.unlock();
            retired.append(allocator, .{ .ctx = ctx, .free_fn = free_fn, .targets = targets }) catch {
                allocator.destroy(targets);
                return false;
            };
            return true;
        }

        fn quiesced(targets: *const [config.slots]u32) bool {
            for (&slot_pool, 0..) |*s, i| {
                const gen = quiesceOf(@atomicLoad(u64, &s.census, .acquire));
                // Wrap-safe "the generation has reached the target": the
                // difference stays in the upper half of the u32 range until the
                // target is passed.
                if (gen -% targets[i] >= 0x8000_0000) return false;
            }
            return true;
        }

        /// Free everything whose grace period has elapsed. Driven from
        /// registration and from table teardown, never from the read path.
        ///
        /// The due entries are taken off the list under `retire_mutex` and
        /// freed after it is released. A `free_fn` drops Python references —
        /// a displaced handler, a router's bindings — and a last reference runs
        /// a finalizer: arbitrary Python, which can stop at a safe point for a
        /// stop-the-world pause, or register a route and so call `retire`, which
        /// takes this same mutex. Held across that, the first is a thread the
        /// pause waits on blocked behind a thread the pause has stopped, and
        /// the second is a thread waiting on a lock it holds itself.
        pub fn reclaim() void {
            var due: std.ArrayList(Retired) = .empty;
            defer due.deinit(allocator);
            {
                retire_mutex.lock();
                defer retire_mutex.unlock();
                var i: usize = 0;
                while (i < retired.items.len) {
                    const item = retired.items[i];
                    if (!quiesced(item.targets)) {
                        i += 1;
                        continue;
                    }
                    // Out of memory for the batch: what is left stays on the
                    // list for the next reclaim, which strands nothing for good
                    // and frees nothing early.
                    due.append(allocator, item) catch break;
                    _ = retired.swapRemove(i);
                }
            }
            for (due.items) |item| {
                allocator.destroy(item.targets);
                item.free_fn(item.ctx);
            }
        }

        /// How many displaced allocations are still waiting for their grace
        /// period. Exposed so a test can assert that re-registration does not
        /// accumulate them.
        pub fn pendingRetired() usize {
            retire_mutex.lock();
            defer retire_mutex.unlock();
            return retired.items.len;
        }

        /// The bytes a table hands out — a handler key, say — outlive the read
        /// window, so a re-registration cannot free the displaced slice
        /// outright. The slice header is boxed so it can travel through the
        /// type-erased retirement list, and it carries its own allocator because
        /// the caller need not be using the one this file allocates its
        /// bookkeeping from. Strands the allocation if the retirement itself
        /// cannot be recorded — never frees early.
        pub fn retireBytes(alloc: std.mem.Allocator, bytes: []const u8) void {
            const box = alloc.create(RetiredBytes) catch return;
            box.* = .{ .alloc = alloc, .bytes = @constCast(bytes) };
            if (!retire(box, RetiredBytes.free)) alloc.destroy(box);
        }

        const RetiredBytes = struct {
            alloc: std.mem.Allocator,
            bytes: []u8,

            fn free(ctx: *anyopaque) void {
                const self: *RetiredBytes = @ptrCast(@alignCast(ctx));
                const alloc = self.alloc;
                alloc.free(self.bytes);
                alloc.destroy(self);
            }
        };
    };
}

// ── Tests ────────────────────────────────────────────────────────────────────
//
// Both instantiations are exercised here, against the SAME types the two tables
// use — `ReaderEpoch` memoises on its argument, so naming the shared configs is
// naming the production statics. Privacy in Zig is per file, so these reach the
// internals (`slot_pool`, `slot_cursor`, `claimExclusive`) the way the two
// copies' own tests used to reach their own.
//
// The detaching instantiation is claimed through `claimExclusive`: the test
// binary links libpython but never initialises an interpreter, so there is no
// thread state to release. What the detach wraps is exactly this function, and
// the bridge's threaded Python test is where the wrapper itself runs.

const Table = ReaderEpoch(route_table_config);
const Bridge = ReaderEpoch(router_bridge_config);

test "the read window nests and unwinds on one slot, in both instantiations" {
    var ts = Table.Slot{};
    Table.enter(&ts);
    try std.testing.expectEqual(@as(u32, 1), ts.in_window);
    Table.enter(&ts);
    try std.testing.expectEqual(@as(u32, 2), ts.in_window);
    // The table's windows are counted apart from its borrows, so opening one
    // leaves the census — what retirement reads — alone.
    try std.testing.expectEqual(@as(u32, 0), Table.borrowingOf(ts.census));
    Table.leave(&ts);
    Table.leave(&ts);
    try std.testing.expectEqual(@as(u32, 0), ts.in_window);

    var bs = Bridge.Slot{};
    Bridge.enter(&bs);
    try std.testing.expectEqual(@as(u32, 1), Bridge.borrowingOf(bs.census));
    Bridge.enter(&bs);
    try std.testing.expectEqual(@as(u32, 2), Bridge.borrowingOf(bs.census));
    Bridge.leave(&bs);
    Bridge.leave(&bs);
    try std.testing.expectEqual(@as(u32, 0), Bridge.borrowingOf(bs.census));
    // And the bridge's window IS its borrow, so closing the last one advanced
    // the quiesce generation that retirement waits on.
    try std.testing.expectEqual(@as(u32, 1), Bridge.quiesceOf(bs.census));
}

test "the quiesce generation advances only when the last borrower on a slot leaves" {
    var s = Table.Slot{};
    Table.beginBorrow(&s);
    try std.testing.expectEqual(@as(u32, 1), Table.borrowingOf(s.census));
    try std.testing.expectEqual(@as(u32, 0), Table.quiesceOf(s.census));
    // A second borrow on the same slot — which is what two threads whose slot
    // indices collided have.
    Table.beginBorrow(&s);
    try std.testing.expectEqual(@as(u32, 2), Table.borrowingOf(s.census));
    Table.endBorrow(&s);
    // One of the two is gone, but the slot is not empty, so nothing that was
    // borrowing when it was full may be released yet.
    try std.testing.expectEqual(@as(u32, 1), Table.borrowingOf(s.census));
    try std.testing.expectEqual(@as(u32, 0), Table.quiesceOf(s.census));
    Table.endBorrow(&s);
    try std.testing.expectEqual(@as(u32, 0), Table.borrowingOf(s.census));
    try std.testing.expectEqual(@as(u32, 1), Table.quiesceOf(s.census));
    // And an empty slot that fills and empties again keeps counting.
    Table.beginBorrow(&s);
    Table.endBorrow(&s);
    try std.testing.expectEqual(@as(u32, 2), Table.quiesceOf(s.census));
}

test "the generation counter wrapping does not release memory early" {
    var s = Bridge.Slot{};
    // One reader in flight, with the generation one short of wrapping.
    s.census = (@as(u64, 0xFFFF_FFFF) << 32) | 1;
    const target = Bridge.quiesceOf(s.census) +% @intFromBool(Bridge.borrowingOf(s.census) != 0);
    try std.testing.expectEqual(@as(u32, 0), target); // wrapped
    try std.testing.expect(Bridge.quiesceOf(s.census) -% target >= 0x8000_0000);
    Bridge.leave(&s);
    try std.testing.expectEqual(@as(u32, 0), Bridge.quiesceOf(s.census));
    try std.testing.expect(Bridge.quiesceOf(s.census) -% target < 0x8000_0000);
}

test "a borrow taken before the barrier went up is respected by the writer" {
    // The ordering the whole scheme rests on. A reader opens its window, a
    // writer raises the barrier: the writer must see that window and wait,
    // rather than finding an empty pool and rebuilding under the reader.
    const Held = struct {
        var claimed: std.atomic.Value(bool) = .init(false);
        fn writer() void {
            if (!Table.claimExclusive()) return;
            claimed.store(true, .release);
            Table.endExclusive();
        }
    };
    Held.claimed.store(false, .monotonic);

    const reader_slot = Table.slot();
    Table.enter(reader_slot);
    const t = try std.Thread.spawn(.{}, Held.writer, .{});
    py.sleep(20 * std.time.ns_per_ms);
    try std.testing.expect(!Held.claimed.load(.acquire));
    Table.leave(reader_slot);
    t.join();
    try std.testing.expect(Held.claimed.load(.acquire));
}

test "an idle table is claimed exclusively and released" {
    const s = Table.slot();
    Table.enter(s);
    Table.leave(s);
    try std.testing.expect(Table.claimExclusive());
    Table.endExclusive();
    // The window is available again once the barrier is down.
    Table.enter(s);
    Table.leave(s);
}

test "a reader arriving at the route table while the barrier is up waits" {
    const Gate = struct {
        var entered: std.atomic.Value(bool) = .init(false);
        fn reader() void {
            const s = Table.slot();
            Table.enter(s);
            entered.store(true, .release);
            Table.leave(s);
        }
    };
    Gate.entered.store(false, .monotonic);

    try std.testing.expect(Table.claimExclusive());
    const t = try std.Thread.spawn(.{}, Gate.reader, .{});
    py.sleep(20 * std.time.ns_per_ms);
    try std.testing.expect(!Gate.entered.load(.acquire));
    Table.endExclusive();
    t.join();
    try std.testing.expect(Gate.entered.load(.acquire));
}

test "a bridge reader holding a window is waited for, not walked over" {
    const Held = struct {
        var claimed: std.atomic.Value(bool) = .init(false);
        fn writer() void {
            if (!Bridge.claimExclusive()) return;
            claimed.store(true, .release);
            Bridge.endExclusive();
        }
    };
    Held.claimed.store(false, .monotonic);

    const reader_slot = Bridge.slot();
    Bridge.enter(reader_slot);
    const t = try std.Thread.spawn(.{}, Held.writer, .{});
    py.sleep(20 * std.time.ns_per_ms);
    try std.testing.expect(!Held.claimed.load(.acquire));
    Bridge.leave(reader_slot);
    t.join();
    try std.testing.expect(Held.claimed.load(.acquire));
}

test "a reader arriving while the barrier is up waits instead of reading" {
    const Gate = struct {
        var entered: std.atomic.Value(bool) = .init(false);
        fn reader() void {
            const s = Bridge.slot();
            Bridge.enter(s);
            entered.store(true, .release);
            Bridge.leave(s);
        }
    };
    Gate.entered.store(false, .monotonic);

    try std.testing.expect(Bridge.claimExclusive());
    const t = try std.Thread.spawn(.{}, Gate.reader, .{});
    py.sleep(20 * std.time.ns_per_ms);
    try std.testing.expect(!Gate.entered.load(.acquire));
    Bridge.endExclusive();
    t.join();
    try std.testing.expect(Gate.entered.load(.acquire));
}

test "a second writer on the route table waits for the first instead of sharing it" {
    // What the exclusion is for. Without it both callers raise the same one-word
    // barrier, both believe they own the table, and the first to finish lowers
    // the barrier under the second — which is then rebuilding while dispatch
    // walks it.
    const Second = struct {
        var inside: std.atomic.Value(bool) = .init(false);
        var done: std.atomic.Value(bool) = .init(false);
        fn writer() void {
            if (!Table.claimExclusive()) return;
            inside.store(true, .release);
            Table.endExclusive();
            done.store(true, .release);
        }
    };
    Second.inside.store(false, .monotonic);
    Second.done.store(false, .monotonic);
    const before = Table.exclusiveStats();

    try std.testing.expect(Table.claimExclusive());
    const t = try std.Thread.spawn(.{}, Second.writer, .{});
    // Long enough that a second writer which was NOT excluded would have raised
    // the barrier, found every slot idle and returned.
    py.sleep(50 * std.time.ns_per_ms);
    try std.testing.expect(!Second.inside.load(.acquire));
    // And the table is still barred while the first writer holds it.
    try std.testing.expectEqual(@as(u32, 1), @atomicLoad(u32, &Table.table_barrier, .acquire));

    Table.endExclusive();
    t.join();
    try std.testing.expect(Second.done.load(.acquire));
    // The barrier is down exactly once, by the writer that lowered it last.
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &Table.table_barrier, .acquire));

    const after = Table.exclusiveStats();
    try std.testing.expectEqual(before.writer_waits + 1, after.writer_waits);
    try std.testing.expectEqual(before.timeouts, after.timeouts);
}

test "a second writer on the bridge waits for the first instead of sharing it" {
    // The same property on the instantiation that had no exclusion of its own —
    // it relied on four call sites in one file each taking a registry mutex
    // first, which nothing here enforced and nothing there stated.
    const Second = struct {
        var inside: std.atomic.Value(bool) = .init(false);
        var done: std.atomic.Value(bool) = .init(false);
        fn writer() void {
            if (!Bridge.claimExclusive()) return;
            inside.store(true, .release);
            Bridge.endExclusive();
            done.store(true, .release);
        }
    };
    Second.inside.store(false, .monotonic);
    Second.done.store(false, .monotonic);
    const before = Bridge.exclusiveStats();

    try std.testing.expect(Bridge.claimExclusive());
    const t = try std.Thread.spawn(.{}, Second.writer, .{});
    py.sleep(50 * std.time.ns_per_ms);
    try std.testing.expect(!Second.inside.load(.acquire));
    try std.testing.expectEqual(@as(u32, 1), @atomicLoad(u32, &Bridge.table_barrier, .acquire));

    Bridge.endExclusive();
    t.join();
    try std.testing.expect(Second.done.load(.acquire));
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &Bridge.table_barrier, .acquire));

    const after = Bridge.exclusiveStats();
    try std.testing.expectEqual(before.writer_waits + 1, after.writer_waits);
    try std.testing.expectEqual(before.timeouts, after.timeouts);
}

test "writers run one at a time however many arrive at once" {
    // Eight threads racing at the bridge's barrier. If the window were shared
    // the overlap counter would see more than one writer inside at a time; the
    // mutex makes the maximum observed concurrency exactly one, and every writer
    // still gets its turn.
    const Race = struct {
        const WRITERS: usize = 8;
        const ROUNDS: usize = 16;
        var inside: std.atomic.Value(u32) = .init(0);
        var max_seen: std.atomic.Value(u32) = .init(0);
        var completed: std.atomic.Value(u32) = .init(0);
        fn writer() void {
            var n: usize = 0;
            while (n < ROUNDS) : (n += 1) {
                if (!Bridge.claimExclusive()) continue;
                const now = inside.fetchAdd(1, .acq_rel) + 1;
                _ = max_seen.fetchMax(now, .acq_rel);
                // Hold it briefly so an unexcluded second writer would overlap.
                py.sleep(100 * std.time.ns_per_us);
                _ = inside.fetchSub(1, .acq_rel);
                Bridge.endExclusive();
                _ = completed.fetchAdd(1, .acq_rel);
            }
        }
    };
    Race.inside.store(0, .monotonic);
    Race.max_seen.store(0, .monotonic);
    Race.completed.store(0, .monotonic);

    var threads: [Race.WRITERS]std.Thread = undefined;
    for (&threads) |*t| t.* = try std.Thread.spawn(.{}, Race.writer, .{});
    for (&threads) |*t| t.join();

    try std.testing.expectEqual(@as(u32, 1), Race.max_seen.load(.acquire));
    try std.testing.expectEqual(@as(u32, 0), Race.inside.load(.acquire));
    try std.testing.expectEqual(
        @as(u32, Race.WRITERS * Race.ROUNDS),
        Race.completed.load(.acquire),
    );
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &Bridge.table_barrier, .acquire));
}

test "a writer that gives up waiting holds nothing" {
    // The refusal path has to hand back everything the claim took, or one wedged
    // reader would lock registration out for the life of the process: the
    // barrier stays up and the next writer blocks on a mutex whose owner already
    // returned.
    const saved = Bridge.exclusive_timeout_ns;
    defer Bridge.exclusive_timeout_ns = saved;
    Bridge.exclusive_timeout_ns = 20 * std.time.ns_per_ms;

    const before = Bridge.exclusiveStats();
    const reader_slot = Bridge.slot();
    Bridge.enter(reader_slot); // a window the writer cannot drain

    try std.testing.expect(!Bridge.claimExclusive());
    try std.testing.expectEqual(before.timeouts + 1, Bridge.exclusiveStats().timeouts);
    // Barrier down, so reads are not shut out by a registration that failed.
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &Bridge.table_barrier, .acquire));

    Bridge.leave(reader_slot);

    // And the mutex was released: the next writer takes it without waiting,
    // which is the observable difference between "handed back" and "leaked".
    const waits = Bridge.exclusiveStats().writer_waits;
    Bridge.exclusive_timeout_ns = saved;
    try std.testing.expect(Bridge.claimExclusive());
    Bridge.endExclusive();
    try std.testing.expectEqual(waits, Bridge.exclusiveStats().writer_waits);
}

test "a route-table writer that gives up waiting holds nothing either" {
    const saved = Table.exclusive_timeout_ns;
    defer Table.exclusive_timeout_ns = saved;
    Table.exclusive_timeout_ns = 20 * std.time.ns_per_ms;

    const before = Table.exclusiveStats();
    const reader_slot = Table.slot();
    Table.enter(reader_slot);

    try std.testing.expect(!Table.claimExclusive());
    try std.testing.expectEqual(before.timeouts + 1, Table.exclusiveStats().timeouts);
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &Table.table_barrier, .acquire));

    Table.leave(reader_slot);

    const waits = Table.exclusiveStats().writer_waits;
    Table.exclusive_timeout_ns = saved;
    try std.testing.expect(Table.claimExclusive());
    Table.endExclusive();
    try std.testing.expectEqual(waits, Table.exclusiveStats().writer_waits);
}

test "retired memory is held until the borrowing reader ends" {
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    Probe.freed = false;
    const s = Table.slot();
    Table.beginBorrow(s);
    var sentinel: u8 = 0;
    try std.testing.expect(Table.retire(&sentinel, Probe.free));
    Table.reclaim();
    try std.testing.expect(!Probe.freed);
    try std.testing.expectEqual(@as(usize, 1), Table.pendingRetired());
    Table.endBorrow(s);
    Table.reclaim();
    try std.testing.expect(Probe.freed);
    try std.testing.expectEqual(@as(usize, 0), Table.pendingRetired());
}

test "a borrow that outlives its window still holds a retirement back" {
    // The streaming shape, which is the reason the route table has two counters.
    // The response has left the table-read window — the trie walk is long over —
    // and is still using what it found, so a route replaced now must wait for
    // it.
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    Probe.freed = false;
    const s = Table.slot();
    Table.beginBorrow(s);
    Table.enter(s);
    Table.leave(s); // the walk is done; the stream keeps what it found
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &s.in_window, .acquire));

    // A writer can therefore take the table — a long-lived stream must not block
    // registration — and the retirement it makes still waits for the stream.
    try std.testing.expect(Table.claimExclusive());
    Table.endExclusive();

    var sentinel: u8 = 0;
    try std.testing.expect(Table.retire(&sentinel, Probe.free));
    Table.reclaim();
    try std.testing.expect(!Probe.freed);

    Table.endBorrow(s);
    Table.reclaim();
    try std.testing.expect(Probe.freed);
}

test "a retired bridge router is destroyed only after the resolve inside it leaves" {
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    Probe.freed = false;
    const s = Bridge.slot();
    Bridge.enter(s);
    var sentinel: u8 = 0;
    try std.testing.expect(Bridge.retire(&sentinel, Probe.free));
    Bridge.reclaim();
    try std.testing.expect(!Probe.freed);
    try std.testing.expectEqual(@as(usize, 1), Bridge.pendingRetired());
    Bridge.leave(s);
    Bridge.reclaim();
    try std.testing.expect(Probe.freed);
    try std.testing.expectEqual(@as(usize, 0), Bridge.pendingRetired());
}

test "a reader that starts after the retirement does not hold it back" {
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    Probe.freed = false;
    var sentinel: u8 = 0;
    try std.testing.expect(Bridge.retire(&sentinel, Probe.free));
    // A reader that began after the replacement was published can only find the
    // replacement, so it holds nothing back.
    const s = Bridge.slot();
    Bridge.enter(s);
    Bridge.reclaim();
    try std.testing.expect(Probe.freed);
    Bridge.leave(s);
}

test "retirement on one slot does not wait on an unrelated idle slot" {
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    Probe.freed = false;
    // A slot that has served before and is idle now must not look like one that
    // is mid-borrow.
    const s = Table.slot();
    Table.beginBorrow(s);
    Table.endBorrow(s);
    var sentinel: u8 = 0;
    try std.testing.expect(Table.retire(&sentinel, Probe.free));
    Table.reclaim();
    try std.testing.expect(Probe.freed);
}

test "a slot shared by two threads holds retired memory until both borrowers finish" {
    // The slot pool is fixed and slot indices are taken modulo its size, so two
    // threads DO land on one slot. The second thread here is driven through the
    // first thread's slot pointer, which is exactly what `slot()` hands a thread
    // whose index collided.
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    const Sharer = struct {
        var done: std.atomic.Value(bool) = .init(false);
        /// A whole request by the OTHER thread on the same slot: it began after
        /// the retirement, so it points at the new table and holds nothing back.
        fn serve(shared: *Table.Slot) void {
            Table.beginBorrow(shared);
            Table.endBorrow(shared);
            done.store(true, .release);
        }
    };
    Probe.freed = false;
    Sharer.done.store(false, .monotonic);

    const shared = Table.slot();
    Table.beginBorrow(shared); // this thread's request, live across the retirement
    var sentinel: u8 = 0;
    try std.testing.expect(Table.retire(&sentinel, Probe.free));

    const t = try std.Thread.spawn(.{}, Sharer.serve, .{shared});
    t.join();
    try std.testing.expect(Sharer.done.load(.acquire));

    // The other thread's request has completed. That says nothing about ours,
    // which is still dereferencing the retired table.
    Table.reclaim();
    try std.testing.expect(!Probe.freed);
    try std.testing.expectEqual(@as(usize, 1), Table.pendingRetired());

    Table.endBorrow(shared);
    Table.reclaim();
    try std.testing.expect(Probe.freed);
    try std.testing.expectEqual(@as(usize, 0), Table.pendingRetired());
}

test "a recycled slot is one that reads quiet, not whatever the cursor landed on" {
    // The state this is about: the pool has been handed out once, so the next
    // thread must reuse a slot. Drive the cursor there rather than spawning five
    // hundred threads.
    const saved_cursor = @atomicLoad(usize, &Table.slot_cursor, .monotonic);
    const saved_recycles = @atomicLoad(u64, &Table.slot_recycles, .monotonic);
    const saved_shares = @atomicLoad(u64, &Table.slot_busy_shares, .monotonic);
    defer {
        @atomicStore(usize, &Table.slot_cursor, saved_cursor, .monotonic);
        @atomicStore(u64, &Table.slot_recycles, saved_recycles, .monotonic);
        @atomicStore(u64, &Table.slot_busy_shares, saved_shares, .monotonic);
    }
    @atomicStore(usize, &Table.slot_cursor, Table.SLOTS, .monotonic);

    // Slot 0 is where a bare `cursor % SLOTS` would send the next thread. Put a
    // live request on it — a long-lived stream, say.
    const wrapped = &Table.slot_pool[0];
    Table.beginBorrow(wrapped);
    defer Table.endBorrow(wrapped);

    const Claimer = struct {
        var got: ?*Table.Slot = null;
        fn take() void {
            got = Table.claimSlot();
        }
    };
    Claimer.got = null;
    const t = try std.Thread.spawn(.{}, Claimer.take, .{});
    t.join();

    try std.testing.expect(Claimer.got != null);
    // Not the busy one, and still inside the pool.
    try std.testing.expect(Claimer.got.? != wrapped);
    try std.testing.expect(@intFromPtr(Claimer.got.?) >= @intFromPtr(&Table.slot_pool[0]));
    try std.testing.expect(@intFromPtr(Claimer.got.?) <= @intFromPtr(&Table.slot_pool[Table.SLOTS - 1]));
    // It was a recycle, and it did not have to share a live slot.
    try std.testing.expectEqual(saved_recycles + 1, @atomicLoad(u64, &Table.slot_recycles, .monotonic));
    try std.testing.expectEqual(saved_shares, @atomicLoad(u64, &Table.slot_busy_shares, .monotonic));
}

test "a retirement taken while a slot is busy is not held by the NEXT thread too" {
    // What the rule buys. A stream holds slot 0; a route is replaced while it is
    // holding it, so the retirement waits for slot 0 to empty. A thread that
    // starts dispatching now must not land on slot 0, because its requests would
    // overlap the stream's borrow and the slot would never be observed empty —
    // the retirement would then wait on traffic rather than on the stream.
    const Probe = struct {
        var freed: bool = false;
        fn free(ctx: *anyopaque) void {
            _ = ctx;
            freed = true;
        }
    };
    Probe.freed = false;
    const saved_cursor = @atomicLoad(usize, &Table.slot_cursor, .monotonic);
    defer @atomicStore(usize, &Table.slot_cursor, saved_cursor, .monotonic);
    @atomicStore(usize, &Table.slot_cursor, Table.SLOTS, .monotonic);

    const stream = &Table.slot_pool[0];
    Table.beginBorrow(stream); // the stream, open across the replacement

    var sentinel: u8 = 0;
    try std.testing.expect(Table.retire(&sentinel, Probe.free));

    // A newly arrived thread serves request after request on whatever slot it
    // was given.
    const Newcomer = struct {
        var slot_used: ?*Table.Slot = null;
        fn serve() void {
            const s = Table.claimSlot();
            slot_used = s;
            var n: usize = 0;
            while (n < 64) : (n += 1) {
                Table.beginBorrow(s);
                Table.endBorrow(s);
            }
        }
    };
    Newcomer.slot_used = null;
    const t = try std.Thread.spawn(.{}, Newcomer.serve, .{});
    t.join();
    try std.testing.expect(Newcomer.slot_used.? != stream);

    // The stream is still open, so the retirement is still waiting — on the
    // stream, and on nothing else.
    Table.reclaim();
    try std.testing.expect(!Probe.freed);

    Table.endBorrow(stream);
    Table.reclaim();
    try std.testing.expect(Probe.freed);
}

test "with every slot busy a claim shares one rather than inventing a slot" {
    const saved_cursor = @atomicLoad(usize, &Bridge.slot_cursor, .monotonic);
    const saved_shares = @atomicLoad(u64, &Bridge.slot_busy_shares, .monotonic);
    defer {
        @atomicStore(usize, &Bridge.slot_cursor, saved_cursor, .monotonic);
        @atomicStore(u64, &Bridge.slot_busy_shares, saved_shares, .monotonic);
    }
    // Wrap to a known index and make the whole pool look mid-read.
    const base: usize = 7;
    @atomicStore(usize, &Bridge.slot_cursor, Bridge.SLOTS * 3 + base, .monotonic);
    for (&Bridge.slot_pool) |*s| Bridge.enter(s);
    defer for (&Bridge.slot_pool) |*s| Bridge.leave(s);

    const Claimer = struct {
        var got: ?*Bridge.Slot = null;
        fn take() void {
            got = Bridge.claimSlot();
        }
    };
    Claimer.got = null;
    const t = try std.Thread.spawn(.{}, Claimer.take, .{});
    t.join();

    // The cursor wraps: index (SLOTS * 3 + base) % SLOTS.
    try std.testing.expectEqual(&Bridge.slot_pool[base], Claimer.got.?);
    try std.testing.expectEqual(saved_shares + 1, @atomicLoad(u64, &Bridge.slot_busy_shares, .monotonic));
}

test "a thread keeps one slot, and slot assignment never runs out" {
    const s = Table.slot();
    // Repeat calls on the same thread are the same slot, and cost no assignment.
    const cursor = @atomicLoad(usize, &Table.slot_cursor, .monotonic);
    try std.testing.expectEqual(s, Table.slot());
    try std.testing.expectEqual(cursor, @atomicLoad(usize, &Table.slot_cursor, .monotonic));
    try std.testing.expect(@intFromPtr(s) >= @intFromPtr(&Table.slot_pool[0]));
    try std.testing.expect(@intFromPtr(s) <= @intFromPtr(&Table.slot_pool[Table.SLOTS - 1]));

    // A fresh thread gets its own slot and advances the cursor exactly once.
    const Spawned = struct {
        var got: ?*Table.Slot = null;
        fn take() void {
            got = Table.slot();
        }
    };
    Spawned.got = null;
    const t = try std.Thread.spawn(.{}, Spawned.take, .{});
    t.join();
    try std.testing.expectEqual(cursor + 1, @atomicLoad(usize, &Table.slot_cursor, .monotonic));
    try std.testing.expect(Spawned.got != null);
}

test "the two instantiations own separate statics" {
    // The reason the config carries a name. If these were one type the bridge's
    // barrier would bar the server's dispatch and a Python `Router.__del__`
    // would wait on an HTTP stream.
    try std.testing.expect(@intFromPtr(&Table.slot_pool[0]) != @intFromPtr(&Bridge.slot_pool[0]));
    try std.testing.expect(@intFromPtr(&Table.table_barrier) != @intFromPtr(&Bridge.table_barrier));
    try std.testing.expect(Table.Slot != Bridge.Slot);

    try std.testing.expect(Table.claimExclusive());
    // The bridge is untouched by the route table's barrier, and vice versa.
    try std.testing.expectEqual(@as(u32, 0), @atomicLoad(u32, &Bridge.table_barrier, .acquire));
    try std.testing.expect(Bridge.claimExclusive());
    Bridge.endExclusive();
    Table.endExclusive();
}
