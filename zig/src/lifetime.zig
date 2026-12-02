// lifetime.zig — making a process-lifetime object IMMORTAL, so reading it
// costs nothing that twenty-four threads have to share.
//
// Why this exists, measured rather than assumed
// ---------------------------------------------
// On free-threaded 3.14 every ordinary reference to a shared object is a
// contended reference count. `scripts/bench_per_thread_primitives_scaling.py`
// puts the two reads side by side on this machine: a module-level name whose
// value is IMMORTAL is read at 190 M ops/sec and speeds up 5.66x across
// twenty-four threads; the same read where the value is an ordinary object
// delivers 3.5 M ops/sec and 0.12x — extra threads subtract throughput. Every
// settings table, route table, serializer plan and registry the platform reads
// on a request is the second shape today, and that is the ceiling under every
// Python-dominated path in the scaling ledger.
//
// CPython already has the primitive; it just never exposed it to an extension
// in a form Python can call. This module is that form and nothing else.
//
// What the runtime actually does with an immortal object — verified against
// CPython 3.14.7, not recalled
// ----------------------------------------------------------------------------
// `_Py_SetImmortal` is a `PyAPI_FUNC` declared at
// `include/python3.14t/internal/pycore_object.h:198` and exported from
// `libpython3.14t.dylib` (`nm -gU` shows `T __Py_SetImmortal`), the same
// private-but-exported class as `_PyDict_NewPresized`, which `py.zig` already
// declares `extern` and this extension has used for years.
//
// Its body, `Objects/object.c` at tag v3.14.7:
//
//     _Py_SetImmortal(PyObject *op) {
//         if (PyObject_IS_GC(op) && _PyObject_GC_IS_TRACKED(op)) {
//             _PyObject_GC_UNTRACK(op);
//         }
//         _Py_SetImmortalUntracked(op);
//     }
//
// and, under `Py_GIL_DISABLED`, `_Py_SetImmortalUntracked` returns immediately
// when the object is already immortal (so the operation is idempotent in
// CPython itself, not merely in this wrapper), and otherwise stores
// `ob_tid = _Py_UNOWNED_TID` (0), `ob_ref_local = _Py_IMMORTAL_REFCNT_LOCAL`
// (`UINT32_MAX`, `refcount.h:76`), `ob_ref_shared = 0`, and ORs
// `_PyGC_BITS_DEFERRED` into `ob_gc_bits`.
//
// Three consequences worth writing down, because each one is a rule a caller
// has to live by:
//
// 1. **A GC-tracked object becomes UNTRACKED.** This is the opposite of what
//    "it stays tracked" would suggest, and it is the safe direction: an
//    untracked container is a GC root. The collector never traverses it, so it
//    never subtracts the references it holds, so everything it points at keeps
//    its external-reference contribution and is never collected while the
//    immortal container holds it. What is given up is cycle collection THROUGH
//    the pinned object — which costs nothing, because the pinned object is
//    never freed either way. Observable: `gc.is_tracked(obj)` answers False
//    after pinning, and `gc.get_objects()` stops listing it.
//
// 2. **The free-threaded collector defends itself independently.** In
//    `Python/gc_free_threading.c` (v3.14.7) `update_refs` excludes an immortal
//    object before it computes anything — it zeroes `ob_tid`, untracks the
//    object and clears its unreachable bit (`gc_free_threading.c:1005-1012`) —
//    and `visit_decref` skips immortal objects when subtracting internal
//    references (`gc_free_threading.c:976`). So even an immortal object that
//    somehow reached a collection still tracked is untracked there and is never
//    decref'd through. That is the proof behind the concurrency detector:
//    `gc.collect()` on eight threads while sixteen others read and mutate
//    pinned containers cannot collect, move, or miscount any of them.
//
// 3. **Immortal means NEVER FREED.** There is no un-pin: `_Py_SetMortal` and
//    `_Py_ClearImmortal` are documented for runtime finalization only. So the
//    caller's discipline — pin only what lives for the process — is the whole
//    safety argument, and it is stated in `hyperdjango/immortal.py` where the
//    callers read it.
//
// 3.15 publishes both halves, and only one is usable here
// --------------------------------------------------------
// `PyUnstable_IsImmortal` (cpython/object.h, "cannot fail") is the read, and
// this module uses it: the extension no longer indexes `ob_ref_local` to answer
// the question. `PyUnstable_SetImmortal` is the store, and it refuses any object
// that is not uniquely referenced, and every `str`: measured on 3.15.0rc3, it
// returned 0 for a fresh dict, a module table, a class, a fresh str, tuple and
// int as passed from Python, because an object handed to `_immortalize` is
// always held by its caller too. Every object the platform pins is shared by
// construction (that is why it is pinned), so the store stays the exported
// `_Py_SetImmortal` below, which the public function itself calls once its
// uniqueness check passes.

