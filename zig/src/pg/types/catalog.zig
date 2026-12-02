//! What one database's catalogue says a column's type is, as far as the
//! renderers need to know it.
//!
//! The driver renders most columns by OID: a built-in type has a fixed number
//! and an arm of its own in every renderer. The types a DATABASE numbers — an
//! enum, an extension's type such as citext, the array type of either — have
//! no fixed number, so no arm can name them, and two databases give them
//! different numbers (the number one database gave an enum can be an unrelated
//! type in another). Their rendering therefore depends on the pool the row came
//! from: each pool keeps a `Snapshot` of the OIDs its database has told it
//! about, published copy-on-write so a reader never locks, and every result
//! resolves its columns against it ONCE, into a `ColumnType` per column that
//! the row loops read by index.

const std = @import("std");
const render = @import("render.zig");

/// How a column whose type has no arm of its own is rendered.
pub const TypeClass = enum(u8) {
    /// A type the renderers have an arm for, or one the catalogue could not
    /// be asked about: rendered by its OID, as before.
    builtin = 0,
    /// Text in the session's encoding: an enum's label (typtype 'e') or a
    /// string-category type (typcategory 'S') such as citext. Both are sent
    /// as `textsend` sends text.
    text,
    /// An array (typcategory 'A'): its elements are rendered by the element
    /// OID its own header names, as that element type's class says.
    array,
    /// A type the catalogue names and none of the above: the fallback.
    other,
};

/// A column's class, and for an array the class of its element type.
pub const ColumnType = struct {
    class: TypeClass = .builtin,
    elem: TypeClass = .builtin,
};

/// One OID a database has named.
pub const Entry = struct {
    oid: i32,
    type: ColumnType,
};

/// The class the catalogue's `typtype` and `typcategory` give a type.
pub fn classify(typtype: u8, typcategory: u8) TypeClass {
    if (typtype == 'e' or typcategory == 'E' or typcategory == 'S') return .text;
    if (typcategory == 'A') return .array;
    return .other;
}

/// A column type from the catalogue's answer for it and, for an array, for
/// its element type. An element is never itself an array in PostgreSQL (a
/// multi-dimensional array is one array type); an answer that says otherwise
/// is read as `other`, so an element never recurses into the array reader.
pub fn columnTypeOf(typtype: u8, typcategory: u8, elem_typtype: u8, elem_typcategory: u8) ColumnType {
    const class = classify(typtype, typcategory);
    if (class != .array) return .{ .class = class };
    const elem = classify(elem_typtype, elem_typcategory);
    return .{ .class = .array, .elem = if (elem == .array) .other else elem };
}

/// Whether the renderers have an arm for `oid`, so a column of it needs no
/// catalogue: every scalar and array type any of the object path, the JSON
/// path and the auto-CRUD renderer dispatches on by number. Kept as the union
/// of those switches — an OID missing here costs one catalogue question per
/// pool, an OID wrongly present here is rendered by the fallback.
pub fn hasArm(oid: i32) bool {
    return switch (oid) {
        // Scalars.
        16, 17, 18, 19, 20, 21, 23, 25, 27, 114, 142, 194, 650, 700, 701, 705, 774, 790, 829, 869, 1042, 1043, 1082, 1083, 1114, 1184, 1186, 1266, 1560, 1562, 1700, 1790, 2275, 2950, 3220, 3614, 3615, 3802, 4072 => true,
        // Range types the renderers answer as None / null.
        3904, 3906, 3908, 3910, 3912, 3926 => true,
        // Arrays with a decoder of their own.
        199, 651, 1000, 1001, 1003, 1005, 1007, 1009, 1015, 1016, 1021, 1022, 1028, 1041, 1115, 1182, 1183, 1185, 1187, 1231, 1270, 2951, 3807 => true,
        // oid, xid, cid, xid8 and the reg* types: one list, `render.unsignedWidth`.
        else => render.unsignedWidth(oid) != null,
    };
}

/// An immutable, sorted set of the OIDs one database has named. Never changed
/// once published: a new registration builds a new snapshot (`merge`) and the
/// pool swaps the pointer, so a reader holding the old one reads it whole.
pub const Snapshot = struct {
    /// Ascending by OID, each OID once.
    entries: []const Entry,

    /// The type recorded for `oid`, or null when this database has not named it.
    pub fn find(self: *const Snapshot, oid: i32) ?ColumnType {
        var lo: usize = 0;
        var hi: usize = self.entries.len;
        while (lo < hi) {
            const mid = lo + (hi - lo) / 2;
            const e = self.entries[mid];
            if (e.oid == oid) return e.type;
            if (e.oid < oid) lo = mid + 1 else hi = mid;
        }
        return null;
    }

    /// A new snapshot holding `old`'s entries with `adds` merged in; an added
    /// OID replaces the entry it shares a number with (a re-registration after
    /// the type was dropped and its number reused), and a later add replaces
    /// an earlier one of the same OID.
    pub fn merge(alloc: std.mem.Allocator, old: ?*const Snapshot, adds: []const Entry) error{OutOfMemory}!*Snapshot {
        const old_entries: []const Entry = if (old) |o| o.entries else &.{};
        var list: std.ArrayList(Entry) = .empty;
        errdefer list.deinit(alloc);
        try list.ensureTotalCapacity(alloc, old_entries.len + adds.len);
        list.appendSliceAssumeCapacity(old_entries);
        for (adds) |add| {
            for (list.items) |*e| {
                if (e.oid == add.oid) {
                    e.type = add.type;
                    break;
                }
            } else list.appendAssumeCapacity(add);
        }
        std.mem.sort(Entry, list.items, {}, lessThan);
        const snap = try alloc.create(Snapshot);
        errdefer alloc.destroy(snap);
        snap.* = .{ .entries = try list.toOwnedSlice(alloc) };
        return snap;
    }

    pub fn destroy(self: *const Snapshot, alloc: std.mem.Allocator) void {
        alloc.free(self.entries);
        alloc.destroy(self);
    }

    fn lessThan(_: void, a: Entry, b: Entry) bool {
        return a.oid < b.oid;
    }
};
