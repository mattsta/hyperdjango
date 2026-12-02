// names.zig — the one table of Python attribute, method and key names native
// code asks objects for, interned once and pinned.
//
// Why a name is an object here and never a C string
// --------------------------------------------------
// Every `*String` form of a CPython lookup — `PyObject_GetAttrString`,
// `PyObject_HasAttrString`, `PyObject_CallMethod(obj, "name", ...)`,
// `PyObject_GetOptionalAttrString` — builds a NEW, never-interned `str` from the
// C string on every call, hashes it, looks it up and drops it. The type
// attribute cache is keyed on interned names, so a lookup by a fresh string
// misses it every time and walks the class's MRO the slow way; on the
// free-threaded build that walk is shared state every thread doing it
// serialises on. A class attribute read by a fresh name ran at 9 % of the
// machine's no-shared-state control across twenty-four threads, and by an
// interned name at 103 % (`scripts/bench_validated_dump_scaling.py`). The JSON
// writer asked `isoformat`, `_value_` and `model_dump` that way once per VALUE
// of every response body — a datetime-heavy dump ran at 12 % of control, an
// enum-heavy one at 6 %.
//
// So every name a per-request or per-value path asks for is an entry of `Name`
// below. `init` interns and pins them all at module exec (`main.zig`'s
// `module_exec`, on the importing thread, before any entry point can run), and
// `get` is then a plain load of a pinned pointer: no string is built, no
// reference count moves, nothing is shared that a thread writes. The text of
// each name IS its tag, so the table cannot drift from what it spells.
//
// The same holds for dict KEYS. `PyDict_SetItemString` (and
// `PyMapping_SetItemString`) intern the key they build, which takes the
// interpreter's one intern lock on every call; `PyDict_GetItemString` builds
// and hashes a new string per call. A constant key is an entry here and goes
// through `PyDict_SetItem` / `PyDict_GetItem`; a key that is runtime data goes
// through an interned-name cache (the template engine's `cachedName`) or is
// built un-interned (`py.dictSetCStr`, for snapshot dicts nobody reads per
// request).
//
// `tests/test_native_attr_names_gate.py` refuses a C-string lookup or a
// string-keyed dict call anywhere under `zig/src` unless the line says why it
// is not on such a path (`attr-name: once: <why>`).

const py = @import("py.zig");
const lifetime = @import("lifetime.zig");
const c = py.c;

/// Every name native code asks for on a request path. The tag is the text.
pub const Name = enum {
    // JSON writer: the per-value protocol questions.
    isoformat,
    _value_,
    model_dump,
    __dict__,
    key,
    mode,
    json,
    // Model construction and dump.
    __dhi_compiled_specs__,
    __dhi_native_dump_ok__,
    __pydantic_fields_set__,
    __pydantic_extra__,
    __pydantic_private__,
    __name__,
    // String methods the validators and the template filters call.
    strip,
    lower,
    upper,
    title,
    capitalize,
    isupper,
    islower,
    replace,
    // Template engine protocol reads.
    __html__,
    __round__,
    items,
    keys,
    // Datetime offsets and the database driver's date decode.
    utcoffset,
    fromordinal,
    // WHERE-tree node attributes.
    template,
    bind_values,
    children,
    negated,
    connector,
    // The pull of a streamed response: the chunk loop closes it when it is
    // done with the stream (server.zig `closeStreamPull`).
    close,
    // The native logger's level methods.
    info,
    warning,
    @"error",
    exc_info,
    // The attributes a database error carries.
    sqlstate,
    constraint_name,
    server_message,
    // Dict KEYS. `PyDict_SetItemString` interns its key on every call — under
    // the interpreter's one intern lock — and `PyDict_GetItemString` builds and
    // hashes a new string per call; both are replaced by the object forms with
    // one of these.
    //
    // The fast handler dispatch's keyword arguments.
    path_params,
    query_string,
    body,
    // The native response builder's state dict and its default header.
    status_code,
    headers,
    @"content-type",
    // The template engine's `loop` object, and the callable a recursive loop
    // stores under `__call__`.
    index0,
    index,
    revindex,
    revindex0,
    first,
    last,
    length,
    nextitem,
    previtem,
    depth,
    depth0,
    _prev,
    cycle,
    changed,
    loop,
    _changed_prev,
    __call__,
    // The builtins the `sum`, `min` and `max` filters call.
    sum,
    min,
    max,
    // A drained span, in the OpenTelemetry JSON shape.
    trace_id,
    span_id,
    parent_id,
    name,
    start_time_unix_nano,
    end_time_unix_nano,
    status,
    code,
    message,
    attributes,
    events,
    time_unix_nano,
    // A nested model's refusal, read into dotted error keys: the
    // `ValidationErrors.errors` list and each `ValidationError`'s `field`
    // (its `message` is the span name above).
    errors,
    field,
};

const COUNT = @typeInfo(Name).@"enum".field_names.len;

// bounded: one slot per `Name` tag, sized from the enum itself.
var table: [COUNT]?*c.PyObject = @splat(null);

/// `("mode",)`, the keyword-name tuple for `model_dump(mode="json")`.
var mode_kwnames: ?*c.PyObject = null;

/// Intern and pin every name. Returns 0, or -1 with a Python exception set;
/// module exec fails the import on -1, so no caller ever sees a missing name.
pub fn init() c_int {
    // module-exec: called only from the module-exec slot, before any entry point runs.
    const info = @typeInfo(Name).@"enum";
    inline for (info.field_names, info.field_values) |name, value| {
        const s = c.PyUnicode_InternFromString(name) orelse return -1;
        lifetime.pin(s);
        table[value] = s;
    }
    const kw = c.PyTuple_Pack(1, get(.mode)) orelse return -1;
    lifetime.pin(kw);
    mode_kwnames = kw;
    return 0;
}

/// The interned, pinned name. A borrowed reference that never needs releasing.
pub inline fn get(name: Name) *c.PyObject {
    // checked: set by init at module exec, before any entry point runs.
    return table[@backingInt(name)].?;
}

/// The pinned keyword-name tuple `("mode",)`.
pub inline fn modeKwnames() *c.PyObject {
    // checked: set by init at module exec, before any entry point runs.
    return mode_kwnames.?;
}
