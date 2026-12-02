//! Pure readers for three binary wire formats the driver renders two ways:
//! `hstore`, `tsvector` and `tsquery`.
//!
//! Each of them is decoded into a Python object on the object path and
//! written as JSON on the JSON paths. The JSON paths used to have no reader of
//! their own for any of them: a `tsvector` or `tsquery` went out as the hex of
//! its binary form and an `hstore` as the same, so one row read two ways gave a
//! dict or a list on one side and an opaque string on the other. Both sides now
//! walk the payload through the readers here, so they accept exactly the same
//! bytes, stop at exactly the same place, and fail on exactly the same values.
//!
//! Nothing here allocates except `renderTsquery`, which lays the query's nodes
//! out before writing its text into the caller's sink; nothing here touches
//! Python.

const std = @import("std");
const ClientEncoding = @import("client_encoding.zig").ClientEncoding;

/// A count or length the wire declared, as a usize — or null when it is
/// negative or claims more than `max`, which is what the payload can hold.
fn wireCount(raw: i32, max: usize) ?usize {
    if (raw < 0) return null;
    // checked: raw was confirmed non-negative on the line above.
    const n: usize = @intCast(raw);
    if (n > max) return null;
    return n;
}

pub const Malformed = error{Malformed};

// ── hstore ───────────────────────────────────────────────────────────────────

/// One key and its value; a null value is hstore's NULL.
pub const HstorePair = struct { key: []const u8, value: ?[]const u8 };

/// Walk an hstore binary value: int32 pair count, then per pair an int32 key
/// length and the key, an int32 value length (negative for NULL) and the value.
///
/// `next` answers null after the last pair the header declared, when the
/// payload ends there. Every payload that is not an hstore is
/// `error.Malformed`: one shorter than its header, bytes left after the last
/// declared pair, a
/// negative pair count or one the payload cannot hold, a pair cut off before
/// its key, inside it, or before its value length, and a key or value length
/// past the payload's end. The server sends none of these; a reader that
/// answered the pairs before the cut would hand a caller a smaller mapping
/// than the column holds as if it were the whole value.
pub const HstoreIter = struct {
    data: []const u8,
    offset: usize = 4,
    remaining: usize,
    /// The header itself is not one an hstore has; `next` refuses the value.
    bad_header: bool = false,

    pub fn init(data: []const u8) HstoreIter {
        if (data.len < 4) return .{ .data = data, .remaining = 0, .bad_header = true };
        // The shortest pair is eight bytes: two four-byte lengths with an empty
        // key and value. A header claiming more pairs than that is malformed.
        const n = wireCount(std.mem.readInt(i32, data[0..4], .big), (data.len - 4) / 8) orelse
            return .{ .data = data, .remaining = 0, .bad_header = true };
        return .{ .data = data, .remaining = n };
    }

    pub fn next(self: *HstoreIter) Malformed!?HstorePair {
        if (self.bad_header) return error.Malformed;
        // After the last declared pair the payload must be spent: `hstore_send`
        // writes the pairs and nothing after them, so bytes left over mean the
        // count and the payload disagree, and the pairs read are not the value.
        if (self.remaining == 0) return if (self.offset == self.data.len) null else error.Malformed;
        self.remaining -= 1;
        const data = self.data;
        if (self.offset + 4 > data.len) return error.Malformed;
        const key_len_raw = std.mem.readInt(i32, data[self.offset..][0..4], .big);
        self.offset += 4;
        // Bounded against what remains BEFORE the slice: a negative length cast
        // to usize would make `offset + key_len` wrap.
        const key_len = wireCount(key_len_raw, data.len - self.offset) orelse return error.Malformed;
        const key = data[self.offset..][0..key_len];
        self.offset += key_len;
        if (self.offset + 4 > data.len) return error.Malformed;
        const val_len_raw = std.mem.readInt(i32, data[self.offset..][0..4], .big);
        self.offset += 4;
        if (val_len_raw < 0) return .{ .key = key, .value = null };
        const val_len = wireCount(val_len_raw, data.len - self.offset) orelse return error.Malformed;
        const value = data[self.offset..][0..val_len];
        self.offset += val_len;
        return .{ .key = key, .value = value };
    }
};

