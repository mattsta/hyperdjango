"""Validation gate: no native code holds a borrowed reference from a container
another thread may change, unless it says why that cannot happen.

Free-threaded CPython makes ONE C-API call on a dict or a list atomic — the
container takes its own per-object lock — but nothing protects what such a call
hands back once it returns. ``PyDict_GetItem``, ``PyDict_GetItemWithError``,
``PyDict_GetItemString``, ``_PyDict_GetItem_KnownHash``, ``PyList_GetItem`` and
``PyList_GET_ITEM`` return a BORROWED reference: another thread can delete or
replace that entry the next instant, dropping the container's reference, and
the object is freed while native code still reads it (a ``Py_IncRef`` written
on the next line does not close the window — it is the window). ``PyDict_Next``
has the same out-parameters and also needs the dict's critical section between
steps. Cached model instances, a caller's context dict, a caller's list of
rows: all of them are shared.

So every such call is refused unless it states one of:

- ``// local: <why>`` — the container is created by this call or is private to
  it (a list this call just built, a loop dict this render owns);
- ``// immutable: <why>`` — nothing writes the container after it is
  published (a copy-on-write list, a tuple-like cache entry);
- ``// guarded: <why>`` — the read runs inside the container's critical
  section and its results are made strong before anything else runs (the
  ``py.DictItems`` walk).

The statement sits on the call's line or in the comment block directly above
it. Everything else reads through ``py.dictGetRef`` /
``py.listGetRef`` (new references, taken under the container's lock) or walks
a dict with ``py.DictItems``. ``test`` blocks are not judged: they read
containers the test itself built, to prove a contract.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, shipped  # noqa: E402

ZIG_SRC = REPO_ROOT / "zig" / "src"

#: The C APIs that hand back a borrowed reference out of a mutable container.
_BORROWING = (
    "PyDict_GetItemWithError",
    "PyDict_GetItemString",
    "PyDict_GetItem",
    "_PyDict_GetItem_KnownHash",
    "PyList_GetItem",
    "PyList_GET_ITEM",
    "PyDict_Next",
)

#: The call, by its exact name: `PyDict_GetItemRef(` and `PyList_GetItemRef(`
#: are the strong forms and do not match (the name must be followed by `(`).
_CALL = re.compile(r"(?<![\w.])(?:c\.)?(" + "|".join(_BORROWING) + r")\(")

#: A statement of why the borrowed read is sound, with a reason after it.
_MARKER = re.compile(r"//\s*(local|immutable|guarded):\s*\S")

_TEST_BLOCK_START = re.compile(r'^test\b(\s+"[^"]*")?\s*\{')


def _comment_block_above(lines: list[str], index: int) -> list[str]:
    """The contiguous `//` comment lines directly above line ``index``."""
    block: list[str] = []
    j = index - 1
    while j >= 0 and lines[j].lstrip().startswith("//"):
        block.append(lines[j])
        j -= 1
    return block


def offenders_in(text: str, label: str) -> list[str]:
    """Every borrowed-reference call in ``text`` with no statement of why."""
    found: list[str] = []
    lines = text.splitlines()
    in_test = False
    for index, line in enumerate(lines):
        if in_test:
            if line.startswith("}"):
                in_test = False
            continue
        if _TEST_BLOCK_START.match(line):
            in_test = not line.rstrip().endswith("}")
            continue
        code, _, comment = line.partition("//")
        if not _CALL.search(code):
            continue
        if comment and _MARKER.search("//" + comment):
            continue
        if any(_MARKER.search(above) for above in _comment_block_above(lines, index)):
            continue
        found.append(f"{label}:{index + 1}: {line.strip()}")
    return found


def _offenders() -> list[str]:
    found: list[str] = []
    for path in sorted(shipped(ZIG_SRC, "*.zig")):
        source = read_source(path)
        if source is None:
            continue
        found.extend(offenders_in(source, str(path.relative_to(REPO_ROOT))))
    return found


def test_no_borrowed_reference_from_a_shared_container():
    offenders = _offenders()
    assert not offenders, (
        "A borrowed reference out of a dict or list another thread may change "
        "can be freed while native code reads it. Read through py.dictGetRef / "
        "py.listGetRef, walk a dict with py.DictItems, or state "
        "why the container cannot change (`// local: <why>`, "
        "`// immutable: <why>`, `// guarded: <why>`) on the line or in the "
        "comment block above it:\n\n" + "\n".join(offenders)
    )


def test_the_detector_refuses_a_bare_call():
    fixture = (
        "fn f(d: *c.PyObject, k: *c.PyObject) void {\n"
        "    const v = c.PyDict_GetItem(d, k) orelse return;\n"
        "    _ = v;\n"
        "}\n"
    )
    assert offenders_in(fixture, "fixture") == [
        "fixture:2: const v = c.PyDict_GetItem(d, k) orelse return;"
    ]


def test_the_detector_sees_every_borrowing_api():
    for name in _BORROWING:
        fixture = f"fn f() void {{\n    _ = c.{name}(a, b);\n}}\n"
        assert len(offenders_in(fixture, "fixture")) == 1, name


def test_a_stated_reason_passes_on_the_line_or_in_the_block_above():
    same_line = "    const v = c.PyList_GetItem(l, 0); // local: built two lines up\n"
    assert offenders_in(same_line, "fixture") == []
    block_above = (
        "    // immutable: the cache never writes a published list; readers\n"
        "    // only read it.\n"
        "    const v = c.PyList_GetItem(l, 0);\n"
    )
    assert offenders_in(block_above, "fixture") == []
    guarded = (
        "    // guarded: inside the walk's critical section.\n"
        "    while (c.PyDict_Next(d, &pos, &k, &v) != 0) {}\n"
    )
    assert offenders_in(guarded, "fixture") == []


def test_a_marker_without_a_reason_or_out_of_reach_does_not_pass():
    no_reason = "    const v = c.PyDict_GetItem(d, k); // local:\n"
    assert len(offenders_in(no_reason, "fixture")) == 1
    separated = (
        "    // local: this statement is about some other line\n"
        "\n"
        "    const v = c.PyDict_GetItem(d, k);\n"
    )
    assert len(offenders_in(separated, "fixture")) == 1


def test_the_strong_forms_and_comments_are_not_calls():
    fixture = (
        "    const s = c.PyDict_GetItemRef(d, k, &out);\n"
        "    const t = c.PyList_GetItemRef(l, 0);\n"
        "    // `PyDict_GetItem(` in prose is not a call\n"
        "    const u = py.dictGetRef(d, k);\n"
    )
    assert offenders_in(fixture, "fixture") == []


def test_test_blocks_are_not_judged():
    fixture = (
        'test "reads what it built" {\n'
        "    const v = c.PyDict_GetItem(d, k);\n"
        "}\n"
        "test {\n"
        "    _ = c.PyList_GetItem(l, 0);\n"
        "}\n"
        "fn after() void {\n"
        "    _ = c.PyList_GetItem(l, 0);\n"
        "}\n"
    )
    assert offenders_in(fixture, "fixture") == [
        "fixture:8: _ = c.PyList_GetItem(l, 0);"
    ]


def test_the_gate_reads_the_native_tree():
    assert len(list(shipped(ZIG_SRC, "*.zig"))) > 30
