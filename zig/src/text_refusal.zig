// text_refusal.zig — what a `str` field refuses in its value, over UTF-8 bytes.
//
// One definition for every native checker of text: the model validator
// (`model_validator.zig`, scalar str fields and the items of a `list[str]`)
// and the pre-GIL body validator (`dhi_validator.zig`). The Python engine
// makes the same decision with `_REFUSED_TEXT` in
// `hyperdjango/validation/core/model.py`; the two must agree, since a value
// the native side accepts and Python refuses (or the reverse) answers
// differently depending on which path a model took.

const std = @import("std");

/// Whether `b` is a C0 control a str field refuses by default: every byte
/// below 0x20 except TAB, LF and CR, which are ordinary text.
pub inline fn isRefusedControl(b: u8) bool {
    return b < 0x20 and b != '\t' and b != '\n' and b != '\r';
}

/// The first byte of `bytes` a str field refuses, or null.
///
/// In UTF-8 every byte of a multi-byte sequence is 0x80 or above, so a byte
/// below 0x20 is always the whole of a C0 character: scanning the encoded
/// bytes answers exactly the question asked of the code points. Sixteen bytes
/// are compared at once; only a block holding some byte below 0x20 (TAB, LF
/// and CR included) is looked at one byte at a time. With `allow_controls`
/// only NUL is refused — no text column can hold it under any declaration.
pub fn firstRefusedControl(bytes: []const u8, allow_controls: bool) ?u8 {
    const V = @Vector(16, u8);
    const space: V = @splat(0x20);
    const nul: V = @splat(0);
    var i: usize = 0;
    while (i + 16 <= bytes.len) : (i += 16) {
        const block: V = bytes[i..][0..16].*;
        const hit = if (allow_controls) block == nul else block < space;
        if (@reduce(.Or, hit)) {
            for (bytes[i .. i + 16]) |b| {
                if (b == 0 or (!allow_controls and isRefusedControl(b))) return b;
            }
        }
    }
    for (bytes[i..]) |b| {
        if (b == 0 or (!allow_controls and isRefusedControl(b))) return b;
    }
    return null;
}

test "firstRefusedControl: TAB LF CR pass, other C0 refused, NUL always" {
    try std.testing.expect(firstRefusedControl("tab\tlf\ncr\r", false) == null);
    try std.testing.expectEqual(@as(?u8, 0x1f), firstRefusedControl("unit\x1fsep", false));
    try std.testing.expect(firstRefusedControl("unit\x1fsep", true) == null);
    try std.testing.expectEqual(@as(?u8, 0), firstRefusedControl("nul\x00", true));
}