// ── tsvector ─────────────────────────────────────────────────────────────────

/// One lexeme and its packed position words.
pub const TsvLexeme = struct {
    lexeme: []const u8,
    /// Two bytes per position, big-endian; the low fourteen bits are the
    /// position, the high two its weight.
    words: []const u8,

    pub fn positionCount(self: TsvLexeme) usize {
        return self.words.len / 2;
    }

    pub fn position(self: TsvLexeme, i: usize) u16 {
        return std.mem.readInt(u16, self.words[i * 2 ..][0..2], .big) & 0x3FFF;
    }
};

/// Walk a tsvector binary value: int32 lexeme count, then per lexeme a
/// NUL-terminated string, a u16 position count and that many u16 words.
///
/// `next` answers null after the last lexeme the header declared, when the
/// payload ends there. Every payload that is not a tsvector is
/// `error.Malformed`: one shorter than its header, bytes left after the last
/// declared lexeme, a negative lexeme count or one the payload cannot hold, a lexeme
/// with no terminator or no room for its position count, and a position count
/// past what remains. `tsvectorsend` writes every one of those fields whole;
/// a reader that answered the lexemes before the cut, or the positions that
/// happened to arrive, would hand a caller a smaller value than the column
/// holds as if it were the whole value.
pub const TsvectorIter = struct {
    data: []const u8,
    offset: usize = 4,
    remaining: usize,
    /// The header itself is not one a tsvector has; `next` refuses the value.
    bad_header: bool = false,

    pub fn init(data: []const u8) TsvectorIter {
        if (data.len < 4) return .{ .data = data, .remaining = 0, .bad_header = true };
        // The shortest lexeme is three bytes: an empty NUL-terminated string
        // and a two-byte position count.
        const n = wireCount(std.mem.readInt(i32, data[0..4], .big), (data.len - 4) / 3) orelse
            return .{ .data = data, .remaining = 0, .bad_header = true };
        return .{ .data = data, .remaining = n };
    }

    /// How many lexemes the header declared; none for a header `next` refuses.
    pub fn count(self: TsvectorIter) usize {
        return self.remaining;
    }

    pub fn next(self: *TsvectorIter) Malformed!?TsvLexeme {
        if (self.bad_header) return error.Malformed;
        // After the last declared lexeme the payload must be spent, as
        // `tsvectorsend` leaves it: trailing bytes are a value this is not.
        if (self.remaining == 0) return if (self.offset == self.data.len) null else error.Malformed;
        self.remaining -= 1;
        const data = self.data;
        const start = self.offset;
        while (self.offset < data.len and data[self.offset] != 0) : (self.offset += 1) {}
        if (self.offset >= data.len) return error.Malformed;
        const lexeme = data[start..self.offset];
        self.offset += 1;
        if (self.offset + 2 > data.len) return error.Malformed;
        const npos: usize = std.mem.readInt(u16, data[self.offset..][0..2], .big);
        self.offset += 2;
        if (npos > (data.len - self.offset) / 2) return error.Malformed;
        const words = data[self.offset..][0 .. npos * 2];
        self.offset += npos * 2;
        return .{ .lexeme = lexeme, .words = words };
    }
};

// ── tsquery ──────────────────────────────────────────────────────────────────

/// tsquery operator codes (PostgreSQL's ts_type.h).
const OP_NOT: u8 = 1;
const OP_AND: u8 = 2;
const OP_OR: u8 = 3;
const OP_PHRASE: u8 = 4;

/// An operator's binding strength, PostgreSQL's `tsearch_op_priority`:
/// NOT binds tightest, then PHRASE, then AND, then OR.
fn opPriority(op: u8) i8 {
    return switch (op) {
        OP_NOT => 4,
        OP_PHRASE => 3,
        OP_AND => 2,
        else => 1, // OP_OR — the only other code the reader admits
    };
}

/// One node of a tsquery, as the wire lists it.
const TsqNode = struct {
    is_val: bool,
    /// Operator code, for an operator node.
    op: u8 = 0,
    /// Phrase distance, for OP_PHRASE.
    distance: u16 = 0,
    /// Weight bits (A = 8, B = 4, C = 2, D = 1), for an operand.
    weight: u8 = 0,
    prefix: bool = false,
    lexeme: []const u8 = "",
};

