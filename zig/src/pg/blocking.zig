//! Blocking sections: every wait this driver makes, and what the waiting thread
//! lets go of while it waits.
//!
//! The driver's waits are few and all of them are here or call in here: a
//! socket read, a socket write, a connect (name resolution included), a
//! condition-variable wait for a pooled connection, a sleep between connect
//! attempts, and the join of the pool's reconnect thread. An embedder whose
//! threads hold something another thread may need while they wait — CPython's
//! attached thread state, which a stop-the-world pause (a garbage collection,
//! a type-cache clear) must see every thread give up before it can proceed —
//! declares `pg_blocking_host` in its root source file with three functions:
//!
//!   release() ?*anyopaque        give it up; the token to take it back, or
//!                                null when the thread held nothing
//!   reacquire(token) void        take it back
//!   holding() bool               whether the thread holds it now
//!
//! Absent (the driver's own tests), every section is empty and compiles away.
//!
//! Sections nest: an inner section finds the thread already released and is
//! empty, so a thread is released once and taken back once however deep the
//! waits it passes through, and the host is never asked to release twice.
//!
//! The one rule a caller carries: a section is begun BEFORE taking any lock the
//! wait inside it may be made under, never with such a lock held. Taking the
//! thread back can itself wait (for a pause another thread asked for), and a
//! thread that waits there while holding a lock an attached thread is blocked
//! on is a deadlock: the pause waits for the attached thread, the attached
//! thread waits for the lock, the lock's holder waits for the pause. The
//! condition-variable waits assert it (`assertReleased`).
const std = @import("std");
const root = @import("root");

/// Whether this build has a host to release to.
pub const has_host = @hasDecl(root, "pg_blocking_host");
const Host = if (has_host) root.pg_blocking_host else struct {};

/// One blocking section. `end` exactly once, by `defer` at the point `begin`
/// was called, so every exit — an error return included — takes back what the
/// section let go of.
pub const Section = struct {
    token: ?*anyopaque,

    pub inline fn end(self: Section) void {
        if (comptime has_host) {
            if (self.token) |t| Host.reacquire(t);
        }
    }
};

/// Begin a blocking section: release what the calling thread holds, if it
/// holds anything. No object of the embedder's may be touched until `end`.
pub inline fn begin() Section {
    if (comptime !has_host) return .{ .token = null };
    return .{ .token = Host.release() };
}

/// A wait made under a lock (a condition-variable wait) must run inside a
/// section that was begun before the lock was taken. Checked in every build
/// that keeps safety checks; free otherwise.
pub inline fn assertReleased() void {
    if (comptime has_host and @import("builtin").optimize.runtimeSafety()) {
        std.debug.assert(!Host.holding());
    }
}
