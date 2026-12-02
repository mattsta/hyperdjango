// Model-level native validation — single FFI call validates entire model
//
// Reimplements dhi's _native.c compile_model_specs + init_model_full in Zig.
// Zero per-field Python overhead: all constraints pre-parsed at class definition
// time into Zig structs, then validated in one tight loop at instantiation.
//
// API:
//   compile_model_specs(field_specs_tuple) -> PyCapsule
//   init_model_full(self, kwargs, capsule, extra_mode) -> None | [(field, msg)]

const std = @import("std");
pub const py = @import("py.zig");
const c = py.c;
const validator = @import("validator");
const json_writer = @import("json_writer.zig");
const pynames = @import("names.zig");
const text_refusal = @import("text_refusal.zig");

// ── Compiled field spec (mirrors dhi's CompiledFieldSpec) ────────────────────

pub const CompiledFieldSpec = struct {
    // Field identity
    name_obj: *c.PyObject,
    name_hash: c.Py_hash_t,
    alias_obj: *c.PyObject,

    // Requirements
    required: bool,
    default_val: *c.PyObject,

    // Type code: 0=any, 1=int, 2=float, 3=str, 4=bool, 5=bytes, 6=nested,
    // 7=list-of-models, 8=union, 9=enum, 10-14=collection, 15=dict,
    // 16=coerced (exact class passes, anything else goes through a coercer)
    type_code: i32,
    strict: bool,

    // The annotation is Optional[T]: None is accepted and returned untouched,
    // and every check below applies only to a non-None value. This is what lets
    // `created_at: datetime | None` compile natively at all — and with it every
    // class that declares one, since a single non-native field demotes the
    // whole class off the ultra-fast construction path.
    nullable: bool,

    // Numeric constraints (pre-parsed as native values)
    has_gt: bool,
    has_ge: bool,
    has_lt: bool,
    has_le: bool,
    has_mul: bool,
    gt_long: c_long,
    ge_long: c_long,
    lt_long: c_long,
    le_long: c_long,
    mul_long: c_long,
    gt_dbl: f64,
    ge_dbl: f64,
    lt_dbl: f64,
    le_dbl: f64,
    mul_dbl: f64,

    // Length constraints
    has_minl: bool,
    has_maxl: bool,
    min_len: c.Py_ssize_t,
    max_len: c.Py_ssize_t,

    // String transforms
    strip_ws: bool,
    to_lower: bool,
    to_upper: bool,

    // Float special
    allow_inf_nan: bool,

    // Format validation: 0=none, 1=email, 2=url, 3=uuid, 4=ipv4, 5=ipv6, 6=base64, 7=iso_date, 8=iso_datetime
    format_code: i32,

    // A str field (type code 3) refuses the C0 control characters other than
    // TAB, LF and CR, and a lone surrogate, unless this is set. NUL cannot be
    // stored in PostgreSQL text at all; the others are invisible, end a JSON or
    // XML document's validity and forge log lines. A lone surrogate has no
    // UTF-8 encoding, so no column and no JSON writer can hold it. The field
    // opts out with `Field(allow_control_chars=True)`, which still refuses NUL.
    allow_controls: bool,

    // Nested model support
    nested_model_type: ?*c.PyObject,
    union_types_tuple: ?*c.PyObject,

    // The enum class a type_code 9 field coerces a raw scalar into. It arrives
    // in the same spec slot as nested_model_type — both are type objects, so
    // the type code is what distinguishes them — and is kept apart here so no
    // path can mistake one for the other.
    enum_type: ?*c.PyObject,

    // Which container a collection field (type codes 10-14) holds, resolved
    // from the carrier when the spec compiles. Null on every other field, and
    // the type code is checked before it is read, so the two can never disagree.
    container_kind: ?ContainerKind,

    // A type_code 16 field: the class whose EXACT instances are already the
    // answer (a datetime from the clock or the database — one pointer compare),
    // and the coercer every other value is handed to. The coercer returns the
    // value the field holds or raises ValueError naming what it refused. The
    // class may be null, which means every value goes through the coercer (a
    // `dict[int, V]` whose str keys have to be read back as ints, where a dict
    // being a dict proves nothing about its keys).
    coerce_exact_type: ?*c.PyObject,
    coercer: ?*c.PyObject,
    // A type_code 16 field that is a `dict[K, V]` whose reader turns each
    // key's text back into a K: the one field whose top-level non-str keys
    // the model writer spells as text. Carried explicitly, because a missing
    // exact class says nothing about keys — a container coercer
    // (`dict[str, Decimal]`, `list[Status]`) has none either.
    coerce_spells_keys: bool,

    // Produces this field's default when the field is absent, for a default
    // that must not be shared between instances. Non-null takes precedence
    // over default_val, which is None in that case.
    default_factory: ?*c.PyObject,
};

pub const CompiledModelSpecs = struct {
    n_fields: usize,
    specs: [*]CompiledFieldSpec,
};

/// Number of slots a constraints tuple must carry:
///   (type_code, strict, gt, ge, lt, le, multiple_of, min_len, max_len,
///    allow_inf_nan, format_code, strip_ws, to_lower, to_upper, nullable,
///    allow_controls)
/// Both compile_model_specs and validate_field read every one by index, so a
/// shorter tuple is refused rather than indexed past.
pub const CONSTRAINT_SLOTS: c.Py_ssize_t = 16;

/// Type code for a field annotated as an enum class: coerce a raw scalar into
/// a member of that class, and perform no other check. The class itself rides
/// in the spec's carrier slot.
pub const TYPE_CODE_ENUM: i32 = 9;

/// Type codes for a homogeneous collection — `list[str]`, `set[int]`,
/// `frozenset[float]` and the rest — laid out as a small family so the item
/// type is part of the code rather than needing a constraint slot of its own:
///
///   10  collection, items unchecked (a bare `list` / `set` / `frozenset`)
///   11  collection of int      13  collection of str
///   12  collection of float    14  collection of bool
///
/// The offset from the base is exactly the item's own scalar type code, which
/// is what makes the family readable: 11 is 10 plus the code for int.
///
/// The CONTAINER class (`list`, `set` or `frozenset`) rides in the spec's
/// carrier slot — the same slot an enum class and a nested model class use, a
/// type object in every case, with the type code saying which kind it is.
///
/// Why this shape rather than two more constraint slots: the constraints tuple
/// is a fixed row of numbers that `validate_field` reads too, and widening it
/// would change that entry point's protocol for every caller to carry two
/// values only this family uses. The enum family already established that a
/// field needing a class reference is described by a type code plus a carrier,
/// and this is the same arrangement.
pub const TYPE_CODE_COLLECTION_BASE: i32 = 10;
pub const TYPE_CODE_COLLECTION_MAX: i32 = 14;

/// Type code for a field annotated `dict` (or `dict[str, V]`): the value must
/// be a dict — `PyDict_CheckExact` under strict, `PyDict_Check` otherwise,
/// where a frozendict (which is not a dict subclass) is also taken and held as
/// a new dict of its items. It needs no class reference, so `validate_field`
/// takes it as well.
pub const TYPE_CODE_DICT: i32 = 15;

/// Type code for a field whose type has a lax coercion the Python side owns —
/// Decimal, datetime, date, time, timedelta, UUID, the ipaddress types, tuple,
/// and a dict whose keys are read back from JSON text. The carrier slot holds a
/// 2-tuple `(exact_class_or_None, coercer)`. A value whose type IS the class
/// passes with one pointer compare, which is every value in the common case —
/// a datetime from the clock or the database. Anything else is handed to the
/// coercer, the same callable the Python validator calls, so the two paths
/// accept and refuse exactly the same inputs.
pub const TYPE_CODE_COERCED: i32 = 16;

/// Which container a collection field's carrier names. Decided once when the
/// spec compiles, so the per-value check is one tag comparison rather than a
/// walk through three type checks.
pub const ContainerKind = enum(i32) {
    list = 0,
    set = 1,
    frozenset = 2,

    fn displayName(self: ContainerKind) [*:0]const u8 {
        return switch (self) {
            .list => "list",
            .set => "set",
            .frozenset => "frozenset",
        };
    }
};

/// Is this type code one of the collection family?
fn isCollectionCode(code: i32) bool {
    return code >= TYPE_CODE_COLLECTION_BASE and code <= TYPE_CODE_COLLECTION_MAX;
}

/// The container tag for a carrier that names `list`, `set` or `frozenset`.
/// Null for anything else, which the caller turns into a refused capsule.
fn containerKindOf(carrier: *c.PyObject) ?ContainerKind {
    const as_type: *c.PyTypeObject = @ptrCast(@alignCast(carrier));
    if (as_type == &c.PyList_Type) return .list;
    if (as_type == &c.PySet_Type) return .set;
    if (as_type == &c.PyFrozenSet_Type) return .frozenset;
    return null;
}

// ── Helpers ──────────────────────────────────────────────────────────────────

/// A declared bound read into the c_long window the integer comparisons use.
/// `ok` is false when the bound does not fit that window, so comparing against
/// `value` would enforce a different constraint than the one that was declared.
const BoundLong = struct {
    value: c_long,
    ok: bool,
};

/// A declared bound read into the f64 window the float comparisons use.
const BoundDouble = struct {
    value: f64,
    ok: bool,
};

/// Smallest f64 strictly above c_long's range. @intFromFloat is undefined for a
/// value the destination cannot hold, so every float→long bound is screened
/// against this pair before conversion.
const LONG_MAX_AS_F64: f64 = @floatFromInt(std.math.maxInt(c_long));
const LONG_MIN_AS_F64: f64 = @floatFromInt(std.math.minInt(c_long));

fn asLongCoerce(obj: *c.PyObject) BoundLong {
    if (c.PyLong_Check(obj) != 0) {
        const v = c.PyLong_AsLong(obj);
        if (v == -1 and c.PyErr_Occurred() != null) {
            // Bound wider than c_long. Clear the OverflowError so it cannot
            // corrupt the next C-API call and report the bound as unusable.
            c.PyErr_Clear();
            return .{ .value = 0, .ok = false };
        }
        return .{ .value = v, .ok = true };
    }
    if (c.PyFloat_Check(obj) != 0) {
        const d = c.PyFloat_AsDouble(obj);
        if (!std.math.isFinite(d) or d >= LONG_MAX_AS_F64 or d < LONG_MIN_AS_F64) {
            return .{ .value = 0, .ok = false };
        }
        return .{ .value = @intFromFloat(d), .ok = true };
    }
    return .{ .value = 0, .ok = false };
}

fn asDoubleCoerce(obj: *c.PyObject) BoundDouble {
    if (c.PyFloat_Check(obj) != 0) {
        return .{ .value = c.PyFloat_AsDouble(obj), .ok = true };
    }
    if (c.PyLong_Check(obj) != 0) {
        const d = c.PyLong_AsDouble(obj);
        if (d == -1.0 and c.PyErr_Occurred() != null) {
            c.PyErr_Clear();
            return .{ .value = 0.0, .ok = false };
        }
        return .{ .value = d, .ok = true };
    }
    return .{ .value = 0.0, .ok = false };
}

/// Reads the numeric and length bounds of one field's constraint tuple into `fs`.
///
/// Returns the name of the first constraint whose declared bound falls outside
/// the window this field's comparisons run in — f64 for a float field (which
/// coerces its value to PyFloat before comparing), 64-bit signed integers for
/// every other field. A bound outside that window cannot be enforced as
/// written, so the caller raises instead of comparing against a truncated
/// number that silently means something else.
fn readBounds(
    fs: *CompiledFieldSpec,
    gt: *c.PyObject,
    ge: *c.PyObject,
    lt: *c.PyObject,
    le: *c.PyObject,
    mul: *c.PyObject,
    minl: *c.PyObject,
    maxl: *c.PyObject,
) ?[*c]const u8 {
    fs.has_gt = !isNone(gt);
    fs.has_ge = !isNone(ge);
    fs.has_lt = !isNone(lt);
    fs.has_le = !isNone(le);
    fs.has_mul = !isNone(mul);
    fs.has_minl = !isNone(minl);
    fs.has_maxl = !isNone(maxl);

    const usable_long = BoundLong{ .value = 0, .ok = true };
    const usable_dbl = BoundDouble{ .value = 0.0, .ok = true };

    const gt_l = if (fs.has_gt) asLongCoerce(gt) else usable_long;
    const ge_l = if (fs.has_ge) asLongCoerce(ge) else usable_long;
    const lt_l = if (fs.has_lt) asLongCoerce(lt) else usable_long;
    const le_l = if (fs.has_le) asLongCoerce(le) else usable_long;
    const mul_l = if (fs.has_mul) asLongCoerce(mul) else usable_long;

    const gt_d = if (fs.has_gt) asDoubleCoerce(gt) else usable_dbl;
    const ge_d = if (fs.has_ge) asDoubleCoerce(ge) else usable_dbl;
    const lt_d = if (fs.has_lt) asDoubleCoerce(lt) else usable_dbl;
    const le_d = if (fs.has_le) asDoubleCoerce(le) else usable_dbl;
    const mul_d = if (fs.has_mul) asDoubleCoerce(mul) else usable_dbl;

    fs.gt_long = gt_l.value;
    fs.ge_long = ge_l.value;
    fs.lt_long = lt_l.value;
    fs.le_long = le_l.value;
    fs.mul_long = mul_l.value;
    fs.gt_dbl = gt_d.value;
    fs.ge_dbl = ge_d.value;
    fs.lt_dbl = lt_d.value;
    fs.le_dbl = le_d.value;
    fs.mul_dbl = mul_d.value;

    fs.min_len = if (fs.has_minl) c.PyLong_AsSsize_t(minl) else 0;
    if (c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        return "min_length";
    }
    fs.max_len = if (fs.has_maxl) c.PyLong_AsSsize_t(maxl) else 0;
    if (c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        return "max_length";
    }

    // type_code 2 is float; its values never reach the integer comparisons.
    if (fs.type_code == 2) {
        if (!gt_d.ok) return "gt";
        if (!ge_d.ok) return "ge";
        if (!lt_d.ok) return "lt";
        if (!le_d.ok) return "le";
        if (!mul_d.ok) return "multiple_of";
        return null;
    }
    if (!gt_l.ok) return "gt";
    if (!ge_l.ok) return "ge";
    if (!lt_l.ok) return "lt";
    if (!le_l.ok) return "le";
    if (!mul_l.ok) return "multiple_of";
    return null;
}