/// Render a tsquery binary value exactly as PostgreSQL's own text output
/// (`tsqueryout`) spells it, into `sink`, which has an `append(bytes) !void`.
///
/// The wire form is an int32 node count and the nodes in the order the server
/// stores them: an operator, then its RIGHT operand's subtree, then its LEFT
/// operand's. A VAL node is type 1, a weight byte, a prefix flag and a
/// NUL-terminated lexeme; an OPER node is type 2 and an operator byte (NOT 1,
/// AND 2, OR 3, PHRASE 4 followed by a two-byte distance). The text puts the
/// left operand first, parenthesises an operand whose operator binds more
/// loosely than its parent's (and a phrase that is a phrase's right operand,
/// whose meaning depends on grouping), spells a phrase distance other than one
/// as `<N>`, doubles a quote or backslash inside a lexeme, and follows a
/// lexeme with `:` and `*` for a prefix match and `ABCD` for its weights.
///
/// The lexemes arrive in the session's client encoding, `encoding`. The
/// server doubles a quote or backslash CHARACTER, stepping by `pg_mblen`; in
/// the client-only encodings (SJIS, BIG5, GBK, UHC, GB18030, JOHAB) a byte
/// 0x27 or 0x5C can be the second byte of a longer character, which it does
/// not double, so the walk here steps by characters of that encoding too.
///
/// The tree is laid out in two passes over the node array and emitted with an
/// explicit stack rather than by recursion: a query of ten thousand ANDed
/// terms is an ordinary value, and the depth of a hostile one is limited only
/// by the payload's length — a recursive walk puts that on the thread's stack.
///
/// A payload that is not a tsquery — it ends before the declared nodes, a node
/// type or operator code no tsquery has, an operator whose operands are not
/// there, or nodes left over after the tree — is `error.Malformed`.
pub fn renderTsquery(alloc: std.mem.Allocator, data: []const u8, encoding: ClientEncoding, sink: anytype) !void {
    if (data.len < 4) return error.Malformed;
    // A node is at least two bytes, so a header claiming more nodes than the
    // payload can hold is malformed.
    const n = wireCount(std.mem.readInt(i32, data[0..4], .big), (data.len - 4) / 2) orelse
        return error.Malformed;
    if (n == 0) return; // the empty query, whose text is empty

    const nodes = try alloc.alloc(TsqNode, n);
    defer alloc.free(nodes);
    var offset: usize = 4;
    for (nodes) |*node| {
        if (offset + 2 > data.len) return error.Malformed;
        const node_type = data[offset];
        offset += 1;
        switch (node_type) {
            1 => {
                if (offset + 2 > data.len) return error.Malformed;
                const weight = data[offset];
                const prefix = data[offset + 1] != 0;
                offset += 2;
                const end = std.mem.findScalarPos(u8, data, offset, 0) orelse return error.Malformed;
                node.* = .{ .is_val = true, .weight = weight, .prefix = prefix, .lexeme = data[offset..end] };
                offset = end + 1;
            },
            2 => {
                const op = data[offset];
                offset += 1;
                if (op < OP_NOT or op > OP_PHRASE) return error.Malformed;
                var distance: u16 = 0;
                if (op == OP_PHRASE) {
                    if (offset + 2 > data.len) return error.Malformed;
                    distance = std.mem.readInt(u16, data[offset..][0..2], .big);
                    offset += 2;
                }
                node.* = .{ .is_val = false, .op = op, .distance = distance };
            },
            else => return error.Malformed,
        }
    }

    // Subtree sizes, last node first: every operand sits after its operator,
    // so each child's size is known when its parent is reached.
    const size = try alloc.alloc(usize, n);
    defer alloc.free(size);
    var i: usize = n;
    while (i > 0) {
        i -= 1;
        const node = nodes[i];
        if (node.is_val) {
            size[i] = 1;
            continue;
        }
        const right = i + 1;
        if (right >= n) return error.Malformed;
        if (node.op == OP_NOT) {
            size[i] = 1 + size[right];
            continue;
        }
        const left = right + size[right];
        if (left >= n) return error.Malformed;
        size[i] = 1 + size[right] + size[left];
    }
    if (size[0] != n) return error.Malformed;

    const Step = union(enum) {
        node: struct { idx: usize, parent_priority: i8, right_phrase: bool },
        text: []const u8,
        phrase: u16,
    };
    var stack: std.ArrayList(Step) = .empty;
    defer stack.deinit(alloc);
    try stack.append(alloc, .{ .node = .{ .idx = 0, .parent_priority = -1, .right_phrase = false } });

    while (stack.pop()) |step| {
        switch (step) {
            .text => |t| try sink.append(t),
            .phrase => |d| {
                if (d == 1) {
                    try sink.append(" <-> ");
                } else {
                    // bounded: " <" + the five digits of a u16 + "> ".
                    var dbuf: [2 + 5 + 2]u8 = undefined;
                    const s = std.mem.print(&dbuf, " <{d}> ", .{d}) catch return error.Malformed;
                    try sink.append(s);
                }
            },
            .node => |nd| {
                const node = nodes[nd.idx];
                if (node.is_val) {
                    try appendOperand(sink, node, encoding);
                    continue;
                }
                const priority = opPriority(node.op);
                const right = nd.idx + 1;
                if (node.op == OP_NOT) {
                    const paren = priority < nd.parent_priority;
                    if (paren) try sink.append("( ");
                    try sink.append("!");
                    if (paren) try stack.append(alloc, .{ .text = " )" });
                    try stack.append(alloc, .{ .node = .{ .idx = right, .parent_priority = priority, .right_phrase = false } });
                    continue;
                }
                const left = right + size[right];
                const paren = priority < nd.parent_priority or (node.op == OP_PHRASE and nd.right_phrase);
                if (paren) try sink.append("( ");
                // Popped in reverse: left, the operator, right, the parenthesis.
                if (paren) try stack.append(alloc, .{ .text = " )" });
                try stack.append(alloc, .{ .node = .{ .idx = right, .parent_priority = priority, .right_phrase = node.op == OP_PHRASE } });
                switch (node.op) {
                    OP_OR => try stack.append(alloc, .{ .text = " | " }),
                    OP_AND => try stack.append(alloc, .{ .text = " & " }),
                    else => try stack.append(alloc, .{ .phrase = node.distance }),
                }
                try stack.append(alloc, .{ .node = .{ .idx = left, .parent_priority = priority, .right_phrase = false } });
            },
        }
    }
}

