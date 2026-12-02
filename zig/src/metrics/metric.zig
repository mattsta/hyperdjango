const std = @import("std");

const ascii = std.ascii;
const Allocator = std.mem.Allocator;

const MetricType = enum {
    counter,
    gauge,
    histogram,
};

// Writes value to writer. Value can either be an integer or float.
pub fn write(value: anytype, writer: *std.Io.Writer) !void {
    switch (@typeInfo(@TypeOf(value))) {
        .int => return writer.printInt(value, 10, .lower, .{}),
        .float => return writer.print("{d}", .{value}),
        else => unreachable, // there are guards that prevent this from being possible
    }
}

// Validates that a metric name is valid, based on:
// https://prometheus.io/docs/concepts/data_model/#metric-names-and-labels
fn validateName(comptime name: []const u8) void {
    if (name.len == 0) {
        @compileError("Empty metric name is not valid");
    }

    {
        const c = name[0];
        if (!ascii.isAlphabetic(c) and c != '_' and c != ':') {
            @compileError("Metric name must begin with a letter, underscore or colon ([a-zA-Z_:])");
        }
    }

    for (name[1..]) |c| {
        if (!ascii.isAlphanumeric(c) and c != '_' and c != ':') {
            @compileError("Metric name can only contain ascii letters, numbers, underscores and colons ([a-zA-Z_:][a-zA-Z0-9_:]*)");
        }
    }
}

// The "preamble" is the optional "# HELP $DESC\n" and "# TYPE $TYPE\n" string
// which is output before the metric value. Help is optional, when null the
// "# HELP ..." line is omitted.
pub fn preamble(comptime name: []const u8, comptime tpe: MetricType, comptime append_name: bool, comptime help_: ?[]const u8) []const u8 {
    comptime {
        const suffix = if (append_name) name ++ " " else "";
        const type_line = std.fmt.comptimePrint("# TYPE {s} {s}\n{s}", .{ name, @tagName(tpe), suffix });
        const help = help_ orelse return type_line;

        // Help text requires \\ and \n to be escaped. Let's count how many of those we have.
        var escape_count: usize = 0;
        for (help) |c| {
            if (c == '\\' or c == '\n') {
                escape_count += 1;
            }
        }

        var h = help;
        if (escape_count > 0) {
            // We need to escape at least one special character. We need to allocate
            // a new string to hold the escaped value

            // Since we know the original length and the # of characters that need to
            // be escaped, we know the final length)
            var escaped: [help.len + escape_count]u8 = undefined;

            var pos: usize = 0;
            for (help) |c| {
                switch (c) {
                    '\\' => {
                        escaped[pos] = '\\';
                        pos += 1;
                        escaped[pos] = '\\';
                    },
                    '\n' => {
                        escaped[pos] = '\\';
                        pos += 1;
                        escaped[pos] = 'n';
                    },
                    else => escaped[pos] = c,
                }
                pos += 1;
            }

            h = &escaped;
        }

        return std.fmt.comptimePrint("# HELP {s} {s}\n{s}", .{ name, h, type_line });
    }
}

const t = @import("t.zig");
test "preamble: no help" {
    const p = comptime preamble("metric_test_1", .counter, true, null);
    try t.expectString("# TYPE metric_test_1 counter\nmetric_test_1 ", p);
}

test "preamble: no help, histogram" {
    // histogram doesn't include the metric name it he preamble
    const p = comptime preamble("metric_test_1", .histogram, false, null);
    try t.expectString("# TYPE metric_test_1 histogram\n", p);
}

test "preamble: simple help" {
    const p = comptime preamble("metric_test_2", .gauge, true, "this is a valid help line");
    try t.expectString("# HELP metric_test_2 this is a valid help line\n# TYPE metric_test_2 gauge\nmetric_test_2 ", p);
}

test "preamble: escape help" {
    const p = comptime preamble("metric_test_3", .histogram, false, "th\\is is a\nvalid help line");
    try t.expectString("# HELP metric_test_3 th\\\\is is a\\nvalid help line\n# TYPE metric_test_3 histogram\n", p);
}
