// dhi_validator.zig — runtime JSON schema validation for request bodies.
// Runs in Zig before the request touches the Python GIL.
// Supports nested objects, unions (str | int), typed arrays, and field constraints.

const std = @import("std");

// Shared allocator authority: c_allocator in production, or the safety-checking
// SafeAllocator under -Dheap-safety=true. A schema parsed here is boxed and
// retired by the server, whose frees reach this same authority, so a schema
// allocated on one side is always given back by the allocator that made it —
// and the safety build sees both halves.
const allocator = @import("heap.zig").gpa;
const text_refusal = @import("text_refusal.zig");

// ── Schema types ────────────────────────────────────────────────────────────

pub const FieldType = enum {
    string,
    integer,
    float,
    boolean,
    array,
    object,
    union_type,
    any,
};

/// Which characters a string field refuses, as the Python `str` validator
/// would: `c0` is its default (every C0 control but TAB, LF and CR), `nul` is
/// what it refuses under `allow_control_chars=True` or when it strips the
/// value first (a stripped leading control is not there to refuse), `none`
/// checks nothing.
pub const ControlRefusal = enum { none, nul, c0 };

pub const FieldConstraint = struct {
    name: []const u8,
    field_type: FieldType,
    required: bool = true,
    // Whether a JSON null is a value the field holds (its annotation admits
    // None). A field that does not admit it refuses a null by its type.
    nullable: bool = true,
    // String constraints. Lengths count code points, as Python's len() does.
    min_length: ?usize = null,
    max_length: ?usize = null,
    control_refusal: ControlRefusal = .none,
    // Numeric constraints
    gt: ?f64 = null,
    ge: ?f64 = null,
    lt: ?f64 = null,
    le: ?f64 = null,
    // Nested object schema (for type=object with a dhi model)
    nested_schema: ?*const ModelSchema = null,
    // Array item type (for type=array with typed items like list[str])
    items_type: ?FieldType = null,
    // Array item schema (for type=array with nested models like list[ContactInfo])
    items_schema: ?*const ModelSchema = null,
    // Union allowed types (for type=union like str | int)
    union_types: ?[]const FieldType = null,
};

pub const ModelSchema = struct {
    name: []const u8,
    fields: []const FieldConstraint,
};

pub const ValidationResult = union(enum) {
    ok: []const u8,
    err: ValidationError,
};

// This validator is the pre-GIL twin of the Python pre-view validation
// middleware, so it answers with that middleware's statuses and that
// middleware's body shape — `{"detail","status"}` plus `"errors"` keyed by
// field. A client parses ONE error contract regardless of which layer rejected
// the request; the native path is an optimization, never a second protocol.

/// A well-formed body whose content violates the schema is a 400, carrying the
/// `errors` map naming the fields. A body this parser cannot read is not
/// refused here at all: Python's JSON reader accepts what this one does not
/// (`NaN` and `Infinity` tokens, a repeated key, a lone surrogate escape), and
/// refuses on its own — the same 400 — what it cannot read either.
pub const INVALID_STATUS: u16 = 400;

pub const ValidationError = struct {
    status_code: u16,
    body: []const u8,

    pub fn deinit(self: ValidationError) void {
        if (self.body.len > 0) allocator.free(@constCast(self.body));
    }
};

// ── Validation ──────────────────────────────────────────────────────────────

/// At most this many refusals are reported for one body. Every refusal is a
/// path and a message, and a hostile body of a few bytes per element (an
/// array of 8 million `1`s where objects are expected) would otherwise answer
/// with a response many times its own size. Past the cap the walk stops and
/// the body is refused with the refusals already found — a body with this
/// many failures is refused whichever layer counts them all.
pub const MAX_REPORTED_REFUSALS: usize = 256;

/// Validate raw JSON bytes against a runtime schema.
///
/// Every field the schema describes is checked and every failure is kept, so
/// the `errors` map is the one the Python validator answers for the same
/// body — the same keys (a nested field by its dotted path, "contact.email",
/// an element of a list by its index, "items.0.email") and the same messages
/// — for every failure this pass checks. A body this pass cannot read, or
/// cannot finish judging (an allocation failed), is passed on for Python to
/// decide: the native pass is a filter, and a verdict it could not reach is
/// not a refusal. Python's JSON reader takes `NaN`, a repeated key and a lone
/// surrogate escape, which this parser refuses; a body neither can read is
/// Python's 400 "Invalid JSON in request body".
pub fn validateJson(json_bytes: []const u8, schema: *const ModelSchema) ValidationResult {
    // The tree and every refusal live in one arena that does not outlive this
    // call; only the rendered body is allocated to outlive it.
    var arena = std.heap.ArenaAllocator.init(allocator);
    defer arena.deinit();

    const value = std.json.parseFromSliceLeaky(std.json.Value, arena.allocator(), json_bytes, .{}) catch return .{ .ok = "" };

    var refusals: Refusals = .{ .arena = arena.allocator() };
    refusals.checkObject(value, schema, "");
    if (refusals.out_of_memory or refusals.entries.items.len == 0) return .{ .ok = "" };
    const body = refusals.render() orelse return .{ .ok = "" };
    return .{ .err = .{ .status_code = INVALID_STATUS, .body = body } };
}

