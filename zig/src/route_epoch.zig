//! Coordination between route-table mutation and the lock-free dispatch path.
//!
//! Route registration is not confined to startup. `server_add_route*`,
//! `server_add_file_route`, `server_add_static_route` and the native/db route
//! entry points are callable at any moment, including while every worker thread
//! is serving. What they touch is exactly what dispatch reads without a lock:
//!
//!   * the radix trie — inserting a path reallocates a node's child array and
//!     frees the old one;
//!   * the per-kind entry maps — a rehash moves every value, so any pointer the
//!     dispatch map holds into one of them dangles;
//!   * the dispatch map itself — a rehash moves the entries whose addresses were
//!     stamped into the trie nodes.
//!
//! So the table read — the trie traversal plus the one dispatch-entry load — is
//! bracketed by `enterTable`/`leaveTable`. That window is bounded by a trie walk;
//! it never waits on a socket or on Python. A writer raises a barrier and waits
//! for every thread to be out of the window, which gives it the trie, the entry
//! maps and the dispatch map entirely to itself. Threads arriving while the
//! barrier is up step back out and wait, so a writer cannot be starved by a
//! steady stream of requests.
//!
//! Deliberately NOT covered by the window: the entry contents a resolved route
//! hands back — the handler key, the entry box, the Python callable — which the
//! request keeps using long after the window closes. A streamed response holds
//! them for as long as the stream lives, so blocking registration on that would
//! let one long-lived connection stall it forever.
//!
//! Those borrows are handled the other way round, by *retirement*. A replaced
//! route's memory is not freed at replacement: it is handed to `retire`, which
//! records which reader slots have a borrower right now, and `reclaim` frees it
//! only once every one of those slots has been seen empty again — at which
//! point every request that was borrowing has finished. `beginRequest`/
//! `endRequest` keep that census. Requests that start later cannot reach the old
//! memory — the replacement was published before the census was taken — so they
//! do not hold it back.
//!
//! Reclamation is driven from registration, not from the dispatch path, and it
//! is conservative by slot: a request that stays open indefinitely (a long-lived
//! stream) holds its slot un-advanced, and retired memory waits for it. That
//! bounds the wait by the longest live request on that slot, never by anything
//! unbounded, and it strands memory rather than freeing something still in use.
//!
//! Cost on the dispatch path is four uncontended read-modify-writes on a
//! cache-line-exclusive slot plus one load of a read-mostly barrier word.
//!
//! ## Where the mechanism lives
//!
//! All of the above is `reader_epoch.ReaderEpoch`, which the Python router
//! bridge instantiates a second time for its own registry. This file is the
//! route table's instantiation and its names: it is a table whose borrows
//! OUTLIVE the read window (that is the streamed response two paragraphs up, and
//! it is why the slot carries a window count and a borrow census rather than one
//! packed word), and it must NOT release the Python thread state around a claim
//! — its claims arrive on threads whose Python state is not this layer's to
//! touch, and its tests run with no interpreter at all.
//!
//! Writers exclude each other inside `beginExclusive`, which takes the epoch's
//! own mutex before raising the barrier: there is no precondition on what a
//! caller holds. Every call site does hold the server's route-registry mutex
//! first, and where it does the lock order is registry then writers — the only
//! order there is, because nothing under here reaches back into a caller's
//! locks. A claim that answers `false` has released everything it took, so the
//! caller must not call `endExclusive`.

const reader_epoch = @import("reader_epoch.zig");

const Epoch = reader_epoch.ReaderEpoch(reader_epoch.route_table_config);

/// One thread's view of the route table, on a cache line of its own.
pub const Slot = Epoch.Slot;

/// This thread's slot, assigned on first dispatch and kept for the thread's life.
pub const slot = Epoch.slot;

/// Enter and leave the table-read window — the trie traversal and the dispatch
/// entry load, which no writer may run underneath.
pub const enterTable = Epoch.enter;
pub const leaveTable = Epoch.leave;

/// Mark the start and end of a request that borrows route-table memory beyond
/// the read window: the entry box it resolved to, the handler key the trie
/// handed it, the Python callable.
pub const beginRequest = Epoch.beginBorrow;
pub const endRequest = Epoch.endBorrow;

/// Take the route table exclusively, and give it back. See the header: the
/// exclusion is inside the claim, and a `false` answer means the caller holds
/// nothing.
pub const beginExclusive = Epoch.beginExclusive;
pub const endExclusive = Epoch.endExclusive;

/// Hand memory over to be freed once every request borrowing it has finished,
/// and free what has reached that point. Retirement must be called AFTER the
/// replacement is published; reclamation is driven from registration, never from
/// the dispatch path.
pub const retire = Epoch.retire;
pub const retireBytes = Epoch.retireBytes;
pub const reclaim = Epoch.reclaim;

/// How many displaced allocations are still waiting for their grace period.
pub const pendingRetired = Epoch.pendingRetired;

/// How slot assignment and the exclusive window have gone over the life of the
/// process, for the route-registry stats surface.
pub const SlotClaims = Epoch.SlotClaims;
pub const slotClaims = Epoch.slotClaims;
pub const ExclusiveStats = Epoch.ExclusiveStats;
pub const exclusiveStats = Epoch.exclusiveStats;
