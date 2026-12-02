const std = @import("std");
const Allocator = std.mem.Allocator;

const m = @import("metric.zig");
const Metric = m.Metric;

const RegistryOpts = @import("registry.zig").Opts;

const Opts = struct {
    help: ?[]const u8 = null,
};

pub fn Histogram(comptime V: type, comptime upper_bounds: []const V) type {
    assertHistogramType(V);
    assertUpperBounds(upper_bounds);

    return union(enum) {
        noop: void,
        impl: Impl,

        const Self = @This();

        pub fn init(comptime name: []const u8, comptime opts: Opts, comptime ropts: RegistryOpts) Self {
            switch (ropts.shouldExclude(name)) {
                true => return .{ .noop = {} },
                false => return .{ .impl = comptime Impl.init(ropts.prefix ++ name, opts) },
            }
        }

        pub fn observe(self: *Self, value: V) void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| impl.observe(value),
            }
        }

        pub fn write(self: *Self, writer: *std.Io.Writer) !void {
            switch (self.*) {
                .noop => {},
                .impl => |*impl| return impl.write(writer),
            }
        }

        pub const Impl = struct {
            sum: V,
            count: usize,
            preamble: []const u8,
            buckets: [upper_bounds.len]V,
            output_sum_prefix: []const u8,
            output_count_prefix: []const u8,
            output_bucket_prefixes: [upper_bounds.len][]const u8,
            output_bucket_inf_prefix: []const u8,

            pub fn init(comptime name: []const u8, comptime opts: Opts) Impl {
                comptime {
                    const output_sum_prefix = std.fmt.comptimePrint("\n{s}_sum ", .{name});
                    const output_count_prefix = std.fmt.comptimePrint("\n{s}_count ", .{name});

                    const output_bucket_inf_prefix = std.fmt.comptimePrint("{s}_bucket{{le=\"+Inf\"}} ", .{name});
                    var output_bucket_prefixes: [upper_bounds.len][]const u8 = undefined;

                    for (upper_bounds, 0..) |upper, i| {
                        output_bucket_prefixes[i] = std.fmt.comptimePrint("{s}_bucket{{le=\"{d}\"}} ", .{ name, upper });
                    }

                    return .{
                        .sum = 0,
                        .count = 0,
                        .preamble = m.preamble(name, .histogram, false, opts.help),
                        .output_sum_prefix = output_sum_prefix,
                        .output_count_prefix = output_count_prefix,
                        .output_bucket_prefixes = output_bucket_prefixes,
                        .output_bucket_inf_prefix = output_bucket_inf_prefix,
                        .buckets = std.mem.zeroes([upper_bounds.len]V),
                    };
                }
            }

            pub fn observe(self: *Impl, value: V) void {
                _ = @atomicRmw(usize, &self.count, .Add, 1, .monotonic);
                _ = @atomicRmw(V, &self.sum, .Add, value, .monotonic);

                const idx = blk: {
                    for (upper_bounds, 0..) |upper, i| {
                        if (value < upper) {
                            break :blk i;
                        }
                    }
                    // this is our implicit bucket to +Inf. Implicit because the count
                    // and sum, updated above, will contain this entry
                    return;
                };

                _ = @atomicRmw(V, &self.buckets[idx], .Add, 1, .monotonic);
            }

            pub fn write(self: *Impl, writer: *std.Io.Writer) !void {
                try writer.writeAll(self.preamble);

                var sum: V = 0;
                for (self.output_bucket_prefixes, 0..) |prefix, i| {
                    sum += @atomicRmw(V, &self.buckets[i], .Xchg, 0, .monotonic);
                    try writer.writeAll(prefix);
                    try m.write(sum, writer);
                    try writer.writeByte('\n');
                }

                const total_count = @atomicRmw(usize, &self.count, .Xchg, 0, .monotonic);
                {
                    // write +Inf
                    try writer.writeAll(self.output_bucket_inf_prefix);
                    try writer.printInt(total_count, 10, .lower, .{});
                }

                {
                    //write sum
                    // this includes a leading newline, hence we didn't need to write
                    // it after our output_bucket_inf_prefix
                    try writer.writeAll(self.output_sum_prefix);
                    try m.write(@atomicRmw(V, &self.sum, .Xchg, 0, .monotonic), writer);
                }

                {
                    //write count
                    // this includes a leading newline, hence we didn't need to write
                    // it after our output_sum_prefix
                    try writer.writeAll(self.output_count_prefix);
                    try writer.printInt(total_count, 10, .lower, .{});
                    try writer.writeByte('\n');
                }
            }
        };
    };
}