/// The `errors` key for a body that is not an object at all: the name the
/// Python validator gives the same refusal.
const ROOT_KEY = "__root__";

/// The Python type name of the value a JSON token decodes to — what the
/// Python validator's "got X" names. A number too large for an i64 arrives as
/// its text; it is an int unless it is written as a float.
fn pyTypeName(val: std.json.Value) []const u8 {
    return switch (val) {
        .null => "NoneType",
        .bool => "bool",
        .integer => "int",
        .float => "float",
        .number_string => |s| if (std.mem.findAny(u8, s, ".eE") != null) "float" else "int",
        .string => "str",
        .array => "list",
        .object => "dict",
    };
}

const Refusal = struct { path: []const u8, message: []const u8 };

/// The refusals one body collects, in the order the Python validator finds
/// them: fields in declaration order, list elements in index order.
const Refusals = struct {
    arena: std.mem.Allocator,
    entries: std.ArrayList(Refusal) = .empty,
    out_of_memory: bool = false,

    fn done(self: *const Refusals) bool {
        return self.out_of_memory or self.entries.items.len >= MAX_REPORTED_REFUSALS;
    }

    fn add(self: *Refusals, path: []const u8, message: []const u8) void {
        if (self.done()) return;
        self.entries.append(self.arena, .{ .path = path, .message = message }) catch {
            self.out_of_memory = true;
        };
    }

    fn addFmt(self: *Refusals, path: []const u8, comptime fmt: []const u8, args: anytype) void {
        if (self.done()) return;
        const message = self.arena.print(fmt, args) catch {
            self.out_of_memory = true;
            return;
        };
        self.add(path, message);
    }

    /// `name` under `parent`; a field of the body itself is named bare.
    fn childPath(self: *Refusals, parent: []const u8, name: []const u8) ?[]const u8 {
        if (parent.len == 0) return name;
        return self.arena.print("{s}.{s}", .{ parent, name }) catch {
            self.out_of_memory = true;
            return null;
        };
    }

    /// Element `i` of the list at `parent`, as one more dotted segment.
    fn indexPath(self: *Refusals, parent: []const u8, i: usize) ?[]const u8 {
        return self.arena.print("{s}.{d}", .{ parent, i }) catch {
            self.out_of_memory = true;
            return null;
        };
    }

    fn checkObject(self: *Refusals, value: std.json.Value, schema: *const ModelSchema, path: []const u8) void {
        if (value != .object) {
            // Only the body itself reaches here as a non-object: a nested
            // model's field refuses its own non-object value by type.
            self.addFmt(ROOT_KEY, "Expected dict or {s}, got {s}", .{ schema.name, pyTypeName(value) });
            return;
        }
        for (schema.fields) |*field| {
            if (self.done()) return;
            const field_path = self.childPath(path, field.name) orelse return;
            const val = value.object.get(field.name) orelse {
                if (field.required) self.add(field_path, "Field required");
                continue;
            };
            // A null is a value like any other: a field that does not admit
            // None refuses it by its type, as Python does.
            if (val == .null and field.nullable) continue;
            self.checkField(val, field, field_path);
        }
    }

    /// The refusal of a value that is not of the field's type.
    fn refuseType(self: *Refusals, field: *const FieldConstraint, path: []const u8, got: []const u8) void {
        switch (field.field_type) {
            .string => self.addFmt(path, "Expected str, got {s}", .{got}),
            .boolean => self.addFmt(path, "Expected bool, got {s}", .{got}),
            .array => self.addFmt(path, "Expected list, got {s}", .{got}),
            .integer => self.addFmt(path, "Expected int, got {s}", .{got}),
            .float => self.addFmt(path, "Expected float, got {s}", .{got}),
            .object => if (field.nested_schema) |ns| {
                if (field.nullable) {
                    self.addFmt(path, "Expected {s}, dict, or None, got {s}", .{ ns.name, got });
                } else {
                    self.addFmt(path, "Expected {s} or dict, got {s}", .{ ns.name, got });
                }
            } else self.addFmt(path, "Expected dict, got {s}", .{got}),
            .union_type => self.add(path, "Value does not match any union type"),
            .any => {},
        }
    }

    fn checkField(self: *Refusals, val: std.json.Value, field: *const FieldConstraint, path: []const u8) void {
        switch (field.field_type) {
            .string => {
                if (val != .string) return self.refuseType(field, path, pyTypeName(val));
                self.checkString(val.string, field, path);
            },
            // A number too large for the parser's own types arrives as its
            // text; Python reads it and decides.
            .integer => switch (val) {
                .integer => |n| self.checkNumber(@floatFromInt(n), field, path),
                .number_string => {},
                else => self.refuseType(field, path, pyTypeName(val)),
            },
            .float => switch (val) {
                .float => |f| self.checkNumber(f, field, path),
                .integer => |n| self.checkNumber(@floatFromInt(n), field, path),
                .number_string => {},
                else => self.refuseType(field, path, pyTypeName(val)),
            },
            .boolean => if (val != .bool) self.refuseType(field, path, pyTypeName(val)),
            .object => {
                if (val != .object) return self.refuseType(field, path, pyTypeName(val));
                if (field.nested_schema) |ns| self.checkObject(val, ns, path);
            },
            .array => {
                if (val != .array) return self.refuseType(field, path, pyTypeName(val));
                for (val.array.items, 0..) |item, i| {
                    if (self.done()) return;
                    if (field.items_schema) |is| {
                        // An element that is not an object is refused under the
                        // list's own name, as the Python item loop refuses it;
                        // one that is, by the dotted path of each field it fails.
                        if (item != .object) {
                            self.addFmt(path, "Item {d}: Expected {s} or dict, got {s}", .{ i, is.name, pyTypeName(item) });
                            continue;
                        }
                        const item_path = self.indexPath(path, i) orelse return;
                        self.checkObject(item, is, item_path);
                    } else if (field.items_type) |it| {
                        if (!checkType(item, it)) {
                            const item_path = self.indexPath(path, i) orelse return;
                            self.add(item_path, "Invalid item type");
                        }
                    }
                }
            },
            .union_type => if (field.union_types) |types| {
                for (types) |t| {
                    if (checkType(val, t)) return;
                }
                self.refuseType(field, path, pyTypeName(val));
            },
            .any => {},
        }
    }

    /// A str field's checks, in the Python validator's order: a refused
    /// control character first, then the length. A length is a count of code
    /// points, which is what `len()` measures. A string that is not valid UTF-8
    /// (a lone surrogate escape) is not judged here at all — Python names that
    /// refusal, and which of it and a control character it names first
    /// depends on their positions.
    fn checkString(self: *Refusals, s: []const u8, field: *const FieldConstraint, path: []const u8) void {
        const measure = field.min_length != null or field.max_length != null;
        var count: usize = 0;
        if (measure) count = std.unicode.utf8CountCodepoints(s) catch return;
        if (field.control_refusal != .none) {
            if (text_refusal.firstRefusedControl(s, field.control_refusal == .nul)) |b| {
                if (!measure and !std.unicode.utf8ValidateSlice(s)) return;
                self.addFmt(path, "String contains control character U+{X:0>4}", .{b});
                return;
            }
        }
        if (!measure) return;
        if (field.min_length) |ml| {
            if (count < ml) return self.addFmt(path, "Length must be >= {d}, got {d}", .{ ml, count });
        }
        if (field.max_length) |ml| {
            if (count > ml) return self.addFmt(path, "Length must be <= {d}, got {d}", .{ ml, count });
        }
    }

    fn checkNumber(self: *Refusals, v: f64, field: *const FieldConstraint, path: []const u8) void {
        if (field.gt) |gt| {
            if (v <= gt) return self.add(path, "Value must be greater than constraint");
        }
        if (field.ge) |ge| {
            if (v < ge) return self.add(path, "Value must be >= constraint");
        }
        if (field.lt) |lt| {
            if (v >= lt) return self.add(path, "Value must be less than constraint");
        }
        if (field.le) |le| {
            if (v > le) return self.add(path, "Value must be <= constraint");
        }
    }

    /// The unified error body: `{"detail","status","errors"}`, the errors map
    /// grouping every message under its path in the order found — the map
    /// the Python validator's refusal renders to. Null when the body could
    /// not be allocated.
    fn render(self: *const Refusals) ?[]u8 {
        var out: std.ArrayList(u8) = .empty;
        self.renderInto(&out) catch {
            out.deinit(allocator);
            return null;
        };
        // bounded: null is this function's documented answer to a failed
        // allocation, and the caller passes the body on to Python on null.
        return out.toOwnedSlice(allocator) catch null;
    }

    fn renderInto(self: *const Refusals, out: *std.ArrayList(u8)) !void {
        try out.print(allocator,
            \\{{"detail":"Validation error","status":{d},"errors":{{
        , .{INVALID_STATUS});
        const entries = self.entries.items;
        var first_key = true;
        for (entries, 0..) |entry, i| {
            // A path already written carried every message under it.
            const seen = for (entries[0..i]) |earlier| {
                if (std.mem.eql(u8, earlier.path, entry.path)) break true;
            } else false;
            if (seen) continue;
            if (!first_key) try out.append(allocator, ',');
            first_key = false;
            try out.append(allocator, '"');
            try appendEscaped(out, entry.path);
            try out.appendSlice(allocator, "\":[");
            var first_message = true;
            for (entries[i..]) |same| {
                if (!std.mem.eql(u8, same.path, entry.path)) continue;
                if (!first_message) try out.append(allocator, ',');
                first_message = false;
                try out.append(allocator, '"');
                try appendEscaped(out, same.message);
                try out.append(allocator, '"');
            }
            try out.append(allocator, ']');
        }
        try out.appendSlice(allocator, "}}");
    }
};

fn checkType(val: std.json.Value, t: FieldType) bool {
    return switch (t) {
        .string => val == .string,
        .integer => val == .integer,
        .float => val == .float or val == .integer,
        .boolean => val == .bool,
        .array => val == .array,
        .object => val == .object,
        .any => true,
        .union_type => true,
    };
}

// ── Error formatting ────────────────────────────────────────────────────────

/// Append `s` to `out` JSON-escaped, without surrounding quotes.
///
/// Field paths are built from schema field names supplied by application code,
/// so they are escaped rather than assumed to be quote-free: an unescaped quote
/// would produce a body the client cannot parse at all.
fn appendEscaped(out: *std.ArrayList(u8), s: []const u8) !void {
    for (s) |ch| {
        switch (ch) {
            '"' => try out.appendSlice(allocator, "\\\""),
            '\\' => try out.appendSlice(allocator, "\\\\"),
            '\n' => try out.appendSlice(allocator, "\\n"),
            '\r' => try out.appendSlice(allocator, "\\r"),
            '\t' => try out.appendSlice(allocator, "\\t"),
            0x00...0x08, 0x0b, 0x0c, 0x0e...0x1f => try out.print(allocator, "\\u{x:0>4}", .{ch}),
            else => try out.append(allocator, ch),
        }
    }
}

// ── Schema parsing ──────────────────────────────────────────────────────────

/// Why a schema descriptor did not become a ModelSchema.
///
/// The two are kept apart on purpose. `MalformedSchema` is a statement about
/// the document — it says the same thing every time it is parsed — while
/// `OutOfMemory` says nothing about the document at all. The nested-schema
/// branches rely on the distinction: a nested block that does not describe a
/// schema is skipped, the leniency this format has always had, but running out
/// of memory stops the parse rather than silently yielding a field with its
/// nested schema quietly missing.
pub const SchemaParseError = error{ OutOfMemory, MalformedSchema };

/// Parse a JSON schema descriptor into a ModelSchema owned by `alloc`.
///
/// The allocator is a parameter rather than this file's default because a
/// schema outlives the call by a long way — it is boxed and retired by the
/// route registry — so the one that made it has to be nameable by the one that
/// gives it back, and a test has to be able to hand in a failing allocator.
pub fn parseSchema(alloc: std.mem.Allocator, schema_json: []const u8) ?ModelSchema {
    const parsed = std.json.parseFromSlice(std.json.Value, alloc, schema_json, .{}) catch return null;
    // parseSchemaValue dupes every name/array it retains into `alloc`-owned
    // memory (recursively, including nested schemas), so the parse arena is never
    // referenced past this point and can always be freed.
    defer parsed.deinit();
    // bounded: a schema this process cannot parse - malformed, or too large for the allocator -
    // is answered with null, which the caller reports as a schema it will not compile rather
    // than a schema it half understood.
    return parseSchemaValue(alloc, parsed.value) catch null;
}

/// Release everything `parseSchema` allocated for `schema`, recursively: the
/// field array, every duplicated name, every nested and item schema box, and
/// every union-type list. `alloc` must be the one `parseSchema` was given.
///
/// Route registration is the caller. A route re-registered over an existing one
/// parses a fresh schema and displaces the one that was there; without this the
/// displaced schema stays allocated and unreachable for the life of the process.
pub fn deinitSchema(alloc: std.mem.Allocator, schema: ModelSchema) void {
    for (schema.fields) |f| deinitFieldConstraint(alloc, f);
    alloc.free(schema.fields);
    alloc.free(schema.name);
}

/// Release one field's allocations. Shared by `deinitSchema` and by the parser's
/// own unwinding, so a field that is abandoned half-built goes back exactly the
/// way a fully built one does.
fn deinitFieldConstraint(alloc: std.mem.Allocator, f: FieldConstraint) void {
    alloc.free(f.name);
    if (f.nested_schema) |ns| {
        deinitSchema(alloc, ns.*);
        alloc.destroy(@constCast(ns));
    }
    if (f.items_schema) |is| {
        deinitSchema(alloc, is.*);
        alloc.destroy(@constCast(is));
    }
    if (f.union_types) |ut| alloc.free(ut);
}

fn parseSchemaValue(alloc: std.mem.Allocator, root: std.json.Value) SchemaParseError!ModelSchema {
    if (root != .object) return error.MalformedSchema;

    const name_val = root.object.get("name") orelse return error.MalformedSchema;
    if (name_val != .string) return error.MalformedSchema;
    const name = try alloc.dupe(u8, name_val.string);
    errdefer alloc.free(name);

    const fields_val = root.object.get("fields") orelse return error.MalformedSchema;
    if (fields_val != .array) return error.MalformedSchema;

    const fields = try alloc.alloc(FieldConstraint, fields_val.array.items.len);
    // Only the fields actually built are given back — the rest of the array is
    // uninitialised memory, and freeing it as if it held constraints would read
    // pointers that were never written.
    var built: usize = 0;
    errdefer {
        for (fields[0..built]) |f| deinitFieldConstraint(alloc, f);
        alloc.free(fields);
    }

    for (fields_val.array.items) |item| {
        fields[built] = try parseFieldConstraint(alloc, item);
        built += 1;
    }

    return .{ .name = name, .fields = fields };
}

/// A nested block that does not describe a schema is skipped; only running out
/// of memory stops the parse.
fn parseNestedSchema(alloc: std.mem.Allocator, value: std.json.Value) SchemaParseError!?*ModelSchema {
    const nested = parseSchemaValue(alloc, value) catch |err| switch (err) {
        error.MalformedSchema => return null,
        error.OutOfMemory => return err,
    };
    // `nested` is fully owned from here. If it cannot be boxed it has to be
    // given back before unwinding, or the whole sub-tree is stranded with no
    // name left pointing at it.
    const box = alloc.create(ModelSchema) catch {
        deinitSchema(alloc, nested);
        return error.OutOfMemory;
    };
    box.* = nested;
    return box;
}

fn parseFieldConstraint(alloc: std.mem.Allocator, item: std.json.Value) SchemaParseError!FieldConstraint {
    if (item != .object) return error.MalformedSchema;

    const fname = item.object.get("name") orelse return error.MalformedSchema;
    if (fname != .string) return error.MalformedSchema;

    const ftype_str = if (item.object.get("type")) |t| (if (t == .string) t.string else "any") else "any";
    const ft = parseFieldType(ftype_str);

    var fc = FieldConstraint{
        .name = try alloc.dupe(u8, fname.string),
        .field_type = ft,
        .required = if (item.object.get("required")) |r| (if (r == .bool) r.bool else true) else true,
        .nullable = if (item.object.get("nullable")) |n| (if (n == .bool) n.bool else true) else true,
        .min_length = extractUsize(item.object.get("min_length")),
        .max_length = extractUsize(item.object.get("max_length")),
        .control_refusal = parseControlRefusal(item.object.get("control_chars")),
        .gt = if (item.object.get("gt")) |v| extractFloat(v) else null,
        .ge = if (item.object.get("ge")) |v| extractFloat(v) else null,
        .lt = if (item.object.get("lt")) |v| extractFloat(v) else null,
        .le = if (item.object.get("le")) |v| extractFloat(v) else null,
    };
    // Reads `fc` when it runs, not when it is declared, so it covers whatever
    // the branches below have attached by the time one of them fails.
    errdefer deinitFieldConstraint(alloc, fc);

    // Nested schema, for an object field carrying a model of its own.
    if (item.object.get("schema")) |schema_val| {
        fc.nested_schema = try parseNestedSchema(alloc, schema_val);
    }

    // Item schema, for an array field whose items are models.
    if (item.object.get("items_schema")) |is_val| {
        fc.items_schema = try parseNestedSchema(alloc, is_val);
    }

    // Item type, for a typed array like list[str].
    if (item.object.get("items_type")) |it_val| {
        if (it_val == .string) {
            fc.items_type = parseFieldType(it_val.string);
        }
    }

    // Allowed types, for a union field like str | int.
    if (item.object.get("union_types")) |ut_val| {
        if (ut_val == .array) {
            const types = try alloc.alloc(FieldType, ut_val.array.items.len);
            for (ut_val.array.items, 0..) |t, j| {
                types[j] = if (t == .string) parseFieldType(t.string) else .any;
            }
            fc.union_types = types;
        }
    }

    return fc;
}

/// `"refuse"` is the default str refusal, `"nul"` the NUL-only one; anything
/// else (or absent) checks nothing.
fn parseControlRefusal(v_opt: ?std.json.Value) ControlRefusal {
    const v = v_opt orelse return .none;
    if (v != .string) return .none;
    if (std.mem.eql(u8, v.string, "refuse")) return .c0;
    if (std.mem.eql(u8, v.string, "nul")) return .nul;
    return .none;
}

fn extractFloat(v: std.json.Value) ?f64 {
    return switch (v) {
        .float => v.float,
        .integer => @as(f64, @floatFromInt(v.integer)),
        else => null,
    };
}

fn extractUsize(v_opt: ?std.json.Value) ?usize {
    const v = v_opt orelse return null;
    // checked: the same line refuses a negative integer before the cast, and a JSON integer is
    // an i64 so it fits usize on every target this builds for.
    if (v == .integer and v.integer >= 0) return @intCast(v.integer);
    return null;
}

fn parseFieldType(s: []const u8) FieldType {
    if (std.mem.eql(u8, s, "string") or std.mem.eql(u8, s, "str")) return .string;
    if (std.mem.eql(u8, s, "integer") or std.mem.eql(u8, s, "int")) return .integer;
    if (std.mem.eql(u8, s, "float") or std.mem.eql(u8, s, "number")) return .float;
    if (std.mem.eql(u8, s, "boolean") or std.mem.eql(u8, s, "bool")) return .boolean;
    if (std.mem.eql(u8, s, "array") or std.mem.eql(u8, s, "list")) return .array;
    if (std.mem.eql(u8, s, "object") or std.mem.eql(u8, s, "dict")) return .object;
    if (std.mem.eql(u8, s, "union")) return .union_type;
    return .any;
}

test "string lengths count code points and the default refusal refuses C0" {
    const fields = [_]FieldConstraint{
        .{ .name = "title", .field_type = .string, .max_length = 3, .control_refusal = .c0 },
        .{ .name = "note", .field_type = .string, .required = false, .control_refusal = .nul },
    };
    const schema = ModelSchema{ .name = "Doc", .fields = &fields };
    // Three code points, six bytes: within max_length=3.
    switch (validateJson("{\"title\":\"\\u00e9\\u00e9\\u00e9\"}", &schema)) {
        .ok => {},
        .err => |e| {
            e.deinit();
            return error.TestUnexpectedResult;
        },
    }
    // Four code points: over it.
    switch (validateJson("{\"title\":\"\\u00e9\\u00e9\\u00e9\\u00e9\"}", &schema)) {
        .ok => return error.TestUnexpectedResult,
        .err => |e| e.deinit(),
    }
    // A unit separator in a default str field is refused; TAB is text.
    switch (validateJson("{\"title\":\"a\\u001fb\"}", &schema)) {
        .ok => return error.TestUnexpectedResult,
        .err => |e| e.deinit(),
    }
    switch (validateJson("{\"title\":\"a\\tb\"}", &schema)) {
        .ok => {},
        .err => |e| {
            e.deinit();
            return error.TestUnexpectedResult;
        },
    }
    // Under the NUL-only refusal a C0 control passes and NUL does not.
    switch (validateJson("{\"title\":\"x\",\"note\":\"a\\u0007\"}", &schema)) {
        .ok => {},
        .err => |e| {
            e.deinit();
            return error.TestUnexpectedResult;
        },
    }
    switch (validateJson("{\"title\":\"x\",\"note\":\"a\\u0000\"}", &schema)) {
        .ok => return error.TestUnexpectedResult,
        .err => |e| e.deinit(),
    }
}

test "errors are keyed as the Python validator keys them" {
    const inner = [_]FieldConstraint{
        .{ .name = "email", .field_type = .string, .min_length = 3 },
    };
    const inner_schema = ModelSchema{ .name = "Contact", .fields = &inner };
    const fields = [_]FieldConstraint{
        .{ .name = "title", .field_type = .string },
        .{ .name = "contact", .field_type = .object, .required = false, .nested_schema = &inner_schema },
        .{ .name = "contacts", .field_type = .array, .required = false, .items_schema = &inner_schema },
    };
    const schema = ModelSchema{ .name = "Doc", .fields = &fields };
    const cases = [_]struct { body: []const u8, key: []const u8 }{
        // A top-level field is named bare, with no "body." prefix.
        .{ .body = "{}", .key = "\"errors\":{\"title\":" },
        // A nested one by its dotted path from the root.
        .{ .body = "{\"title\":\"t\",\"contact\":{\"email\":\"x\"}}", .key = "\"errors\":{\"contact.email\":" },
        // An element of a list by its index as one more dotted segment.
        .{ .body = "{\"title\":\"t\",\"contacts\":[{\"email\":\"abc\"},{\"email\":\"x\"}]}", .key = "\"errors\":{\"contacts.1.email\":" },
        // A body that is not an object at all.
        .{ .body = "[1,2]", .key = "\"errors\":{\"__root__\":" },
    };
    for (cases) |case| {
        switch (validateJson(case.body, &schema)) {
            .ok => return error.TestUnexpectedResult,
            .err => |e| {
                defer e.deinit();
                try std.testing.expect(std.mem.find(u8, e.body, case.key) != null);
            },
        }
    }
}

test "every failure is reported, worded as the Python validator words it" {
    const inner = [_]FieldConstraint{
        .{ .name = "email", .field_type = .string, .nullable = false, .min_length = 3, .control_refusal = .c0 },
    };
    const inner_schema = ModelSchema{ .name = "Contact", .fields = &inner };
    const fields = [_]FieldConstraint{
        .{ .name = "title", .field_type = .string, .nullable = false },
        .{ .name = "contact", .field_type = .object, .nullable = false, .nested_schema = &inner_schema },
        .{ .name = "items", .field_type = .array, .required = false, .nullable = false, .items_schema = &inner_schema },
        .{ .name = "maybe", .field_type = .object, .required = false, .nested_schema = &inner_schema },
    };
    const schema = ModelSchema{ .name = "Order", .fields = &fields };
    const cases = [_]struct { body: []const u8, expected: []const u8 }{
        // Two top-level failures and one nested: all three, in field order.
        .{
            .body = "{\"title\":null,\"contact\":{\"email\":\"ab\"}}",
            .expected = "{\"detail\":\"Validation error\",\"status\":400,\"errors\":{\"title\":[\"Expected str, got NoneType\"],\"contact.email\":[\"Length must be >= 3, got 2\"]}}",
        },
        // A list's non-object elements share the list's key, in index order;
        // an object element's failures are keyed by its index.
        .{
            .body = "{\"title\":\"t\",\"contact\":{\"email\":\"abc\"},\"items\":[5,{\"email\":\"a\\u0001bc\"},true]}",
            .expected = "{\"detail\":\"Validation error\",\"status\":400,\"errors\":{\"items\":[\"Item 0: Expected Contact or dict, got int\",\"Item 2: Expected Contact or dict, got bool\"],\"items.1.email\":[\"String contains control character U+0001\"]}}",
        },
        // A missing field, a nested model given a scalar, a nullable one given
        // a scalar.
        .{
            .body = "{\"contact\":7,\"maybe\":\"x\"}",
            .expected = "{\"detail\":\"Validation error\",\"status\":400,\"errors\":{\"title\":[\"Field required\"],\"contact\":[\"Expected Contact or dict, got int\"],\"maybe\":[\"Expected Contact, dict, or None, got str\"]}}",
        },
        // A body that is not an object.
        .{
            .body = "[1]",
            .expected = "{\"detail\":\"Validation error\",\"status\":400,\"errors\":{\"__root__\":[\"Expected dict or Order, got list\"]}}",
        },
    };
    for (cases) |case| {
        switch (validateJson(case.body, &schema)) {
            .ok => return error.TestUnexpectedResult,
            .err => |e| {
                defer e.deinit();
                try std.testing.expectEqualStrings(case.expected, e.body);
            },
        }
    }
    // A nullable field takes null, and a valid body passes.
    switch (validateJson("{\"title\":\"t\",\"contact\":{\"email\":\"abc\"},\"maybe\":null}", &schema)) {
        .ok => {},
        .err => |e| {
            e.deinit();
            return error.TestUnexpectedResult;
        },
    }
}

test "a hostile body reports at most MAX_REPORTED_REFUSALS refusals" {
    const inner = [_]FieldConstraint{.{ .name = "email", .field_type = .string }};
    const inner_schema = ModelSchema{ .name = "Contact", .fields = &inner };
    const fields = [_]FieldConstraint{
        .{ .name = "items", .field_type = .array, .items_schema = &inner_schema },
    };
    const schema = ModelSchema{ .name = "Order", .fields = &fields };
    // One element over the cap, each refused.
    var body: std.ArrayList(u8) = .empty;
    defer body.deinit(std.testing.allocator);
    try body.appendSlice(std.testing.allocator, "{\"items\":[");
    var i: usize = 0;
    while (i < MAX_REPORTED_REFUSALS + 1) : (i += 1) {
        if (i > 0) try body.append(std.testing.allocator, ',');
        try body.append(std.testing.allocator, '1');
    }
    try body.appendSlice(std.testing.allocator, "]}");
    switch (validateJson(body.items, &schema)) {
        .ok => return error.TestUnexpectedResult,
        .err => |e| {
            defer e.deinit();
            try std.testing.expectEqual(MAX_REPORTED_REFUSALS, std.mem.count(u8, e.body, "Expected Contact or dict"));
        },
    }
}

// ── Fuzz tests ───────────────────────────────────────────────────────────────
// Run: zig build fuzz-json  (then execute the binary with --fuzz)

const fuzz_schema = ModelSchema{
    .name = "FuzzModel",
    .fields = &[_]FieldConstraint{
        .{ .name = "name", .field_type = .string, .required = true, .min_length = 1, .max_length = 100 },
        .{ .name = "age", .field_type = .integer, .required = true, .gt = 0, .lt = 200 },
        .{ .name = "score", .field_type = .float, .required = false },
        .{ .name = "tags", .field_type = .array, .required = false, .items_type = .string },
        .{ .name = "meta", .field_type = .object, .required = false },
        .{ .name = "flag", .field_type = .boolean, .required = false },
    },
};

const fuzzInput = @import("fuzz_input.zig").fuzzInput;

fn fuzz_validateJson(_: void, smith: *std.testing.Smith) anyerror!void {
    // bounded: the fuzz harness's own input buffer; fuzzInput fills at most this many bytes and
    // returns the prefix it wrote.
    var in_buf: [4096]u8 = undefined;
    const input = fuzzInput(smith, &in_buf);
    const result = validateJson(input, &fuzz_schema);
    switch (result) {
        .ok => {},
        .err => |e| {
            defer e.deinit();
            // Must always be the framework's rejected-body status, never 500
            try std.testing.expect(e.status_code == INVALID_STATUS);
            // Error body must be non-empty
            try std.testing.expect(e.body.len > 0);
        },
    }
}

test "fuzz: validateJson — never panics, always ok or 4xx" {
    try std.testing.fuzz({}, fuzz_validateJson, .{
        .corpus = &.{
            // Happy path
            "{\"name\":\"Alice\",\"age\":30}",
            // Missing required field
            "{\"name\":\"Bob\"}",
            // Wrong types
            "{\"name\":123,\"age\":\"old\"}",
            // Null values
            "{\"name\":null,\"age\":null}",
            // Empty object
            "{}",
            // Empty input
            "",
            // Not JSON
            "hello world",
            // Deeply nested meta (depth probe)
            "{\"name\":\"x\",\"age\":1,\"meta\":{\"a\":{\"b\":{\"c\":{\"d\":{\"e\":{}}}}}}}",
            // Constraint violations
            "{\"name\":\"\",\"age\":1}",
            "{\"name\":\"x\",\"age\":-5}",
            "{\"name\":\"x\",\"age\":999}",
            // Float in integer field
            "{\"name\":\"x\",\"age\":1.5}",
            // Array of mixed types
            "{\"name\":\"x\",\"age\":1,\"tags\":[1,null,true,\"ok\"]}",
            // Invalid UTF-8 byte sequence
            "{\"name\":\"\xFF\xFE\",\"age\":1}",
            // Unicode name
            "{\"name\":\"\xE3\x81\x93\xE3\x82\x93\",\"age\":1}",
            // Very large integer
            "{\"name\":\"x\",\"age\":99999999999999999999}",
            // Extra unknown fields (should be ignored / ok)
            "{\"name\":\"x\",\"age\":1,\"unknown\":\"extra\",\"another\":42}",
            // JSON array at top level instead of object
            "[{\"name\":\"x\",\"age\":1}]",
            // JSON string at top level
            "\"just a string\"",
            // Trailing garbage after valid JSON
            "{\"name\":\"x\",\"age\":1}garbage",
        },
    });
}

/// The schema descriptor the schema tests parse: a schema name, a plain field
/// with string constraints, a nested object schema carrying a union type list,
/// an array item schema nested one level deeper again, a typed array, and a
/// numeric bound. Between them these reach every allocation the parser makes.
const test_schema_json =
    \\{"name":"Order","fields":[
    \\  {"name":"reference","type":"str","min_length":1,"max_length":64},
    \\  {"name":"customer","type":"object","schema":{"name":"Customer","fields":[
    \\     {"name":"email","type":"str"},
    \\     {"name":"tier","type":"union","union_types":["str","int"]}]}},
    \\  {"name":"lines","type":"array","items_schema":{"name":"Line","fields":[
    \\     {"name":"sku","type":"str"},
    \\     {"name":"qty","type":"int","ge":1}]}},
    \\  {"name":"tags","type":"array","items_type":"str"},
    \\  {"name":"total","type":"float","gt":0}
    \\]}
;

test "a parsed schema can be given back, every branch of it" {
    const json = test_schema_json;

    const schema = parseSchema(std.testing.allocator, json) orelse return error.SchemaDidNotParse;
    try std.testing.expectEqualStrings("Order", schema.name);
    try std.testing.expectEqual(@as(usize, 5), schema.fields.len);
    try std.testing.expect(schema.fields[1].nested_schema != null);
    try std.testing.expect(schema.fields[2].items_schema != null);
    try std.testing.expect(schema.fields[1].nested_schema.?.fields[1].union_types != null);
    deinitSchema(std.testing.allocator, schema);

    // Re-registering a route parses the same schema again and gives back the one
    // it displaces, over and over. Every pass must reach the same result — a
    // wrong free shows up here as a corrupt parse or a crash on the next pass.
    var pass: usize = 0;
    while (pass < 2000) : (pass += 1) {
        const again = parseSchema(std.testing.allocator, json) orelse return error.SchemaDidNotParse;
        try std.testing.expectEqualStrings("Order", again.name);
        try std.testing.expectEqual(@as(usize, 5), again.fields.len);
        try std.testing.expectEqualStrings("reference", again.fields[0].name);
        try std.testing.expectEqualStrings("Customer", again.fields[1].nested_schema.?.name);
        try std.testing.expectEqual(@as(usize, 2), again.fields[1].nested_schema.?.fields[1].union_types.?.len);
        deinitSchema(std.testing.allocator, again);
    }
}

test "a schema parse that runs out of memory strands nothing, at any point" {
    // The parser allocates at ten or so places while walking one descriptor: the
    // schema name, each field name, the field array, a boxed nested schema, a
    // boxed item schema (itself a whole sub-parse), and a union type list. A
    // failure at any one of them used to walk away from everything allocated
    // before it — there was no name left pointing at those bytes, so nothing
    // could ever free them.
    //
    // std.testing.allocator fails the test on any leak, so driving the failure
    // point across the whole range asserts the property directly: the parse
    // either produces a schema that is then given back, or it produces nothing
    // and has kept nothing.
    var fail_at: usize = 0;
    var reached_success = false;
    while (fail_at < 64) : (fail_at += 1) {
        var failing = std.testing.FailingAllocator.init(std.testing.allocator, .{ .fail_index = fail_at });
        const alloc = failing.allocator();
        if (parseSchema(alloc, test_schema_json)) |schema| {
            // Past the last allocation the parse needs — the descriptor parses
            // in full, and is handed back through the same allocator.
            reached_success = true;
            try std.testing.expectEqualStrings("Order", schema.name);
            deinitSchema(alloc, schema);
        }
        // Whether it succeeded or gave up, nothing may be outstanding.
        try std.testing.expectEqual(failing.allocated_bytes, failing.freed_bytes);
    }
    // Guard against the whole sweep silently landing before the first allocation
    // (which would make every iteration a trivial pass).
    try std.testing.expect(reached_success);
}

test "a malformed schema descriptor strands nothing either" {
    // The other way a parse stops part-way: the document itself is wrong. Each
    // of these gets far enough to allocate before the flaw is reached — a field
    // list whose third entry is not an object, a field with no name, a field
    // whose name is not a string — so each one exercises the unwinding of a
    // partially built schema rather than an early refusal.
    const malformed = [_][]const u8{
        \\{"name":"Order","fields":[{"name":"a","type":"str"},{"name":"b"},"not-an-object"]}
        ,
        \\{"name":"Order","fields":[{"name":"a","type":"str"},{"type":"str"}]}
        ,
        \\{"name":"Order","fields":[{"name":"a","type":"str"},{"name":42}]}
        ,
        \\{"name":"Order","fields":[{"name":"a","type":"object","schema":{"name":"N","fields":[{"name":"x"}]}},{"name":"b"},7]}
        ,
        \\{"name":"Order"}
        ,
        \\{"name":"Order","fields":"not-an-array"}
        ,
    };
    for (malformed) |json| {
        try std.testing.expect(parseSchema(std.testing.allocator, json) == null);
    }
}