pub fn pyNone() *c.PyObject {
    return @as(*c.PyObject, @ptrCast(&c._Py_NoneStruct));
}

pub fn isNone(obj: *c.PyObject) bool {
    return obj == pyNone();
}

// ── Multi-word field bitset ──────────────────────────────────────────────────
// Tracks which field indices were seen (for defaults / required / fields_set).
// A single u64 silently dropped every field ≥64, AND `@as(u64, 1) << @intCast(i)`
// for i ≥ 64 is an illegal @intCast (UB in ReleaseFast, panic in ReleaseSafe).
// One bit per field across an []u64 fixes both: the shift amount is always the
// word-relative index (0..63).
inline fn bitsetWordCount(n_fields: usize) usize {
    return (n_fields + 63) / 64;
}
inline fn bitsetSet(words: []u64, i: usize) void {
    // bounded: i & 63 is 0..63, exactly the shift amounts a u64 accepts — that
    // masking is why the bitset is an array of words rather than one word.
    words[i >> 6] |= (@as(u64, 1) << @intCast(i & 63));
}
inline fn bitsetIsSet(words: []const u64, i: usize) bool {
    // bounded: i & 63 is 0..63, the shift amounts a u64 accepts.
    return (words[i >> 6] & (@as(u64, 1) << @intCast(i & 63))) != 0;
}

// Lazy-allocate error list and append (field_name_obj, msg_str) tuple
fn appendError(errors: *?*c.PyObject, name_obj: *c.PyObject, msg: *c.PyObject) void {
    if (errors.* == null) {
        errors.* = c.PyList_New(0);
        if (errors.* == null) return;
    }
    const err = c.Py_BuildValue("(OO)", name_obj, msg);
    if (err) |e| {
        _ = c.PyList_Append(errors.*.?, e);
        c.Py_DECREF(e);
    }
    c.Py_DECREF(msg);
}

pub fn appendErrorStr(errors: *?*c.PyObject, name_obj: *c.PyObject, msg_str: [*c]const u8) void {
    const msg = c.PyUnicode_FromString(msg_str) orelse return;
    appendError(errors, name_obj, msg);
}

/// `appendError` for a key built here: both `key` and `msg` are consumed.
fn appendErrorOwnedKey(errors: *?*c.PyObject, key: *c.PyObject, msg: *c.PyObject) void {
    appendError(errors, key, msg);
    c.Py_DECREF(key);
}

/// The key a nested failure is reported under: `<field>.<inner>`, or
/// `<field>.<index>.<inner>` for one element of a list. The Python validator
/// and the request pre-validator name a nested field by the same dotted path,
/// so a client reads one shape whichever engine refused the body.
fn nestedKey(name_obj: *c.PyObject, index: ?c.Py_ssize_t, inner: *c.PyObject) ?*c.PyObject {
    if (index) |i| return c.PyUnicode_FromFormat("%U.%zd.%U", name_obj, i, inner);
    return c.PyUnicode_FromFormat("%U.%U", name_obj, inner);
}

/// Append one `(field, message)` error read off a validation error object,
/// its field named under `name_obj`. False when `err` does not carry both.
fn appendFieldError(errors: *?*c.PyObject, name_obj: *c.PyObject, index: ?c.Py_ssize_t, err: *c.PyObject) bool {
    const field = c.PyObject_GetAttr(err, pynames.get(.field)) orelse {
        c.PyErr_Clear();
        return false;
    };
    defer c.Py_DECREF(field);
    if (c.PyUnicode_Check(field) == 0) return false;
    const message = c.PyObject_GetAttr(err, pynames.get(.message)) orelse {
        c.PyErr_Clear();
        return false;
    };
    const key = nestedKey(name_obj, index, field) orelse {
        c.PyErr_Clear();
        c.Py_DECREF(message);
        return false;
    };
    appendErrorOwnedKey(errors, key, message);
    return true;
}

/// Append the field errors a raised `ValidationErrors` carries, each keyed by
/// its dotted path under `name_obj`. False when `exc` carries no such list,
/// which leaves the caller to report the exception as the field's own error.
fn appendNestedErrorList(errors: *?*c.PyObject, name_obj: *c.PyObject, index: ?c.Py_ssize_t, exc: *c.PyObject) bool {
    const list = c.PyObject_GetAttr(exc, pynames.get(.errors)) orelse {
        c.PyErr_Clear();
        return false;
    };
    defer c.Py_DECREF(list);
    if (c.PyList_Check(list) == 0) return false;
    const n = c.PyList_Size(list);
    if (n <= 0) return false;
    var appended = false;
    var i: c.Py_ssize_t = 0;
    while (i < n) : (i += 1) {
        // Strong: `appendFieldError` reads attributes off the error (Python),
        // and the list is the exception's own attribute, not this call's.
        const err = py.listGetRef(list, i) catch {
            c.PyErr_Clear();
            continue;
        };
        defer c.Py_DECREF(err);
        if (appendFieldError(errors, name_obj, index, err)) appended = true;
    }
    return appended;
}

/// Report what constructing a nested model (or one list element's model)
/// raised. A `ValidationErrors` or `ValidationError` names the nested model's
/// own fields, and each becomes an error keyed by its dotted path. Anything
/// else is the field's error, its text positioned by index for an element.
/// Consumes the pending exception.
fn appendRaisedNested(errors: *?*c.PyObject, name_obj: *c.PyObject, index: ?c.Py_ssize_t) void {
    const raised = c.PyErr_GetRaisedException() orelse {
        appendErrorStr(errors, name_obj, "Invalid value");
        return;
    };
    defer c.Py_DECREF(raised);
    if (appendNestedErrorList(errors, name_obj, index, raised)) return;
    if (appendFieldError(errors, name_obj, index, raised)) return;
    const text = c.PyObject_Str(raised) orelse {
        c.PyErr_Clear();
        appendErrorStr(errors, name_obj, "Invalid value");
        return;
    };
    defer c.Py_DECREF(text);
    const msg = if (index) |i|
        c.PyUnicode_FromFormat("Item %zd: %U", i, text)
    else
        c.PyUnicode_FromFormat("%U", text);
    if (msg) |m| appendError(errors, name_obj, m) else c.PyErr_Clear();
}

// Inline email validation (same as dhi)
const FormatCheck = struct { valid: bool, name: [*c]const u8 };

// Dispatch a string-format code to its validator. Codes 5-8 (ipv6/base64/
// iso_date/iso_datetime) are defined (see CompiledFieldSpec.format_code) but not
// yet implemented, so the `else` arm FAILS CLOSED: an unknown/unimplemented
// format code rejects rather than silently accepting any string. This keeps
// future native-format wiring from bypassing validation unnoticed.
fn checkFormat(format_code: i32, str_val: [*c]const u8) FormatCheck {
    return switch (format_code) {
        1 => .{ .valid = inlineValidateEmail(str_val), .name = "email" },
        2 => .{ .valid = inlineValidateUrl(str_val), .name = "URL" },
        3 => .{ .valid = inlineValidateUuid(str_val), .name = "UUID" },
        4 => .{ .valid = inlineValidateIpv4(str_val), .name = "IPv4" },
        else => .{ .valid = false, .name = "unimplemented" },
    };
}

fn inlineValidateEmail(str_val: [*c]const u8) bool {
    if (str_val == null) return false;
    const s = std.mem.span(str_val);
    if (s.len == 0) return false;

    // Find @
    const at_pos = std.mem.find(u8, s, "@") orelse return false;
    if (at_pos == 0) return false;

    // Domain part
    const domain = s[at_pos + 1 ..];
    if (domain.len == 0) return false;

    // Must have dot in domain, not at start/end
    const dot_pos = std.mem.find(u8, domain, ".") orelse return false;
    if (dot_pos == 0 or dot_pos == domain.len - 1) return false;

    return true;
}

// Inline URL validation
fn inlineValidateUrl(str_val: [*c]const u8) bool {
    const s = std.mem.span(str_val);
    if (s.len < 8) return false;
    // Must start with http:// or https://
    if (std.mem.startsWith(u8, s, "https://") or std.mem.startsWith(u8, s, "http://")) {
        // Must have something after the scheme
        const after = if (std.mem.startsWith(u8, s, "https://")) s[8..] else s[7..];
        return after.len > 0;
    }
    return false;
}

// Inline UUID validation (8-4-4-4-12 hex format)
fn inlineValidateUuid(str_val: [*c]const u8) bool {
    const s = std.mem.span(str_val);
    if (s.len != 36) return false;
    // Check dash positions
    if (s[8] != '-' or s[13] != '-' or s[18] != '-' or s[23] != '-') return false;
    // Check all other chars are hex
    for (s, 0..) |ch, i| {
        if (i == 8 or i == 13 or i == 18 or i == 23) continue;
        if (!std.ascii.isHex(ch)) return false;
    }
    return true;
}

// Inline IPv4 validation
fn inlineValidateIpv4(str_val: [*c]const u8) bool {
    const s = std.mem.span(str_val);
    var parts: u8 = 0;
    var num: u16 = 0;
    var digits: u8 = 0;
    for (s) |ch| {
        if (ch == '.') {
            if (digits == 0 or num > 255) return false;
            parts += 1;
            num = 0;
            digits = 0;
        } else if (ch >= '0' and ch <= '9') {
            num = num * 10 + @as(u16, ch - '0');
            digits += 1;
            if (digits > 3) return false;
        } else return false;
    }
    if (digits == 0 or num > 255) return false;
    return parts == 3;
}

// ── PyCapsule destructor ─────────────────────────────────────────────────────

// Release the Python refs the capsule retained for each field spec (see the
// INCREFs in py_compile_model_specs). Mirrors that INCREF set exactly.
fn releaseSpecRefs(specs: []CompiledFieldSpec) void {
    for (specs) |*fs| {
        c.Py_DECREF(fs.name_obj);
        c.Py_DECREF(fs.alias_obj);
        c.Py_DECREF(fs.default_val);
        if (fs.nested_model_type) |nm| c.Py_DECREF(nm);
        if (fs.union_types_tuple) |ut| c.Py_DECREF(ut);
        if (fs.enum_type) |et| c.Py_DECREF(et);
        if (fs.coerce_exact_type) |ct| c.Py_DECREF(ct);
        if (fs.coercer) |co| c.Py_DECREF(co);
        if (fs.default_factory) |df| c.Py_DECREF(df);
    }
}

fn capsuleDestructor(capsule: ?*c.PyObject) callconv(.c) void {
    if (capsule == null) return;
    const ptr = c.PyCapsule_GetPointer(capsule, "hyperdjango.compiled_specs");
    if (ptr) |p| {
        const ms: *CompiledModelSpecs = @ptrCast(@alignCast(p));
        releaseSpecRefs(ms.specs[0..ms.n_fields]);
        std.heap.c_allocator.free(ms.specs[0..ms.n_fields]);
        std.heap.c_allocator.destroy(ms);
    }
}

// ── compile_model_specs ──────────────────────────────────────────────────────
// Parses Python field spec tuples into native Zig structs at class definition.
// Returns a PyCapsule wrapping CompiledModelSpecs.

