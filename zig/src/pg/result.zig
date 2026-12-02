const std = @import("std");
const lib = @import("lib.zig");

const types = lib.types;
const proto = lib.proto;
const Conn = lib.Conn;
const Allocator = std.mem.Allocator;
const ArenaAllocator = std.heap.ArenaAllocator;

pub const Result = struct {
    number_of_columns: usize,

    // will be empty unless the query was executed with the column_names = true option
    column_names: [][]const u8,

    _conn: *Conn,
    _arena: *ArenaAllocator,

    // The extension type OIDs of the database this result came from, taken
    // from its pool when the result was created; every row carries a copy.
    _ext: types.ExtensionOids = .{},

    // Each column's type as the pool's catalogue names it (see
    // `types.catalog`), resolved once when the statement ran; empty when every
    // column has an arm of its own. Every row carries it.
    _types: []const types.catalog.ColumnType = &.{},

    // a sliced version of _state.oids (so we don't have to keep reslicing it to
    // number_of_columns on each row)
    _oids: []i32,

    // a sliced version of _state.values (so we don't have to keep reslicing it to
    // number_of_columns on each row)
    _values: []State.Value,

    // When set, result.deinit() gives the connection back under this lease
    // (the token the pool handed with it). Used when the result came directly
    // from the pool.query() helper.
    _release_lease: ?u64,

    // Rows the statement affected, as PostgreSQL reported it in CommandComplete.
    //
    // Both paths that consume a result — drain() and _next() — see that message
    // and used to discard it, which left a caller executing DML through a
    // Result with no way to learn what it had done. `null` until the statement
    // completes, and null afterwards for a command whose tag carries no count
    // (BEGIN, a DDL statement); rowsAffected() is the reader.
    _affected: ?i64 = null,

    pub fn deinit(self: *const Result) void {
        // value.data references the buffer of the reader, this buffer is potentially
        // reused and potentially discarded. There are at least a few very good
        // reasons why the least we can do is blank it out.
        for (self._values) |*value| {
            value.data = &[_]u8{};
        }

        self._conn._reader.endFlow() catch {
            // this can only fail in extreme conditions (OOM) and it will only impact
            // the next query (and if the app is using the pool, the pool will try to
            // recover from this anyways)
            self._conn._state = .fail;
        };

        if (self._release_lease) |token| {
            // A refusal (error.StaleLease) means this checkout was already
            // given back; the pool counted it, and the connection belongs to
            // whoever holds it now — nothing here may touch it.
            self._conn.release(token) catch {};
        }

        const arena = self._arena;
        const allocator = arena.child_allocator;
        arena.deinit();
        allocator.destroy(arena);
    }

    // Caller should typically call next() until null is returned.
    // But in some cases, that might not be desirable. So they can
    // "drain" to empty the rest of the result.
    // I don't want to do this implictly in deinit because it can fail
    // and returning an error union in deinit is a pain for the caller.
    /// Record the affected-row count from a CommandComplete payload.
    ///
    /// A payload that is not a NUL-terminated tag, or a counting command's tag
    /// without a well-formed count, is refused: the statement's outcome is
    /// unknown. The connection is marked failed, because its ReadyForQuery is
    /// still unread and a server that wrote such a tag is not one to reuse.
    fn captureAffected(self: *Result, data: []const u8) proto.CommandComplete.CountError!void {
        const cc = proto.CommandComplete.parse(data) catch {
            self._conn._state = .fail;
            return error.MalformedCommandTag;
        };
        self._affected = cc.rowsAffected() catch |err| {
            self._conn._state = .fail;
            return err;
        };
    }

    /// Rows the completed statement affected, or null if it has not completed
    /// or its command tag carries no count.
    pub fn rowsAffected(self: *const Result) ?i64 {
        return self._affected;
    }

    pub fn drain(self: *Result) !void {
        var conn = self._conn;
        if (conn._state == .idle) {
            return;
        }

        while (true) {
            const msg = try conn.read();
            switch (msg.type) {
                'C' => try self.captureAffected(msg.data),
                'D' => {}, // DataRow
                'Z' => return,
                else => return error.UnexpectedDBMessage,
            }
        }
    }

    pub fn next(self: *Result) !?Row {
        return self._next(.safe);
    }
    pub fn nextUnsafe(self: *Result) !?RowUnsafe {
        return self._next(.unsafe);
    }

    fn _next(self: *Result, comptime fail_mode: lib.FailMode) !(if (fail_mode == .safe) ?Row else ?RowUnsafe) {
        if (self._conn._state != .query) {
            // Possibly weird state. Most likely cause is calling next() multiple times
            // despite null being returned.
            return null;
        }

        const msg = try self._conn.read();
        switch (msg.type) {
            'D' => {
                const data = msg.data;
                // Since our Row API gets data by column #, we need translate the column
                // # to a slice within msg.data. We could do this on the fly within Row,
                // but creating this mapping up front simplifies things and, in normal
                // cases, performs best. "Normal case" here assumes that the client app
                // is going to fetch most/all columns.

                // first column starts at position 2
                var offset: usize = 2;
                const values = self._values;
                for (values) |*value| {
                    // The 4-byte field-length prefix is attacker-controlled wire
                    // data: validate it fits in `data` before reading, reject any
                    // length < -1, and confirm the sliced payload stays in bounds.
                    // reader.zig only validates the OUTER frame; this is the sole
                    // guard for the INNER per-column lengths every row flows through.
                    const data_start = offset + 4;
                    if (data_start > data.len) return error.InvalidDataRow;
                    const length = std.mem.readInt(i32, data[offset..data_start][0..4], .big);
                    if (length == -1) {
                        value.is_null = true;
                        value.data = &[_]u8{};
                        offset = data_start;
                    } else {
                        if (length < -1) return error.InvalidDataRow;
                        // checked: the line above refuses every length below -1 and the -1 NULL
                        // case took the other branch, so length is non-negative here; the line
                        // below bounds the resulting slice against data.len before it is taken.
                        const data_end = data_start + @as(usize, @intCast(length));
                        if (data_end > data.len) return error.InvalidDataRow;
                        value.is_null = false;
                        value.data = data[data_start..data_end];
                        offset = data_end;
                    }
                }

                return .{
                    .values = values,
                    .oids = self._oids,
                    ._result = self,
                    .ext = self._ext,
                    .types = self._types,
                };
            },
            'C' => {
                try self.captureAffected(msg.data);
                try self._conn.readyForQuery();
                return null;
            },
            else => return error.UnexpectedDBMessage,
        }
    }

    pub fn columnIndex(self: *const Result, column_name: []const u8) ?usize {
        for (self.column_names, 0..) |n, i| {
            if (std.mem.eql(u8, n, column_name)) {
                return i;
            }
        }
        return null;
    }

    const MapperOpts = struct {
        dupe: bool = false,
        allocator: ?Allocator = null,
    };

    pub fn mapper(self: *Result, comptime T: type, opts: MapperOpts) Mapper(T) {
        const field_names = @typeInfo(T).@"struct".field_names;
        var column_indexes: [field_names.len]?usize = undefined;

        inline for (field_names, 0..) |field_name, i| {
            column_indexes[i] = self.columnIndex(field_name);
        }

        // if we're given an allocator, use that.
        // if we're not given an allocator, but asked to dupe use our arena and thus
        // tie the lifetime of the returned T to the lifetime of the DB result object.
        var allocator: ?Allocator = null;
        if (opts.allocator) |a| {
            allocator = a;
        } else if (opts.dupe) {
            allocator = self._arena.allocator();
        }

        return .{
            .result = self,
            .allocator = allocator,
            .column_indexes = column_indexes,
        };
    }

    // For every query, we need to store the type of each column (so we know
    // how to parse the data). Optionally, we might need the name of each column.
    // The connection has a default Result.State for a max # of columns, and we'll use
    // that whenever we can. Otherwise, we'll create this dynamically.
    pub const State = struct {
        // The name for each returned column, we only populate this if we're told
        // to (since it requires us to dupe the data)
        names: [][]const u8,

        // This is different than the above. The above are set once per query
        // from the RowDescription response of our Describe message. This is set for
        // each DataRow message we receive. It maps a column position with the encoded
        // value.
        values: []Value,

        // The OID for each returned column
        oids: []i32,

        pub const Value = struct {
            is_null: bool,
            data: []const u8,
        };

        pub fn init(allocator: Allocator, size: usize) !State {
            const names = try allocator.alloc([]const u8, size);
            errdefer allocator.free(names);

            const values = try allocator.alloc(Value, size);
            errdefer allocator.free(values);

            const oids = try allocator.alloc(i32, size);
            errdefer allocator.free(oids);

            return .{
                .names = names,
                .values = values,
                .oids = oids,
            };
        }

        // Populates the State from the RowDescription payload
        // We already read the number_of_columns from data, so we pass it in here
        // We also already know that number_of_columns fits within our arrays
        pub fn from(self: *State, number_of_columns: u16, data: []const u8, allocator: ?Allocator) !void {
            // skip the column count, which we already know as number_of_columns
            var pos: usize = 2;

            for (0..number_of_columns) |i| {
                const end_pos = std.mem.findScalarPos(u8, data, pos, 0) orelse return error.InvalidDataRow;
                if (data.len < (end_pos + 19)) {
                    return error.InvalidDataRow;
                }
                if (allocator) |a| {
                    self.names[i] = try a.dupe(u8, data[pos..end_pos]);
                }

                // skip the name null terminator (1)
                // skip the table object_id this table belongs to (4)
                // skip the attribute number of this table column (2)
                pos = end_pos + 7;

                {
                    const end = pos + 4;
                    self.oids[i] = std.mem.readInt(i32, data[pos..end][0..4], .big);
                    pos = end;
                }

                // skip date type size (2), type modifier (4) format code (2)
                pos += 8;
            }
        }

        pub fn deinit(self: State, allocator: Allocator) void {
            allocator.free(self.names);
            allocator.free(self.values);
            allocator.free(self.oids);
        }
    };
};

pub const Row = RowT(.safe);
pub const RowUnsafe = RowT(.unsafe);