/// An operand as `tsqueryout` writes it: the lexeme quoted with every quote
/// and backslash character doubled, then `:` with `*` for a prefix match and
/// the weight letters A, B, C, D for the bits set. The lexeme is walked by
/// characters of `encoding`, so a quote or backslash byte that is the second
/// byte of a longer character is left as it is, as the server leaves it.
fn appendOperand(sink: anytype, node: TsqNode, encoding: ClientEncoding) !void {
    try sink.append("'");
    const lexeme = node.lexeme;
    var start: usize = 0;
    var j: usize = 0;
    while (j < lexeme.len) {
        const step = encoding.charLen(lexeme[j..]);
        if (step == 1 and (lexeme[j] == '\'' or lexeme[j] == '\\')) {
            try sink.append(lexeme[start .. j + 1]);
            try sink.append(lexeme[j .. j + 1]);
            start = j + 1;
        }
        j += step;
    }
    try sink.append(lexeme[start..]);
    try sink.append("'");
    if (node.weight == 0 and !node.prefix) return;
    try sink.append(":");
    if (node.prefix) try sink.append("*");
    if (node.weight & 8 != 0) try sink.append("A");
    if (node.weight & 4 != 0) try sink.append("B");
    if (node.weight & 2 != 0) try sink.append("C");
    if (node.weight & 1 != 0) try sink.append("D");
}

/// A sink over a growable byte list.
pub const ListSink = struct {
    alloc: std.mem.Allocator,
    list: *std.ArrayList(u8),

    pub fn append(self: ListSink, bytes: []const u8) error{OutOfMemory}!void {
        try self.list.appendSlice(self.alloc, bytes);
    }
};