pub fn py_compile_model_specs(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var field_specs: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "O!", &c.PyTuple_Type, &field_specs) == 0) return null;

    const specs_obj = field_specs.?;
    const n: usize = @intCast(c.PyTuple_Size(specs_obj));

    // Allocate specs array
    const specs = std.heap.c_allocator.alloc(CompiledFieldSpec, n) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };

    for (0..n) |i| {
        const spec = c.PyTuple_GetItem(specs_obj, @as(c.Py_ssize_t, @intCast(i))).?;
        const spec_len = c.PyTuple_Size(spec);
        var fs = &specs[i];

        fs.name_obj = c.PyTuple_GetItem(spec, 0).?;
        fs.name_hash = c.PyObject_Hash(fs.name_obj);
        fs.alias_obj = c.PyTuple_GetItem(spec, 1).?;
        fs.required = c.PyObject_IsTrue(c.PyTuple_GetItem(spec, 2)) == 1;
        fs.default_val = c.PyTuple_GetItem(spec, 3).?;

        const constraints = c.PyTuple_GetItem(spec, 4).?;
        // Every slot below is read by index, so a short tuple would index past
        // the end. Refuse the capsule with a named error rather than reading
        // whatever follows in memory.
        if (c.PyTuple_Check(constraints) == 0 or
            c.PyTuple_Size(constraints) < CONSTRAINT_SLOTS)
        {
            const bad_field = fs.name_obj;
            releaseSpecRefs(specs[0..i]);
            std.heap.c_allocator.free(specs);
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "%S: constraints must be a tuple of at least %d values",
                bad_field,
                @as(c_int, CONSTRAINT_SLOTS),
            );
            return null;
        }

        // Pre-parse constraint values. The type code is read BEFORE the
        // carrier slot because it is what says which kind of class that slot
        // holds: an enum class and a nested model class are both type objects,
        // and PyType_Check cannot tell them apart.
        fs.type_code = @intCast(c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 0)));

        // The carrier (6th element): a nested model class, an enum class, a
        // container class, or a tuple of model types for a list/union field.
        fs.nested_model_type = null;
        fs.union_types_tuple = null;
        fs.enum_type = null;
        fs.container_kind = null;
        fs.coerce_exact_type = null;
        fs.coercer = null;
        fs.coerce_spells_keys = false;
        if (spec_len >= 6) {
            const sixth = c.PyTuple_GetItem(spec, 5).?;
            if (!isNone(sixth)) {
                if (fs.type_code == TYPE_CODE_COERCED) {
                    // `(exact_class_or_None, coercer, spells_keys)`. Anything
                    // else leaves coercer null and the capsule is refused just
                    // below.
                    if (c.PyTuple_Check(sixth) != 0 and c.PyTuple_Size(sixth) == 3) {
                        const exact = c.PyTuple_GetItem(sixth, 0).?;
                        const coerce = c.PyTuple_GetItem(sixth, 1).?;
                        const spells = c.PyTuple_GetItem(sixth, 2).?;
                        if ((isNone(exact) or c.PyType_Check(exact) != 0) and
                            c.PyCallable_Check(coerce) != 0 and
                            c.PyBool_Check(spells) != 0)
                        {
                            fs.coerce_exact_type = if (isNone(exact)) null else exact;
                            fs.coercer = coerce;
                            fs.coerce_spells_keys = spells == py.pyTrue();
                        }
                    }
                } else if (c.PyType_Check(sixth) != 0) {
                    if (fs.type_code == TYPE_CODE_ENUM) {
                        fs.enum_type = sixth;
                    } else if (isCollectionCode(fs.type_code)) {
                        // The container class, resolved to a tag now so the
                        // per-value check costs one comparison. Identity rather
                        // than a subclass test: the annotation names exactly one
                        // of the three, and a subclass of it is still accepted
                        // below by the isinstance-shaped check the value takes.
                        fs.container_kind = containerKindOf(sixth);
                    } else {
                        fs.nested_model_type = sixth;
                        fs.type_code = 6;
                    }
                } else if (c.PyTuple_Check(sixth) != 0) {
                    fs.union_types_tuple = sixth;
                }
            }
        }
        // type_code 7/8 kept from constraints for list-of-models/union

        // A collection field with no container class, or one naming something
        // other than list/set/frozenset, could only stop checking the container
        // it was declared with. Refuse the capsule rather than pass values
        // through unchecked.
        if (isCollectionCode(fs.type_code) and fs.container_kind == null) {
            const bad_field = fs.name_obj;
            releaseSpecRefs(specs[0..i]);
            std.heap.c_allocator.free(specs);
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "%S: a collection field spec must carry list, set or frozenset",
                bad_field,
            );
            return null;
        }

        // A coerced field with no coercer could only pass every value through
        // unchecked — the defect this type code exists to close — so the
        // capsule is refused instead.
        if (fs.type_code == TYPE_CODE_COERCED and fs.coercer == null) {
            const bad_field = fs.name_obj;
            releaseSpecRefs(specs[0..i]);
            std.heap.c_allocator.free(specs);
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "%S: a coerced field spec must carry (exact class or None, coercer, spells_keys)",
                bad_field,
            );
            return null;
        }

        // An enum field with no class to coerce into could only silently stop
        // coercing, so the capsule is refused instead.
        if (fs.type_code == TYPE_CODE_ENUM and fs.enum_type == null) {
            const bad_field = fs.name_obj;
            releaseSpecRefs(specs[0..i]);
            std.heap.c_allocator.free(specs);
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "%S: an enum field spec must carry its enum class",
                bad_field,
            );
            return null;
        }

        // The default factory (7th element), called once per constructed
        // instance for a default that must not be shared.
        fs.default_factory = null;
        if (spec_len >= 7) {
            const seventh = c.PyTuple_GetItem(spec, 6).?;
            if (!isNone(seventh)) fs.default_factory = seventh;
        }

        fs.strict = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 1)) != 0;

        const gt = c.PyTuple_GetItem(constraints, 2).?;
        const ge = c.PyTuple_GetItem(constraints, 3).?;
        const lt = c.PyTuple_GetItem(constraints, 4).?;
        const le = c.PyTuple_GetItem(constraints, 5).?;
        const mul = c.PyTuple_GetItem(constraints, 6).?;
        const minl = c.PyTuple_GetItem(constraints, 7).?;
        const maxl = c.PyTuple_GetItem(constraints, 8).?;

        if (readBounds(fs, gt, ge, lt, le, mul, minl, maxl)) |bad| {
            // The bound cannot be enforced as declared, so refuse the whole
            // capsule at class-creation time rather than compare every future
            // value against a truncated number. The field name is read out
            // BEFORE the specs array is freed (it is a borrowed ref into the
            // caller's still-live spec tuple, so it outlives that free). Only
            // the fields already compiled hold retained refs — this one's
            // INCREFs run at the end of the iteration, below.
            const bad_field = fs.name_obj;
            releaseSpecRefs(specs[0..i]);
            std.heap.c_allocator.free(specs);
            _ = c.PyErr_Format(
                c.PyExc_ValueError,
                "%S: %s bound is outside the range the native validator can compare against",
                bad_field,
                bad,
            );
            return null;
        }

        fs.allow_inf_nan = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 9)) != 0;
        fs.format_code = @intCast(c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 10)));
        fs.strip_ws = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 11)) != 0;
        fs.to_lower = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 12)) != 0;
        fs.to_upper = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 13)) != 0;
        fs.nullable = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 14)) != 0;
        fs.allow_controls = c.PyLong_AsLong(c.PyTuple_GetItem(constraints, 15)) != 0;

        // The capsule outlives the field-spec tuple passed in: model.py calls
        // compile_model_specs(tuple(native_init_specs)) with a TEMPORARY tuple
        // (not stored on the class), and its inline default / union-type-tuple
        // items are held only by that soon-freed tuple. PyTuple_GetItem returns
        // BORROWED refs, so retain everything the capsule keeps alive; the
        // capsule destructor (releaseSpecRefs) releases them.
        c.Py_INCREF(fs.name_obj);
        c.Py_INCREF(fs.alias_obj);
        c.Py_INCREF(fs.default_val);
        if (fs.nested_model_type) |nm| c.Py_INCREF(nm);
        if (fs.union_types_tuple) |ut| c.Py_INCREF(ut);
        if (fs.enum_type) |et| c.Py_INCREF(et);
        if (fs.coerce_exact_type) |ct| c.Py_INCREF(ct);
        if (fs.coercer) |co| c.Py_INCREF(co);
        if (fs.default_factory) |df| c.Py_INCREF(df);
    }

    // Create wrapper struct
    const ms = std.heap.c_allocator.create(CompiledModelSpecs) catch {
        releaseSpecRefs(specs);
        std.heap.c_allocator.free(specs);
        _ = c.PyErr_NoMemory();
        return null;
    };
    ms.n_fields = n;
    ms.specs = specs.ptr;

    const capsule = c.PyCapsule_New(ms, "hyperdjango.compiled_specs", capsuleDestructor);
    if (capsule == null) {
        // Capsule creation failed → the destructor will never run, so release
        // the retained refs and the backing allocations here.
        releaseSpecRefs(ms.specs[0..ms.n_fields]);
        std.heap.c_allocator.free(ms.specs[0..ms.n_fields]);
        std.heap.c_allocator.destroy(ms);
        return null;
    }
    return capsule;
}

// ── init_model_full ──────────────────────────────────────────────────────────
// METH_FASTCALL: validates entire model in one native call.
// Args: (self, kwargs_dict, capsule, extra_mode_int)
// Returns: None on success, list of (field, msg) tuples on error.
// Sets __pydantic_fields_set__, __pydantic_private__, __pydantic_extra__ directly.

/// Build `model_type(**mapping)`: a nested model from the mapping a field
/// holds. No positional arguments are passed at all, so no shared empty tuple
/// exists to create — the one this module used to build on first use was a
/// plain global written by whichever constructing thread got there first.
///
/// A frozendict is a mapping a nested model is read from like a dict. The
/// keyword-argument protocol is stated for a dict, so its items are handed
/// over in one: a new dict, read from it and released after the call.
fn constructFromMapping(model_type: *c.PyObject, mapping: *c.PyObject) ?*c.PyObject {
    if (c.PyDict_Check(mapping) != 0) return c.PyObject_VectorcallDict(model_type, null, 0, mapping);
    const kwargs = py.dictFromAnyDict(mapping) orelse return null;
    defer c.Py_DECREF(kwargs);
    return c.PyObject_VectorcallDict(model_type, null, 0, kwargs);
}

// The attribute, method and key names the construction and dump paths use
// (`__dhi_compiled_specs__`, `model_dump`, `strip`, the three pydantic keys)
// are the interned, pinned names of the one registry, `names.zig`, interned at
// module exec before any entry point runs. Spelled as C strings per call they
// missed the type attribute cache: `dump_model_compiled`, which re-read
// `__dhi_compiled_specs__` that way on every call, ran at 12 % of control
// against 111 % for `dump_model_to_json` given its capsule
// (`scripts/bench_validated_dump_scaling.py`). The three pydantic keys were
// interned by the first construction that needed them, a plain unsynchronised
// write every other constructing thread could race.

/// Give a model instance a fresh attribute dictionary of its own and return it
/// (a new reference), sized for its fields plus the three pydantic keys.
///
/// The dictionary is built and HANDED to the instance, never asked for. Asking
/// an instance for its `__dict__` (`PyObject_GenericGetDict`) materialises one
/// from the class's shared keys object, and that takes a reference on the
/// shared keys — one word every thread constructing an instance of the model
/// writes. Construction ran at a quarter of the machine's control across
/// twenty-four threads on that one write (`object.__new__(User).__dict__`
/// alone: 16 %; building a dict and assigning it: 103 %,
/// `scripts/bench_validation_slowpaths_scaling.py`). `Model.from_record` hands
/// its row over the same way for the same reason.
///
/// Replacing the dictionary is also the constructor's contract: validation
/// decides every attribute the instance holds, as pydantic's does (it assigns
/// `__dict__` wholesale too), so attributes set on the instance before this
/// call are not carried over.
fn installInstanceDict(model_self: *c.PyObject, ms: *const CompiledModelSpecs) ?*c.PyObject {
    // bounded: n_fields is the number of fields one class statement declares,
    // fixed when its specs were compiled; the cast refuses rather than wraps.
    const presize = std.math.cast(c.Py_ssize_t, ms.n_fields + 3) orelse {
        c.PyErr_SetString(c.PyExc_OverflowError, "model has too many fields");
        return null;
    };
    const fresh = py._PyDict_NewPresized(presize) orelse return null;
    if (c.PyObject_GenericSetDict(model_self, fresh, null) != 0) {
        c.Py_DECREF(fresh);
        return null;
    }
    return fresh;
}

pub fn py_init_model_full(_: ?*c.PyObject, args: [*c]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (nargs != 4) {
        c.PyErr_SetString(c.PyExc_TypeError, "init_model_full requires 4 arguments");
        return null;
    }

    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const model_self = args[0] orelse {
        c.PyErr_SetString(c.PyExc_TypeError, "self is NULL");
        return null;
    };
    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const kwargs = args[1] orelse {
        c.PyErr_SetString(c.PyExc_TypeError, "kwargs is NULL");
        return null;
    };
    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const capsule = args[2] orelse {
        c.PyErr_SetString(c.PyExc_TypeError, "capsule is NULL");
        return null;
    };
    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const extra_mode_obj = args[3] orelse {
        c.PyErr_SetString(c.PyExc_TypeError, "extra_mode is NULL");
        return null;
    };

    if (c.PyDict_Check(kwargs) == 0) {
        c.PyErr_SetString(c.PyExc_TypeError, "kwargs must be a dict");
        return null;
    }

    // checked: the extra_mode argument is one of three small enumerated values the Python side
    // passes, validated by the branch above this; a value outside that set is refused there
    // before the cast.
    const extra_mode: i32 = @intCast(c.PyLong_AsLong(extra_mode_obj));

    const ms_ptr = c.PyCapsule_GetPointer(capsule, "hyperdjango.compiled_specs") orelse return null;
    const ms: *CompiledModelSpecs = @ptrCast(@alignCast(ms_ptr));

    const obj_dict = installInstanceDict(model_self, ms) orelse return null;
    defer c.Py_DECREF(obj_dict);

    // Multi-word "field seen" bitset — tracks fields ≥64 (a plain u64 could not).
    const bitset_words = std.heap.c_allocator.alloc(u64, @max(1, bitsetWordCount(ms.n_fields))) catch {
        _ = c.PyErr_NoMemory();
        return null;
    };
    defer std.heap.c_allocator.free(bitset_words);
    @memset(bitset_words, 0);

    var errors: ?*c.PyObject = null;
    var found_count: c.Py_ssize_t = 0;
    const kwargs_size = c.PyDict_Size(kwargs);

    var i: usize = 0;
    while (i < ms.n_fields) : (i += 1) {
        const fs = &ms.specs[i];

        // --- Extract value from kwargs ---
        // As NEW references: `model_validate(d)` hands the CALLER's dict
        // straight to this call, and another thread may write it while the
        // value is validated (which runs Python: a coercer, a nested model).
        // A str key's hash is cached on the object, so the lookup that
        // computes it costs what the known-hash borrowed read did.
        var value: ?*c.PyObject = null;
        if (!isNone(fs.alias_obj)) {
            value = py.dictGetRef(kwargs, fs.alias_obj) catch {
                if (errors) |e| c.Py_DECREF(e);
                return null;
            };
        }
        if (value == null) {
            value = py.dictGetRef(kwargs, fs.name_obj) catch {
                if (errors) |e| c.Py_DECREF(e);
                return null;
            };
        }

        if (value == null) {
            if (!fs.required) {
                if (fs.default_factory) |factory| {
                    // Called per instance, which is the whole reason a factory
                    // exists: a list/dict/set produced once would be shared by
                    // every instance of the class.
                    const made = c.PyObject_CallNoArgs(factory) orelse {
                        // The factory raising is a program error, not a value
                        // being rejected, so it propagates as itself rather
                        // than becoming a validation message.
                        if (errors) |e| c.Py_DECREF(e);
                        return null;
                    };
                    _ = c.PyDict_SetItem(obj_dict, fs.name_obj, made);
                    c.Py_DECREF(made);
                } else {
                    _ = c.PyDict_SetItem(obj_dict, fs.name_obj, fs.default_val);
                }
                continue;
            }
            appendErrorStr(&errors, fs.name_obj, "Field required");
            continue;
        }

        found_count += 1;
        bitsetSet(bitset_words, i);

        // --- Type checking + validation ---
        // validateField consumes the reference the lookup took.
        const validated = validateField(fs, value.?, &errors);
        if (validated) |v| {
            _ = c.PyDict_SetItem(obj_dict, fs.name_obj, v);
            c.Py_DECREF(v);
        }
        // if null, error was already appended
    }

    // --- Handle extra fields ---
    var extra_data: ?*c.PyObject = null;
    if (extra_mode != 0 and found_count < kwargs_size) {
        // The caller's dict again, walked while each key is compared by
        // `__eq__` (Python): under its critical section, each key and value
        // held for its step.
        var items = py.DictItems.init(kwargs);
        items.begin();
        defer items.end();
        while (items.next()) |item| {
            const key = item.key;
            const val = item.value;
            var is_known = false;
            var j: usize = 0;
            while (j < ms.n_fields) : (j += 1) {
                const fs = &ms.specs[j];
                if (c.PyObject_RichCompareBool(key, fs.name_obj, c.Py_EQ) == 1) {
                    is_known = true;
                    break;
                }
                if (!isNone(fs.alias_obj) and c.PyObject_RichCompareBool(key, fs.alias_obj, c.Py_EQ) == 1) {
                    is_known = true;
                    break;
                }
            }
            if (!is_known) {
                if (extra_mode == 1) { // forbid
                    appendErrorStr(&errors, key, "Extra inputs are not permitted");
                } else if (extra_mode == 2) { // allow
                    if (extra_data == null) {
                        extra_data = c.PyDict_New();
                    }
                    if (extra_data) |ed| {
                        _ = c.PyDict_SetItem(ed, key, val);
                    }
                }
            }
        }
    }

    // --- Set pydantic internal attributes ---

    // Build fields_set from bitmask
    const fields_set = c.PySet_New(null) orelse {
        if (extra_data) |ed| c.Py_DECREF(ed);
        if (errors) |e| c.Py_DECREF(e);
        return null;
    };
    {
        var j: usize = 0;
        while (j < ms.n_fields) : (j += 1) {
            if (bitsetIsSet(bitset_words, j)) {
                _ = c.PySet_Add(fields_set, ms.specs[j].name_obj);
            }
        }
    }

    _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_fields_set__), fields_set);
    c.Py_DECREF(fields_set);

    if (extra_data) |ed| {
        _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_extra__), ed);
        c.Py_DECREF(ed);
    } else {
        _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_extra__), pyNone());
    }
    _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_private__), pyNone());

    // Return errors or None
    if (errors) |e| {
        if (c.PyList_Size(e) > 0) return e;
        c.Py_DECREF(e);
    }
    return py.pyNone();
}