pub fn RowT(comptime fail_mode: lib.FailMode) type {
    return struct {
        _result: *Result,
        oids: []i32,
        values: []Result.State.Value,
        /// The extension type OIDs of the database the row came from.
        ext: types.ExtensionOids = .{},
        /// Each column's type as the row's database's catalogue names it;
        /// empty when every column has an arm of its own.
        types: []const types.catalog.ColumnType = &.{},

        const Self = @This();

        pub fn get(self: *const Self, comptime T: type, col: usize) if (fail_mode == .safe) lib.TypeError!T else T {
            const value = self.values[col];
            const TT = switch (@typeInfo(T)) {
                .optional => |opt| {
                    if (value.is_null) {
                        return null;
                    }
                    const val = self.get(opt.child, col);
                    if (comptime fail_mode == .safe) {
                        return try val;
                    }
                    return val;
                },
                .@"struct" => blk: {
                    if (@hasDecl(T, "fromPgzRow") == true) {
                        return T.fromPgzRow(value.data, self.oids[col]) catch |err| {
                            if (comptime fail_mode == .safe) {
                                return err;
                            }
                            std.debug.panic("PostgreSQL value of type {s} could not be read into a " ++ @typeName(T) ++ ".", .{types.oidToString(self.oids[col])});
                        };
                    }
                    break :blk T;
                },
                else => blk: {
                    lib.verifyNotNull(fail_mode, T, value.is_null) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk T;
                },
            };

            return getScalar(fail_mode, TT, value.data, self.oids[col]);
        }

        pub fn getCol(self: *const Self, comptime T: type, name: []const u8) if (fail_mode == .safe) lib.TypeError!T else T {
            const col = self._result.columnIndex(name);
            try lib.verifyColumnName(fail_mode, name, col != null);
            return self.get(T, col.?);
        }

        pub fn iterator(self: *const Self, comptime T: type, col: usize) if (fail_mode == .safe) lib.TypeError!Iterator(T) else IteratorUnsafe(T) {
            const value = self.values[col];
            if (value.is_null) {
                return IteratorT(fail_mode, T).asNull();
            }
            return IteratorT(fail_mode, T).fromPgzRow(value.data, self.oids[col]) catch |err| {
                if (comptime fail_mode == .safe) {
                    return err;
                }
                @panic("Could not get iterator of type " ++ @typeName(T) ++ " for row.");
            };
        }

        pub fn iteratorCol(self: *const Self, comptime T: type, name: []const u8) if (fail_mode == .safe) lib.TypeError!Iterator(T) else IteratorUnsafe(T) {
            const col = self._result.columnIndex(name);
            try lib.verifyColumnName(fail_mode, name, col != null);
            return self.iterator(T, col.?);
        }

        pub fn record(self: *const Self, col: usize) RecordT(fail_mode) {
            const data = self.values[col].data;
            // The 4-byte column count is a prefix of peer-controlled composite
            // wire data. record() has no error channel, so guard the read and a
            // negative count and hand back an empty record (next() yields nothing)
            // rather than over-reading / wrapping the @intCast.
            if (data.len < 4) {
                return .{ .data = &.{}, .number_of_columns = 0 };
            }
            const number_of_columns = std.mem.readInt(i32, data[0..4], .big);
            if (number_of_columns < 0) {
                return .{ .data = &.{}, .number_of_columns = 0 };
            }
            return .{
                .data = data[4..],
                // checked: a negative column count returns an empty record three lines above,
                // so this value is non-negative.
                .number_of_columns = @intCast(number_of_columns),
            };
        }

        pub fn recordCol(self: *const Self, name: []const u8) if (fail_mode == .safe) lib.TypeError!Record else RecordUnsafe {
            const col = self._result.columnIndex(name);
            try lib.verifyColumnName(fail_mode, name, col != null);
            return self.record(col.?);
        }

        const ToOpts = struct {
            dupe: bool = false,
            map: Mapping = .ordinal,
            allocator: ?Allocator = null,

            const Mapping = enum {
                name,
                ordinal,
            };
        };

        pub fn to(self: *const Self, T: type, opts: ToOpts) !T {
            // if we're given an allocator, use that.
            // if we're not given an allocator, but asked to dupe use our arena and thus
            // tie the lifetime of the returned T to the lifetime of the DB result object.
            var allocator: ?Allocator = null;
            if (opts.allocator) |a| {
                allocator = a;
            } else if (opts.dupe) {
                allocator = self._result._arena.allocator();
            }

            return switch (opts.map) {
                .ordinal => self.toUsingOrdinal(T, allocator),
                .name => return self.toUsingName(T, allocator),
            };
        }

        fn toUsingOrdinal(self: *const Self, T: type, allocator: ?Allocator) !T {
            var value: T = undefined;
            const info = @typeInfo(T).@"struct";
            inline for (info.field_names, info.field_types, info.field_attrs, 0..) |field_name, field_type, field_attrs, column_index| {
                @field(value, field_name) = try self.mapColumn(field_type, field_attrs.default_value_ptr, column_index, allocator);
            }
            return value;
        }

        fn toUsingName(self: *const Self, T: type, allocator: ?Allocator) !T {
            var value: T = undefined;
            const result = self._result;
            const info = @typeInfo(T).@"struct";
            inline for (info.field_names, info.field_types, info.field_attrs) |field_name, field_type, field_attrs| {
                const name = field_name;
                @field(value, name) = try self.mapColumn(field_type, field_attrs.default_value_ptr, result.columnIndex(name), allocator);
            }
            return value;
        }

        fn mapColumn(self: *const Self, comptime FieldType: type, comptime default_value_ptr: ?*const anyopaque, optional_column_index: ?usize, allocator: ?Allocator) !FieldType {
            const T = FieldType;
            const column_index = optional_column_index orelse {
                if (default_value_ptr) |dflt| {
                    return @as(*align(1) const FieldType, @ptrCast(dflt)).*;
                }
                return error.FieldColumnMismatch;
            };

            if (comptime isSlice(T)) |S| {
                const slice = blk: {
                    if (@typeInfo(T) == .optional) {
                        break :blk self.get(?Iterator(S), column_index) orelse return null;
                    } else {
                        break :blk self.get(Iterator(S), column_index);
                    }
                };
                return try slice.alloc(allocator orelse return error.AllocatorRequiredForSliceMapping);
            }

            const value = self.get(FieldType, column_index);
            const a = allocator orelse return value;
            return mapValue(T, if (comptime fail_mode == .safe) try value else value, a);
        }

        /// Write a single column's value as JSON to a buffer.
        /// Handles all Postgres types: int, float, numeric, bool, text, jsonb, arrays, timestamps.
        /// Returns the number of bytes written.
        ///
        /// Two failures, never confused with each other or with a value:
        /// `error.NoSpace` means `buf` cannot hold the rendering and the caller
        /// grows it and retries; `error.Malformed` means the column's wire bytes
        /// are not a value of the type they claim to be — narrower than its fixed
        /// width, an array whose elements run past its payload, a vector whose
        /// length does not hold its dimension — and no buffer will ever fit it.
        /// The object path fails the query for exactly those values, so a JSON
        /// rendering of the same row must not answer `null` or `[]` for them:
        /// either reads as a value the server sent. A value the object path
        /// answers as None (SQL NULL, a date outside the years Python can
        /// represent) renders as `null` here too.
        ///
        /// A type no arm below can name — an enum, an extension's type, the
        /// array type of either — is rendered as the row's database's
        /// catalogue says (`columnType`): a label or a string-category value as
        /// text, an array element by element.
        pub fn writeJsonValue(self: *const Self, col: usize, buf: []u8) JsonWriteError!usize {
            const value = self.values[col];
            if (value.is_null) return jsonNull(buf);
            return self.writeJsonDatum(value.data, self.oids[col], self.columnType(col), buf);
        }

        /// Column `col`'s type as the row's database's catalogue names it.
        pub fn columnType(self: *const Self, col: usize) types.catalog.ColumnType {
            return if (col < self.types.len) self.types[col] else .{};
        }

        /// One value of type `oid` — a column's, or an element of an array —
        /// as JSON. `ct` is what the catalogue says about `oid`, consulted only
        /// for an OID no arm names.
        fn writeJsonDatum(self: *const Self, data: []const u8, oid: i32, ct: types.catalog.ColumnType, buf: []u8) JsonWriteError!usize {
            switch (oid) {
                // Integers. The wire payload is peer-controlled: the fixed width
                // is verified before the read, and a narrower value is malformed.
                21 => { // int2
                    if (data.len < 2) return error.Malformed;
                    return printInto(buf, std.mem.readInt(i16, data[0..2], .big));
                },
                23 => { // int4
                    if (data.len < 4) return error.Malformed;
                    return printInto(buf, std.mem.readInt(i32, data[0..4], .big));
                },
                20 => { // int8
                    if (data.len < 8) return error.Malformed;
                    return printInto(buf, std.mem.readInt(i64, data[0..8], .big));
                },
                // Bool
                16 => {
                    if (data.len < 1) return error.Malformed;
                    return copyInto(buf, if (data[0] != 0) "true" else "false");
                },
                // Text-bearing types — name, text, bpchar, varchar, and xml,
                // pg_node_tree, unknown, refcursor and cstring, each sent as its
                // text in the session's encoding — the characters, escaped and
                // quoted, as the object path's str is built from them. Never
                // the hex fallback below: under a client_encoding that is not
                // UTF8 their bytes are that encoding's, and `writeJsonRow`
                // refuses the value rather than shipping a hex string a reader
                // takes for text.
                19, 25, 142, 194, 705, 1042, 1043, 1790, 2275 => {
                    if (buf.len < 2) return error.NoSpace;
                    var pos: usize = 1;
                    buf[0] = '"';
                    pos += simdJsonEscape(data, buf[pos..]) orelse return error.NoSpace;
                    if (buf.len - pos < 1) return error.NoSpace;
                    buf[pos] = '"';
                    return pos + 1;
                },
                // "CHAR" — its one byte, sent as it is in no encoding: a byte of
                // 0x80 or above is not UTF-8 under any session, and the object
                // path's str refuses it. Checked here whatever the session, since
                // `writeJsonRow`'s check runs only under a non-UTF8 one.
                18 => return writeQuotedUtf8(buf, data),
                // JSONPATH — a version byte, then the path's text, as a string.
                4072 => {
                    if (data.len == 0 or data[0] != JSONPATH_VERSION) return error.Malformed;
                    if (buf.len < 2) return error.NoSpace;
                    var pos: usize = 1;
                    buf[0] = '"';
                    pos += simdJsonEscape(data[1..], buf[pos..]) orelse return error.NoSpace;
                    if (buf.len - pos < 1) return error.NoSpace;
                    buf[pos] = '"';
                    return pos + 1;
                },
                // JSON / JSONB — the compact document `types.render.jsonDocument`
                // writes, the one `_db_query_json` emits: PostgreSQL's spaced
                // jsonb text, and a json value as it was written, both lose
                // their insignificant whitespace. A jsonb payload without its
                // version byte is not a jsonb value.
                114, 3802 => return types.render.jsonDocument(oid, data, buf),
                // Integer arrays
                1005, 1007, 1016 => return writeArrayJson(data, oid, buf),
                // Text arrays
                1009, 1015 => return writeArrayJson(data, oid, buf),
                // Every other array type the object path decodes: each element
                // by the element OID its header names, through the arms here.
                1000, 1001, 1003, 1021, 1022, 1041, 651, 1115, 1182, 1183, 1185, 1187, 1231, 1270, 2951, 3807, 199 => return self.writeAnyArrayJson(data, .builtin, null, buf),
                // oid[]: its elements are oids, unsigned, as `_db_query_json`
                // reads them — never a signed int4, which reads 4294967295 as -1.
                1028 => return self.writeAnyArrayJson(data, .builtin, 26, buf),
                // BYTEA — raw binary → `\xDEADBEEF` hex JSON string (matches PG's
                // ::text rendering and db.zig's writeJsonHexString; never raw bytes).
                17 => return writeJsonHex(buf, data),
                // BIT / VARBIT — the `'0'`/`'1'` digits, read by the unpacker
                // `_db_query_json` and the object path use. They used to fall
                // to the fallback below and go out as the hex of their packed
                // wire bytes.
                1560, 1562 => {
                    const nbits = types.render.bitCount(data) orelse return error.Malformed;
                    if (buf.len < nbits + 2) return error.NoSpace;
                    buf[0] = '"';
                    types.render.writeBitDigits(data, nbits, buf[1..][0..nbits]);
                    buf[nbits + 1] = '"';
                    return nbits + 2;
                },
                // TSVECTOR / TSQUERY — the list of `(lexeme, [positions])` and
                // the text the object path answers, through the readers it
                // uses. They used to fall through to the hex branch below.
                3614 => return writeTsvectorJson(buf, data),
                3615 => {
                    var text: std.ArrayList(u8) = .empty;
                    const alloc = self._result._arena.allocator();
                    types.tsearch.renderTsquery(alloc, data, self.clientEncoding(), types.tsearch.ListSink{ .alloc = alloc, .list = &text }) catch |err| return switch (err) {
                        error.Malformed => error.Malformed,
                        error.OutOfMemory => error.NoSpace,
                    };
                    return writeQuotedUtf8(buf, text.items);
                },
                // Everything else — the shared text renderers, then pgvector,
                // hstore and the catalogue, then the fallback.
                else => {
                    // Float4 and float8, numeric, uuid, the date/time family,
                    // money, macaddr, inet, cidr, pg_lsn, timetz and interval:
                    // the one renderer per type
                    // in `types.render`, which `_db_query_json` dispatches
                    // through as well, so the two JSON paths write one value one
                    // way.
                    // bounded: JSON_TEXT_MAX is the widest text any jsonText arm writes (a
                    // 64-group NUMERIC), and every arm refuses rather than writing past it.
                    var tbuf: [types.render.JSON_TEXT_MAX]u8 = undefined;
                    if (types.render.jsonText(oid, data, &tbuf)) |rendered| return writeRenderedText(buf, rendered);
                    // pgvector support — dynamic OID, check at runtime. A payload
                    // that is not a vector (dimension 0, or a length that is not
                    // the header plus four bytes per dimension) is malformed:
                    // pgvector stores no empty vector, so "[]" would be a value
                    // the server never sent.
                    if (self.ext.vector != 0 and oid == self.ext.vector) {
                        const vec = types.Vector.decode(data) orelse return error.Malformed;
                        const n = vec.writeJson(buf);
                        if (n == 0) return error.NoSpace;
                        return n;
                    }
                    // hstore — the object path's mapping, as a JSON object.
                    if (self.ext.hstore != 0 and oid == self.ext.hstore) return writeHstoreJson(buf, data);
                    switch (ct.class) {
                        // An enum label, or a string-category type such as
                        // citext: text in the session's encoding, as `text`
                        // is. Under a session that is not UTF8 `writeJsonRow`
                        // then refuses one that is not UTF-8, where the hex
                        // below would have read as the value's text.
                        .text => {
                            if (buf.len < 2) return error.NoSpace;
                            var pos: usize = 1;
                            buf[0] = '"';
                            pos += simdJsonEscape(data, buf[pos..]) orelse return error.NoSpace;
                            if (buf.len - pos < 1) return error.NoSpace;
                            buf[pos] = '"';
                            return pos + 1;
                        },
                        // An array of any element type: an enum array, a
                        // `"char"[]`, a citext[].
                        .array => return self.writeAnyArrayJson(data, ct.elem, null, buf),
                        .builtin, .other => {},
                    }
                    // What reaches here is a type the renderers cannot read: a
                    // binary built-in (point, box, …) or an extension type
                    // the catalogue calls neither text nor an array.
                    // resultEncodingFor requests every one of them in BINARY.
                    // Bytes that happen to be UTF-8 are quoted as a string; any
                    // other value would produce INVALID JSON if quoted, and goes
                    // out as a lossless `\x`hex string instead — identical to
                    // db.zig's sibling serializer (no raw binary).
                    if (std.unicode.utf8ValidateSlice(data)) {
                        if (buf.len < 2) return error.NoSpace;
                        var pos: usize = 0;
                        buf[pos] = '"';
                        pos += 1;
                        pos += simdJsonEscape(data, buf[pos..]) orelse return error.NoSpace;
                        if (buf.len - pos < 1) return error.NoSpace;
                        buf[pos] = '"';
                        pos += 1;
                        return pos;
                    }
                    return writeJsonHex(buf, data);
                },
            }
        }

        /// A binary array of any element type, each element rendered by
        /// `writeJsonDatum` under the element OID the array's own header names
        /// (or `elem_override`), with `elem_class` as its catalogue class.
        ///
        /// PostgreSQL has no array whose elements are arrays — more dimensions
        /// are one array value — so an element OID that names an array type is
        /// a payload this is not, and `error.Malformed`: following it would
        /// let a payload nest arrays as deep as its length allows.
        fn writeAnyArrayJson(self: *const Self, data: []const u8, elem_class: types.catalog.TypeClass, elem_override: ?i32, buf: []u8) JsonWriteError!usize {
            if (data.len < 12) return error.Malformed;
            const elem_oid = elem_override orelse std.mem.readInt(i32, data[8..12], .big);
            if (isArrayArm(elem_oid)) return error.Malformed;
            const elems = DatumElems{ .row = self, .oid = elem_oid, .ct = .{ .class = if (elem_class == .array) .other else elem_class } };
            return writeArrayJsonWith(data, elems, buf);
        }

        /// The element writer `writeAnyArrayJson` hands the array walker.
        const DatumElems = struct {
            row: *const Self,
            oid: i32,
            ct: types.catalog.ColumnType,

            fn write(e: DatumElems, elem: []const u8, buf: []u8) JsonWriteError!usize {
                return e.row.writeJsonDatum(elem, e.oid, e.ct, buf);
            }
        };

        /// The client encoding of the session the row was read in: the one
        /// its text is in.
        pub fn clientEncoding(self: *const Self) types.ClientEncoding {
            return self._result._conn.clientEncoding();
        }

        /// Write an entire row as a JSON object: {"col1":val1,"col2":val2,...}
        /// Requires column_names to be populated (queryOpts with .column_names = true).
        /// Fails the way `writeJsonValue` does: `error.NoSpace` to grow and
        /// retry, `error.Malformed` for a column no buffer will render — the
        /// index of that column is written to `malformed_col`.
        ///
        /// A session whose client_encoding is not UTF8 sends its text in that
        /// encoding, and the text arms copy those bytes as they are; each
        /// rendered value is then checked, as `_db_query_json` checks its own,
        /// and one that is not UTF-8 is `error.Malformed` — a document that is
        /// not UTF-8 is not JSON. A UTF8 session's text is UTF-8 by the
        /// server's own conversion, so its path takes no check.
        pub fn writeJsonRow(self: *const Self, col_names: []const []const u8, buf: []u8, malformed_col: *usize) JsonWriteError!usize {
            const check_utf8 = !self._result._conn.clientEncodingIsUtf8();
            var pos: usize = 0;
            if (buf.len - pos < 1) return error.NoSpace;
            buf[pos] = '{';
            pos += 1;

            const ncols = @min(col_names.len, self.values.len);
            for (0..ncols) |i| {
                if (i > 0) {
                    if (buf.len - pos < 1) return error.NoSpace;
                    buf[pos] = ',';
                    pos += 1;
                }
                // Column name: opening quote + escaped name + closing quote +
                // colon. The name is the server's, and a column or alias may
                // hold a quote, a backslash or a control character — copied
                // raw, any of them made the row unparseable, and a quote let
                // the name's own text close the key and write JSON of its own.
                const name = col_names[i];
                if (buf.len - pos < 1) return error.NoSpace;
                buf[pos] = '"';
                pos += 1;
                pos += simdJsonEscape(name, buf[pos..]) orelse return error.NoSpace;
                if (buf.len - pos < 2) return error.NoSpace;
                buf[pos] = '"';
                pos += 1;
                buf[pos] = ':';
                pos += 1;
                const value_start = pos;
                pos += self.writeJsonValue(i, buf[pos..]) catch |err| {
                    if (err == error.Malformed) malformed_col.* = i;
                    return err;
                };
                if (check_utf8 and !std.unicode.utf8ValidateSlice(buf[value_start..pos])) {
                    malformed_col.* = i;
                    return error.Malformed;
                }
            }

            if (buf.len - pos < 1) return error.NoSpace;
            buf[pos] = '}';
            pos += 1;
            return pos;
        }
    };
}

/// Whether `oid` is an array type `writeJsonDatum` has an arm for.
fn isArrayArm(oid: i32) bool {
    return switch (oid) {
        199, 651, 1000, 1001, 1003, 1005, 1007, 1009, 1015, 1016, 1021, 1022, 1028, 1041, 1115, 1182, 1183, 1185, 1187, 1231, 1270, 2951, 3807 => true,
        else => false,
    };
}

/// The version byte `jsonpath_send` writes before a path's text.
const JSONPATH_VERSION: u8 = 1;

