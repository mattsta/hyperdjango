// log_helpers.zig — Native helpers for logging hot path acceleration.
//
// Provides:
//   _log_timestamp_iso() → ISO 8601 UTC timestamp bytes (no Python datetime overhead)
//   _log_basename(path) → basename without os.path overhead
//   _log_splitext(basename) → module name (strip .py extension)

const std = @import("std");
const py = @import("py.zig");
const time_ops = @import("time_ops.zig");
const c = py.c;

/// Return ISO 8601 UTC timestamp as bytes: "2026-03-23T14:30:45.123456+00:00"
///
/// The clock read, the calendar conversion and the formatting all live in
/// `time_ops`, which is the only place any of them is implemented. This used to
/// carry its own copy of the civil-date arithmetic and its own PAIR of clock
/// reads — seconds from one, sub-second digits from another. A second boundary
/// falling between those two reads produced a stamp a whole second in the past:
/// seconds sampled at `...:00.999999` combined with microseconds sampled at
/// `...:01.000001` formatted as `...:00.000001`. One read cannot do that.
pub fn log_timestamp_iso(_: ?*c.PyObject, _: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var buf: [time_ops.ISO_LEN]u8 = undefined;
    time_ops.formatIso(time_ops.partsFromNanos(time_ops.realtimeNanos()), &buf);
    return c.PyBytes_FromStringAndSize(&buf, time_ops.ISO_LEN);
}

/// Extract basename from a path (last component after / or \).
/// Avoids os.path.basename() overhead in the logging hot path.
pub fn log_basename(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var path_ptr: [*c]const u8 = undefined;
    var path_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "s#", &path_ptr, &path_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const path = path_ptr[0..@intCast(path_len)];

    // Find last separator
    var i: usize = path.len;
    while (i > 0) : (i -= 1) {
        if (path[i - 1] == '/' or path[i - 1] == '\\') break;
    }

    const basename = path[i..];
    return c.PyUnicode_FromStringAndSize(basename.ptr, @intCast(basename.len));
}

/// Extract module name from basename (strip .py extension).
/// "app.py" → "app", "foo.bar.py" → "foo.bar", "no_ext" → "no_ext"
pub fn log_module_name(_: ?*c.PyObject, args: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    var name_ptr: [*c]const u8 = undefined;
    var name_len: c.Py_ssize_t = 0;

    if (c.PyArg_ParseTuple(args, "s#", &name_ptr, &name_len) == 0) return null;

    // checked: the pointer and the length came together out of one PyArg_ParseTuple "s#"
    // conversion, which fails the call rather than returning a pointer that does not cover its
    // length; the length is a non-negative Py_ssize_t, so the cast to usize is exact.
    const name = name_ptr[0..@intCast(name_len)];

    // Find last dot
    var dot: usize = name.len;
    var i: usize = name.len;
    while (i > 0) : (i -= 1) {
        if (name[i - 1] == '.') {
            dot = i - 1;
            break;
        }
    }

    return c.PyUnicode_FromStringAndSize(name.ptr, @intCast(dot));
}