// ── Per-field validation (called from init_model_full loop) ──────────────────
// Returns validated (possibly transformed) value, or null on error (error appended to errors list)

pub fn validateField(fs: *const CompiledFieldSpec, result_in: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    var result = result_in;

    // An Optional field returns None untouched, before any check runs. This
    // mirrors the Python `optional_validator`, which returns None without ever
    // reaching the inner validator — a type check, a bound or a length applied
    // to None would reject a value the annotation explicitly permits.
    if (fs.nullable and isNone(result)) return result;

    // --- TYPE CHECKING ---
    switch (fs.type_code) {
        1 => { // int
            if (fs.strict) {
                if (c.PyLong_CheckExact(result) == 0 or c.PyBool_Check(result) != 0) {
                    const tname = py.typeShortNameZ(result);
                    c.Py_DECREF(result);
                    const msg = c.PyUnicode_FromFormat(
                        "Expected exactly int, got %s",
                        tname,
                    );
                    if (msg) |m| appendError(errors, fs.name_obj, m);
                    return null;
                }
            } else {
                if (c.PyBool_Check(result) != 0) {
                    c.Py_DECREF(result);
                    const msg = c.PyUnicode_FromFormat("Expected int, got bool");
                    if (msg) |m| appendError(errors, fs.name_obj, m);
                    return null;
                }
                if (c.PyLong_Check(result) == 0) {
                    if (c.PyFloat_Check(result) != 0) {
                        // Reject fractional / non-finite floats for int fields
                        // instead of silently truncating (1.5 -> 1). Whole-valued
                        // floats such as 5.0 -> 5 are still accepted.
                        const dval = c.PyFloat_AsDouble(result);
                        if (!std.math.isFinite(dval) or dval != std.math.floor(dval)) {
                            c.Py_DECREF(result);
                            const msg = c.PyUnicode_FromFormat("Expected int, got float with fractional part");
                            if (msg) |m| appendError(errors, fs.name_obj, m);
                            return null;
                        }
                        const new_val = c.PyNumber_Long(result);
                        if (new_val == null) {
                            c.PyErr_Clear();
                            c.Py_DECREF(result);
                            const msg = c.PyUnicode_FromFormat("Cannot convert float to int");
                            if (msg) |m| appendError(errors, fs.name_obj, m);
                            return null;
                        }
                        c.Py_DECREF(result);
                        result = new_val.?;
                    } else {
                        const tname = py.typeShortNameZ(result);
                        c.Py_DECREF(result);
                        const msg = c.PyUnicode_FromFormat(
                            "Expected int, got %s",
                            tname,
                        );
                        if (msg) |m| appendError(errors, fs.name_obj, m);
                        return null;
                    }
                }
            }
        },
        2 => { // float
            if (fs.strict) {
                if (c.PyFloat_CheckExact(result) == 0) {
                    const tname = py.typeShortNameZ(result);
                    c.Py_DECREF(result);
                    const msg = c.PyUnicode_FromFormat(
                        "Expected exactly float, got %s",
                        tname,
                    );
                    if (msg) |m| appendError(errors, fs.name_obj, m);
                    return null;
                }
            } else {
                if (c.PyBool_Check(result) != 0) {
                    c.Py_DECREF(result);
                    const msg = c.PyUnicode_FromFormat("Expected float, got bool");
                    if (msg) |m| appendError(errors, fs.name_obj, m);
                    return null;
                }
                if (c.PyFloat_Check(result) == 0) {
                    if (c.PyLong_Check(result) != 0) {
                        const new_val = c.PyNumber_Float(result);
                        if (new_val == null) {
                            c.PyErr_Clear();
                            c.Py_DECREF(result);
                            const msg = c.PyUnicode_FromFormat("Cannot convert int to float");
                            if (msg) |m| appendError(errors, fs.name_obj, m);
                            return null;
                        }
                        c.Py_DECREF(result);
                        result = new_val.?;
                    } else {
                        const tname = py.typeShortNameZ(result);
                        c.Py_DECREF(result);
                        const msg = c.PyUnicode_FromFormat(
                            "Expected float, got %s",
                            tname,
                        );
                        if (msg) |m| appendError(errors, fs.name_obj, m);
                        return null;
                    }
                }
            }
        },
        3 => { // str
            // Strict is exact-type, as the Python validator's
            // `type(value) is str` is: a str subclass — a StrEnum member
            // among them — is refused, not kept as itself.
            const is_str = if (fs.strict) c.PyUnicode_CheckExact(result) != 0 else c.PyUnicode_Check(result) != 0;
            if (!is_str) {
                const tname = py.typeShortNameZ(result);
                c.Py_DECREF(result);
                const msg = if (fs.strict)
                    c.PyUnicode_FromFormat("Expected exactly str, got %s", tname)
                else
                    c.PyUnicode_FromFormat(
                        "Expected str, got %s",
                        tname,
                    );
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
        },
        4 => { // bool
            // bool cannot be subclassed, so the check is exact either way; a
            // strict field words the refusal as the Python strict check does.
            if (c.PyBool_Check(result) == 0) {
                const tname = py.typeShortNameZ(result);
                c.Py_DECREF(result);
                const msg = if (fs.strict)
                    c.PyUnicode_FromFormat("Expected exactly bool, got %s", tname)
                else
                    c.PyUnicode_FromFormat(
                        "Expected bool, got %s",
                        tname,
                    );
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
        },
        5 => { // bytes
            // Lax: a str is its UTF-8 encoding — the form a bytes field's JSON
            // text holds, so a dumped value reads back as itself. A lone
            // surrogate has no UTF-8 encoding and is refused.
            if (!fs.strict and c.PyUnicode_Check(result) != 0) {
                const encoded = c.PyUnicode_AsUTF8String(result) orelse {
                    c.PyErr_Clear();
                    c.Py_DECREF(result);
                    appendErrorStr(errors, fs.name_obj, "Expected bytes, got a str with no UTF-8 encoding");
                    return null;
                };
                c.Py_DECREF(result);
                result = encoded;
            }
            // Strict is exact-type, as the Python validator's
            // `type(value) is bytes` is: a bytes subclass is refused.
            const is_bytes = if (fs.strict) c.PyBytes_CheckExact(result) != 0 else c.PyBytes_Check(result) != 0;
            if (!is_bytes) {
                const tname = py.typeShortNameZ(result);
                c.Py_DECREF(result);
                const msg = if (fs.strict)
                    c.PyUnicode_FromFormat("Expected exactly bytes, got %s", tname)
                else
                    c.PyUnicode_FromFormat(
                        "Expected bytes, got %s",
                        tname,
                    );
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
        },
        6 => { // nested model
            return validateNestedModel(fs, result, errors);
        },
        7 => { // list of models
            return validateListOfModels(fs, result, errors);
        },
        8 => { // union of model types
            return validateUnionOfModels(fs, result, errors);
        },
        TYPE_CODE_ENUM => {
            return validateEnum(fs, result, errors);
        },
        TYPE_CODE_COLLECTION_BASE...TYPE_CODE_COLLECTION_MAX => {
            // The container check, the item checks and the length constraints
            // are all in there — nothing below the switch applies to a
            // collection, so this returns rather than falling through.
            return validateCollection(fs, result, errors);
        },
        TYPE_CODE_DICT => {
            // Lax: a frozendict is a mapping, and the field declares a dict,
            // so it holds a new dict of the same items — the Python
            // validator's own rule. Strict names the container's own type and
            // refuses it below ("Expected exactly dict, got frozendict").
            if (!fs.strict and py.isFrozenDict(result)) {
                const as_dict = py.dictFromAnyDict(result);
                c.Py_DECREF(result);
                result = as_dict orelse {
                    c.PyErr_Clear();
                    appendErrorStr(errors, fs.name_obj, "a frozendict could not be read into a dict");
                    return null;
                };
            }
            const is_dict = if (fs.strict) c.PyDict_CheckExact(result) != 0 else c.PyDict_Check(result) != 0;
            if (!is_dict) {
                const tname = py.typeShortNameZ(result);
                c.Py_DECREF(result);
                const msg = if (fs.strict)
                    c.PyUnicode_FromFormat("Expected exactly dict, got %s", tname)
                else
                    c.PyUnicode_FromFormat("Expected dict, got %s", tname);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
        },
        TYPE_CODE_COERCED => {
            return validateCoerced(fs, result, errors);
        },
        else => {},
    }

    // --- STRING TRANSFORMS ---
    if (c.PyUnicode_Check(result) != 0) {
        if (fs.strip_ws) {
            const s = c.PyObject_CallMethodNoArgs(result, pynames.get(.strip));
            if (s == null) {
                // Clear the pending exception: the caller keeps validating other
                // fields after a null return, so a leftover error would corrupt a
                // later C-API call.
                c.PyErr_Clear();
                c.Py_DECREF(result);
                return null;
            }
            c.Py_DECREF(result);
            result = s.?;
        }
        if (fs.to_lower) {
            const s = c.PyObject_CallMethodNoArgs(result, pynames.get(.lower));
            if (s == null) {
                c.PyErr_Clear();
                c.Py_DECREF(result);
                return null;
            }
            c.Py_DECREF(result);
            result = s.?;
        }
        if (fs.to_upper) {
            const s = c.PyObject_CallMethodNoArgs(result, pynames.get(.upper));
            if (s == null) {
                c.PyErr_Clear();
                c.Py_DECREF(result);
                return null;
            }
            c.Py_DECREF(result);
            result = s.?;
        }
    }

    // --- TEXT CONTENT ---
    if (fs.type_code == TYPE_CODE_STR and c.PyUnicode_Check(result) != 0) {
        if (refuseText(fs, result, errors)) {
            c.Py_DECREF(result);
            return null;
        }
    }

    // --- NUMERIC CONSTRAINTS (inlined) ---
    if (c.PyLong_Check(result) != 0 and c.PyBool_Check(result) == 0) {
        const val = c.PyLong_AsLong(result);
        if (val == -1 and c.PyErr_Occurred() != null) {
            // The value overflows c_long. Clear the pending OverflowError so it
            // cannot corrupt the next C-API call, then apply the bounds BY SIGN.
            // A magnitude outside the c_long window is outside every c_long-sized
            // bound, so a positive value violates any declared lt/le and a
            // negative value violates any declared gt/ge. Treating it as
            // unconstrained would let a caller escape a declared range simply by
            // making the number big enough — Python ints are unbounded and a JSON
            // body can carry an arbitrarily long integer literal.
            c.PyErr_Clear();
            var sign: c_int = 0;
            // PyLong_Check already passed, so this cannot fail.
            _ = c.PyLong_GetSign(result, &sign);
            // The value is not formatted into the message: str() of a very large
            // int is itself expensive and can raise under the interpreter's
            // integer-to-string digit limit.
            if (sign < 0 and fs.has_gt) {
                const msg = c.PyUnicode_FromFormat("Value must be > %ld, got an integer below the 64-bit range", fs.gt_long);
                c.Py_DECREF(result);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            if (sign < 0 and fs.has_ge) {
                const msg = c.PyUnicode_FromFormat("Value must be >= %ld, got an integer below the 64-bit range", fs.ge_long);
                c.Py_DECREF(result);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            if (sign > 0 and fs.has_lt) {
                const msg = c.PyUnicode_FromFormat("Value must be < %ld, got an integer above the 64-bit range", fs.lt_long);
                c.Py_DECREF(result);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            if (sign > 0 and fs.has_le) {
                const msg = c.PyUnicode_FromFormat("Value must be <= %ld, got an integer above the 64-bit range", fs.le_long);
                c.Py_DECREF(result);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            // Divisibility cannot be decided on a value that does not fit, so
            // reject rather than let it through unchecked.
            if (fs.has_mul and fs.mul_long != 0) {
                const msg = c.PyUnicode_FromFormat("Value must be a multiple of %ld, got an integer outside the 64-bit range", fs.mul_long);
                c.Py_DECREF(result);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            // No numeric constraint declared: an unbounded int field keeps
            // accepting arbitrarily large values.
        } else {
            if (fs.has_gt and val <= fs.gt_long) {
                c.Py_DECREF(result);
                const msg = c.PyUnicode_FromFormat("Value must be > %ld, got %ld", fs.gt_long, val);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            if (fs.has_ge and val < fs.ge_long) {
                c.Py_DECREF(result);
                const msg = c.PyUnicode_FromFormat("Value must be >= %ld, got %ld", fs.ge_long, val);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            if (fs.has_lt and val >= fs.lt_long) {
                c.Py_DECREF(result);
                const msg = c.PyUnicode_FromFormat("Value must be < %ld, got %ld", fs.lt_long, val);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            if (fs.has_le and val > fs.le_long) {
                c.Py_DECREF(result);
                const msg = c.PyUnicode_FromFormat("Value must be <= %ld, got %ld", fs.le_long, val);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
            // Defense in depth: Python-side MultipleOf rejects 0 at construction,
            // but guard here too — @mod(x, 0) is undefined in ReleaseFast and panics in Debug.
            if (fs.has_mul and fs.mul_long != 0 and @mod(val, fs.mul_long) != 0) {
                c.Py_DECREF(result);
                const msg = c.PyUnicode_FromFormat("Value must be a multiple of %ld, got %ld", fs.mul_long, val);
                if (msg) |m| appendError(errors, fs.name_obj, m);
                return null;
            }
        }
    } else if (c.PyFloat_Check(result) != 0) {
        const val = c.PyFloat_AsDouble(result);
        if (!fs.allow_inf_nan and !std.math.isFinite(val)) {
            c.Py_DECREF(result);
            const msg = c.PyUnicode_FromFormat("Value must be finite");
            if (msg) |m| appendError(errors, fs.name_obj, m);
            return null;
        }
        var failed: i32 = 0;
        if (fs.has_gt and val <= fs.gt_dbl) failed = 1;
        if (failed == 0 and fs.has_ge and val < fs.ge_dbl) failed = 2;
        if (failed == 0 and fs.has_lt and val >= fs.lt_dbl) failed = 3;
        if (failed == 0 and fs.has_le and val > fs.le_dbl) failed = 4;
        if (failed == 0 and fs.has_mul and fs.mul_dbl != 0.0) {
            const remainder = @mod(val, fs.mul_dbl);
            if (remainder != 0.0 and @abs(remainder) > 1e-9) failed = 5;
        }
        if (failed != 0) {
            c.Py_DECREF(result);
            // Format error using Zig fmt — each branch is comptime-known
            // bounded: one constraint message with two numbers in it; every bufPrint below
            // refuses rather than writing a partial message, and falls back to the fixed
            // "Validation failed".
            var buf: [256]u8 = undefined;
            const formatted: []const u8 = switch (failed) {
                // bounded: a comptime format and two f64s; bufPrint refuses rather than
                // overruns, and the fallback is the literal on the same line.
                1 => std.mem.print(&buf, "Value must be > {d}, got {d}", .{ fs.gt_dbl, val }) catch "Validation failed",
                // bounded: a comptime format and two f64s; bufPrint refuses rather than
                // overruns, and the fallback is the literal on the same line.
                2 => std.mem.print(&buf, "Value must be >= {d}, got {d}", .{ fs.ge_dbl, val }) catch "Validation failed",
                // bounded: a comptime format and two f64s; bufPrint refuses rather than
                // overruns, and the fallback is the literal on the same line.
                3 => std.mem.print(&buf, "Value must be < {d}, got {d}", .{ fs.lt_dbl, val }) catch "Validation failed",
                // bounded: a comptime format and two f64s; bufPrint refuses rather than
                // overruns, and the fallback is the literal on the same line.
                4 => std.mem.print(&buf, "Value must be <= {d}, got {d}", .{ fs.le_dbl, val }) catch "Validation failed",
                // bounded: a comptime format and two f64s; bufPrint refuses rather than
                // overruns, and the fallback is the literal on the same line.
                5 => std.mem.print(&buf, "Value must be a multiple of {d}, got {d}", .{ fs.mul_dbl, val }) catch "Validation failed",
                else => "Validation failed",
            };
            const msg = c.PyUnicode_FromStringAndSize(formatted.ptr, @intCast(formatted.len));
            if (msg) |m| appendError(errors, fs.name_obj, m);
            return null;
        }
    }

    // --- LENGTH CONSTRAINTS ---
    if (fs.has_minl or fs.has_maxl) {
        const length = c.PyObject_Length(result);
        if (length == -1 and c.PyErr_Occurred() != null) {
            c.Py_DECREF(result);
            c.PyErr_Clear();
            return null;
        }
        if (fs.has_minl and length < fs.min_len) {
            c.Py_DECREF(result);
            const msg = c.PyUnicode_FromFormat("Length must be >= %zd, got %zd", fs.min_len, length);
            if (msg) |m| appendError(errors, fs.name_obj, m);
            return null;
        }
        if (fs.has_maxl and length > fs.max_len) {
            c.Py_DECREF(result);
            const msg = c.PyUnicode_FromFormat("Length must be <= %zd, got %zd", fs.max_len, length);
            if (msg) |m| appendError(errors, fs.name_obj, m);
            return null;
        }
    }

    // --- FORMAT VALIDATION ---
    if (fs.format_code > 0 and c.PyUnicode_Check(result) != 0) {
        const str_val = c.PyUnicode_AsUTF8(result);
        if (str_val == null) {
            // Surrogate/non-UTF8 str — clear the pending exception so it can't
            // corrupt the caller's next field validation.
            c.PyErr_Clear();
            c.Py_DECREF(result);
            return null;
        }
        const fc = checkFormat(fs.format_code, str_val);
        if (!fc.valid) {
            c.Py_DECREF(result);
            const msg = c.PyUnicode_FromFormat("Invalid %s format", fc.name);
            if (msg) |m| appendError(errors, fs.name_obj, m);
            return null;
        }
    }

    return result;
}

// ── Text content ─────────────────────────────────────────────────────────────

/// Type code of a `str` field.
pub const TYPE_CODE_STR: i32 = 3;

// What a str field refuses is defined once, for every native checker of text.
const firstRefusedControl = text_refusal.firstRefusedControl;

/// Refuse a str value holding a character no text column can hold faithfully.
/// Returns true (with the error appended) when the value is refused.
///
/// The UTF-8 form is the one every writer of the value — the database driver,
/// the JSON writer — asks CPython for, and CPython caches it on the string, so
/// reading it here is paid once per string, not once per reader. A str with a
/// lone surrogate has no UTF-8 form at all; that is the refusal, not an error
/// to propagate.
fn refuseText(fs: *const CompiledFieldSpec, value: *c.PyObject, errors: *?*c.PyObject) bool {
    return refuseTextAt(fs, value, errors, null);
}

/// `refuseText` for a scalar str (`item` null) or for item `item` of a
/// `list[str]` / `set[str]` / `frozenset[str]`, whose message carries the
/// index the way the Python item loop's does (`Item 2: String contains ...`).
fn refuseTextAt(fs: *const CompiledFieldSpec, value: *c.PyObject, errors: *?*c.PyObject, item: ?c.Py_ssize_t) bool {
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(value, &len);
    if (ptr == null) {
        c.PyErr_Clear();
        const surrogate = "String contains a lone surrogate, which is not valid Unicode text";
        if (item) |index| {
            const msg = c.PyUnicode_FromFormat("Item %zd: %s", index, @as([*:0]const u8, surrogate));
            if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
        } else {
            appendErrorStr(errors, fs.name_obj, surrogate);
        }
        return true;
    }
    // checked: ptr and len came together from PyUnicode_AsUTF8AndSize, which
    // returns a buffer covering exactly the length it reports; the null case
    // returned above, and a Py_ssize_t length it reports is non-negative.
    const bytes = ptr[0..@intCast(len)];
    if (firstRefusedControl(bytes, fs.allow_controls)) |b| {
        // Every refused byte is below 0x20, so the code point is U+00 and two
        // hex digits, written here rather than trusting a width flag.
        const hex = "0123456789ABCDEF";
        const msg = if (item) |index| c.PyUnicode_FromFormat(
            "Item %zd: String contains control character U+00%c%c",
            index,
            @as(c_int, hex[b >> 4]),
            @as(c_int, hex[b & 0x0f]),
        ) else c.PyUnicode_FromFormat(
            "String contains control character U+00%c%c",
            @as(c_int, hex[b >> 4]),
            @as(c_int, hex[b & 0x0f]),
        );
        if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
        return true;
    }
    return false;
}

test "firstRefusedControl refuses C0 except TAB LF CR, and NUL even when controls are allowed" {
    try std.testing.expect(firstRefusedControl("plain text", false) == null);
    try std.testing.expect(firstRefusedControl("tab\tlf\ncr\r", false) == null);
    try std.testing.expectEqual(@as(?u8, 0), firstRefusedControl("a\x00b", false));
    try std.testing.expectEqual(@as(?u8, 0x1b), firstRefusedControl("0123456789abcdef\x1b", false));
    try std.testing.expectEqual(@as(?u8, 0x07), firstRefusedControl("0123456789abcd\x07f0123", false));
    try std.testing.expect(firstRefusedControl("bell\x07", true) == null);
    try std.testing.expectEqual(@as(?u8, 0), firstRefusedControl("0123456789abcdef0\x00", true));
}

// ── Enum coercion ────────────────────────────────────────────────────────────

/// Turn a raw scalar into a member of the field's enum class.
///
/// A text or integer column arrives as a str or an int, and a field annotated
/// with an enum has to hold the member, or an equality check against a member
/// is silently false. Calling the class is how an enum looks a value up, and it
/// returns the member unchanged when handed one — the instance check before it
/// is a shortcut, not a different answer. Coercion is the whole of the check:
/// no bound or length below could be applied to a member, which is why this
/// returns rather than falling through.
fn validateEnum(fs: *const CompiledFieldSpec, result: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    // compile_model_specs refuses a type_code 9 spec without one.
    const enum_type = fs.enum_type.?;

    const is_member = c.PyObject_IsInstance(result, enum_type);
    if (is_member < 0) {
        // A metaclass __instancecheck__ that raises leaves the call below to
        // decide; the pending exception must not outlive this frame.
        c.PyErr_Clear();
    } else if (is_member == 1) {
        return result;
    }

    const coerced = c.PyObject_CallOneArg(enum_type, result);
    if (coerced) |cv| {
        c.Py_DECREF(result);
        return cv;
    }

    // Enum lookup raises ValueError for an unknown value and TypeError for one
    // it cannot even hash; both are the same answer to the caller, and the
    // message matches what the Python validator reports for this field.
    c.PyErr_Clear();
    const type_name = c.PyObject_GetAttr(enum_type, pynames.get(.__name__));
    const msg = if (type_name) |tn|
        c.PyUnicode_FromFormat("Invalid %U value: %R", tn, result)
    else
        c.PyUnicode_FromFormat("Invalid enum value: %R", result);
    if (type_name) |tn| c.Py_DECREF(tn);
    c.Py_DECREF(result);
    if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
    return null;
}

// ── Coerced scalar validation ────────────────────────────────────────────────

/// A value of exactly the declared class is returned as is — one pointer
/// compare, which answers for every datetime the clock or the database hands
/// a timestamp field. Anything else goes to the field's coercer, the callable
/// the Python validator calls for the same field, which returns the value the
/// field holds or raises. A raise is the refusal: its message becomes the
/// field's error, exactly the text the Python validator reports.
fn validateCoerced(fs: *const CompiledFieldSpec, result: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    if (fs.coerce_exact_type) |exact| {
        if (@as(*c.PyObject, @ptrCast(c.Py_TYPE(result))) == exact) return result;
    }
    // compile_model_specs refuses a type_code 16 spec without one.
    const coercer = fs.coercer.?;
    const coerced = c.PyObject_CallOneArg(coercer, result);
    if (coerced) |cv| {
        c.Py_DECREF(result);
        return cv;
    }
    const raised = c.PyErr_GetRaisedException();
    c.Py_DECREF(result);
    // A container coercer reports a nested model element's own failures as a
    // `ValidationErrors` whose fields are paths inside the container
    // ("k.email", "0.email"); each is named under this field, the path the
    // Python validator reports for the same value.
    if (raised) |exc| {
        if (appendNestedErrorList(errors, fs.name_obj, null, exc)) {
            c.Py_DECREF(exc);
            return null;
        }
    }
    const msg = if (raised) |exc| c.PyObject_Str(exc) else null;
    if (raised) |exc| c.Py_DECREF(exc);
    if (msg) |m| {
        appendError(errors, fs.name_obj, m);
    } else {
        c.PyErr_Clear();
        appendErrorStr(errors, fs.name_obj, "Invalid value");
    }
    return null;
}

// ── Homogeneous collection validation ────────────────────────────────────────

/// Does `item` satisfy the item type this collection was declared with, and
/// what does the field hold in its place?
///
/// `.keep` and `.replace` are separate answers because only a float item is
/// converted: `list[float]` accepts an int and holds a float, the way the
/// Python item loop's `float(item)` does. An int, str or bool item is stored
/// exactly as it arrived.
const ItemCheck = union(enum) {
    keep,
    replace: *c.PyObject,
    /// The type name to name in the error, borrowed from the item's type.
    wrong: [*c]const u8,
};

fn checkItem(item_code: i32, item: *c.PyObject) ItemCheck {
    return switch (item_code) {
        // int: a bool is not one. Unlike a scalar int field, a float item is
        // NOT converted — the Python item loop rejects it outright, and a
        // collection that silently truncated its items would be a different
        // contract from the one the annotation states.
        1 => if (c.PyLong_Check(item) != 0 and c.PyBool_Check(item) == 0)
            .keep
        else
            .{ .wrong = py.typeShortNameZ(item) },
        // float: a bool is refused before the int branch can accept it, then
        // an int or a float is passed through `float()` exactly as the Python
        // loop does — which returns an exact float unchanged and converts
        // everything else.
        2 => blk: {
            if (c.PyBool_Check(item) != 0) break :blk .{ .wrong = py.typeShortNameZ(item) };
            if (c.PyFloat_Check(item) == 0 and c.PyLong_Check(item) == 0) {
                break :blk .{ .wrong = py.typeShortNameZ(item) };
            }
            const converted = c.PyNumber_Float(item) orelse {
                c.PyErr_Clear();
                break :blk .{ .wrong = py.typeShortNameZ(item) };
            };
            break :blk .{ .replace = converted };
        },
        3 => if (c.PyUnicode_Check(item) != 0)
            .keep
        else
            .{ .wrong = py.typeShortNameZ(item) },
        4 => if (c.PyBool_Check(item) != 0)
            .keep
        else
            .{ .wrong = py.typeShortNameZ(item) },
        // Item code 0: a bare `list` / `set` / `frozenset` states no item type,
        // so there is nothing to check.
        else => .keep,
    };
}

/// The name the error message uses for an item type code.
fn itemTypeName(item_code: i32) [*:0]const u8 {
    return switch (item_code) {
        1 => "int",
        2 => "float",
        3 => "str",
        4 => "bool",
        else => "object",
    };
}

/// Does `value` belong to the container this field was declared with?
///
/// The checks are the C-level spelling of `isinstance(value, list)` and
/// friends, which is what the Python validator applies — so a list subclass is
/// accepted as a list. A set or frozenset field also reads a list, a tuple or
/// the other kind of set as the elements it holds: a set's JSON form is an
/// array, which arrives as a list, and a field that refused it could not read
/// back its own dump. `isExactContainer` says whether the value already IS the
/// declared container, the one case a bare annotation hands back unrebuilt.
fn matchesContainer(kind: ContainerKind, value: *c.PyObject) bool {
    return switch (kind) {
        .list => c.PyList_Check(value) != 0,
        .set, .frozenset => c.PyAnySet_Check(value) or c.PyList_Check(value) != 0 or c.PyTuple_Check(value) != 0,
    };
}

fn isExactContainer(kind: ContainerKind, value: *c.PyObject) bool {
    return switch (kind) {
        .list => c.PyList_Check(value) != 0,
        .set => c.PySet_Check(value),
        .frozenset => c.PyFrozenSet_Check(value),
    };
}

/// Validate a `list[T]` / `set[T]` / `frozenset[T]` field and its items.
///
/// This is the whole of the field's checking, which is why it returns rather
/// than falling through: the numeric bounds and string transforms below the
/// switch have nothing to apply to a collection, and the length constraints —
/// which DO apply, and mean element count — are applied here instead.
///
/// The result is always a NEW container, even when no item changed. That is
/// what the Python item loop does (it builds `validated_items` and rebuilds
/// from it), and it is the safer answer besides: the model does not end up
/// aliasing a mutable object the caller still holds.
///
/// An item-level failure names the same field and carries the same message and
/// index the Python loop produces — `Item 2: Expected int, got str` — because
/// the index is the only thing that tells a caller which element to fix.
fn validateCollection(fs: *const CompiledFieldSpec, result: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    // compile_model_specs refuses a collection spec without a container class.
    const kind = fs.container_kind.?;
    const item_code = fs.type_code - TYPE_CODE_COLLECTION_BASE;

    if (!matchesContainer(kind, result)) {
        const tname = py.typeShortNameZ(result);
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat(
            "Expected %s, got %s",
            kind.displayName(),
            tname,
        );
        if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
        return null;
    }

    // Items are collected into a list whatever the container is: a list is the
    // answer for a list field, and the argument PySet_New/PyFrozenSet_New want
    // for the other two.
    const size = c.PyObject_Length(result);
    if (size < 0) {
        c.PyErr_Clear();
        c.Py_DECREF(result);
        return null;
    }

    // The length constraints mean ELEMENT COUNT on a collection, and they are
    // checked before the items so an over-long input is rejected without
    // walking all of it.
    if (fs.has_minl and size < fs.min_len) {
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat("Length must be >= %zd, got %zd", fs.min_len, size);
        if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
        return null;
    }
    if (fs.has_maxl and size > fs.max_len) {
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat("Length must be <= %zd, got %zd", fs.max_len, size);
        if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
        return null;
    }

    // A bare `list` / `set` / `frozenset` states no item type, so there is
    // nothing to walk and nothing to rebuild — and the Python validator, whose
    // item loop runs only when the annotation named an item type, hands the
    // caller's own container straight back for this shape. Rebuilding here
    // would change what `model.field is the_list_I_passed` answers.
    if (item_code == 0 and isExactContainer(kind, result)) return result;

    const collected = c.PyList_New(size) orelse {
        c.PyErr_Clear();
        c.Py_DECREF(result);
        return null;
    };

    const iter = c.PyObject_GetIter(result) orelse {
        c.PyErr_Clear();
        c.Py_DECREF(collected);
        c.Py_DECREF(result);
        return null;
    };
    defer c.Py_DecRef(iter);

    var index: c.Py_ssize_t = 0;
    while (c.PyIter_Next(iter)) |item| {
        // The item is owned from here: either it is handed to the list (which
        // steals the reference) or it is released on the way out.
        if (index >= size) {
            // The container changed length under iteration, which only a
            // hostile subclass can do. Stop rather than write past the list.
            c.Py_DECREF(item);
            c.Py_DECREF(collected);
            c.Py_DECREF(result);
            const msg = c.PyUnicode_FromFormat("Collection changed size during validation");
            if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
            return null;
        }
        switch (checkItem(item_code, item)) {
            .keep => {
                // A str item is text in a text column and is refused what a
                // str field refuses (the field's allow_control_chars reaches
                // its items), as the Python item loop refuses it.
                if (item_code == TYPE_CODE_STR and refuseTextAt(fs, item, errors, index)) {
                    c.Py_DECREF(item);
                    c.Py_DECREF(collected);
                    c.Py_DECREF(result);
                    return null;
                }
                _ = c.PyList_SetItem(collected, index, item);
            },
            .replace => |converted| {
                c.Py_DECREF(item);
                _ = c.PyList_SetItem(collected, index, converted);
            },
            .wrong => |got| {
                const msg = c.PyUnicode_FromFormat(
                    "Item %zd: Expected %s, got %s",
                    index,
                    itemTypeName(item_code),
                    got,
                );
                c.Py_DECREF(item);
                c.Py_DECREF(collected);
                c.Py_DECREF(result);
                if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
                return null;
            },
        }
        index += 1;
    }
    if (c.PyErr_Occurred() != null) {
        c.PyErr_Clear();
        c.Py_DECREF(collected);
        c.Py_DECREF(result);
        return null;
    }
    if (index < size) {
        // Shorter than announced, same hostile-subclass case as above. The
        // tail slots of the list are NULL and must not escape.
        c.Py_DECREF(collected);
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat("Collection changed size during validation");
        if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
        return null;
    }

    c.Py_DECREF(result);
    switch (kind) {
        .list => return collected,
        .set, .frozenset => {
            defer c.Py_DecRef(collected);
            const rebuilt = if (kind == .set)
                c.PySet_New(collected)
            else
                c.PyFrozenSet_New(collected);
            if (rebuilt == null) {
                // An unhashable element, possible only when the value arrived
                // as a list or tuple: the same refusal the Python validator
                // makes, never a null with no error behind it.
                c.PyErr_Clear();
                const msg = c.PyUnicode_FromFormat("%s items must be hashable", kind.displayName());
                if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
            }
            return rebuilt;
        },
    }
}

// ── Nested model validation ──────────────────────────────────────────────────

fn validateNestedModel(fs: *const CompiledFieldSpec, result: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    const model_type = fs.nested_model_type orelse {
        c.Py_DECREF(result);
        return null;
    };

    // An instance of the model or of a subclass of it is taken as it is: it
    // was validated when it was built, and a subclass carries every field the
    // model declares. This is the Python validator's `isinstance` rule. The
    // subtype test reads the type's MRO directly (the model metaclass defines
    // no `__instancecheck__`), so an exact match is one compare and a
    // subclass costs no attribute lookup.
    if (c.PyType_IsSubtype(c.Py_TYPE(result), @ptrCast(@alignCast(model_type))) != 0) {
        return result;
    }

    // Dict (or frozendict) → create nested model
    if (py.isAnyDict(result)) {
        const nested_obj = constructFromMapping(model_type, result);
        c.Py_DECREF(result);
        if (nested_obj == null) {
            // Each of the nested model's failing fields is reported under
            // its dotted path ("inner.email").
            appendRaisedNested(errors, fs.name_obj, null);
            return null;
        }
        return nested_obj;
    }

    // Wrong type
    const expected_name = @as(*c.PyTypeObject, @ptrCast(@alignCast(model_type))).*.tp_name;
    const tname = py.typeShortNameZ(result);
    c.Py_DECREF(result);
    const msg = c.PyUnicode_FromFormat(
        "Expected %s or dict, got %s",
        expected_name,
        tname,
    );
    if (msg) |m| appendError(errors, fs.name_obj, m);
    return null;
}

// ── List-of-models validation ────────────────────────────────────────────────

fn validateListOfModels(fs: *const CompiledFieldSpec, result: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    if (c.PyList_Check(result) == 0) {
        const tname = py.typeShortNameZ(result);
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat("Expected list, got %s", tname);
        if (msg) |m| appendError(errors, fs.name_obj, m);
        return null;
    }

    // Length constraints
    const list_len = c.PyList_Size(result);
    if (fs.has_minl and list_len < fs.min_len) {
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat("Length must be >= %zd, got %zd", fs.min_len, list_len);
        if (msg) |m| appendError(errors, fs.name_obj, m);
        return null;
    }
    if (fs.has_maxl and list_len > fs.max_len) {
        c.Py_DECREF(result);
        const msg = c.PyUnicode_FromFormat("Length must be <= %zd, got %zd", fs.max_len, list_len);
        if (msg) |m| appendError(errors, fs.name_obj, m);
        return null;
    }

    // The list is the CALLER's (`model_validate(d)` passes the caller's dict,
    // and this is one of its values), so another thread — or the Python a
    // model constructor below runs — can change it while it is walked. Each
    // element is read as a strong reference under the list's lock, and a
    // list whose length moved under the walk is refused as the field's error;
    // the borrowed `.?` reads it replaced panicked past a shrunken end.
    //
    // Every element is a model instance or a mapping built into one. A
    // mapping the model refuses is reported by the dotted path of each field
    // it failed ("items.0.email"); an element that is neither is refused as
    // the Python item loop refuses it.
    const union_types = fs.union_types_tuple orelse return result;
    const n_types = c.PyTuple_Size(union_types);
    var has_dicts = false;
    var failed = false;
    var j: c.Py_ssize_t = 0;
    while (j < list_len) : (j += 1) {
        const item = listItemOrResized(result, j, fs, errors) orelse return null;
        defer c.Py_DECREF(item);
        if (py.isAnyDict(item)) {
            has_dicts = true;
            continue;
        }
        const is_model = c.PyObject_IsInstance(item, union_types);
        if (is_model == 1) continue;
        if (is_model < 0) c.PyErr_Clear();
        failed = true;
        const tname = py.typeShortNameZ(item);
        const msg = if (n_types == 1)
            c.PyUnicode_FromFormat(
                "Item %zd: Expected %s or dict, got %s",
                j,
                @as(*c.PyTypeObject, @ptrCast(@alignCast(c.PyTuple_GetItem(union_types, 0)))).*.tp_name,
                tname,
            )
        else
            c.PyUnicode_FromFormat("Item %zd: Expected a model or dict, got %s", j, tname);
        if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
    }

    // A list that GREW under the walk holds elements nothing checked.
    if (c.PyList_Size(result) != list_len) {
        c.Py_DECREF(result);
        appendErrorStr(errors, fs.name_obj, "List changed size during validation");
        return null;
    }

    if (!has_dicts) {
        if (failed) {
            c.Py_DECREF(result);
            return null;
        }
        return result;
    }

    // Coerce dict items
    const new_list = c.PyList_New(list_len) orelse {
        c.Py_DECREF(result);
        return null;
    };

    j = 0;
    while (j < list_len) : (j += 1) {
        const item = listItemOrResized(result, j, fs, errors) orelse {
            c.Py_DECREF(new_list);
            return null;
        };
        defer c.Py_DECREF(item);
        if (py.isAnyDict(item)) {
            // One model type: its refusal is reported field by field. Several:
            // each is tried in turn, and an element none of them takes is
            // refused as matching none.
            var coerced: ?*c.PyObject = null;
            if (n_types == 1) {
                coerced = constructFromMapping(c.PyTuple_GetItem(union_types, 0).?, item);
                if (coerced == null) appendRaisedNested(errors, fs.name_obj, j);
            } else {
                var t: c.Py_ssize_t = 0;
                while (t < n_types) : (t += 1) {
                    const model_type = c.PyTuple_GetItem(union_types, t);
                    coerced = constructFromMapping(model_type.?, item);
                    if (coerced != null) break;
                    c.PyErr_Clear();
                }
                if (coerced == null) {
                    const msg = c.PyUnicode_FromFormat("Item %zd: Value does not match any expected type", j);
                    if (msg) |m| appendError(errors, fs.name_obj, m) else c.PyErr_Clear();
                }
            }
            if (coerced) |co| {
                _ = c.PyList_SetItem(new_list, j, co); // steals ref
            } else {
                failed = true;
                c.Py_INCREF(item);
                _ = c.PyList_SetItem(new_list, j, item);
            }
        } else {
            c.Py_INCREF(item);
            _ = c.PyList_SetItem(new_list, j, item);
        }
    }

    if (c.PyList_Size(result) != list_len) {
        c.Py_DECREF(new_list);
        c.Py_DECREF(result);
        appendErrorStr(errors, fs.name_obj, "List changed size during validation");
        return null;
    }
    c.Py_DECREF(result);
    if (failed) {
        c.Py_DECREF(new_list);
        return null;
    }
    return new_list;
}

/// `list[j]` as a strong reference for `validateListOfModels`, or null when
/// the list no longer reaches `j` — it shrank while it was walked — after
/// releasing `list` (the field value the caller handed over) and reporting
/// the change as the field's error.
fn listItemOrResized(list: *c.PyObject, j: c.Py_ssize_t, fs: *const CompiledFieldSpec, errors: *?*c.PyObject) ?*c.PyObject {
    return py.listGetRef(list, j) catch {
        c.PyErr_Clear();
        c.Py_DECREF(list);
        appendErrorStr(errors, fs.name_obj, "List changed size during validation");
        return null;
    };
}

// ── Union-of-models validation ───────────────────────────────────────────────

fn validateUnionOfModels(fs: *const CompiledFieldSpec, result: *c.PyObject, errors: *?*c.PyObject) ?*c.PyObject {
    const union_types = fs.union_types_tuple orelse {
        c.Py_DECREF(result);
        return null;
    };

    // Check if already an instance of any union type
    if (c.PyObject_IsInstance(result, union_types) == 1) {
        return result;
    }

    // Try dict coercion
    if (py.isAnyDict(result)) {
        const n_types = c.PyTuple_Size(union_types);
        var t: c.Py_ssize_t = 0;
        while (t < n_types) : (t += 1) {
            const model_type = c.PyTuple_GetItem(union_types, t);
            const coerced = constructFromMapping(model_type.?, result);
            if (coerced) |co| {
                c.Py_DECREF(result);
                return co;
            }
            c.PyErr_Clear();
        }
    }

    c.Py_DECREF(result);
    const msg = c.PyUnicode_FromFormat("Value does not match any expected type");
    if (msg) |m| appendError(errors, fs.name_obj, m);
    return null;
}

// ── validate_field ───────────────────────────────────────────────────────────
// Per-field validation: validate_field(value, field_name, constraints_tuple)
// constraints_tuple: (type_code, strict, gt, ge, lt, le, multiple_of,
//                     min_len, max_len, allow_inf_nan, format_code,
//                     strip_ws, to_lower, to_upper)
// Returns: validated (possibly transformed) value
// Raises: ValueError on validation failure

pub fn py_validate_field(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var value: ?*c.PyObject = null;
    var field_name_obj: ?*c.PyObject = null;
    var constraints: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OOO!", &value, &field_name_obj, &c.PyTuple_Type, &constraints) == 0)
        return null;

    const val = value.?;
    const cons = constraints.?;
    const fname = field_name_obj.?;

    // Every slot is read by index below; a short tuple would index past the end.
    if (c.PyTuple_Size(cons) < CONSTRAINT_SLOTS) {
        _ = c.PyErr_Format(
            c.PyExc_ValueError,
            "%S: constraints must be a tuple of at least %d values",
            fname,
            @as(c_int, CONSTRAINT_SLOTS),
        );
        return null;
    }

    // Parse constraints tuple
    var fs: CompiledFieldSpec = undefined;
    fs.name_obj = fname;
    fs.name_hash = 0;
    fs.alias_obj = pyNone();
    fs.required = true;
    fs.default_val = pyNone();

    fs.type_code = @intCast(c.PyLong_AsLong(c.PyTuple_GetItem(cons, 0)));
    fs.strict = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 1)) != 0;

    const gt = c.PyTuple_GetItem(cons, 2).?;
    const ge = c.PyTuple_GetItem(cons, 3).?;
    const lt = c.PyTuple_GetItem(cons, 4).?;
    const le = c.PyTuple_GetItem(cons, 5).?;
    const mul = c.PyTuple_GetItem(cons, 6).?;
    const minl = c.PyTuple_GetItem(cons, 7).?;
    const maxl = c.PyTuple_GetItem(cons, 8).?;

    if (readBounds(&fs, gt, ge, lt, le, mul, minl, maxl)) |bad| {
        _ = c.PyErr_Format(
            c.PyExc_ValueError,
            "%S: %s bound is outside the range the native validator can compare against",
            fname,
            bad,
        );
        return null;
    }

    fs.allow_inf_nan = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 9)) != 0;
    fs.format_code = @intCast(c.PyLong_AsLong(c.PyTuple_GetItem(cons, 10)));
    fs.strip_ws = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 11)) != 0;
    fs.to_lower = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 12)) != 0;
    fs.to_upper = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 13)) != 0;
    fs.nullable = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 14)) != 0;
    fs.allow_controls = c.PyLong_AsLong(c.PyTuple_GetItem(cons, 15)) != 0;
    fs.nested_model_type = null;
    fs.union_types_tuple = null;
    fs.enum_type = null;
    fs.container_kind = null;
    fs.coerce_exact_type = null;
    fs.coercer = null;
    fs.coerce_spells_keys = false;
    fs.default_factory = null;

    // A coerced field's coercer rides in a spec slot this entry point does not
    // have; without it every value would pass unchecked.
    if (fs.type_code == TYPE_CODE_COERCED) {
        _ = c.PyErr_Format(
            c.PyExc_ValueError,
            "%S: a coerced field cannot be validated through validate_field, which carries no coercer",
            fname,
        );
        return null;
    }

    // This entry point takes a row of numbers and nothing else, so it has no
    // place for the class an enum field would have to be coerced into. Say so
    // rather than pass the value through unchecked.
    if (fs.type_code == TYPE_CODE_ENUM) {
        _ = c.PyErr_Format(
            c.PyExc_ValueError,
            "%S: an enum field cannot be validated through validate_field, which carries no enum class",
            fname,
        );
        return null;
    }

    // Same for a collection: the container class rides in a spec slot this
    // entry point does not have, so there would be nothing to check the value
    // against.
    if (isCollectionCode(fs.type_code)) {
        _ = c.PyErr_Format(
            c.PyExc_ValueError,
            "%S: a collection field cannot be validated through validate_field, which carries no container class",
            fname,
        );
        return null;
    }

    // Validate using the same core function as init_model_full
    c.Py_INCREF(val);
    var errors: ?*c.PyObject = null;
    const result = validateField(&fs, val, &errors);

    if (result) |r| {
        // Success — clean up any empty error list
        if (errors) |e| c.Py_DECREF(e);
        return r;
    }

    // Validation failed — raise ValueError with the error message
    if (errors) |e| {
        if (c.PyList_Size(e) > 0) {
            // local: `e` is the error list this call's validateField built.
            const err_tuple = c.PyList_GetItem(e, 0);
            if (err_tuple) |et| {
                const err_msg = c.PyTuple_GetItem(et, 1); // borrowed
                if (err_msg) |em| {
                    c.PyErr_SetObject(c.PyExc_ValueError, em);
                }
            }
        }
        c.Py_DECREF(e);
    } else {
        c.PyErr_SetString(c.PyExc_ValueError, "Validation failed");
    }
    return null;
}

// ── dump_model_compiled ──────────────────────────────────────────────────────
// Ultra-fast model_dump using pre-compiled specs.
// dump_model_compiled(self, capsule) -> dict | None
//
// The python-mode `model_dump()` of a class whose compiled specs are its whole
// answer (`__dhi_native_dump_ok__` and no extras — the gate the caller
// applies). Each field value is what `BaseModel._dump_field_value` makes of it
// in python mode (`_python_form`): every model in it, at any depth, is its own
// `model_dump()`, and every container around one is rebuilt — a list as a
// new list, a dict as a new dict with the same keys, a tuple as a tuple, a set
// as a set and a frozenset as a frozenset — so the dump never shares a
// container with the model. A field the instance holds no value for is left
// out. A nested model's own dump is this walk again only on the terms the
// caller applied at the top (`nestedWalkAnswers`); any other nested model is
// dumped by its `model_dump()`, which keeps its computed fields and extras and
// withholds its `exclude=True` fields. Nesting past `DUMP_MAX_DEPTH` (a
// container holding itself among it) returns None with no exception set, and
// the caller answers with the Python path, which makes the same values.

/// How deep the native python-mode dump walks — nested models and containers
/// together — before handing the whole dump back to the Python path.
/// bounded: the native JSON walk's own ceiling, `json_writer.RESPONSE_MAX_DEPTH`.
const DUMP_MAX_DEPTH: usize = json_writer.RESPONSE_MAX_DEPTH;

/// Why the native dump stopped: `PyErr` with a Python exception set, or
/// `TooDeep` with none, for the Python path to answer.
const DumpError = error{ PyErr, TooDeep };

pub fn py_dump_model_compiled(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var model_self: ?*c.PyObject = null;
    var capsule: ?*c.PyObject = null;
    if (c.PyArg_ParseTuple(args, "OO", &model_self, &capsule) == 0)
        return null;

    // The specs are the capsule the caller hands over (`model_dump` passes its
    // class's own), read here rather than looked up again on the class.
    const ms = specsOf(capsule.?) orelse {
        c.PyErr_Clear();
        return c.PyObject_CallMethodNoArgs(model_self.?, pynames.get(.model_dump));
    };
    return dumpModelRecursive(model_self.?, ms, 0) catch |err| switch (err) {
        error.PyErr => null,
        error.TooDeep => py.pyNone(),
    };
}

/// The compiled specs a capsule carries, or null with an exception set when
/// the object is not a compiled-specs capsule.
fn specsOf(capsule: *c.PyObject) ?*CompiledModelSpecs {
    const ptr = c.PyCapsule_GetPointer(capsule, "hyperdjango.compiled_specs") orelse return null;
    return @ptrCast(@alignCast(ptr));
}

/// Whether a nested model's compiled specs are its whole dump: its class says
/// `__dhi_native_dump_ok__` and the instance holds no `extra` values
/// (`__pydantic_extra__`, kept in its `__dict__`) — the terms `model_dump`
/// and `model_dump_json` apply before walking a top-level class. False with an
/// exception set only when reading the class attribute raised.
pub fn nestedWalkAnswers(value: *c.PyObject, instance_dict: *c.PyObject) bool {
    const ok_attr = c.PyObject_GetAttr(
        @as(*c.PyObject, @ptrCast(c.Py_TYPE(value))),
        pynames.get(.__dhi_native_dump_ok__),
    ) orelse return false;
    defer c.Py_DECREF(ok_attr);
    if (ok_attr != @as(*c.PyObject, @ptrCast(&c._Py_TrueStruct))) return false;
    // Strong: the instance can be a cached one every reader shares, and
    // another thread replacing its extras would free the dict read below.
    const extra = (py.dictGetRef(instance_dict, pynames.get(.__pydantic_extra__)) catch return false) orelse return true;
    defer c.Py_DECREF(extra);
    if (py.isNone(extra)) return true;
    return c.PyDict_Check(extra) != 0 and c.PyDict_Size(extra) == 0;
}

/// A C-API result as a new reference, or `PyErr` when the call returned null
/// with its exception set.
fn pyResult(o: ?*c.PyObject) DumpError!*c.PyObject {
    return o orelse error.PyErr;
}

fn dumpModelRecursive(model_self: *c.PyObject, ms: *const CompiledModelSpecs, depth: usize) DumpError!*c.PyObject {
    if (depth > DUMP_MAX_DEPTH) return error.TooDeep;
    const obj_dict = try pyResult(c.PyObject_GenericGetDict(model_self, null));
    defer c.Py_DECREF(obj_dict);

    const result = try pyResult(c.PyDict_New());
    errdefer c.Py_DECREF(result);

    var i: usize = 0;
    while (i < ms.n_fields) : (i += 1) {
        const fs = &ms.specs[i];
        // A field the instance holds no value for is left out: None would be
        // a value nobody set. Read as a strong reference: the instance may be
        // a cached one other threads share, and dumping the value runs Python
        // (a nested `model_dump()`).
        const value = (py.dictGetRef(obj_dict, fs.name_obj) catch return error.PyErr) orelse continue;
        defer c.Py_DECREF(value);
        const dumped = try dumpValue(value, depth + 1);
        const set_rc = c.PyDict_SetItem(result, fs.name_obj, dumped);
        c.Py_DECREF(dumped);
        if (set_rc < 0) return error.PyErr;
    }

    return result;
}

/// A nested model's own python-mode `model_dump()`: this walk when its specs
/// are the whole answer, its method otherwise. A new reference.
fn dumpNestedModel(model: *c.PyObject, depth: usize) DumpError!*c.PyObject {
    const nested_dict = try pyResult(c.PyObject_GenericGetDict(model, null));
    defer c.Py_DECREF(nested_dict);
    if (nestedWalkAnswers(model, nested_dict)) {
        // The nested model's own class's specs, by the interned name.
        const compiled_attr = try pyResult(c.PyObject_GetAttr(
            @as(*c.PyObject, @ptrCast(c.Py_TYPE(model))),
            pynames.get(.__dhi_compiled_specs__),
        ));
        defer c.Py_DECREF(compiled_attr);
        if (!isNone(compiled_attr)) {
            if (specsOf(compiled_attr)) |ms| return dumpModelRecursive(model, ms, depth);
            c.PyErr_Clear();
        }
    }
    if (c.PyErr_Occurred() != null) return error.PyErr;
    return pyResult(c.PyObject_CallMethodNoArgs(model, pynames.get(.model_dump)));
}

/// A new dict of `mapping`'s keys (a dict or a frozendict), each value made as
/// `dumpValue` makes it. A new reference.
fn dumpMappingItems(mapping: *c.PyObject, depth: usize) DumpError!*c.PyObject {
    const new_dict = try pyResult(c.PyDict_New());
    errdefer c.Py_DECREF(new_dict);
    // The mapping is a field's value, which a shared (cached) instance hands
    // to every reader: walked under its critical section with each key and
    // value held while a nested `model_dump()` (Python) runs.
    var items = py.DictItems.init(mapping);
    items.begin();
    defer items.end();
    while (items.next()) |item| {
        const dumped = try dumpValue(item.value, depth + 1);
        const set_rc = c.PyDict_SetItem(new_dict, item.key, dumped);
        c.Py_DECREF(dumped);
        if (set_rc < 0) return error.PyErr;
    }
    return new_dict;
}

/// One item of a container being dumped, held by a strong reference while a
/// nested `model_dump()` (Python code) may run. A new reference.
fn dumpHeldItem(item: *c.PyObject, depth: usize) DumpError!*c.PyObject {
    c.Py_INCREF(item);
    defer c.Py_DECREF(item);
    return dumpValue(item, depth);
}

/// A value as python-mode `_python_form` makes it: a model is its own dump; a
/// list, dict, frozendict, tuple, set or frozenset (or a subclass of one) is a
/// new one of the base kind with every value in it made the same way, at any
/// depth; a dict or frozendict keeps its keys; anything else is itself. A set
/// member that dumps to a dict raises TypeError from `PySet_Add`, as the
/// Python set display does. A new reference.
fn dumpValue(value: *c.PyObject, depth: usize) DumpError!*c.PyObject {
    // The common field and item values answer before any container or model
    // test.
    if (c.PyUnicode_CheckExact(value) != 0 or c.PyLong_CheckExact(value) != 0 or
        c.PyFloat_CheckExact(value) != 0 or c.PyBool_Check(value) != 0 or isNone(value))
    {
        c.Py_INCREF(value);
        return value;
    }
    if (depth > DUMP_MAX_DEPTH) return error.TooDeep;
    if (c.PyList_Check(value) != 0) {
        const len = c.PyList_Size(value);
        const new_list = try pyResult(c.PyList_New(len));
        errdefer c.Py_DECREF(new_list);
        // The list can be shared and the walk runs Python per item, so each
        // item is a strong reference read under the list's lock, and a list
        // that changed size meanwhile is refused by name rather than dumped
        // short or with a hole.
        var j: c.Py_ssize_t = 0;
        while (j < len) : (j += 1) {
            const item = py.listGetRef(value, j) catch {
                if (c.PyErr_ExceptionMatches(c.PyExc_IndexError) != 0) {
                    c.PyErr_Clear();
                    py.setListResized("model_dump", len);
                }
                return error.PyErr;
            };
            defer c.Py_DECREF(item);
            const dumped = try dumpValue(item, depth + 1);
            _ = c.PyList_SetItem(new_list, j, dumped); // steals the reference
        }
        if (c.PyList_Size(value) != len) {
            py.setListResized("model_dump", len);
            return error.PyErr;
        }
        return new_list;
    }
    if (c.PyDict_Check(value) != 0) return dumpMappingItems(value, depth);
    // A frozendict is a frozendict, as `_python_form` makes it: a new one of
    // the same keys, every value made the same way.
    if (py.isFrozenDict(value)) {
        const items = try dumpMappingItems(value, depth);
        defer c.Py_DECREF(items);
        return pyResult(c.PyFrozenDict_New(items));
    }
    if (c.PyTuple_Check(value) != 0) {
        const len = c.PyTuple_Size(value);
        const new_tuple = try pyResult(c.PyTuple_New(len));
        errdefer c.Py_DECREF(new_tuple);
        var j: c.Py_ssize_t = 0;
        while (j < len) : (j += 1) {
            const item = try pyResult(c.PyTuple_GetItem(value, j));
            const dumped = try dumpHeldItem(item, depth + 1);
            _ = c.PyTuple_SetItem(new_tuple, j, dumped); // steals the reference
        }
        return new_tuple;
    }
    if (c.PyAnySet_Check(value)) {
        const is_frozen = c.PyFrozenSet_Check(value);
        const new_set = try pyResult(if (is_frozen) c.PyFrozenSet_New(null) else c.PySet_New(null));
        errdefer c.Py_DECREF(new_set);
        const iter = try pyResult(c.PyObject_GetIter(value));
        defer c.Py_DECREF(iter);
        while (c.PyIter_Next(iter)) |member| {
            defer c.Py_DECREF(member);
            const dumped = try dumpValue(member, depth + 1);
            const add_rc = c.PySet_Add(new_set, dumped);
            c.Py_DECREF(dumped);
            if (add_rc < 0) return error.PyErr;
        }
        if (c.PyErr_Occurred() != null) return error.PyErr;
        return new_set;
    }
    if (json_writer.isPlatformModel(value)) return dumpNestedModel(value, depth);
    c.Py_INCREF(value);
    return value;
}

// ── JSON → Model (single pass, no intermediate dict) ─────────────────────────
//
// json_loads_model: parses JSON bytes directly into a validated model instance,
// skipping the intermediate Python dict. Compares JSON key bytes directly against
// compiled field spec names using byte comparison — no Python string creation or
// hash lookup for known fields.
//
// Flow: JSON bytes → SIMD parse → type check → validate → store on __dict__
// vs old: JSON → dict → init_model_full → store on __dict__

const simd = @import("dhi/simd_json_parser.zig");
const json_parser = @import("json_parser.zig");

/// Pre-extracted field name bytes for O(1) byte comparison against JSON keys.
/// Cached per-spec to avoid repeated PyUnicode_AsUTF8AndSize calls.
const FieldNameCache = struct {
    ptr: [*]const u8,
    len: usize,
};

fn getFieldNameBytes(spec: *const CompiledFieldSpec) FieldNameCache {
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(spec.name_obj, &len);
    if (ptr == null) return .{ .ptr = "".ptr, .len = 0 };
    return .{ .ptr = @ptrCast(ptr.?), .len = @intCast(len) };
}

fn getAliasBytes(spec: *const CompiledFieldSpec) ?FieldNameCache {
    if (isNone(spec.alias_obj)) return null;
    var len: c.Py_ssize_t = 0;
    const ptr = c.PyUnicode_AsUTF8AndSize(spec.alias_obj, &len);
    if (ptr == null) return null;
    return .{ .ptr = @ptrCast(ptr.?), .len = @intCast(len) };
}

/// Match a JSON key (raw bytes) against compiled field specs.
/// Returns field index or null if no match.
fn matchFieldSpec(key: []const u8, ms: *const CompiledModelSpecs, name_cache: []const FieldNameCache, alias_cache: []const ?FieldNameCache) ?usize {
    for (0..ms.n_fields) |i| {
        // Check alias first (if present)
        if (alias_cache[i]) |ac| {
            if (ac.len == key.len and std.mem.eql(u8, key, ac.ptr[0..ac.len])) return i;
        }
        // Then check name
        const nc = name_cache[i];
        if (nc.len == key.len and std.mem.eql(u8, key, nc.ptr[0..nc.len])) return i;
    }
    return null;
}

/// json_loads_model(json_bytes, model_self, capsule, extra_mode) → None | [(field, msg)]
///
/// Single-pass JSON → validated model. Parses JSON bytes directly into model
/// instance __dict__, skipping the intermediate Python dict. Matches JSON keys
/// against compiled field specs via byte comparison — no Python string creation
/// or hash lookup for known fields.
///
/// Uses json_parser.parseValue (with shared position pointer) for value parsing,
/// ensuring exactly one parse pass with consistent position tracking.
pub fn py_json_loads_model(_: ?*c.PyObject, args: [*c]const ?*c.PyObject, nargs: c.Py_ssize_t) callconv(.c) ?*c.PyObject {
    if (nargs != 4) {
        c.PyErr_SetString(c.PyExc_TypeError, "json_loads_model requires 4 arguments: json_bytes, model_self, capsule, extra_mode");
        return null;
    }

    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const json_obj = args[0] orelse return null;
    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const model_self = args[1] orelse return null;
    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const capsule = args[2] orelse return null;
    // checked: args is the vectorcall argument array and nargs was tested for the exact count
    // this function takes a few lines above, so every index below it is present. (The scanner
    // reads the subscript as a fixed-size array declaration; it is an index into the caller's
    // array, bounded by that test.)
    const extra_mode_obj = args[3] orelse return null;

    // Extract JSON bytes
    var json_len: c.Py_ssize_t = 0;
    const json_ptr: ?[*]const u8 = if (c.PyBytes_Check(json_obj) != 0)
        @ptrCast(c.PyBytes_AsString(json_obj))
    else if (c.PyUnicode_Check(json_obj) != 0)
        @ptrCast(c.PyUnicode_AsUTF8AndSize(json_obj, &json_len))
    else {
        c.PyErr_SetString(c.PyExc_TypeError, "json_loads_model: first argument must be str or bytes");
        return null;
    };
    if (json_ptr == null) return null;

    if (c.PyBytes_Check(json_obj) != 0) {
        json_len = c.PyBytes_Size(json_obj);
    }
    const json = (json_ptr.?)[0..@intCast(json_len)];

    // Extract compiled specs
    // checked: the extra_mode argument is one of three small enumerated values the Python side
    // passes; anything else is refused by the spec lookup below before it is used as an index.
    const extra_mode: i32 = @intCast(c.PyLong_AsLong(extra_mode_obj));
    const ms_ptr = c.PyCapsule_GetPointer(capsule, "hyperdjango.compiled_specs") orelse return null;
    const ms: *CompiledModelSpecs = @ptrCast(@alignCast(ms_ptr));

    // The instance's attribute dictionary, built and handed over (see
    // installInstanceDict for why it is never asked for).
    const obj_dict = installInstanceDict(model_self, ms) orelse return null;
    defer c.Py_DECREF(obj_dict);

    // Pre-extract field name bytes for fast byte-level matching
    const alloc = std.heap.c_allocator;
    const name_cache = alloc.alloc(FieldNameCache, ms.n_fields) catch return null;
    defer alloc.free(name_cache);
    const alias_cache = alloc.alloc(?FieldNameCache, ms.n_fields) catch return null;
    defer alloc.free(alias_cache);

    for (0..ms.n_fields) |i| {
        name_cache[i] = getFieldNameBytes(&ms.specs[i]);
        alias_cache[i] = getAliasBytes(&ms.specs[i]);
    }

    // State tracking. Multi-word bitset so fields ≥64 are tracked (a plain u64
    // could not, and shifting by ≥64 is UB).
    const bitset_words = alloc.alloc(u64, @max(1, bitsetWordCount(ms.n_fields))) catch return null;
    defer alloc.free(bitset_words);
    @memset(bitset_words, 0);
    var errors: ?*c.PyObject = null;
    var extra_dict: ?*c.PyObject = null;

    // Single position pointer shared across all parsing
    var pos: usize = 0;
    pos = simd.skipWhitespaceSIMD(json, pos);
    if (pos >= json.len or json[pos] != '{') {
        c.PyErr_SetString(c.PyExc_ValueError, "json_loads_model: expected JSON object");
        return null;
    }
    pos += 1; // skip '{'
    pos = simd.skipWhitespaceSIMD(json, pos);

    if (!(pos < json.len and json[pos] == '}')) {
        // Parse key-value pairs
        while (pos < json.len) {
            pos = simd.skipWhitespaceSIMD(json, pos);
            if (pos >= json.len or json[pos] != '"') break;

            // SIMD-extract key bytes — no Python string created
            pos += 1; // skip opening quote
            const key_result = simd.extractString(json, pos) catch break;
            const key_bytes = key_result.slice; // content between quotes
            pos = key_result.end; // already past closing quote

            pos = simd.skipWhitespaceSIMD(json, pos);
            if (pos >= json.len or json[pos] != ':') break;
            pos += 1; // skip ':'

            // Parse value through json_parser.parseValue — the single, iterative
            // JSON→PyObject materializer shared across the codebase. It tracks
            // nesting on an explicit heap stack (not the native call stack) and
            // enforces the depth policy internally, so a deeply-nested field
            // value yields a normal parse error here instead of crashing.
            const value = json_parser.parseValue(json, &pos) orelse {
                // parseValue set a Python exception (e.g. the depth-policy error
                // on a pathologically-nested value). Propagate it cleanly rather
                // than returning with a dangling exception set (which CPython
                // reports as a confusing SystemError). obj_dict/name caches are
                // freed by their defers above.
                if (errors) |e| c.Py_DecRef(e);
                if (extra_dict) |ed| c.Py_DecRef(ed);
                return null;
            };

            // Match key against compiled field specs
            if (matchFieldSpec(key_bytes, ms, name_cache, alias_cache)) |field_idx| {
                const fs = &ms.specs[field_idx];

                bitsetSet(bitset_words, field_idx);

                // Validate and store directly on model __dict__
                const validated = validateField(fs, value, &errors);
                if (validated) |v| {
                    _ = c.PyDict_SetItem(obj_dict, fs.name_obj, v);
                    c.Py_DECREF(v);
                }
            } else {
                // Unknown field
                if (extra_mode == 1) {
                    // forbid
                    if (py.newString(key_bytes)) |k| {
                        appendErrorStr(&errors, k, "Extra fields not permitted");
                        c.Py_DecRef(k);
                    }
                    c.Py_DecRef(value);
                } else if (extra_mode == 2) {
                    // allow — collect in extra dict
                    if (extra_dict == null) extra_dict = c.PyDict_New();
                    if (extra_dict) |ed| {
                        if (py.newString(key_bytes)) |k| {
                            _ = c.PyDict_SetItem(ed, k, value);
                            c.Py_DecRef(k);
                        }
                    }
                    c.Py_DecRef(value);
                } else {
                    c.Py_DecRef(value); // ignore
                }
            }

            pos = simd.skipWhitespaceSIMD(json, pos);
            if (pos >= json.len) break;
            if (json[pos] == '}') break;
            if (json[pos] == ',') {
                pos += 1;
                continue;
            }
            break;
        }
    }

    // Set defaults for missing fields, report missing required
    for (0..ms.n_fields) |i| {
        if (bitsetIsSet(bitset_words, i)) continue;
        const fs = &ms.specs[i];
        if (!fs.required) {
            _ = c.PyDict_SetItem(obj_dict, fs.name_obj, fs.default_val);
        } else {
            appendErrorStr(&errors, fs.name_obj, "Field required");
        }
    }

    // Set pydantic attributes
    setFieldsSet(obj_dict, bitset_words, ms);
    if (extra_dict) |ed| {
        _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_extra__), ed);
        c.Py_DecRef(ed);
    } else {
        _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_extra__), py.borrowedNone());
    }
    _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_private__), py.borrowedNone());

    if (errors) |e| return e;
    return py.pyNone();
}