/// How rendering one value as JSON into a fixed buffer can fail. `NoSpace` is
/// the buffer's (grow it and retry); `Malformed` is the value's (the wire bytes
/// are not a value of their type, and no buffer will render them).
pub const JsonWriteError = error{ NoSpace, Malformed };

/// `{d}`-format `v` into `buf`.
fn printInto(buf: []u8, v: anytype) JsonWriteError!usize {
    const s = std.mem.print(buf, "{d}", .{v}) catch return error.NoSpace;
    return s.len;
}

/// Copy `s` verbatim into `buf`.
fn copyInto(buf: []u8, s: []const u8) JsonWriteError!usize {
    if (buf.len < s.len) return error.NoSpace;
    @memcpy(buf[0..s.len], s);
    return s.len;
}

/// Emit a JSON `null` literal: a SQL NULL, or a value the object path also
/// answers as None. Never a placeholder for a value that could not be read —
/// that is `error.Malformed`.
fn jsonNull(buf: []u8) JsonWriteError!usize {
    return copyInto(buf, "null");
}

/// Escape a single byte into `buf` at `pos` per RFC 8259 and return the new
/// position, or null if the destination can't hold the escape (caller must then
/// bail so the grow-and-retry path engages). Control characters (< 0x20) MUST be
/// escaped — the old escaper silently DROPPED them, corrupting the value and (for
/// e.g. 0x00) losing data. \b \t \n \f \r get their short forms; every other
/// control byte becomes `\u00XX`. Mirrors db.zig's writeJsonString so both JSON
/// serializers escape identically.
fn writeEscapedByte(buf: []u8, pos: usize, ch: u8) ?usize {
    const two = struct {
        fn w(b: []u8, p: usize, second: u8) ?usize {
            if (p + 2 > b.len) return null;
            b[p] = '\\';
            b[p + 1] = second;
            return p + 2;
        }
    }.w;
    return switch (ch) {
        '"' => two(buf, pos, '"'),
        '\\' => two(buf, pos, '\\'),
        0x08 => two(buf, pos, 'b'),
        0x09 => two(buf, pos, 't'),
        0x0a => two(buf, pos, 'n'),
        0x0c => two(buf, pos, 'f'),
        0x0d => two(buf, pos, 'r'),
        else => blk: {
            if (ch < 0x20) {
                // Remaining control chars → \u00XX (six bytes).
                if (pos + 6 > buf.len) break :blk null;
                const hex = "0123456789abcdef";
                buf[pos] = '\\';
                buf[pos + 1] = 'u';
                buf[pos + 2] = '0';
                buf[pos + 3] = '0';
                buf[pos + 4] = hex[ch >> 4];
                buf[pos + 5] = hex[ch & 0x0f];
                break :blk pos + 6;
            }
            if (pos + 1 > buf.len) break :blk null;
            buf[pos] = ch;
            break :blk pos + 1;
        },
    };
}

/// SIMD-accelerated JSON string escaping.
/// Scans 16 bytes at a time for chars needing escape (", \, control chars).
/// Falls back to scalar (writeEscapedByte) for the remainder and any chunk that
/// contains an escape-needing byte. Returns the number of bytes written, or null
/// if `buf` was too small — callers propagate that as a 0 to trigger grow-retry
/// (the old version silently truncated on overflow AND dropped control chars).
fn simdJsonEscape(data: []const u8, buf: []u8) ?usize {
    const simd_width = 16;
    var pos: usize = 0;
    var i: usize = 0;

    // SIMD fast path: check 16 bytes at a time for escape-needing chars
    while (i + simd_width <= data.len) {
        const chunk: @Vector(simd_width, u8) = data[i..][0..simd_width].*;
        // Check for chars needing escape: control (<0x20), quote, backslash
        const ctrl_mask = chunk < @as(@Vector(simd_width, u8), @splat(0x20));
        const quote_mask = chunk == @as(@Vector(simd_width, u8), @splat('"'));
        const bslash_mask = chunk == @as(@Vector(simd_width, u8), @splat('\\'));

        if (!@reduce(.Or, ctrl_mask) and !@reduce(.Or, quote_mask) and !@reduce(.Or, bslash_mask)) {
            // Fast path: no escaping needed, bulk copy
            if (pos + simd_width > buf.len) return null;
            @memcpy(buf[pos..][0..simd_width], data[i..][0..simd_width]);
            pos += simd_width;
        } else {
            // Slow path: at least one char needs escaping, do scalar
            for (data[i..][0..simd_width]) |ch| {
                pos = writeEscapedByte(buf, pos, ch) orelse return null;
            }
        }
        i += simd_width;
    }

    // Scalar remainder
    while (i < data.len) : (i += 1) {
        pos = writeEscapedByte(buf, pos, data[i]) orelse return null;
    }

    return pos;
}

/// PostgreSQL's MAXDIM: the most dimensions an array value can have.
const JSON_ARRAY_MAX_DIMS = 6;

/// Render a PostgreSQL binary int2[]/int4[]/int8[]/text[]/varchar[] value as a
/// (possibly nested) JSON array.
///
/// Layout: ndim, flags and the element OID, then per dimension its length and
/// lower bound, then the elements in row-major order, each an i32 length (-1 is
/// NULL) and that many bytes. PostgreSQL sends an empty array as ndim 0 and
/// never a dimension of length 0, so every dimension here is at least 1, and
/// every element costs at least its four length bytes — which bounds the
/// element count by the payload before a single one is written.
///
/// A header that cannot be read, a dimension count past PostgreSQL's own
/// limit, a dimension below 1, more elements than the payload can hold, an
/// element length below -1, an element running past the payload, an integer
/// element narrower than its type, or a text element that is not UTF-8 is
/// `error.Malformed`: the object path's list fails on the same bytes, and an
/// `[]` or a short array here would read as a value the server sent.
fn writeArrayJson(data: []const u8, array_oid: i32, buf: []u8) JsonWriteError!usize {
    return writeArrayJsonWith(data, BuiltinElems{ .array_oid = array_oid }, buf);
}

/// The element writer for the arrays `writeArrayElemJson` reads by array OID.
const BuiltinElems = struct {
    array_oid: i32,

    fn write(e: BuiltinElems, elem: []const u8, buf: []u8) JsonWriteError!usize {
        return writeArrayElemJson(elem, e.array_oid, buf);
    }
};

/// `writeArrayJson`'s walk, each non-NULL element handed to `elems.write`.
fn writeArrayJsonWith(data: []const u8, elems: anytype, buf: []u8) JsonWriteError!usize {
    if (data.len < 12) return error.Malformed;
    const ndim = std.mem.readInt(i32, data[0..4], .big);
    if (ndim < 0 or ndim > JSON_ARRAY_MAX_DIMS) return error.Malformed;
    if (ndim == 0) return copyInto(buf, "[]");
    // checked: the line above refuses a negative ndim and one past JSON_ARRAY_MAX_DIMS.
    const nd: usize = @intCast(ndim);
    // bounded: JSON_ARRAY_MAX_DIMS dimensions, and ndim was refused above if it declared more.
    var dims: [JSON_ARRAY_MAX_DIMS]i32 = undefined;
    var offset: usize = 12;
    var elements: u64 = 1;
    for (0..nd) |d| {
        if (data.len - offset < 8) return error.Malformed;
        const len = std.mem.readInt(i32, data[offset..][0..4], .big);
        if (len < 1) return error.Malformed;
        dims[d] = len;
        // checked: len is at least 1 and at most maxInt(i32), and the running product is
        // refused below as soon as it passes the payload length, so it never overflows a u64.
        elements *= @as(u64, @intCast(len));
        if (elements > data.len) return error.Malformed;
        offset += 8;
    }
    if (elements * 4 > data.len - offset) return error.Malformed;
    var pos: usize = 0;
    try writeArrayDimJson(data, &offset, dims[0..nd], 0, elems, buf, &pos);
    return pos;
}

/// One dimension of `writeArrayJson`, recursing into the next until the leaf.
fn writeArrayDimJson(data: []const u8, offset: *usize, dims: []const i32, dim_idx: usize, elems: anytype, buf: []u8, pos: *usize) JsonWriteError!void {
    if (pos.* >= buf.len) return error.NoSpace;
    buf[pos.*] = '[';
    pos.* += 1;
    const is_leaf = dim_idx + 1 >= dims.len;
    var i: i32 = 0;
    while (i < dims[dim_idx]) : (i += 1) {
        if (i > 0) {
            if (pos.* >= buf.len) return error.NoSpace;
            buf[pos.*] = ',';
            pos.* += 1;
        }
        if (!is_leaf) {
            try writeArrayDimJson(data, offset, dims, dim_idx + 1, elems, buf, pos);
            continue;
        }
        if (data.len - offset.* < 4) return error.Malformed;
        const elem_len = std.mem.readInt(i32, data[offset.*..][0..4], .big);
        offset.* += 4;
        if (elem_len == -1) {
            pos.* += try copyInto(buf[pos.*..], "null");
            continue;
        }
        if (elem_len < 0) return error.Malformed;
        // checked: the line above refuses a negative element length.
        const elen: usize = @intCast(elem_len);
        if (elen > data.len - offset.*) return error.Malformed;
        const elem = data[offset.*..][0..elen];
        offset.* += elen;
        pos.* += try elems.write(elem, buf[pos.*..]);
    }
    if (pos.* >= buf.len) return error.NoSpace;
    buf[pos.*] = ']';
    pos.* += 1;
}

/// One non-NULL element of `writeArrayJson`, by the array's type.
fn writeArrayElemJson(elem: []const u8, array_oid: i32, buf: []u8) JsonWriteError!usize {
    switch (array_oid) {
        1005 => { // int2[]
            if (elem.len < 2) return error.Malformed;
            return printInto(buf, std.mem.readInt(i16, elem[0..2], .big));
        },
        1007 => { // int4[]
            if (elem.len < 4) return error.Malformed;
            return printInto(buf, std.mem.readInt(i32, elem[0..4], .big));
        },
        1016 => { // int8[]
            if (elem.len < 8) return error.Malformed;
            return printInto(buf, std.mem.readInt(i64, elem[0..8], .big));
        },
        else => { // text[] / varchar[]
            // The object path builds a str from these bytes and fails on bytes
            // that are not UTF-8; quoted as they are they would not be JSON.
            if (!std.unicode.utf8ValidateSlice(elem)) return error.Malformed;
            if (buf.len < 2) return error.NoSpace;
            var p: usize = 0;
            buf[p] = '"';
            p += 1;
            p += simdJsonEscape(elem, buf[p..]) orelse return error.NoSpace;
            if (p >= buf.len) return error.NoSpace;
            buf[p] = '"';
            return p + 1;
        },
    }
}

/// Write what `types.render.jsonText` rendered: digits bare, text quoted, the
/// object path's None as `null`, and a payload it refused as `error.Malformed`.
fn writeRenderedText(buf: []u8, rendered: types.render.JsonText) JsonWriteError!usize {
    return switch (rendered) {
        .number => |digits| copyInto(buf, digits),
        .string => |text| writeQuotedAscii(buf, text),
        .null_value => jsonNull(buf),
        .malformed => error.Malformed,
    };
}

/// A JSON string of text the object path builds a `str` from: bytes that are
/// not UTF-8 are a value it refuses, so they are `error.Malformed` here.
fn writeQuotedUtf8(buf: []u8, s: []const u8) JsonWriteError!usize {
    if (!std.unicode.utf8ValidateSlice(s)) return error.Malformed;
    if (buf.len < 2) return error.NoSpace;
    var pos: usize = 1;
    buf[0] = '"';
    pos += simdJsonEscape(s, buf[pos..]) orelse return error.NoSpace;
    if (buf.len - pos < 1) return error.NoSpace;
    buf[pos] = '"';
    return pos + 1;
}

/// An hstore as a JSON object of string keys and string-or-null values.
fn writeHstoreJson(buf: []u8, data: []const u8) JsonWriteError!usize {
    var it = types.tsearch.HstoreIter.init(data);
    var pos = try copyInto(buf, "{");
    var first = true;
    while (try it.next()) |pair| {
        if (!first) pos += try copyInto(buf[pos..], ",");
        first = false;
        pos += try writeQuotedUtf8(buf[pos..], pair.key);
        pos += try copyInto(buf[pos..], ":");
        pos += if (pair.value) |v| try writeQuotedUtf8(buf[pos..], v) else try jsonNull(buf[pos..]);
    }
    pos += try copyInto(buf[pos..], "}");
    return pos;
}

/// A tsvector as `[["lexeme",[1,2]],...]`.
fn writeTsvectorJson(buf: []u8, data: []const u8) JsonWriteError!usize {
    var it = types.tsearch.TsvectorIter.init(data);
    var pos = try copyInto(buf, "[");
    var first = true;
    while (try it.next()) |lx| {
        if (!first) pos += try copyInto(buf[pos..], ",");
        first = false;
        pos += try copyInto(buf[pos..], "[");
        pos += try writeQuotedUtf8(buf[pos..], lx.lexeme);
        pos += try copyInto(buf[pos..], ",[");
        for (0..lx.positionCount()) |pi| {
            if (pi > 0) pos += try copyInto(buf[pos..], ",");
            pos += try printInto(buf[pos..], lx.position(pi));
        }
        pos += try copyInto(buf[pos..], "]]");
    }
    pos += try copyInto(buf[pos..], "]");
    return pos;
}

/// Wrap an already-ASCII value `s` in JSON quotes into `buf`. Returns bytes
/// written, or `error.NoSpace` when it doesn't fit (→ grow-and-retry). No
/// escaping: callers pass UUID/date/time/timestamp strings that contain only
/// `[0-9:-.T]`.
fn writeQuotedAscii(buf: []u8, s: []const u8) JsonWriteError!usize {
    if (buf.len < s.len + 2) return error.NoSpace;
    buf[0] = '"';
    @memcpy(buf[1..][0..s.len], s);
    buf[1 + s.len] = '"';
    return s.len + 2;
}

/// Emit `data` as a JSON `"\xDEADBEEF"` hex string (lossless, valid JSON, never
/// raw binary). Byte-for-byte identical to db.zig's writeJsonHexString: the JSON
/// source carries two backslashes + 'x' so the decoded string is `\x`+hex,
/// matching PostgreSQL's own bytea ::text form. Returns 0 when it doesn't fit.
fn writeJsonHex(buf: []u8, data: []const u8) JsonWriteError!usize {
    const need = 2 + 3 + data.len * 2; // 2 quotes + `\\x` + two hex nibbles/byte
    if (buf.len < need) return error.NoSpace;
    const hex = "0123456789abcdef";
    var p: usize = 0;
    buf[p] = '"';
    p += 1;
    buf[p] = '\\';
    p += 1;
    buf[p] = '\\';
    p += 1;
    buf[p] = 'x';
    p += 1;
    for (data) |b| {
        buf[p] = hex[b >> 4];
        buf[p + 1] = hex[b & 0x0f];
        p += 2;
    }
    buf[p] = '"';
    p += 1;
    return p;
}

fn isSlice(comptime T: type) ?type {
    switch (@typeInfo(T)) {
        .pointer => |ptr| {
            if (ptr.size != .slice) {
                compileHaltGetError(T);
            }
            return if (ptr.child == u8) null else ptr.child;
        },
        .optional => |opt| return isSlice(opt.child),
        else => return null,
    }
}

fn mapValue(comptime T: type, value: T, allocator: Allocator) !T {
    switch (@typeInfo(T)) {
        .optional => |opt| {
            if (value) |v| {
                return try mapValue(opt.child, v, allocator);
            }
            return null;
        },
        else => {},
    }

    if (T == []u8 or T == []const u8) {
        return try allocator.dupe(u8, value);
    }

    if (std.meta.hasFn(T, "pgzMoveOwner")) {
        return value.pgzMoveOwner(allocator);
    }

    return value;
}