const std = @import("std");
const py = @import("py.zig");
const c = py.c;

/// `Objects/object.c`. Exported (`PyAPI_FUNC`), declared here the way `py.zig`
/// declares `_PyDict_NewPresized`: `@cImport` does not surface CPython's
/// internal headers, and re-implementing the store would mean duplicating a
/// memory-ordering contract that is the runtime's to state.
pub extern fn _Py_SetImmortal(op: *c.PyObject) void;

/// Whether `obj` is immortal — the runtime's own answer
/// (`PyUnstable_IsImmortal`, public since 3.15 and documented as unable to
/// fail). Called when an object is pinned and by the gates that ask, never
/// per request.
pub fn isImmortal(obj: *c.PyObject) bool {
    return c.PyUnstable_IsImmortal(obj) != 0;
}

/// Pin `obj` for the life of the process, from Zig. Borrows; returns nothing.
///
/// Idempotent, and cheap when it is a no-op: an already-pinned object costs
/// one relaxed atomic load. Native code that resolves a process-lifetime
/// Python object once — a type's method descriptor, a module attribute it
/// will call on every render — pins it HERE rather than routing back through
/// Python, because the reason to pin is the same either way: on the
/// free-threaded build a thread that decrefs an object another thread owns
/// queues that decref onto the owner's biased-refcount queue and takes the
/// owner's mutex to do it, so a shared object touched per call serialises
/// every thread that touches it. An immortal object is never counted at all.
pub fn pin(obj: *c.PyObject) void {
    if (!isImmortal(obj)) {
        _Py_SetImmortal(obj);
    }
}

/// `_immortalize(obj)` → `obj`. Pins `obj` for the life of the process.
///
/// Idempotent twice over: CPython's own `_Py_SetImmortalUntracked` returns
/// early on an object that is already immortal, and this returns the object
/// untouched before making the call at all, so a table populated by an
/// idempotent installer costs one atomic load per already-pinned entry.
///
/// Takes any Python object. There is deliberately no type restriction here:
/// what may be pinned is a question about the object's LIFETIME, which this
/// layer cannot see and `hyperdjango/immortal.py` states the rules for.
pub fn immortalize(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    const obj = arg.?;
    pin(obj);
    // A new reference either way. On an immortal object `Py_IncRef` is a
    // no-op, which is the entire point of the exercise; spelling it anyway
    // keeps this function's contract the same as every other METH_O in the
    // extension, so a reader does not have to know the object is special to
    // know who owns the result.
    return py.incref(obj);
}

/// `_is_immortal(obj)` → `bool`.
pub fn is_immortal(_: ?*c.PyObject, arg: ?*c.PyObject) callconv(.c) ?*c.PyObject {
    return if (isImmortal(arg.?)) py.pyTrue() else py.pyFalse();
}

// ── Header-shape tests ──────────────────────────────────────────────────────
//
// These run in the `zig build test` suite, which links libpython and has no
// interpreter. They assert what this module reads and where it reads it, which
// is the part that could silently start answering about the wrong bytes.

test "the immortal sentinel is the header's UINT32_MAX" {
    try std.testing.expectEqual(@as(u32, 0xFFFF_FFFF), @as(u32, c._Py_IMMORTAL_REFCNT_LOCAL));
}

test "isImmortal is the runtime's exact-sentinel answer" {
    // A header built by hand: no interpreter is running, and the public read
    // needs none. The free-threaded build compares exactly, not against a
    // threshold, and neighbouring fields at the sentinel's bit pattern change
    // nothing.
    var header = std.mem.zeroes(c.PyObject);
    try std.testing.expect(!isImmortal(&header));

    header.ob_ref_local = c._Py_IMMORTAL_REFCNT_LOCAL;
    try std.testing.expect(isImmortal(&header));

    header.ob_ref_local = c._Py_IMMORTAL_REFCNT_LOCAL - 1;
    try std.testing.expect(!isImmortal(&header));

    header.ob_ref_shared = std.math.maxInt(u32);
    header.ob_tid = std.math.maxInt(u32);
    try std.testing.expect(!isImmortal(&header));
}