fn setFieldsSet(obj_dict: *c.PyObject, bits: []const u64, ms: *const CompiledModelSpecs) void {
    const fields_set = c.PySet_New(null) orelse return;
    for (0..ms.n_fields) |i| {
        if (bitsetIsSet(bits, i)) {
            _ = c.PySet_Add(fields_set, ms.specs[i].name_obj);
        }
    }
    _ = c.PyDict_SetItem(obj_dict, pynames.get(.__pydantic_fields_set__), fields_set);
    c.Py_DecRef(fields_set);
}

// Proves the multi-word bitset tracks fields ≥64 (the old u64 could not, and a
// `1 << i` for i≥64 was illegal-cast UB). 200 fields across 4 words.
test "field bitset tracks indices beyond 63" {
    const n = 200;
    try std.testing.expectEqual(@as(usize, 4), bitsetWordCount(n));
    var words: [bitsetWordCount(n)]u64 = @splat(0);

    const set_indices = [_]usize{ 0, 1, 63, 64, 65, 127, 128, 199 };
    for (set_indices) |idx| bitsetSet(&words, idx);

    for (0..n) |i| {
        var expected = false;
        for (set_indices) |idx| {
            if (idx == i) expected = true;
        }
        try std.testing.expectEqual(expected, bitsetIsSet(&words, i));
    }
}

test "checkFormat - unimplemented codes fail closed" {
    // Implemented codes still validate correctly.
    try std.testing.expect(checkFormat(1, "user@example.com").valid);
    try std.testing.expect(!checkFormat(1, "user@.com").valid); // parity w/ SIMD fix
    try std.testing.expect(checkFormat(2, "https://example.com").valid);
    try std.testing.expect(checkFormat(3, "12345678-1234-1234-1234-123456789abc").valid);
    try std.testing.expect(checkFormat(4, "192.168.0.1").valid);

    // Codes 5-8 (ipv6/base64/iso_date/iso_datetime) are declared but not yet
    // implemented — they MUST reject, never pass an arbitrary string through.
    var code: i32 = 5;
    while (code <= 8) : (code += 1) {
        const fc = checkFormat(code, "anything at all");
        try std.testing.expect(!fc.valid);
        try std.testing.expectEqualStrings("unimplemented", std.mem.span(fc.name));
    }
    // Any other out-of-range code also fails closed.
    try std.testing.expect(!checkFormat(99, "x").valid);
    try std.testing.expect(!checkFormat(-1, "x").valid);
}
