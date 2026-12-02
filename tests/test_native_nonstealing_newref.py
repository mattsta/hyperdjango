"""Validation gate: no new reference is handed inline to a C API that does not steal it.

``PyDict_SetItem``, ``PyDict_SetItemString``, ``PyList_Append``,
``PyObject_SetAttr[String]``, ``PyObject_SetItem`` and ``PySet_Add`` take their
OWN reference to the value (and key) they are given. A constructor called
inline as their argument — ``PyDict_SetItemString(d, "n", py.newInt(x))`` —
returns a new reference nobody holds a name for, so nobody can drop it: one
leaked object per call. ``_db_pool_stats`` leaked an int per field that way on
every telemetry drain tick. The same holds for the native helpers that borrow
their value (``dictSetName``, ``mappingSetName``, ``objectSetName``,
``loopSetBorrowed``, ``py.dictSetItemString``), and for ``py.pyNone()`` /
``pyTrue()`` / ``pyFalse()``, which return a new reference for a function's
own return value.

The shape is mechanically findable on one line, so it is refused on one line:
a new value goes through ``py.dictSetStringOwned`` / ``py.dictSetOwned`` (they
drop the caller's reference after the set), a singleton goes in as
``py.borrowedNone()`` / ``borrowedTrue()`` / ``borrowedFalse()``, and anything
else is bound to a name and released by the caller. A call whose arguments
span lines is not seen by this gate; the audit that introduced it found none
of those leaking.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

ZIG_SRC = REPO_ROOT / "zig" / "src"

#: C APIs and native helpers that take their own reference to what they are
#: given (they do not steal).
_NON_STEALING = (
    "PyDict_SetItemString",
    "PyDict_SetItem",
    "PyList_Append",
    "PyList_Insert",
    "PyObject_SetAttrString",
    "PyObject_SetAttr",
    "PyObject_SetItem",
    "PySet_Add",
    "dictSetItemString",
    "dictSetName",
    "mappingSetName",
    "objectSetName",
    "loopSetBorrowed",
)

_CALL = re.compile(r"\b(" + "|".join(_NON_STEALING) + r")\(")

#: An expression that yields a NEW reference.
_NEW_REF = re.compile(
    r"py\.new[A-Z]\w*\("
    r"|\bpy\.py(?:None|True|False)\(\)"
    r"|\bpy\.incref\("
    r"|\bc\.Py\w+_(?:From\w*|New)\("
    r"|\bc\.Py_BuildValue\("
)


def _arguments(line: str, start: int) -> str:
    """The text between the call's parentheses, or the rest of the line."""
    depth = 1
    for i in range(start, len(line)):
        if line[i] == "(":
            depth += 1
        elif line[i] == ")":
            depth -= 1
            if depth == 0:
                return line[start:i]
    return line[start:]


def _offenders() -> list[str]:
    found: list[str] = []
    for path in sorted(shipped(ZIG_SRC, "*.zig")):
        source = read_source(path)
        if source is None:
            continue
        for number, line in enumerate(source.splitlines(), start=1):
            code = line.split("//", 1)[0]
            for match in _CALL.finditer(code):
                if re.search(r"\bfn\s+$", code[: match.start()]):
                    continue
                if _NEW_REF.search(_arguments(code, match.end())):
                    rel = path.relative_to(REPO_ROOT)
                    found.append(f"{rel}:{number}: {line.strip()}")
    return found


def test_no_new_reference_passed_inline_to_a_non_stealing_api():
    offenders = _offenders()
    assert not offenders, (
        "A new reference passed inline to an API that takes its own reference "
        "is leaked on every call. Use py.dictSetStringOwned / py.dictSetOwned, "
        "py.borrowedNone/True/False, or bind the value and release it:\n\n"
        + "\n".join(offenders)
    )


def test_the_detector_sees_the_shape():
    probe = '    _ = c.PyDict_SetItemString(d, "total", py.newInt(@intCast(n)));'
    match = _CALL.search(probe)
    assert match is not None
    assert _NEW_REF.search(_arguments(probe, match.end()))
    fixed = '    _ = py.dictSetStringOwned(d, "total", py.newInt(@intCast(n)));'
    assert _CALL.search(fixed) is None


def test_the_gate_reads_the_native_tree():
    assert len(list(shipped(ZIG_SRC, "*.zig"))) > 30
