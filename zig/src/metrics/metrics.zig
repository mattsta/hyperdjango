const std = @import("std");

// ── A lock without an Io (std's is std.Io since 0.16), shared within metrics ──
pub const Mutex = struct {
    inner: std.c.pthread_mutex_t = std.c.PTHREAD_MUTEX_INITIALIZER,
    pub fn lock(self: *Mutex) void {
        _ = std.c.pthread_mutex_lock(&self.inner);
    }
    pub fn unlock(self: *Mutex) void {
        _ = std.c.pthread_mutex_unlock(&self.inner);
    }
};

const counter = @import("counter.zig");
pub const Counter = counter.Counter;

const gauge = @import("gauge.zig");
pub const Gauge = gauge.Gauge;

const histogram = @import("histogram.zig");
pub const Histogram = histogram.Histogram;

pub const RegistryOpts = @import("registry.zig").Opts;

// This allows a library developer to safely use a library-wide metrics
// instance by defaulting all metrics to "noop" variants. Library developers
// can then expose a function to the main application, say:
//   try thelib.initializeMetrics(allocator)
// which then initializes the metrics instance to real implementations.
// Whether or not the application calls in initializeMetrics, the library
// can safely use the metrics instance, sine this function initialized it to
// noop.
pub fn initializeNoop(comptime T: type) T {
    switch (@typeInfo(T)) {
        .@"struct" => |struct_info| {
            var m: T = undefined;
            inline for (struct_info.field_names, struct_info.field_types, struct_info.field_attrs) |field_name, field_type, field_attrs| {
                switch (@typeInfo(field_type)) {
                    .@"union" => @field(m, field_name) = .{ .noop = {} },
                    else => {
                        if (field_attrs.default_value_ptr) |default_value_ptr| {
                            const default_value = @as(*align(1) const field_type, @ptrCast(default_value_ptr)).*;
                            @field(m, field_name) = default_value;
                        }
                    },
                }
            }
            return m;
        },
        else => @compileError("initializeNoop expects a struct"),
    }
}

pub fn write(metrics: anytype, writer: *std.Io.Writer) !void {
    const S = @typeInfo(@TypeOf(metrics)).pointer.child;
    const info = @typeInfo(S).@"struct";

    inline for (info.field_names, info.field_types) |field_name, field_type| {
        switch (@typeInfo(field_type)) {
            .@"union" => try @constCast(&@field(metrics, field_name)).write(writer),
            else => {},
        }
    }
}

test {
    std.testing.refAllDecls(@This());
}
