const std = @import("std");
const Allocator = std.mem.Allocator;

const m = @import("metric.zig");
const Metric = m.Metric;

const RegistryOpts = @import("registry.zig").Opts;

const Opts = struct {
    help: ?[]const u8 = null,
};

pub fn Gauge(comptime V: type) type {
    assertGaugeType(V);
    return union(enum) {
        noop: void,
        impl: Impl,

        const Self = @This();

        pub fn init(comptime name: []const u8, comptime opts: Opts, comptime ropts: RegistryOpts) Self {
            switch (ropts.shouldExclude(name)) {
                true => return .{ .noop = {} },
                false => return .{ .impl = Impl.init(ropts.prefix ++ name, opts) },
            }
        }

        pub fn incr(self: *Self) void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| impl.incr(),
            }
        }

        pub fn set(self: *Self, value: V) void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| impl.set(value),
            }
        }

        pub fn incrBy(self: *Self, value: V) void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| impl.incrBy(value),
            }
        }

        pub fn write(self: *Self, writer: *std.Io.Writer) !void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| return impl.write(writer),
            }
        }

        pub const Impl = struct {
            value: V,
            preamble: []const u8,

            pub fn init(comptime name: []const u8, comptime opts: Opts) Impl {
                return .{
                    .value = 0,
                    .preamble = comptime m.preamble(name, .gauge, true, opts.help),
                };
            }

            pub fn incr(self: *Impl) void {
                self.incrBy(1);
            }

            pub fn incrBy(self: *Impl, value: V) void {
                _ = @atomicRmw(V, &self.value, .Add, value, .monotonic);
            }

            pub fn set(self: *Impl, value: V) void {
                @atomicStore(V, &self.value, value, .monotonic);
            }

            pub fn write(self: *const Impl, writer: *std.Io.Writer) !void {
                try writer.writeAll(self.preamble);
                try m.write(@atomicLoad(V, &self.value, .monotonic), writer);
                return writer.writeByte('\n');
            }
        };
    };
}

fn assertGaugeType(comptime T: type) void {
    switch (@typeInfo(T)) {
        .float, .int => return,
        else => {},
    }
    @compileError("Gauge metric must be an integer or float, got: " ++ @typeName(T));
}

const t = @import("t.zig");
test "Gauge: noop incr/incrBy/set" {
    // these should just not crash
    var c = Gauge(u32){ .noop = {} };
    c.incr();
    c.incrBy(10);
    c.set(100);

    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();
    try c.write(&writer.writer);
    const buf = writer.writer.buffered();
    try t.expectEqual(0, buf.len);
}

test "Gauge: incr/incrBy/set" {
    var g = Gauge(i32).init("t1", .{}, .{});

    g.incr();
    try t.expectEqual(1, g.impl.value);

    g.incrBy(10);
    try t.expectEqual(11, g.impl.value);

    g.incrBy(-2);
    try t.expectEqual(9, g.impl.value);

    g.set(-10);
    try t.expectEqual(-10, g.impl.value);
}

test "Gauge: write" {
    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();

    var g = Gauge(i32).init("metric_grp_1_x", .{}, .{});

    {
        g.incr();
        try g.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_grp_1_x gauge\nmetric_grp_1_x 1\n", buf);
    }

    {
        writer.clearRetainingCapacity();
        g.incrBy(399929123);
        try g.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_grp_1_x gauge\nmetric_grp_1_x 399929124\n", buf);
    }

    {
        writer.clearRetainingCapacity();
        g.set(-329);
        try g.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_grp_1_x gauge\nmetric_grp_1_x -329\n", buf);
    }
}

test "Gauge: float incr/incrBy/set" {
    var c = Gauge(f32).init("t1", .{}, .{});
    c.incr();
    try t.expectEqual(1, c.impl.value);
    c.incrBy(-3.9);
    try t.expectEqual(-2.9, c.impl.value);
    c.set(99.9);
    try t.expectEqual(99.9, c.impl.value);
}

test "Gauge: float write" {
    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();

    var c = Gauge(f64).init("metric_g_2_x", .{}, .{});

    {
        c.incr();
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_g_2_x gauge\nmetric_g_2_x 1\n", buf);
    }

    {
        writer.clearRetainingCapacity();
        c.incrBy(-9.2);
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_g_2_x gauge\nmetric_g_2_x -8.2\n", buf);
    }

    {
        writer.clearRetainingCapacity();
        c.set(8.888);
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_g_2_x gauge\nmetric_g_2_x 8.888\n", buf);
    }
}
