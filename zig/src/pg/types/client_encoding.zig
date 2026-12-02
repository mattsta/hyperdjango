//! The client encodings a session can ask for, as far as walking its text for
//! ASCII characters needs to tell them apart.
//!
//! PostgreSQL requires every encoding a server can run in to keep a byte below
//! 0x80 a whole ASCII character, and so do its single-byte client encodings:
//! in all of them a byte walk finds every quote and backslash. Six encodings it
//! accepts as client encodings only - SJIS, BIG5, GBK, UHC, GB18030 and JOHAB -
//! are exactly the ones where a byte below 0x80 can be the second byte of a
//! longer character, and a walk that looks for ASCII in their text has to step
//! by characters, as the server's `pg_mblen` does.

const std = @import("std");

pub const ClientEncoding = enum {
    utf8,
    /// Every other encoding whose bytes below 0x80 are always whole ASCII
    /// characters: every server encoding and the single-byte client ones.
    ascii_safe,
    sjis,
    big5,
    gbk,
    uhc,
    gb18030,
    johab,

    /// The encoding a ParameterStatus value names (the bytes after the name,
    /// NUL terminated). PostgreSQL reports the canonical name whatever
    /// spelling the session asked for.
    pub fn fromParameterValue(value: []const u8) ClientEncoding {
        const end = std.mem.findScalar(u8, value, 0) orelse value.len;
        const name = value[0..end];
        // bounded: the seven canonical names this driver tells apart, written out at compile time.
        const names = [_]struct { []const u8, ClientEncoding }{
            .{ "UTF8", .utf8 },
            .{ "SJIS", .sjis },
            .{ "BIG5", .big5 },
            .{ "GBK", .gbk },
            .{ "UHC", .uhc },
            .{ "GB18030", .gb18030 },
            .{ "JOHAB", .johab },
        };
        for (names) |entry| {
            if (std.mem.eql(u8, name, entry[0])) return entry[1];
        }
        return .ascii_safe;
    }

    /// The byte length of the character `s` starts with, as `pg_mblen` reads
    /// it in this encoding, at least 1 and at most `s.len` (`s` is not empty).
    /// For UTF8 and the ASCII-safe encodings it is 1: no byte below 0x80 is
    /// part of a longer character there, so stepping byte by byte finds every
    /// ASCII character, which is all a caller of this needs.
    pub fn charLen(self: ClientEncoding, s: []const u8) usize {
        const b = s[0];
        const n: usize = switch (self) {
            .utf8, .ascii_safe => 1,
            // Half-width katakana are single bytes; any other high byte leads a pair.
            .sjis => if (b >= 0xa1 and b <= 0xdf) 1 else if (b >= 0x80) 2 else 1,
            .big5, .gbk, .uhc => if (b >= 0x80) 2 else 1,
            // A second byte of 0x30-0x39 marks a four-byte sequence.
            .gb18030 => if (b < 0x80) 1 else if (s.len > 1 and s[1] >= 0x30 and s[1] <= 0x39) 4 else 2,
            // JOHAB is read as EUC is: SS2 leads two bytes, SS3 three.
            .johab => if (b == 0x8e) 2 else if (b == 0x8f) 3 else if (b >= 0x80) 2 else 1,
        };
        return @min(n, s.len);
    }
};
