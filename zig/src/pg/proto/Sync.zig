const std = @import("std");
const proto = @import("_proto.zig");

const Sync = @This();
pub fn write(_: Sync, buf: *proto.Buffer) !void {
    try buf.ensureTotalCapacity(5);
    // `try`, not `catch unreachable`. skip() re-ensures capacity and its only
    // failure is the allocator's; turning that into an abort takes the process
    // down for a condition the caller is already able to report.
    var view = try buf.skip(5);
    view.write(&.{ 'S', 0, 0, 0, 4 });
}

const t = proto.testing;
const Reader = proto.Reader;
test "Sync: write" {
    var buf = try proto.Buffer.init(t.allocator, 128);
    defer buf.deinit();

    const s = Sync{};
    try s.write(&buf);

    var reader = Reader.init(buf.string());
    try t.expectEqual('S', try reader.byte());
    try t.expectEqual(4, try reader.int32()); // payload length
    try t.expectString("", reader.rest());
}