pub fn Mapper(comptime T: type) type {
    return struct {
        result: *Result,
        allocator: ?Allocator,
        column_indexes: [@typeInfo(T).@"struct".field_names.len]?usize,

        const Self = @This();

        pub fn next(self: *const Self) !?T {
            const row = (try self.result.next()) orelse return null;

            var value: T = undefined;

            const allocator = self.allocator;
            const info = @typeInfo(T).@"struct";
            inline for (info.field_names, info.field_types, info.field_attrs, self.column_indexes) |field_name, field_type, field_attrs, optional_column_index| {
                @field(value, field_name) = try row.mapColumn(field_type, field_attrs.default_value_ptr, optional_column_index, allocator);
            }
            return value;
        }
    };
}

pub const QueryRow = QueryRowT(.safe);
pub const QueryRowUnsafe = QueryRowT(.unsafe);

pub fn QueryRowT(comptime fail_mode: lib.FailMode) type {
    return struct {
        row: RowT(fail_mode),
        result: *Result,

        const Self = @This();

        pub fn get(self: *const Self, comptime T: type, col: usize) if (fail_mode == .safe) lib.TypeError!T else T {
            return self.row.get(T, col);
        }

        pub fn getCol(self: *const Self, comptime T: type, name: []const u8) if (fail_mode == .safe) lib.TypeError!T else T {
            return self.row.getCol(T, name);
        }

        pub fn iterator(self: *const Self, comptime T: type, col: usize) if (fail_mode == .safe) lib.TypeError!Iterator(T) else IteratorUnsafe(T) {
            return self.row.iterator(T, col);
        }

        pub fn iteratorCol(self: *const Self, comptime T: type, name: []const u8) if (fail_mode == .safe) lib.TypeError!Iterator(T) else IteratorUnsafe(T) {
            return self.row.iteratorCol(T, name);
        }

        pub fn record(self: *const Self, col: usize) RecordT(fail_mode) {
            return self.row.record(col);
        }

        pub fn recordCol(self: *const Self, name: []const u8) if (fail_mode == .safe) lib.TypeError!Record else RecordUnsafe {
            return self.row.recordCol(name);
        }
        pub fn to(self: *const Self, T: type, opts: Row.ToOpts) !T {
            return self.row.to(T, opts);
        }

        pub fn deinit(self: *Self) !void {
            // this is unfortunate
            try self.result.drain();
            self.result.deinit();
        }
    };
}

pub fn Iterator(comptime T: type) type {
    return IteratorT(.safe, T);
}
pub fn IteratorUnsafe(comptime T: type) type {
    return IteratorT(.unsafe, T);
}
pub fn IteratorT(comptime fail_mode: lib.FailMode, comptime T: type) type {
    return struct {
        is_null: bool,
        _len: usize,
        _pos: usize,
        _data: []const u8,
        _decoder: *const fn (data: []const u8) ItemType(),

        fn ItemType() type {
            return switch (@typeInfo(T)) {
                .optional => |opt| opt.child,
                else => T,
            };
        }

        const Self = @This();

        pub fn len(self: Self) usize {
            return self._len;
        }

        fn asNull() Self {
            return .{
                .is_null = true,
                ._len = 0,
                ._pos = 0,
                ._data = &.{},
                ._decoder = struct {
                    fn noop(_: []const u8) ItemType() {
                        // unreachable: asNull() installs this decoder on an iterator whose _len
                        // is 0 and whose _data is empty, and next() stops at pos >= data.len
                        // while fillAlloc() loops to @min(into.len, _len) - so nothing ever
                        // reaches the decoder. It is installed precisely because there is no
                        // item to produce.
                        unreachable;
                    }
                }.noop,
            };
        }

        // used internally by row.get(Iterator(T))
        pub fn fromPgzRow(data: []const u8, oid: i32) !Self {
            const TT = switch (@typeInfo(T)) {
                .optional => |opt| opt.child,
                else => T,
            };

            const decoder = switch (TT) {
                u8 => blk: {
                    lib.verifyDecodeType(fail_mode, []u8, &.{types.CharArray.oid.decimal}, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Char.decodeKnown;
                },
                i16 => blk: {
                    lib.verifyDecodeType(fail_mode, []i16, &.{types.Int16Array.oid.decimal}, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Int16.decodeKnown;
                },
                i32 => blk: {
                    lib.verifyDecodeType(fail_mode, []i32, &.{types.Int32Array.oid.decimal}, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Int32.decodeKnown;
                },
                i64 => switch (oid) {
                    types.TimestampArray.oid.decimal => &types.Timestamp.decodeKnown,
                    types.TimestampTzArray.oid.decimal => &types.Timestamp.decodeKnown,
                    types.Int64Array.oid.decimal => &types.Int64.decodeKnown,
                    else => std.debug.panic("{d} oid cannot target i64 iterator", .{oid}),
                },
                f32 => blk: {
                    lib.verifyDecodeType(fail_mode, []f32, &.{types.Float32Array.oid.decimal}, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Float32.decodeKnown;
                },
                f64 => switch (oid) {
                    types.Float64Array.oid.decimal => &types.Float64.decodeKnown,
                    types.NumericArray.oid.decimal => &types.Numeric.decodeKnownToFloat,
                    else => std.debug.panic("{d} oid cannot target f64 iterator", .{oid}),
                },
                bool => blk: {
                    lib.verifyDecodeType(fail_mode, []bool, &.{types.BoolArray.oid.decimal}, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Bool.decodeKnown;
                },
                []const u8 => switch (oid) {
                    types.JSONBArray.oid.decimal => &types.JSONB.decodeKnown,
                    else => &types.Bytea.decodeKnown,
                },
                []u8 => switch (oid) {
                    types.JSONBArray.oid.decimal => &types.JSONB.decodeKnownMutable,
                    else => &types.Bytea.decodeKnownMutable,
                },
                types.Numeric => blk: {
                    lib.verifyDecodeType(fail_mode, []f64, &.{types.NumericArray.oid.decimal}, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Numeric.decodeKnown;
                },
                types.Cidr => blk: {
                    lib.verifyDecodeType(fail_mode, []types.Cidr, &.{ types.CidrArray.oid.decimal, types.CidrArray.inet_oid.decimal }, oid) catch |err| {
                        // unreachable: the .unsafe fail mode is selected only by
                        // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and nothing
                        // in this extension calls them - every query path takes .safe, where a
                        // value the server did not describe the way the caller asked for is
                        // returned as a TypeError instead of aborting the process.
                        if (comptime fail_mode == .unsafe) unreachable;
                        return err;
                    };
                    break :blk &types.Cidr.decodeKnown;
                },
                else => switch (@typeInfo(TT)) {
                    .@"enum" => blk: {
                        lib.verifyDecodeType(fail_mode, []const u8, &.{types.StringArray.oid.decimal}, oid) catch |err| {
                            // unreachable: the .unsafe fail mode is selected only by
                            // Conn.rowUnsafe, Conn.rowUnsafeOpts and Result.nextUnsafe, and
                            // nothing in this extension calls them - every query path takes
                            // .safe, where a value the server did not describe the way the
                            // caller asked for is returned as a TypeError instead of aborting
                            // the process.
                            if (comptime fail_mode == .unsafe) unreachable;
                            return err;
                        };
                        break :blk &EnumDecoder(TT).decodeKnown;
                    },
                    else => compileHaltGetError(T),
                },
            };

            if (data.len == 12) {
                // we have an empty array
                return .{
                    .is_null = false,
                    ._len = 0,
                    ._pos = 0,
                    ._data = &[_]u8{},
                    ._decoder = decoder,
                };
            }

            // A real 1-D array header is 20 bytes. This is peer-controlled wire
            // data, so validate for real (the lib.asserts here were no-ops in
            // ReleaseFast, letting a short/hostile header slice OOB below).
            if (data.len < 20) return error.InvalidData;
            const dimensions = std.mem.readInt(i32, data[0..4], .big);
            // This decoder only understands 1-D arrays; anything else has a
            // different layout and must not be interpreted with this offset math.
            if (dimensions != 1) return error.InvalidData;

            const has_nulls = std.mem.readInt(i32, data[4..8][0..4], .big);
            // Informational only: NULL elements are rejected/stopped in the
            // decode path (next/fillAlloc), so this stays a debug-only invariant.
            lib.assert(has_nulls == 0 or @typeInfo(T) == .optional);

            // const oid = std.mem.readInt(i32, data[8..12][0..4], .big);
            const l = std.mem.readInt(i32, data[12..16][0..4], .big);
            // const lower_bound = std.mem.readInt(i32, data[16..20][0..4], .big);

            // A negative element count would wrap when @intCast to usize and
            // drive a bogus allocation/loop bound in alloc()/fillAlloc().
            if (l < 0) return error.InvalidData;

            return .{
                .is_null = false,
                // checked: a negative element count is refused four lines above.
                ._len = @intCast(l),
                ._pos = 0,
                ._data = data[20..],
                ._decoder = decoder,
            };
        }

        pub fn pgzMoveOwner(self: Self, allocator: Allocator) !Self {
            return .{
                .is_null = false,
                ._len = self._len,
                ._pos = self._pos,
                ._data = try allocator.dupe(u8, self._data),
                ._decoder = self._decoder,
            };
        }

        // Should only be called if the Iterator was created with row.to(...)
        // or a result mapper AND an explicit allocator was given
        pub fn deinit(self: *const Self, allocator: Allocator) void {
            allocator.free(self._data);
        }

        pub fn next(self: *Self) ?T {
            const pos = self._pos;
            const data = self._data;
            if (pos >= data.len) {
                return null;
            }

            // NOTE: PostgreSQL always sends the 4-byte length prefix, even for fixed-width types.
            // For nullable columns, we must read it to detect NULL (-1). The read is cheap
            // (single i32 decode from already-buffered data) so skipping it has negligible benefit.
            //
            // The prefix and payload are peer-controlled. The lib.assert below was
            // a no-op in ReleaseFast, so a hostile value_len (huge, or negative →
            // wrapping @intCast) produced an OOB slice. Validate for real and stop
            // iterating on any inconsistency (a NULL element, value_len == -1, also
            // stops here — next() has never yielded NULLs; the alloc/fill path does).
            if (pos + 4 > data.len) {
                return null;
            }
            const len_end = pos + 4;
            const value_len = std.mem.readInt(i32, data[pos..len_end][0..4], .big);
            if (value_len < 0) {
                return null;
            }

            // checked: a negative length stops the iteration four lines above, and the next
            // line stops it unless the whole payload is present.
            const data_end = len_end + @as(usize, @intCast(value_len));
            if (data_end > data.len) {
                return null;
            }

            self._pos = data_end;
            return self._decoder(data[len_end..data_end]);
        }

        pub fn alloc(self: *const Self, allocator: Allocator) ![]T {
            const into = try allocator.alloc(T, self._len);
            // fillAlloc can now fail on malformed wire data; don't leak `into`.
            errdefer allocator.free(into);
            try self.fillAlloc(true, into, allocator);
            return into;
        }

        pub fn fill(self: *const Self, into: []T) void {
            // fillAlloc can now fail on malformed wire data. `fill` has no error
            // channel, so swallow it (partial fill) — a `catch unreachable` here
            // would be undefined behaviour in ReleaseFast on hostile input.
            self.fillAlloc(false, into, undefined) catch {};
        }

        fn fillAlloc(self: *const Self, comptime should_dupe: bool, into: []T, allocator: Allocator) !void {
            const data = self._data;
            const decoder = self._decoder;

            var pos: usize = 0;
            const limit = @min(into.len, self._len);
            for (0..limit) |i| {
                // NOTE: PostgreSQL always sends the 4-byte length prefix, even for fixed-width types.
                // For nullable columns, we must read it to detect NULL (-1). The read is cheap
                // (single i32 decode from already-buffered data) so skipping it has negligible benefit.
                //
                // Every length/offset below is peer-controlled: validate the
                // prefix fits, reject a negative (non-NULL) length before the
                // wrapping @intCast, and confirm the payload stays in bounds.
                if (pos + 4 > data.len) return error.InvalidData;
                const len_end = pos + 4;
                const data_len = std.mem.readInt(i32, data[pos..len_end][0..4], .big);

                if ((comptime @typeInfo(T) == .optional) and data_len == -1) {
                    pos = len_end;
                    into[i] = null;
                } else {
                    if (data_len < 0) return error.InvalidData;
                    // checked: a negative length is refused on the line above, and the next
                    // line refuses a payload that runs past the buffer.
                    const end = len_end + @as(usize, @intCast(data_len));
                    if (end > data.len) return error.InvalidData;
                    pos = end;
                    if (comptime should_dupe and (T == []u8 or T == []const u8)) {
                        into[i] = try allocator.dupe(u8, decoder(data[len_end..end]));
                    } else {
                        into[i] = decoder(data[len_end..end]);
                    }
                }
            }
        }
    };
}

fn EnumDecoder(comptime T: type) type {
    return struct {
        pub fn decodeKnown(data: []const u8) T {
            return std.meta.stringToEnum(T, data).?;
        }
    };
}

fn compileHaltGetError(comptime T: type) noreturn {
    @compileError("cannot get value of type " ++ @typeName(T));
}

pub const Record = RecordT(.safe);
pub const RecordUnsafe = RecordT(.unsafe);

pub fn RecordT(comptime fail_mode: lib.FailMode) type {
    return struct {
        data: []const u8,
        number_of_columns: usize,

        const Self = @This();

        pub fn next(self: *Self, comptime T: type) if (fail_mode == .safe) lib.TypeError!T else T {
            const data0 = self.data;

            // Composite element header = 4-byte type oid + 4-byte length. This is
            // peer-controlled wire data; the old `lib.assert(data.len >= 8)` was a
            // no-op in ReleaseFast and let a truncated record over-read. Validate
            // for real (matching the DataRow inner-length fix in _next).
            if (data0.len < 8) {
                if (comptime fail_mode == .safe) return error.InvalidData;
                // unsafe has no error channel: stop advancing, yield a null/sentinel.
                self.data = &.{};
                if (comptime @typeInfo(T) == .optional) return null;
                return getScalar(fail_mode, T, &.{}, 0);
            }

            const oid = std.mem.readInt(i32, data0[0..4], .big);
            const data = data0[4..];
            const len = std.mem.readInt(i32, data[0..4], .big);

            const TT = switch (@typeInfo(T)) {
                .optional => |opt| blk: {
                    if (len == -1) {
                        // NULL element: no payload — advance past the 8-byte header.
                        self.data = data[4..];
                        return null;
                    }
                    break :blk opt.child;
                },
                else => T,
            };

            // A negative (non-NULL) length would wrap the @intCast; a payload that
            // runs past the buffer is likewise malformed.
            if (len < 0) {
                if (comptime fail_mode == .safe) return error.InvalidData;
                self.data = &.{};
                return getScalar(fail_mode, TT, &.{}, oid);
            }

            // end of the data for this "column" (relative to `data`, which already
            // skipped the oid): 4-byte length prefix + payload.
            // checked: a negative length is refused eight lines above, and the next line
            // refuses an end past the buffer.
            const end = @as(usize, @intCast(len)) + 4;
            if (end > data.len) {
                if (comptime fail_mode == .safe) return error.InvalidData;
                self.data = &.{};
                return getScalar(fail_mode, TT, data[4..], oid);
            }

            // the rest of the data
            self.data = data[end..];

            // start at 4 to skip the length which we already read
            return getScalar(fail_mode, TT, data[4..end], oid);
        }
    };
}

fn getScalar(comptime fail_mode: lib.FailMode, comptime T: type, data: []const u8, oid: i32) if (fail_mode == .safe) lib.TypeError!T else T {
    switch (T) {
        u8 => return types.Char.decode(fail_mode, data, oid),
        i16 => return types.Int16.decode(fail_mode, data, oid),
        i32 => return types.Int32.decode(fail_mode, data, oid),
        i64 => return types.Int64.decode(fail_mode, data, oid),
        f32 => return types.Float32.decode(fail_mode, data, oid),
        f64 => return types.Float64.decode(fail_mode, data, oid),
        bool => return types.Bool.decode(fail_mode, data, oid),
        []const u8 => return types.Bytea.decode(data, oid),
        []u8 => return @constCast(types.Bytea.decode(data, oid)),
        types.Numeric => return types.Numeric.decode(fail_mode, data, oid),
        types.Cidr => return types.Cidr.decode(fail_mode, data, oid),
        else => switch (@typeInfo(T)) {
            .@"enum" => {
                const str = types.Bytea.decode(data, oid);
                return std.meta.stringToEnum(T, str).?;
            },
            else => compileHaltGetError(T),
        },
    }
}

const t = lib.testing;

// Composite-decode bounds (no DB): RecordT.next() must not over-read a truncated
// composite. Safe mode returns error.InvalidData on a short/negative-length
// header; a well-formed element decodes normally.
test "Record: next() bounds on truncated composite data" {
    // Header shorter than 8 bytes (oid+len) → InvalidData, not an over-read.
    {
        var rec = Record{ .data = &[_]u8{ 0, 0, 0 }, .number_of_columns = 1 };
        try std.testing.expectError(error.InvalidData, rec.next(i32));
    }
    // Full 8-byte header but the declared payload length runs past the buffer.
    {
        // oid=23 (int4), len=4, but only 2 payload bytes present.
        var rec = Record{ .data = &[_]u8{ 0, 0, 0, 23, 0, 0, 0, 4, 0, 0 }, .number_of_columns = 1 };
        try std.testing.expectError(error.InvalidData, rec.next(i32));
    }
    // Negative (non-NULL) length.
    {
        var rec = Record{ .data = &[_]u8{ 0, 0, 0, 23, 0xff, 0xff, 0xff, 0xfe }, .number_of_columns = 1 };
        try std.testing.expectError(error.InvalidData, rec.next(i32));
    }
    // Well-formed: oid=23 (int4), len=4, payload = 9001 (0x00002329).
    {
        var rec = Record{ .data = &[_]u8{ 0, 0, 0, 23, 0, 0, 0, 4, 0, 0, 0x23, 0x29 }, .number_of_columns = 1 };
        try std.testing.expectEqual(@as(i32, 9001), try rec.next(i32));
    }
}

test "Result: ints" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::smallint, $2::int, $3::bigint";

    {
        // int max
        var result = try c.query(sql, .{ @as(i16, 32767), @as(i32, 2147483647), @as(i64, 9223372036854775807) });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(32767, row.get(i16, 0));
        try t.expectEqual(2147483647, row.get(i32, 1));
        try t.expectEqual(9223372036854775807, row.get(i64, 2));

        try t.expectEqual(32767, row.get(?i16, 0));
        try t.expectEqual(2147483647, row.get(?i32, 1));
        try t.expectEqual(9223372036854775807, row.get(?i64, 2));

        try t.expectEqual(null, result.next());
    }

    {
        // int min
        var result = try c.query(sql, .{ @as(i16, -32768), @as(i32, -2147483648), @as(i64, -9223372036854775808) });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(-32768, row.get(i16, 0));
        try t.expectEqual(-2147483648, row.get(i32, 1));
        try t.expectEqual(-9223372036854775808, row.get(i64, 2));
        try result.drain();
    }

    {
        // int null
        var result = try c.query(sql, .{ null, null, null });
        defer result.deinit();
        defer result.drain() catch unreachable;
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(null, row.get(?i16, 0));
        try t.expectEqual(null, row.get(?i32, 1));
        try t.expectEqual(null, row.get(?i64, 2));
    }

    {
        // uint within limit
        var result = try c.query(sql, .{ @as(u16, 32767), @as(u32, 2147483647), @as(u64, 9223372036854775807) });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(32767, row.get(i16, 0));
        try t.expectEqual(2147483647, row.get(i32, 1));
        try t.expectEqual(9223372036854775807, row.get(i64, 2));

        try t.expectEqual(32767, row.get(?i16, 0));
        try t.expectEqual(2147483647, row.get(?i32, 1));
        try t.expectEqual(9223372036854775807, row.get(?i64, 2));
        try result.drain();
    }

    {
        // u16 outside of limit
        try t.expectError(error.IntWontFit, c.query(sql, .{ @as(u16, 32768), @as(u32, 0), @as(u64, 0) }));
        // u32 outside of limit
        try t.expectError(error.IntWontFit, c.query(sql, .{ @as(u16, 0), @as(u32, 2147483648), @as(u64, 0) }));
        // u64 outside of limit
        try t.expectError(error.IntWontFit, c.query(sql, .{ @as(u16, 0), @as(u32, 0), @as(u64, 9223372036854775808) }));
    }
}

test "Result: floats" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::float4, $2::float8";

    {
        // positive float
        var result = try c.query(sql, .{ @as(f32, 1.23456), @as(f64, 1093.229183) });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(1.23456, row.get(f32, 0));
        try t.expectEqual(1093.229183, row.get(f64, 1));

        try t.expectEqual(1.23456, row.get(?f32, 0));
        try t.expectEqual(1093.229183, row.get(?f64, 1));

        try t.expectEqual(null, result.next());
    }

    {
        // negative float
        var result = try c.query(sql, .{ @as(f32, -392.31), @as(f64, -99991.99992) });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(-392.31, row.get(f32, 0));
        try t.expectEqual(-99991.99992, row.get(f64, 1));
        try t.expectEqual(null, result.next());
    }

    {
        // null float
        var result = try c.query(sql, .{ null, null });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(null, row.get(?f32, 0));
        try t.expectEqual(null, row.get(?f64, 1));
        try t.expectEqual(null, result.next());
    }
}

test "Result: bool" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::bool";

    {
        // true
        var result = try c.query(sql, .{true});
        defer result.deinit();
        defer result.drain() catch unreachable;
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(true, row.get(bool, 0));
        try t.expectEqual(true, row.get(?bool, 0));
        try t.expectEqual(null, result.next());
    }

    {
        // false
        var result = try c.query(sql, .{false});
        defer result.deinit();
        defer result.drain() catch unreachable;
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(false, row.get(bool, 0));
        try t.expectEqual(false, row.get(?bool, 0));
        try t.expectEqual(null, result.next());
    }

    {
        // null
        var result = try c.query(sql, .{null});
        defer result.deinit();
        defer result.drain() catch unreachable;
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(null, row.get(?bool, 0));
        try t.expectEqual(null, result.next());
    }
}

test "Result: text and bytea" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::text, $2::bytea";

    {
        // empty
        var result = try c.query(sql, .{ "", "" });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectString("", row.get([]u8, 0));
        try t.expectString("", row.get(?[]u8, 0).?);
        try t.expectString("", row.get([]u8, 1));
        try t.expectString("", row.get(?[]u8, 1).?);
        try result.drain();
    }

    {
        // not empty
        var result = try c.query(sql, .{ "it's over 9000!!!", "i will Not fear" });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectString("it's over 9000!!!", row.get([]u8, 0));
        try t.expectString("it's over 9000!!!", row.get(?[]const u8, 0).?);
        try t.expectString("i will Not fear", row.get([]const u8, 1));
        try t.expectString("i will Not fear", row.get(?[]u8, 1).?);
        try result.drain();
    }

    {
        // as an array
        var result = try c.query(sql, .{ [_]u8{ 'a', 'c', 'b' }, [_]u8{ 'z', 'z', '3' } });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectString("acb", row.get([]const u8, 0));
        try t.expectString("acb", row.get(?[]u8, 0).?);
        try t.expectString("zz3", row.get([]const u8, 1));
        try t.expectString("zz3", row.get(?[]u8, 1).?);
        try result.drain();
    }

    {
        // as a slice
        const s1 = try t.allocator.alloc(u8, 4);
        defer t.allocator.free(s1);
        @memcpy(s1, "Leto");

        var result = try c.query(sql, .{ s1, constString() });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectString("Leto", row.get([]u8, 0));
        try t.expectString("Leto", row.get(?[]u8, 0).?);
        try t.expectString("Ghanima", row.get([]u8, 1));
        try t.expectString("Ghanima", row.get(?[]u8, 1).?);
        try result.drain();
    }

    {
        // null
        var result = try c.query(sql, .{ null, null });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(null, row.get(?[]u8, 0));
        try t.expectEqual(null, row.get(?[]u8, 1));
        try result.drain();
    }
}

fn constString() []const u8 {
    return "Ghanima";
}

test "Result: optional" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::int, $2::int";

    {
        // int max
        var result = try c.query(sql, .{ @as(?i32, 321), @as(?i32, null) });
        defer result.deinit();
        const row = (try result.nextUnsafe()).?;
        try t.expectEqual(321, row.get(i32, 0));

        try t.expectEqual(321, row.get(?i32, 0));
        try t.expectEqual(null, row.get(?i32, 1));
        try t.expectEqual(null, result.next());
    }
}

test "Result: iterator" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        // empty row.iterator()
        var result = try c.query("select $1::int[]", .{[_]i32{}});
        defer result.deinit();
        var row = (try result.nextUnsafe()).?;

        var iterator = row.iterator(i32, 0);
        try t.expectEqual(0, iterator.len());

        try t.expectEqual(null, iterator.next());
        try t.expectEqual(null, iterator.next());

        const a = try iterator.alloc(t.allocator);
        try t.expectEqual(0, a.len);
        try result.drain();
    }

    {
        // empty row.get()
        var result = try c.query("select $1::int[]", .{[_]i32{}});
        defer result.deinit();
        var row = (try result.nextUnsafe()).?;

        var iterator = row.get(Iterator(i32), 0);
        try t.expectEqual(0, iterator.len());

        try t.expectEqual(null, iterator.next());
        try t.expectEqual(null, iterator.next());

        const a = try iterator.alloc(t.allocator);
        try t.expectEqual(0, a.len);
        try result.drain();
    }

    {
        // one: row.iterator
        var result = try c.query("select $1::int[]", .{[_]i32{9}});
        defer result.deinit();
        var row = (try result.nextUnsafe()).?;

        var iterator = row.iterator(i32, 0);
        try t.expectEqual(1, iterator.len());

        try t.expectEqual(9, iterator.next());
        try t.expectEqual(null, iterator.next());

        const arr = try iterator.alloc(t.allocator);
        defer t.allocator.free(arr);
        try t.expectEqual(1, arr.len);
        try t.expectSlice(i32, &.{9}, arr);
        try result.drain();
    }

    {
        // one: row.get
        var result = try c.query("select $1::int[]", .{[_]i32{9}});
        defer result.deinit();
        var row = (try result.nextUnsafe()).?;

        var iterator = row.get(Iterator(i32), 0);
        try t.expectEqual(1, iterator.len());

        try t.expectEqual(9, iterator.next());
        try t.expectEqual(null, iterator.next());

        const arr = try iterator.alloc(t.allocator);
        defer t.allocator.free(arr);
        try t.expectEqual(1, arr.len);
        try t.expectSlice(i32, &.{9}, arr);
        try result.drain();
    }

    {
        // fill
        var result = try c.query("select $1::int[]", .{[_]i32{ 0, -19 }});
        defer result.deinit();
        var row = (try result.nextUnsafe()).?;

        var iterator = row.iterator(i32, 0);
        try t.expectEqual(2, iterator.len());

        try t.expectEqual(0, iterator.next());
        try t.expectEqual(-19, iterator.next());
        try t.expectEqual(null, iterator.next());

        var arr1: [2]i32 = undefined;
        iterator.fill(&arr1);
        try t.expectSlice(i32, &.{ 0, -19 }, &arr1);
        try result.drain();

        // smaller
        var arr2: [1]i32 = undefined;
        iterator.fill(&arr2);
        try t.expectSlice(i32, &.{0}, &arr2);
        try result.drain();
    }
}

