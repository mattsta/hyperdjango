const std = @import("std");
const Allocator = std.mem.Allocator;

const m = @import("metric.zig");

const RegistryOpts = @import("registry.zig").Opts;

const Opts = struct {
    help: ?[]const u8 = null,
};

pub fn Counter(comptime V: type) type {
    assertCounterType(V);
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

        pub fn incrBy(self: *Self, count: V) void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| impl.incrBy(count),
            }
        }

        pub fn write(self: *Self, writer: *std.Io.Writer) !void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| return impl.write(writer),
            }
        }

        pub const Impl = struct {
            count: V,
            preamble: []const u8,

            pub fn init(comptime name: []const u8, comptime opts: Opts) Impl {
                return .{
                    .count = 0,
                    .preamble = comptime m.preamble(name, .counter, true, opts.help),
                };
            }

            pub fn incr(self: *Impl) void {
                self.incrBy(1);
            }

            pub fn incrBy(self: *Impl, count: V) void {
                _ = @atomicRmw(V, &self.count, .Add, count, .monotonic);
            }

            pub fn write(self: *const Impl, writer: *std.Io.Writer) !void {
                try writer.writeAll(self.preamble);
                const count = @atomicLoad(V, &self.count, .monotonic);
                try m.write(count, writer);
                return writer.writeByte('\n');
            }
        };
    };
}

fn assertCounterType(comptime T: type) void {
    switch (@typeInfo(T)) {
        .float => return,
        .int => |int| {
            if (int.signedness == .unsigned) return;
        },
        else => {},
    }
    @compileError("Counter metric must be an unsigned integer or a float, got: " ++ @typeName(T));
}

const t = @import("t.zig");
test "Counter: noop incr/incrBy" {
    // these should just not crash
    var c = Counter(u32){ .noop = {} };
    c.incr();
    c.incrBy(10);

    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();
    try c.write(&writer.writer);
    try t.expectEqual(0, writer.writer.end);
}

test "Counter: incr/incrBy" {
    var c = Counter(u32).init("t1", .{}, .{});
    c.incr();
    try t.expectEqual(1, c.impl.count);
    c.incrBy(10);
    try t.expectEqual(11, c.impl.count);
}

test "Counter: write" {
    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();

    var c = Counter(u32).init("metric_cnt_1_x", .{}, .{ .exclude = &.{"t_ex"} });

    {
        c.incr();
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_cnt_1_x counter\nmetric_cnt_1_x 1\n", buf);
    }

    {
        writer.clearRetainingCapacity();
        c.incrBy(399929123);
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_cnt_1_x counter\nmetric_cnt_1_x 399929124\n", buf);
    }
}

test "Counter: exclude" {
    var c = Counter(u32).init("t_ex", .{}, .{ .exclude = &.{"t_ex"} });
    c.incr();

    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();
    try c.write(&writer.writer);
    const buf = writer.writer.buffered();
    try t.expectEqual(0, buf.len);
}

test "Counter: prefix" {
    var c = Counter(u32).init("t1_p", .{}, .{ .prefix = "hello_" });
    c.incr();

    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();
    try c.write(&writer.writer);
    const buf = writer.writer.buffered();
    try t.expectString("# TYPE hello_t1_p counter\nhello_t1_p 1\n", buf);
}

test "Counter: float incr/incrBy" {
    var c = Counter(f32).init("t1", .{}, .{});
    c.incr();
    try t.expectEqual(1, c.impl.count);
    c.incrBy(12.1);
    try t.expectEqual(13.1, c.impl.count);
}

test "Counter: float write" {
    var writer: std.Io.Writer.Allocating = .init(
        t.allocator,
    );
    defer writer.deinit();

    var c = Counter(f64).init("metric_cnt_2_x", .{}, .{});

    {
        c.incr();
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_cnt_2_x counter\nmetric_cnt_2_x 1\n", buf);
    }

    {
        writer.clearRetainingCapacity();
        c.incrBy(123.991);
        try c.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString("# TYPE metric_cnt_2_x counter\nmetric_cnt_2_x 124.991\n", buf);
    }
}
