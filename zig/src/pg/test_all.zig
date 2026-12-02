//! Test aggregator for the vendored pg.zig driver module.
//!
//! `zig build test` roots at src/main.zig, whose module imports `pg` as a
//! separate compilation unit — so the pg module's own ~110 unit tests are never
//! collected. This root pulls every test-bearing pg file into one test binary so
//! `zig build test-pg` runs them (against a live PostgreSQL; see t.zig for the
//! env-driven connection + fixture schema).

const std = @import("std");

// First in the binary: a test that crashes names where. The segfault handler
// is on by default only with runtime safety, so a ReleaseFast run (the CI
// release rung) died with "terminated with signal SEGV" and nothing else --
// not the test, not the address, not the frame -- on a host no one can log
// into. Installed here, a crash prints the signal, the faulting address and
// a stack trace (frame pointers are kept) before it aborts.
test "a crash in any driver test reports where it happened" {
    std.debug.attachSegfaultHandler();
}

test {
    _ = @import("lib.zig");
    _ = @import("conn.zig");
    _ = @import("result.zig");
    _ = @import("reader.zig");
    _ = @import("stream.zig");
    _ = @import("pool.zig");
    _ = @import("types.zig");
    _ = @import("auth.zig");
    _ = @import("listener.zig");
    _ = @import("tls.zig");
    _ = @import("gss.zig");
    _ = @import("cancel.zig");
    _ = @import("fileio.zig");
    _ = @import("pg.zig");
}