test "Result: null iterator" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        // null int
        var result = try c.query("select $1::int[]", .{null});
        defer result.deinit();

        var row = (try result.nextUnsafe()).?;

        var iterator = row.iterator(i32, 0);
        try t.expectEqual(true, iterator.is_null);
        try t.expectEqual(null, iterator.next());
        try result.drain();
    }

    {
        // null text
        var result = try c.query("select $1::text[]", .{null});
        defer result.deinit();

        var row = (try result.nextUnsafe()).?;

        var iterator = row.iterator([]u8, 0);
        try t.expectEqual(true, iterator.is_null);
        try t.expectEqual(null, iterator.next());
        try result.drain();
    }
}

test "Result: int[]" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::smallint[], $2::int[], $3::bigint[]";

    var result = try c.query(sql, .{ [_]i16{ -303, 9449, 2 }, [_]i32{ -3003, 49493229, 0 }, [_]i64{ 944949338498392, -2 } });
    defer result.deinit();

    var row = (try result.nextUnsafe()).?;

    const v1 = try row.iterator(i16, 0).alloc(t.allocator);
    defer t.allocator.free(v1);
    try t.expectSlice(i16, &.{ -303, 9449, 2 }, v1);

    const v2 = try row.iterator(i32, 1).alloc(t.allocator);
    defer t.allocator.free(v2);
    try t.expectSlice(i32, &.{ -3003, 49493229, 0 }, v2);

    const v3 = try row.iterator(i64, 2).alloc(t.allocator);
    defer t.allocator.free(v3);
    try t.expectSlice(i64, &.{ 944949338498392, -2 }, v3);
}

test "Result: float[]" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::float4[], $2::float8[]";

    var result = try c.query(sql, .{ [_]f32{ 1.1, 0, -384.2 }, [_]f64{ -888585.123322, 0.001 } });
    defer result.deinit();

    var row = (try result.nextUnsafe()).?;

    const v1 = try row.iterator(f32, 0).alloc(t.allocator);
    defer t.allocator.free(v1);
    try t.expectSlice(f32, &.{ 1.1, 0, -384.2 }, v1);

    const v2 = try row.iterator(f64, 1).alloc(t.allocator);
    defer t.allocator.free(v2);
    try t.expectSlice(f64, &.{ -888585.123322, 0.001 }, v2);
}

test "Result: bool[]" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::bool[]";

    var result = try c.query(sql, .{[_]bool{ true, false, false }});
    defer result.deinit();

    var row = (try result.nextUnsafe()).?;

    const v1 = try row.iterator(bool, 0).alloc(t.allocator);
    defer t.allocator.free(v1);
    try t.expectSlice(bool, &.{ true, false, false }, v1);
}

test "Result: text[] & bytea[]" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::text[], $2::bytea[]";

    var arr1 = [_]u8{ 0, 1, 2 };
    var arr2 = [_]u8{255};
    var result = try c.query(sql, .{ [_][]const u8{ "over", "9000" }, [_][]u8{ &arr1, &arr2 } });
    defer result.deinit();

    var row = (try result.nextUnsafe()).?;

    const v1 = try row.iterator([]u8, 0).alloc(t.allocator);
    defer {
        t.allocator.free(v1[0]);
        t.allocator.free(v1[1]);
        t.allocator.free(v1);
    }
    try t.expectString("over", v1[0]);
    try t.expectString("9000", v1[1]);
    try t.expectEqual(2, v1.len);

    const v2 = try row.iterator([]const u8, 1).alloc(t.allocator);
    defer {
        t.allocator.free(v2[0]);
        t.allocator.free(v2[1]);
        t.allocator.free(v2);
    }
    try t.expectString(&arr1, v2[0]);
    try t.expectString(&arr2, v2[1]);
    try t.expectEqual(2, v2.len);
}