fn assertHistogramType(comptime T: type) void {
    switch (@typeInfo(T)) {
        .float => return,
        .int => |int| {
            if (int.signedness == .unsigned) return;
        },
        else => {},
    }
    @compileError("Histogram metric must be an unsigned integer or a float, got: " ++ @typeName(T));
}

fn assertUpperBounds(upper_bounds: anytype) void {
    if (upper_bounds.len == 0) {
        @compileError("Histogram upper bound cannot be empty");
    }
    var last = upper_bounds[0];
    for (upper_bounds[1..]) |value| {
        if (value < last) {
            @compileError("Histogram upper bounds must be in ascending order");
        }
        last = value;
    }
}

const t = @import("t.zig");
test "Histogram: noop " {
    // these should just not crash
    var h = Histogram(u32, &.{0}){ .noop = {} };
    h.observe(2);

    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();
    try h.write(&writer.writer);
    const buf = writer.writer.buffered();
    try t.expectEqual(0, buf.len);
}

test "Histogram: simple" {
    var h = Histogram(f64, &.{ 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10 }).init("hst_1", .{}, .{});

    var i: f64 = 0.001;
    for (0..1000) |_| {
        i = i + i / 100;
        h.observe(i);
    }

    var writer: std.Io.Writer.Allocating = .init(t.allocator);
    defer writer.deinit();

    {
        try h.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString(
            \\# TYPE hst_1 histogram
            \\hst_1_bucket{le="0.005"} 161
            \\hst_1_bucket{le="0.01"} 231
            \\hst_1_bucket{le="0.025"} 323
            \\hst_1_bucket{le="0.05"} 393
            \\hst_1_bucket{le="0.1"} 462
            \\hst_1_bucket{le="0.25"} 554
            \\hst_1_bucket{le="0.5"} 624
            \\hst_1_bucket{le="1"} 694
            \\hst_1_bucket{le="2.5"} 786
            \\hst_1_bucket{le="5"} 855
            \\hst_1_bucket{le="10"} 925
            \\hst_1_bucket{le="+Inf"} 1000
            \\hst_1_sum 2116.7737194191777
            \\hst_1_count 1000
            \\
        , buf);
    }

    {
        writer.clearRetainingCapacity();
        h.observe(2.8);
        try h.write(&writer.writer);
        const buf = writer.writer.buffered();
        try t.expectString(
            \\# TYPE hst_1 histogram
            \\hst_1_bucket{le="0.005"} 0
            \\hst_1_bucket{le="0.01"} 0
            \\hst_1_bucket{le="0.025"} 0
            \\hst_1_bucket{le="0.05"} 0
            \\hst_1_bucket{le="0.1"} 0
            \\hst_1_bucket{le="0.25"} 0
            \\hst_1_bucket{le="0.5"} 0
            \\hst_1_bucket{le="1"} 0
            \\hst_1_bucket{le="2.5"} 0
            \\hst_1_bucket{le="5"} 1
            \\hst_1_bucket{le="10"} 1
            \\hst_1_bucket{le="+Inf"} 1
            \\hst_1_sum 2.8
            \\hst_1_count 1
            \\
        , buf);
    }
}
