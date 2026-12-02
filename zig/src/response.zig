// ResponseView – Zig-backed HTTP response builder.
// Instead of a Python C-API class (complex),
// we expose fast C functions that a Python wrapper class calls.

const std = @import("std");
const py = @import("py.zig");
const pynames = @import("names.zig");
const c = py.c;

// ── Module-level functions exposed to Python ────────────────────────────────

// All response state is held in a Python dict. The Python-side ResponseView
// class wraps these calls for a clean Python API.
//
// Every constant key is an interned, pinned name from `names.zig`, set and read
// with the object forms of the dict calls: `PyDict_SetItemString` interns the
// key it builds, under the interpreter's one intern lock, on every call, and
// `PyDict_GetItemString` builds and hashes a new string per call. A header name
// the caller passes is runtime data; it is built once per call and never
// interned.

/// `dict[key] = val` where `val` is a NEW reference this call consumes.
fn setOwned(dict: *c.PyObject, key: pynames.Name, val: ?*c.PyObject) bool {
    const v = val orelse return false;
    defer c.Py_DecRef(v);
    return c.PyDict_SetItem(dict, pynames.get(key), v) == 0;
}

/// The state dict's `headers` dict as a NEW reference, or null when it has
/// none (or the state is not a dict), with nothing left pending. A strong
/// reference because the state belongs to a Python object other code holds:
/// a borrowed `headers` replaced meanwhile would be freed under the write the
/// caller is about to make into it.
fn stateHeaders(state: *c.PyObject) ?*c.PyObject {
    if (c.PyDict_Check(state) == 0) return null;
    return py.dictGetRef(state, pynames.get(.headers)) catch {
        c.PyErr_Clear();
        return null;
    };
}

pub fn response_new(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var status_code: c_long = 200;

    if (args) |a| {
        if (c.PyTuple_Size(a) > 0) {
            const first = c.PyTuple_GetItem(a, 0);
            if (first) |item| {
                if (c.PyLong_Check(item) != 0) {
                    status_code = c.PyLong_AsLong(item);
                }
            }
        }
    }

    // Return a dict: {status_code: int, headers: dict, body: bytes}
    const d = c.PyDict_New() orelse return null;
    if (!setOwned(d, .status_code, c.PyLong_FromLong(status_code)) or
        !setOwned(d, .headers, c.PyDict_New()) or
        !setOwned(d, .body, c.PyBytes_FromStringAndSize("", 0)))
    {
        c.Py_DecRef(d);
        return null;
    }
    return d;
}

// set_header(state_dict, name, value)
pub fn response_set_header(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var state: ?*c.PyObject = null;
    var name: [*c]const u8 = null;
    var value: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "Oss", &state, &name, &value) == 0) return null;

    const headers = stateHeaders(state.?) orelse return py.pyNone();
    defer c.Py_DecRef(headers);
    const key = c.PyUnicode_FromString(name) orelse return null;
    defer c.Py_DecRef(key);
    const val_obj = c.PyUnicode_FromString(value) orelse return null;
    defer c.Py_DecRef(val_obj);
    if (c.PyDict_SetItem(headers, key, val_obj) != 0) return null;
    return py.pyNone();
}

// get_header(state_dict, name) -> str | None
pub fn response_get_header(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var state: ?*c.PyObject = null;
    var name: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "Os", &state, &name) == 0) return null;

    const headers = stateHeaders(state.?) orelse return py.pyNone();
    defer c.Py_DecRef(headers);
    const key = c.PyUnicode_FromString(name) orelse return null;
    defer c.Py_DecRef(key);
    if (c.PyDict_Check(headers) == 0) return py.pyNone();
    const found = py.dictGetRef(headers, key) catch return null;
    return found orelse py.pyNone();
}

// set_body(state_dict, text_str)
pub fn response_set_body(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var state: ?*c.PyObject = null;
    var data: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "Os", &state, &data) == 0) return null;

    if (!setOwned(state.?, .body, c.PyBytes_FromString(data))) return null;
    return py.pyNone();
}

// set_body_bytes(state_dict, bytes)
pub fn response_set_body_bytes(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var state: ?*c.PyObject = null;
    var buf: [*c]const u8 = null;
    var len: py.Py_ssize_t = 0;
    if (c.PyArg_ParseTuple(args, "Oy#", &state, &buf, &len) == 0) return null;

    if (!setOwned(state.?, .body, c.PyBytes_FromStringAndSize(buf, len))) return null;
    return py.pyNone();
}

/// Set the body and, when the state has a headers dict, its content type.
fn setTyped(state: *c.PyObject, content_type: [*:0]const u8, data: [*c]const u8) ?*c.PyObject {
    if (stateHeaders(state)) |h| {
        defer c.Py_DecRef(h);
        if (!setOwned(h, .@"content-type", c.PyUnicode_FromString(content_type))) return null;
    }
    if (!setOwned(state, .body, c.PyBytes_FromString(data))) return null;
    return py.pyNone();
}

// json(state_dict, json_str)
pub fn response_json(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var state: ?*c.PyObject = null;
    var data: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "Os", &state, &data) == 0) return null;
    return setTyped(state.?, "application/json", data);
}

// text(state_dict, text_str)
pub fn response_text(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var state: ?*c.PyObject = null;
    var data: [*c]const u8 = null;
    if (c.PyArg_ParseTuple(args, "Os", &state, &data) == 0) return null;
    return setTyped(state.?, "text/plain; charset=utf-8", data);
}