test "Result: text[] alloc dupes" {
    var c = t.connect(.{});
    defer c.deinit();

    var arr1: [][]const u8 = undefined;
    var arr2: [][]const u8 = undefined;
    defer {
        for (arr1) |str| {
            t.allocator.free(str);
        }
        t.allocator.free(arr1);

        for (arr2) |str| {
            t.allocator.free(str);
        }
        t.allocator.free(arr2);
    }

    {
        var row = (try c.rowUnsafe("select array['Leto', 'Test']::text[]", .{})) orelse unreachable;
        defer row.deinit() catch {};
        arr1 = try row.iterator([]const u8, 0).alloc(t.allocator);
    }

    {
        var row = (try c.rowUnsafe("select array['Ghanima', 'Goku']::text[]", .{})) orelse unreachable;
        defer row.deinit() catch {};
        arr2 = try row.iterator([]const u8, 0).alloc(t.allocator);
    }

    try t.expectStringSlice(&.{ "Leto", "Test" }, arr1);
    try t.expectStringSlice(&.{ "Ghanima", "Goku" }, arr2);
}

test "Result: UUID" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::uuid, $2::uuid";
    // A uuid parameter is the uuid's text: the canonical form, and a spelling
    // PostgreSQL's uuid input reads (upper case, no hyphens).
    var result = try c.query(sql, .{ "fcbebf0f-b996-43b9-9818-672bc689cda8", "AE2F475F807041B7BA3386BBA8897BDE" });
    defer result.deinit();

    const row = (try result.nextUnsafe()).?;
    try t.expectSlice(u8, &.{ 252, 190, 191, 15, 185, 150, 67, 185, 152, 24, 103, 43, 198, 137, 205, 168 }, row.get([]u8, 0));
    try t.expectSlice(u8, &.{ 174, 47, 71, 95, 128, 112, 65, 183, 186, 51, 134, 187, 168, 137, 123, 222 }, row.get([]u8, 1));
}

test "Result: lsn" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::pg_lsn + 1";
    var result = try c.query(sql, .{32788447688});
    defer result.deinit();

    const row = (try result.nextUnsafe()).?;
    try t.expectEqual(32788447689, row.get(i64, 0));
}

test "Row: column names" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select 923 as id, 'Leto' as name";
    var row = (try c.rowUnsafeOpts(sql, .{}, .{ .column_names = true })).?;
    defer row.deinit() catch {};

    try t.expectEqual(923, row.getCol(i32, "id"));
    try t.expectString("Leto", row.getCol([]u8, "name"));
}

test "Result: mutable []u8" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select 'Leto'";
    var row = (try c.rowUnsafe(sql, .{})).?;
    defer row.deinit() catch {};

    var name = row.get([]u8, 0);
    name[3] = '!';
    try t.expectString("Let!", name);
}

test "Result: mutable [][]u8" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select array['Leto', 'Test']::text[]";
    var row = (try c.rowUnsafe(sql, .{})).?;
    defer row.deinit() catch {};

    var values = try row.iterator([]u8, 0).alloc(t.allocator);
    defer {
        t.allocator.free(values[0]);
        t.allocator.free(values[1]);
        t.allocator.free(values);
    }
    values[0][0] = 'n';
    try t.expectString("neto", values[0]);
    try t.expectString("Test", values[1]);
}

