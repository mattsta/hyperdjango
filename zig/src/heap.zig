//! Shared allocator authority.
//!
//! Production builds use the raw libc allocator (fast, no bookkeeping).
//! `-Dheap-safety=true` swaps in Zig's `SafeAllocator`, which turns heap misuse
//! into a precise, local panic instead of a remote glibc "double free or
//! corruption" abort: a double free, a free of a foreign or corrupted block,
//! and a race between two frees/resizes of one block panic (or fault); every
//! block carries a checksummed footer, and freed memory is never handed out
//! again, so most writes after free fault and the rest are caught when the
//! footer is next checked. Never reusing memory means the heap-safety lane's
//! footprint only grows — it is a diagnostic build, not one to serve with.
//!
//! Leak reporting needs `safe_instance.deinit()` at shutdown, which the Python
//! extension never performs (the interpreter tears down first), so in practice
//! the corruption detectors are what fire. `SafeAllocator` is thread-safe when
//! its backing allocator is; the page allocator is, so it is sound under the
//! free-threaded (no-GIL) runtime.
const std = @import("std");
const build_options = @import("build_options");

pub var safe_instance: std.heap.SafeAllocator = .init(std.heap.page_allocator, .{});

pub const gpa: std.mem.Allocator = if (build_options.heap_safety)
    safe_instance.allocator()
else
    std.heap.c_allocator;
