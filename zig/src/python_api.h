/* The CPython C API, as the native extension sees it. Translated to Zig by
 * the vendored translate-c package in build.zig (module `python_c`) and
 * re-exported as `py.c` from py.zig: ONE translation unit, so every `PyObject`
 * is the same Zig type everywhere. Defines that depend on build options
 * (ThreadSanitizer) are passed by build.zig, not written here. */
#define PY_SSIZE_T_CLEAN
/* CPython 3.15's object.h declares `ob_tid` as
 * `alignas(_PyObject_MIN_ALIGNMENT) alignas(uintptr_t) uintptr_t` (4 and 8).
 * C applies the greatest of the two; the translator rejects the `alignas(4)`
 * on its own as a decrease. pymacro.h leaves the macro to the includer when it
 * is already defined, and the GCC/clang attribute form it documents never
 * decreases alignment, so the layout is the one CPython compiled with. */
#define _Py_ALIGNED_DEF(N, T) __attribute__((aligned(N))) T
#include <Python.h>
/* datetime's C API, so time_ops.zig can build a real `datetime.datetime`
 * without the interpreter-level constructor (which re-parses its arguments)
 * and without libc's calendar conversion (which serialises threads on a
 * process-global mutex). Same translation unit as Python.h on purpose: a
 * separate one would carry its own nominally-distinct `PyObject`. */
#include <datetime.h>