test "Row.to: ordinal" {
    const User = struct {
        id: i32,
        active: bool,
        name: []const u8,
        note: ?[]const u8,
        choice: Choice,

        const Choice = enum {
            blue,
            green,
            red,
        };
    };

    var c = t.connect(.{});
    defer c.deinit();

    {
        // null, no dupe
        var row = (try c.rowUnsafe("select 1::integer, true, 'teg', null::text, 'blue'", .{})).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{});
        try t.expectEqual(1, user.id);
        try t.expectEqual(true, user.active);
        try t.expectString("teg", user.name);
        try t.expectEqual(null, user.note);
        try t.expectEqual(.blue, user.choice);
    }

    {
        // not null, no dupe
        var row = (try c.rowUnsafe("select 2::integer, false, 'ghanima', 'n1', 'red'", .{})).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{});
        try t.expectEqual(2, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectString("n1", user.note.?);
        try t.expectEqual(.red, user.choice);
    }

    {
        // null, dupe with internal arena
        var row = (try c.rowUnsafe("select 1::integer, true, 'teg', null::text, 'red'", .{})).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .dupe = true });
        try t.expectEqual(1, user.id);
        try t.expectEqual(true, user.active);
        try t.expectString("teg", user.name);
        try t.expectEqual(null, user.note);
        try t.expectEqual(.red, user.choice);
    }

    {
        // not null, dupe with internal arena
        var row = (try c.rowUnsafe("select 2::integer, false, 'ghanima', 'n1', 'red'", .{})).?;
        const user = try row.to(User, .{ .dupe = true });
        defer row.deinit() catch {};

        try t.expectEqual(2, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectString("n1", user.note.?);
        try t.expectEqual(.red, user.choice);
    }

    {
        // null, dupe with explicit allocator
        var row = (try c.rowUnsafe("select 1::integer, true, 'teg', null::text, 'red'", .{})).?;
        const user = try row.to(User, .{ .allocator = t.allocator });
        row.deinit() catch {};

        defer t.allocator.free(user.name);
        try t.expectEqual(1, user.id);
        try t.expectEqual(true, user.active);
        try t.expectString("teg", user.name);
        try t.expectEqual(null, user.note);
        try t.expectEqual(.red, user.choice);
    }

    {
        // not null, dupe with explicit allocator
        var row = (try c.rowUnsafe("select 2::integer, false, 'ghanima', 'n1', 'red'", .{})).?;

        const user = try row.to(User, .{ .allocator = t.allocator });
        row.deinit() catch {};

        defer t.allocator.free(user.name);
        defer t.allocator.free(user.note.?);

        try t.expectEqual(2, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectString("n1", user.note.?);
        try t.expectEqual(.red, user.choice);
    }
}

test "Row.to: name no map" {
    const User = struct {
        id: i32 = 9876,
        active: bool,
        name: []const u8,
        note: ?[]const u8 = null,
    };

    var c = t.connect(.{});
    defer c.deinit();

    {
        // null, no dupe
        var row = (try c.rowUnsafeOpts("select 1 as id, true as active, 'teg' as name, null as note", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .map = .name });
        try t.expectEqual(1, user.id);
        try t.expectEqual(true, user.active);
        try t.expectString("teg", user.name);
        try t.expectEqual(null, user.note);
    }

    {
        // default values are used if no colum
        // and extra columns are ignored
        var row = (try c.rowUnsafeOpts("select 2 as id, false as active, 'ghanima' as name, 'x123' as other", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .map = .name });
        try t.expectEqual(2, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectEqual(null, user.note);
    }

    {
        // nullable fields are nulled if no column
        // and extra columns are ignored
        var row = (try c.rowUnsafeOpts("select false as active, 'ghanima' as name, 'x123' as other", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .map = .name });
        try t.expectEqual(9876, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectEqual(null, user.note);
    }

    {
        // error on missing column with non-default value
        var row = (try c.rowUnsafeOpts("select 1 as id", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        try t.expectError(error.FieldColumnMismatch, row.to(User, .{ .map = .name }));
    }

    {
        // not null, no dupe
        var row = (try c.rowUnsafeOpts("select 2::integer as id, false as active, 'ghanima' as name, 'n1' as note", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .map = .name });
        try t.expectEqual(2, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectString("n1", user.note.?);
    }

    {
        // null, dupe with internal arena
        var row = (try c.rowUnsafeOpts("select 1::integer as id, true as active, 'teg' as name, null::text as note", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .dupe = true, .map = .name });
        try t.expectEqual(1, user.id);
        try t.expectEqual(true, user.active);
        try t.expectString("teg", user.name);
        try t.expectEqual(null, user.note);
    }

    {
        // not null, dupe with internal arena
        var row = (try c.rowUnsafeOpts("select 2::integer as id, false as active, 'ghanima' as name, 'n1' as note", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .dupe = true, .map = .name });
        try t.expectEqual(2, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectString("n1", user.note.?);
    }

    {
        // null, dupe with explicit allocator
        var row = (try c.rowUnsafeOpts("select 1::integer as id, true as active, 'teg' as name, null::text as note", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .allocator = t.allocator, .map = .name });
        defer t.allocator.free(user.name);
        try t.expectEqual(1, user.id);
        try t.expectEqual(true, user.active);
        try t.expectString("teg", user.name);
        try t.expectEqual(null, user.note);
    }

    {
        // not null, dupe with explicit allocator
        var row = (try c.rowUnsafeOpts("select 5::integer as id, false as active, 'ghanima' as name, 'n1' as note", .{}, .{ .column_names = true })).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{ .allocator = t.allocator, .map = .name });
        defer t.allocator.free(user.name);
        defer t.allocator.free(user.note.?);

        try t.expectEqual(5, user.id);
        try t.expectEqual(false, user.active);
        try t.expectString("ghanima", user.name);
        try t.expectString("n1", user.note.?);
    }
}

test "Result.Mapper" {
    var c = t.connect(.{});
    defer c.deinit();

    {
        // mapper with missing column and non-default field
        var result = try c.queryOpts("select 1", .{}, .{ .column_names = true });
        defer result.deinit();
        const mapper = result.mapper(struct { id: i32 }, .{});
        try t.expectError(error.FieldColumnMismatch, mapper.next());
        try result.drain();
    }

    // null, no dupe
    try expectResultMapper(&c, "select 1 as id, true as active, 'teg' as name, null as note", .{
        .id = 1,
        .active = true,
        .name = "teg",
        .note = null,
    }, .{});

    // default values are used if no colum
    // and extra columns are ignored
    try expectResultMapper(&c, "select 2 as id, false as active, 'ghanima' as name, 'x123' as other", .{
        .id = 2,
        .active = false,
        .name = "ghanima",
        .note = null,
    }, .{});

    // nullable fields are nulled if no column
    // and extra columns are ignored
    try expectResultMapper(&c, "select false as active, 'ghanima' as name, 'x123' as other", .{
        .id = 9876,
        .active = false,
        .name = "ghanima",
        .note = null,
    }, .{});

    // not null, no dupe
    try expectResultMapper(&c, "select 2::integer as id, false as active, 'ghanima' as name, 'n1' as note", .{
        .id = 2,
        .active = false,
        .name = "ghanima",
        .note = "n1",
    }, .{});

    // null, dupe with internal arena
    try expectResultMapper(&c, "select 1::integer as id, true as active, 'teg' as name, null::text as note", .{
        .id = 1,
        .active = true,
        .name = "teg",
        .note = null,
    }, .{ .dupe = true });

    // not null, dupe with internal arena
    try expectResultMapper(&c, "select 3::integer as id, false as active, 'ghanima' as name, 'n1' as note", .{
        .id = 3,
        .active = false,
        .name = "ghanima",
        .note = "n1",
    }, .{ .dupe = true });

    // null, dupe with explicit allocator
    try expectResultMapper(&c, "select 4::integer as id, true as active, 'teg' as name, null::text as note", .{
        .id = 4,
        .active = true,
        .name = "teg",
        .note = null,
    }, .{ .allocator = t.allocator });

    // not null, dupe with explicit allocator
    try expectResultMapper(&c, "select 5::integer as id, false as active, 'ghanima' as name, 'n1' as note", .{
        .id = 5,
        .active = false,
        .name = "ghanima",
        .note = "n1",
    }, .{ .allocator = t.allocator });
}

test "Row.to: iterator" {
    const User = struct {
        parents: Iterator(i32),
        tags: ?Iterator([]const u8),
    };

    defer t.reset();
    var c = t.connect(.{});
    defer c.deinit();

    {
        var row = (try c.rowUnsafe("select array[1, 99]::integer[], null", .{})).?;
        defer row.deinit() catch {};

        const user = try row.to(User, .{});
        try t.expectSlice(i32, &.{ 1, 99 }, try user.parents.alloc(t.arena.allocator()));
        try t.expectEqual(null, user.tags);
    }

    {
        var row = (try c.rowUnsafe("select array[0]::integer[], array['over', '9000']::text[]", .{})).?;
        const user = try row.to(User, .{ .allocator = t.allocator });
        row.deinit() catch {};

        defer user.parents.deinit(t.allocator);
        defer user.tags.?.deinit(t.allocator);

        try t.expectSlice(i32, &.{0}, try user.parents.alloc(t.arena.allocator()));
        try t.expectStringSlice(&.{ "over", "9000" }, try user.tags.?.alloc(t.arena.allocator()));
    }

    {
        // dupe with result arena
        var result = try c.query(
            \\ select array[0]::integer[], array['over']::text[]
            \\ union all
            \\ select array[1]::integer[], array['9000']::text[]
        , .{});

        const user1 = try (try result.nextUnsafe()).?.to(User, .{ .dupe = true });
        const user2 = try (try result.nextUnsafe()).?.to(User, .{ .dupe = true });
        try t.expectEqual(null, try result.nextUnsafe());
        defer result.deinit();

        try t.expectSlice(i32, &.{0}, try user1.parents.alloc(t.arena.allocator()));
        try t.expectStringSlice(&.{"over"}, try user1.tags.?.alloc(t.arena.allocator()));

        try t.expectSlice(i32, &.{1}, try user2.parents.alloc(t.arena.allocator()));
        try t.expectStringSlice(&.{"9000"}, try user2.tags.?.alloc(t.arena.allocator()));
    }

    {
        // dupe with explicit arena
        var result = try c.query(
            \\ select array[0]::integer[], array['over']::text[]
            \\ union all
            \\ select array[1]::integer[], array['9000']::text[]
        , .{});

        const user1 = try (try result.nextUnsafe()).?.to(User, .{ .allocator = t.allocator });
        const user2 = try (try result.nextUnsafe()).?.to(User, .{ .allocator = t.allocator });
        try t.expectEqual(null, try result.nextUnsafe());
        result.deinit();

        defer user1.tags.?.deinit(t.allocator);
        defer user1.parents.deinit(t.allocator);
        defer user2.tags.?.deinit(t.allocator);
        defer user2.parents.deinit(t.allocator);

        try t.expectSlice(i32, &.{0}, try user1.parents.alloc(t.arena.allocator()));
        try t.expectStringSlice(&.{"over"}, try user1.tags.?.alloc(t.arena.allocator()));

        try t.expectSlice(i32, &.{1}, try user2.parents.alloc(t.arena.allocator()));
        try t.expectStringSlice(&.{"9000"}, try user2.tags.?.alloc(t.arena.allocator()));
    }
}

test "Row.to: array" {
    const User = struct {
        parents: []i32,
        tags: ?[][]const u8,
        choices: ?[]Choice,

        const Choice = enum {
            red,
            blue,
            green,
        };
    };

    defer t.reset();
    var c = t.connect(.{});
    defer c.deinit();

    {
        var row = (try c.rowUnsafe("select array[1, 99]::integer[], array['over', '9000']::text[], array['red', 'green']::text[]", .{})).?;
        const user = try row.to(User, .{ .allocator = t.allocator });
        row.deinit() catch {};

        defer {
            t.allocator.free(user.tags.?[0]);
            t.allocator.free(user.tags.?[1]);
            t.allocator.free(user.tags.?);
            t.allocator.free(user.parents);
            t.allocator.free(user.choices.?);
        }
        try t.expectSlice(i32, &.{ 1, 99 }, user.parents);
        try t.expectStringSlice(&.{ "over", "9000" }, user.tags.?);
        try t.expectSlice(User.Choice, &.{ .red, .green }, user.choices.?);
    }

    {
        var row = (try c.rowUnsafe("select array[1, 99]::integer[], null::text[], null::text[]", .{})).?;
        const user = try row.to(User, .{ .allocator = t.allocator });
        row.deinit() catch {};

        defer {
            t.allocator.free(user.parents);
        }
        try t.expectSlice(i32, &.{ 1, 99 }, user.parents);
        try t.expectEqual(null, user.tags);
        try t.expectEqual(null, user.choices);
    }
}

test "Result: safe" {
    var c = t.connect(.{});
    defer c.deinit();
    const sql = "select $1::int, $2::int";

    {
        var result = try c.query(sql, .{ @as(?i32, 321), @as(?i32, null) });
        defer result.deinit();
        const row = (try result.next()).?;
        try t.expectEqual(321, try row.get(i32, 0));
        try t.expectEqual(error.InvalidType, row.get(bool, 0));

        try t.expectEqual(321, try row.get(?i32, 0));
        try t.expectEqual(null, try row.get(?i32, 1));
        try t.expectEqual(null, result.next());
    }
}

fn expectResultMapper(conn: *Conn, sql: []const u8, expected: anytype, opts: Result.MapperOpts) !void {
    const User = struct {
        id: i32 = 9876,
        active: bool,
        name: []const u8,
        note: ?[]const u8 = null,
    };

    var result = try conn.queryOpts(sql, .{}, .{ .column_names = true });
    defer result.deinit();
    var mapper = result.mapper(User, opts);

    // unreachable: a test helper against a fixture query that always returns the row it was
    // just given; a missing row is a broken fixture, not an input.
    const user = (try mapper.next()) orelse unreachable;
    try t.expectEqual(expected.id, user.id);
    try t.expectEqual(expected.active, user.active);
    try t.expectString(expected.name, user.name);
    if (opts.allocator) |a| {
        a.free(user.name);
    }
    if (@TypeOf(expected.note) == @TypeOf(null)) {
        try t.expectEqual(null, user.note);
    } else {
        try t.expectString(expected.note, user.note.?);
        if (opts.allocator) |a| {
            a.free(user.note.?);
        }
    }

    try t.expectEqual(null, mapper.next());
}

// ── Wire-fuzz seeds — memory safety of inner-length validation ───────────────
// These exercise the field-length / array-header decoders directly with
// truncated, oversized and negative-length fixtures (no DB connection). They are
// the seed corpus for a broader wire-fuzz harness.

// Build a minimal binary 1-D array header: ndim, has_nulls flag, elem oid,
// dim length, lower bound. Element bytes (each a 4-byte length + payload) follow.
fn testArrayHeader(buf: []u8, has_nulls: i32, elem_oid: i32, dim_len: i32) void {
    std.mem.writeInt(i32, buf[0..4], 1, .big); // ndim
    std.mem.writeInt(i32, buf[4..8], has_nulls, .big);
    std.mem.writeInt(i32, buf[8..12], elem_oid, .big);
    std.mem.writeInt(i32, buf[12..16], dim_len, .big);
    std.mem.writeInt(i32, buf[16..20], 1, .big); // lower bound
}

test "writeArrayJson: a header it cannot read is malformed, an empty array is []" {
    var out: [64]u8 = undefined;
    // Shorter than ndim/flags/element OID: not an array at all.
    try t.expectError(error.Malformed, writeArrayJson(&@as([8]u8, @splat(0)), 1007, &out));
    // ndim 1 with no room for the dimension's length and lower bound.
    var short: [16]u8 = @splat(0);
    std.mem.writeInt(i32, short[0..4], 1, .big);
    try t.expectError(error.Malformed, writeArrayJson(&short, 1007, &out));
    // An empty array is 12 bytes with ndim 0, and IS the empty list.
    const empty: [12]u8 = @splat(0);
    try t.expectString("[]", out[0..try writeArrayJson(&empty, 1007, &out)]);
    // A dimension of length 0 is never sent (PostgreSQL makes that ndim 0).
    var zero_dim: [20]u8 = undefined;
    testArrayHeader(&zero_dim, 0, 23, 0);
    try t.expectError(error.Malformed, writeArrayJson(&zero_dim, 1007, &out));
    // Seven dimensions is past PostgreSQL's MAXDIM.
    var deep: [12]u8 = @splat(0);
    std.mem.writeInt(i32, deep[0..4], 7, .big);
    try t.expectError(error.Malformed, writeArrayJson(&deep, 1007, &out));
}

test "writeArrayJson: valid int4 array, and a 2-D one nested" {
    var data: [20 + 8 + 8]u8 = undefined;
    testArrayHeader(&data, 0, 23, 2);
    std.mem.writeInt(i32, data[20..24], 4, .big);
    std.mem.writeInt(i32, data[24..28], 7, .big);
    std.mem.writeInt(i32, data[28..32], 4, .big);
    std.mem.writeInt(i32, data[32..36], 9, .big);
    var out: [64]u8 = undefined;
    try t.expectString("[7,9]", out[0..try writeArrayJson(&data, 1007, &out)]);

    // {{1,2},{3,NULL}}: two dimensions of two, the last element NULL.
    var two: [12 + 16 + 3 * 8 + 4]u8 = undefined;
    std.mem.writeInt(i32, two[0..4], 2, .big);
    std.mem.writeInt(i32, two[4..8], 1, .big);
    std.mem.writeInt(i32, two[8..12], 23, .big);
    std.mem.writeInt(i32, two[12..16], 2, .big);
    std.mem.writeInt(i32, two[16..20], 1, .big);
    std.mem.writeInt(i32, two[20..24], 2, .big);
    std.mem.writeInt(i32, two[24..28], 1, .big);
    var off: usize = 28;
    for ([_]i32{ 1, 2, 3 }) |v| {
        std.mem.writeInt(i32, two[off..][0..4], 4, .big);
        std.mem.writeInt(i32, two[off + 4 ..][0..4], v, .big);
        off += 8;
    }
    std.mem.writeInt(i32, two[off..][0..4], -1, .big);
    try t.expectString("[[1,2],[3,null]]", out[0..try writeArrayJson(&two, 1007, &out)]);
}

test "writeArrayJson: an element that runs past the payload is malformed, not a shorter array" {
    // dim_len says 2 elements but only 1 (truncated) element of bytes follow.
    var data: [20 + 6]u8 = undefined;
    testArrayHeader(&data, 0, 23, 2);
    std.mem.writeInt(i32, data[20..24], 4, .big); // claims 4-byte value...
    data[24] = 0;
    data[25] = 0; // ...but only 2 bytes present
    var out: [64]u8 = undefined;
    try t.expectError(error.Malformed, writeArrayJson(&data, 1007, &out));

    // A dimension promising more elements than the payload can hold at four
    // bytes each is refused before any element is written.
    var huge: [20 + 8]u8 = undefined;
    testArrayHeader(&huge, 0, 23, std.math.maxInt(i32));
    try t.expectError(error.Malformed, writeArrayJson(&huge, 1007, &out));
}

test "writeArrayJson: a negative element length other than NULL's -1 is malformed" {
    var data: [20 + 4]u8 = undefined;
    testArrayHeader(&data, 0, 23, 1);
    std.mem.writeInt(i32, data[20..24], -5, .big);
    var out: [64]u8 = undefined;
    try t.expectError(error.Malformed, writeArrayJson(&data, 1007, &out));
    testArrayHeader(&data, 0, 25, 1);
    std.mem.writeInt(i32, data[20..24], -9, .big);
    try t.expectError(error.Malformed, writeArrayJson(&data, 1009, &out));
}

test "writeArrayJson: an integer element narrower than its type is malformed" {
    var data: [20 + 4 + 2]u8 = undefined;
    testArrayHeader(&data, 0, 23, 1);
    std.mem.writeInt(i32, data[20..24], 2, .big);
    data[24] = 0;
    data[25] = 7;
    var out: [64]u8 = undefined;
    try t.expectError(error.Malformed, writeArrayJson(&data, 1007, &out));
}

test "writeArrayJson: a tiny output buffer is NoSpace, never Malformed" {
    var data: [20 + 8]u8 = undefined;
    testArrayHeader(&data, 0, 23, 1);
    std.mem.writeInt(i32, data[20..24], 4, .big);
    std.mem.writeInt(i32, data[24..28], 7, .big);
    var out: [1]u8 = undefined; // can't even hold "[]"
    try t.expectError(error.NoSpace, writeArrayJson(&data, 1007, &out));
}

test "writeArrayJson: text elements, a text element that is not UTF-8, a truncated one" {
    // valid two-string array ["ab","c"]
    var data: [20 + (4 + 2) + (4 + 1)]u8 = undefined;
    testArrayHeader(&data, 0, 25, 2);
    std.mem.writeInt(i32, data[20..24], 2, .big);
    data[24] = 'a';
    data[25] = 'b';
    std.mem.writeInt(i32, data[26..30], 1, .big);
    data[30] = 'c';
    var out: [64]u8 = undefined;
    try t.expectString("[\"ab\",\"c\"]", out[0..try writeArrayJson(&data, 1009, &out)]);

    data[30] = 0xE9; // LATIN1 é: not UTF-8
    try t.expectError(error.Malformed, writeArrayJson(&data, 1009, &out));

    // A header claiming a 100-byte string with no payload.
    var trunc: [20 + 4]u8 = undefined;
    testArrayHeader(&trunc, 0, 25, 1);
    std.mem.writeInt(i32, trunc[20..24], 100, .big);
    try t.expectError(error.Malformed, writeArrayJson(&trunc, 1009, &out));
}

test "simdJsonEscape: control chars escaped (not dropped), overflow signalled" {
    var out: [64]u8 = undefined;
    // \b \t \n \f \r short forms + \u00XX for other control chars, + " and \.
    const s = simdJsonEscape("a\x00b\x01\t\n\"\\\x1f", &out).?;
    try t.expectString("a\\u0000b\\u0001\\t\\n\\\"\\\\\\u001f", out[0..s]);

    // No escape needed → verbatim (exercises the SIMD fast path ≥16 bytes).
    const plain = "0123456789abcdefABCDEF";
    const n = simdJsonEscape(plain, &out).?;
    try t.expectString(plain, out[0..n]);

    // Overflow → null so the caller triggers grow-and-retry.
    var tiny: [2]u8 = undefined;
    try t.expectEqual(null, simdJsonEscape("\x01\x01", &tiny)); // needs 12 bytes
}

test "writeJsonHex: `\\x`-prefixed lowercase hex JSON string" {
    var out: [32]u8 = undefined;
    const n = try writeJsonHex(&out, &[_]u8{ 0xde, 0xad, 0xbe, 0xef });
    try t.expectString("\"\\\\xdeadbeef\"", out[0..n]);
    // empty bytea → `"\x"`
    const e = try writeJsonHex(&out, &[_]u8{});
    try t.expectString("\"\\\\x\"", out[0..e]);
    // too small → NoSpace (grow-and-retry)
    var tiny: [4]u8 = undefined;
    try t.expectError(error.NoSpace, writeJsonHex(&tiny, &[_]u8{ 1, 2 }));
}

test "writeJsonValue: binary scalar/array types render as valid JSON" {
    var out: [128]u8 = undefined;
    const S = struct {
        fn render(oid: i32, data: []const u8, buf: []u8) []const u8 {
            var vals = [_]Result.State.Value{.{ .is_null = false, .data = data }};
            var oids = [_]i32{oid};
            // writeJsonValue only reads .values/.oids — _result is never touched.
            const row = Row{ ._result = undefined, .oids = &oids, .values = &vals };
            return buf[0 .. row.writeJsonValue(0, buf) catch unreachable];
        }
    };

    // UUID (2950): 16 binary bytes → canonical quoted string (was corrupt raw bytes).
    const uuid_bytes = [_]u8{ 183, 204, 40, 47, 236, 67, 73, 190, 142, 9, 170, 250, 176, 16, 73, 21 };
    try t.expectString("\"b7cc282f-ec43-49be-8e09-aafab0104915\"", S.render(2950, &uuid_bytes, &out));

    // DATE (1082) day 0 → 2000-01-01; TIME (1083) 0 → 00:00:00.
    try t.expectString("\"2000-01-01\"", S.render(1082, &[_]u8{ 0, 0, 0, 0 }, &out));
    try t.expectString("\"00:00:00\"", S.render(1083, &@as([8]u8, @splat(0)), &out));

    // TIMESTAMP (1114): sub-second preserved, real ISO-8601 (was bare epoch seconds).
    // TIMESTAMPTZ (1184): the same instant, carrying the offset its type states.
    // The two OIDs must not render alike — a column that names an instant and a
    // column that names a wall clock are different answers.
    var ts: [8]u8 = undefined;
    std.mem.writeInt(i64, &ts, 123456, .big);
    try t.expectString("\"2000-01-01T00:00:00.123456\"", S.render(1114, &ts, &out));
    try t.expectString("\"2000-01-01T00:00:00.123456+00:00\"", S.render(1184, &ts, &out));

    // BYTEA (17): `\x`hex JSON string (was raw binary → invalid JSON).
    try t.expectString("\"\\\\xdead\"", S.render(17, &[_]u8{ 0xde, 0xad }, &out));

    // Unknown oid: valid UTF-8 → escaped string; invalid UTF-8 → hex (never raw).
    try t.expectString("\"h\\u0001i\"", S.render(99999, "h\x01i", &out));
    try t.expectString("\"\\\\xfffe\"", S.render(99999, &[_]u8{ 0xff, 0xfe }, &out));

    // text[] (1009) with an embedded control char escapes to valid JSON.
    var arr: [20 + 4 + 3]u8 = undefined;
    testArrayHeader(&arr, 0, 25, 1);
    std.mem.writeInt(i32, arr[20..24], 3, .big);
    arr[24] = 'a';
    arr[25] = '\t';
    arr[26] = 'b';
    try t.expectString("[\"a\\tb\"]", S.render(1009, &arr, &out));
}

test "writeJsonValue: a value narrower than its type is Malformed, never null or []" {
    var out: [128]u8 = undefined;
    const S = struct {
        fn render(oid: i32, data: []const u8, buf: []u8) JsonWriteError!usize {
            var vals = [_]Result.State.Value{.{ .is_null = false, .data = data }};
            var oids = [_]i32{oid};
            const row = Row{ ._result = undefined, .oids = &oids, .values = &vals };
            return row.writeJsonValue(0, buf);
        }
    };
    const three = [_]u8{ 1, 2, 3 };
    // Every fixed-width scalar: one byte short of its width.
    for ([_]i32{ 21, 23, 20, 700, 701, 1082, 1083, 1114, 1184, 2950 }) |oid| {
        try t.expectError(error.Malformed, S.render(oid, three[0..1], &out));
    }
    try t.expectError(error.Malformed, S.render(16, &.{}, &out)); // bool
    try t.expectError(error.Malformed, S.render(3802, &.{}, &out)); // jsonb without its version byte
    try t.expectError(error.Malformed, S.render(1700, &three, &out)); // numeric header cut short
    // A TIME outside one day, and a TIMESTAMP whose year is not 1..9999, are
    // values the object path cannot build either.
    var eight: [8]u8 = undefined;
    std.mem.writeInt(i64, &eight, -1, .big);
    try t.expectError(error.Malformed, S.render(1083, &eight, &out));
    std.mem.writeInt(i64, &eight, std.math.maxInt(i64), .big);
    try t.expectError(error.Malformed, S.render(1114, &eight, &out));
    try t.expectError(error.Malformed, S.render(1184, &eight, &out));
    // A DATE outside 1..9999 is the object path's None: null here, not a failure.
    var four: [4]u8 = undefined;
    std.mem.writeInt(i32, &four, std.math.maxInt(i32), .big);
    try t.expectString("null", out[0..try S.render(1082, &four, &out)]);
    // A buffer too small for a good value is NoSpace — the grow signal.
    var tiny: [1]u8 = undefined;
    std.mem.writeInt(i32, &four, 12345, .big);
    try t.expectError(error.NoSpace, S.render(23, &four, &tiny));
}

test "writeJsonValue: an enum label is text, a binary type's bytes hex" {
    var out: [128]u8 = undefined;
    const S = struct {
        fn render(oid: i32, data: []const u8, buf: []u8) JsonWriteError!usize {
            var vals = [_]Result.State.Value{.{ .is_null = false, .data = data }};
            var oids = [_]i32{oid};
            // The catalogue names 70001 an enum; 70002 it does not name.
            const cts = [_]types.catalog.ColumnType{.{ .class = if (oid == 70001) .text else .builtin }};
            const row = Row{ ._result = undefined, .oids = &oids, .values = &vals, .types = &cts };
            return row.writeJsonValue(0, buf);
        }
    };
    // `café` in LATIN1 is rendered as the label's text; `writeJsonRow` is what
    // refuses it under a session that is not UTF8, as it refuses `text`.
    try t.expectString("\"caf\xe9\"", out[0..try S.render(70001, "caf\xe9", &out)]);
    try t.expectString("\"a\\\"b\"", out[0..try S.render(70001, "a\"b", &out)]);
    // The same bytes under an OID nothing names stay the lossless hex string.
    try t.expectString("\"\\\\x636166e9\"", out[0..try S.render(70002, "caf\xe9", &out)]);
    // "char": one byte, UTF-8 or refused whatever the session.
    try t.expectString("\"a\"", out[0..try S.render(18, "a", &out)]);
    try t.expectError(error.Malformed, S.render(18, "\xc8", &out));
    // jsonpath: the version byte is not part of the text; without it the
    // payload is not a jsonpath.
    try t.expectString("\"$.a\"", out[0..try S.render(4072, "\x01$.a", &out)]);
    try t.expectError(error.Malformed, S.render(4072, "$.a", &out));
}

test "writeJsonValue: an array of a type with no arm renders element by element" {
    var out: [128]u8 = undefined;
    const S = struct {
        fn render(array_oid: i32, ct: types.catalog.ColumnType, data: []const u8, buf: []u8) JsonWriteError!usize {
            var vals = [_]Result.State.Value{.{ .is_null = false, .data = data }};
            var oids = [_]i32{array_oid};
            const cts = [_]types.catalog.ColumnType{ct};
            const row = Row{ ._result = undefined, .oids = &oids, .values = &vals, .types = &cts };
            return row.writeJsonValue(0, buf);
        }
    };
    // An enum array (array OID 70003, element OID 70001): two labels, one
    // holding a quote, and a NULL.
    var arr: [20 + 4 + 2 + 4 + 3 + 4]u8 = undefined;
    testArrayHeader(&arr, 1, 70001, 3);
    std.mem.writeInt(i32, arr[20..24], 2, .big);
    @memcpy(arr[24..26], "ok");
    std.mem.writeInt(i32, arr[26..30], 3, .big);
    @memcpy(arr[30..33], "a\"b");
    std.mem.writeInt(i32, arr[33..37], -1, .big);
    const enum_array: types.catalog.ColumnType = .{ .class = .array, .elem = .text };
    try t.expectString("[\"ok\",\"a\\\"b\",null]", out[0..try S.render(70003, enum_array, &arr, &out)]);
    // A "char"[] (1002): each element through the "char" arm, which refuses
    // a byte that is not UTF-8 wherever it appears.
    var chars: [20 + 5 + 5]u8 = undefined;
    testArrayHeader(&chars, 0, 18, 2);
    std.mem.writeInt(i32, chars[20..24], 1, .big);
    chars[24] = 'x';
    std.mem.writeInt(i32, chars[25..29], 1, .big);
    chars[29] = 'y';
    const plain_array: types.catalog.ColumnType = .{ .class = .array, .elem = .other };
    try t.expectString("[\"x\",\"y\"]", out[0..try S.render(1002, plain_array, &chars, &out)]);
    chars[29] = 0xc8;
    try t.expectError(error.Malformed, S.render(1002, plain_array, &chars, &out));
    // An element OID that names an array type is not an array PostgreSQL
    // sends: refused rather than followed.
    testArrayHeader(&chars, 0, 1007, 2);
    try t.expectError(error.Malformed, S.render(1002, plain_array, &chars, &out));
}

test "writeJsonValue: a pgvector payload that is not a vector is Malformed, never []" {
    var out: [128]u8 = undefined;
    const S = struct {
        fn render(data: []const u8, buf: []u8) JsonWriteError!usize {
            var vals = [_]Result.State.Value{.{ .is_null = false, .data = data }};
            var oids = [_]i32{99001};
            const row = Row{ ._result = undefined, .oids = &oids, .values = &vals, .ext = .{ .vector = 99001 } };
            return row.writeJsonValue(0, buf);
        }
    };
    // dimension 0
    try t.expectError(error.Malformed, S.render(&[_]u8{ 0, 0, 0, 0 }, &out));
    // header only claims one float, none present
    try t.expectError(error.Malformed, S.render(&[_]u8{ 0, 1, 0, 0 }, &out));
    // shorter than the header
    try t.expectError(error.Malformed, S.render(&[_]u8{ 0, 1 }, &out));
    // one byte longer than its dimension
    try t.expectError(error.Malformed, S.render(&[_]u8{ 0, 1, 0, 0, 0x3f, 0x80, 0, 0, 9 }, &out));
    // a real one. Each element is a float4 and renders as one (`1.0`, the text
    // fast_json_dumps writes for the object path's float): `[1]` would read back
    // as the int 1, a value the column never held.
    try t.expectString("[1.0]", out[0..try S.render(&[_]u8{ 0, 1, 0, 0, 0x3f, 0x80, 0, 0 }, &out)]);
}

test "writeJsonValue: non-finite floats + NUMERIC render losslessly, never null/invalid" {
    var out: [128]u8 = undefined;
    const S = struct {
        fn render(oid: i32, data: []const u8, buf: []u8) []const u8 {
            var vals = [_]Result.State.Value{.{ .is_null = false, .data = data }};
            var oids = [_]i32{oid};
            const row = Row{ ._result = undefined, .oids = &oids, .values = &vals };
            return buf[0 .. row.writeJsonValue(0, buf) catch unreachable];
        }
    };
    const N = struct {
        // Build a NUMERIC binary payload: header (ndigits, weight, sign, dscale)
        // + base-10000 digit groups. Returns the slice of `buf` that was written.
        fn wire(buf: []u8, digits: []const i16, weight: i16, sign: u16, dscale: i16) []const u8 {
            std.mem.writeInt(i16, buf[0..2], @intCast(digits.len), .big);
            std.mem.writeInt(i16, buf[2..4], weight, .big);
            std.mem.writeInt(u16, buf[4..6], sign, .big);
            std.mem.writeInt(i16, buf[6..8], dscale, .big);
            for (digits, 0..) |d, i| std.mem.writeInt(i16, buf[8 + i * 2 ..][0..2], d, .big);
            return buf[0 .. 8 + digits.len * 2];
        }
    };

    // float8 (701): NaN / ±Inf → the bare tokens fast_json_dumps writes for the
    // Python float the object path decodes them to, which json.loads and the
    // platform's parser read back as that float. Never null (the value would be
    // gone) and never quoted (a str where the float was).
    var f8: [8]u8 = undefined;
    std.mem.writeInt(u64, &f8, @bitCast(std.math.nan(f64)), .big);
    try t.expectString("NaN", S.render(701, &f8, &out));
    std.mem.writeInt(u64, &f8, @bitCast(std.math.inf(f64)), .big);
    try t.expectString("Infinity", S.render(701, &f8, &out));
    std.mem.writeInt(u64, &f8, @bitCast(-std.math.inf(f64)), .big);
    try t.expectString("-Infinity", S.render(701, &f8, &out));
    // a finite float8 renders as a bare JSON number in repr notation.
    std.mem.writeInt(u64, &f8, @bitCast(@as(f64, 1.5)), .big);
    try t.expectString("1.5", S.render(701, &f8, &out));
    std.mem.writeInt(u64, &f8, @bitCast(@as(f64, 2.0)), .big);
    try t.expectString("2.0", S.render(701, &f8, &out));

    // float4 (700): NaN → the bare token (mirrors float8); 0.1 at its own width.
    var f4: [4]u8 = undefined;
    std.mem.writeInt(u32, &f4, @bitCast(std.math.nan(f32)), .big);
    try t.expectString("NaN", S.render(700, &f4, &out));
    std.mem.writeInt(u32, &f4, @bitCast(@as(f32, 0.1)), .big);
    try t.expectString("0.1", S.render(700, &f4, &out));

    // NUMERIC (1700): exact decimal STRING — no float precision loss, matches
    // db.zig's serializer + str(Decimal). Emitted as a quoted JSON string.
    var w: [64]u8 = undefined;
    // integer 123 (ndigits=1, weight=0, sign=+, dscale=0).
    try t.expectString("\"123\"", S.render(1700, N.wire(&w, &.{123}, 0, 0x0000, 0), &out));
    // 1.5 (digits {1, 5000}, weight=0, dscale=1).
    try t.expectString("\"1.5\"", S.render(1700, N.wire(&w, &.{ 1, 5000 }, 0, 0x0000, 1), &out));
    // 18-significant-digit value a float64 could NOT represent exactly:
    // 123456789012345678, base-10000 = [12, 3456, 7890, 1234, 5678], weight=4
    // (5 integer groups → weight = ndigits-1). Proves the exact-string path.
    try t.expectString(
        "\"123456789012345678\"",
        S.render(1700, N.wire(&w, &.{ 12, 3456, 7890, 1234, 5678 }, 4, 0x0000, 0), &out),
    );
    // -0.5 (negative, digit 5000 at weight -1, dscale 1).
    try t.expectString("\"-0.5\"", S.render(1700, N.wire(&w, &.{5000}, -1, 0x4000, 1), &out));
    // 100.0000 — integer 100 padded to scale 4 (round-4 scale-padding guard).
    try t.expectString("\"100.0000\"", S.render(1700, N.wire(&w, &.{100}, 0, 0x0000, 4), &out));
    // Zero coefficient with dscale >= 7 → scientific "0E-{dscale}" (matches
    // str(Decimal), whose adjusted exponent drops below -6).
    try t.expectString("\"0E-7\"", S.render(1700, N.wire(&w, &.{}, 0, 0x0000, 7), &out));
    // Zero with a small scale → "0.0000"; with scale 0 → "0".
    try t.expectString("\"0.0000\"", S.render(1700, N.wire(&w, &.{}, 0, 0x0000, 4), &out));
    try t.expectString("\"0\"", S.render(1700, N.wire(&w, &.{}, 0, 0x0000, 0), &out));
    // NaN / Infinity / -Infinity specials (encoded in the sign field only).
    try t.expectString("\"NaN\"", S.render(1700, N.wire(&w, &.{}, 0, 0xC000, 0), &out));
    try t.expectString("\"Infinity\"", S.render(1700, N.wire(&w, &.{}, 0, 0xD000, 0), &out));
    try t.expectString("\"-Infinity\"", S.render(1700, N.wire(&w, &.{}, 0, 0xF000, 0), &out));
}

test "writeArrayJson: control char in a text element escaped to valid JSON" {
    // one-element text[] whose element is "a\tb" (embedded TAB) → must escape.
    var data: [20 + 4 + 3]u8 = undefined;
    testArrayHeader(&data, 0, 25, 1);
    std.mem.writeInt(i32, data[20..24], 3, .big);
    data[24] = 'a';
    data[25] = '\t';
    data[26] = 'b';
    var out: [64]u8 = undefined;
    try t.expectString("[\"a\\tb\"]", out[0..try writeArrayJson(&data, 1009, &out)]);
}

test "Iterator.fromPgzRow: rejects malformed 1-D array headers" {
    const It = IteratorT(.safe, i32);
    const oid = types.Int32Array.oid.decimal;

    // header shorter than 20 bytes (but not the empty-array 12) — was a no-op
    // lib.assert, now a real error
    var short: [15]u8 = undefined;
    testArrayHeaderPartial(&short);
    try t.expectError(error.InvalidData, It.fromPgzRow(&short, oid));

    // ndim != 1
    var multidim: [20]u8 = undefined;
    testArrayHeader(&multidim, 0, 23, 0);
    std.mem.writeInt(i32, multidim[0..4], 2, .big);
    try t.expectError(error.InvalidData, It.fromPgzRow(&multidim, oid));

    // negative declared element count
    var negcount: [20]u8 = undefined;
    testArrayHeader(&negcount, 0, 23, -1);
    try t.expectError(error.InvalidData, It.fromPgzRow(&negcount, oid));
}

fn testArrayHeaderPartial(buf: []u8) void {
    std.mem.writeInt(i32, buf[0..4], 1, .big);
    for (buf[4..]) |*b| b.* = 0;
}

test "Iterator.next: hostile element length stops instead of reading OOB" {
    const It = IteratorT(.safe, i32);
    const oid = types.Int32Array.oid.decimal;

    // _len claims 1 element; the element declares a 255-byte value with only
    // 2 payload bytes present. next() must return null (data_end > data.len).
    var data: [20 + 4 + 2]u8 = undefined;
    testArrayHeader(&data, 0, 23, 1);
    std.mem.writeInt(i32, data[20..24], 255, .big);
    data[24] = 0;
    data[25] = 0;
    var it = try It.fromPgzRow(&data, oid);
    try t.expectEqual(null, it.next());
}

test "Iterator.alloc: valid array and truncation error" {
    const It = IteratorT(.safe, i32);
    const oid = types.Int32Array.oid.decimal;

    // valid [7, 9]
    var data: [20 + 8 + 8]u8 = undefined;
    testArrayHeader(&data, 0, 23, 2);
    std.mem.writeInt(i32, data[20..24], 4, .big);
    std.mem.writeInt(i32, data[24..28], 7, .big);
    std.mem.writeInt(i32, data[28..32], 4, .big);
    std.mem.writeInt(i32, data[32..36], 9, .big);
    var it = try It.fromPgzRow(&data, oid);
    const arr = try it.alloc(t.allocator);
    defer t.allocator.free(arr);
    try t.expectSlice(i32, &.{ 7, 9 }, arr);

    // _len says 2 but only 1 element present → fillAlloc errors, no leak
    var trunc: [20 + 8]u8 = undefined;
    testArrayHeader(&trunc, 0, 23, 2);
    std.mem.writeInt(i32, trunc[20..24], 4, .big);
    std.mem.writeInt(i32, trunc[24..28], 7, .big);
    var it2 = try It.fromPgzRow(&trunc, oid);
    try t.expectError(error.InvalidData, it2.alloc(t.allocator));
}
