"""Every Python list the extension builds is sized through one proved cast.

# hyper-test: unit

Run: uv run hyper-test newlist_proof

`py.newList` turned a `usize` count into the `Py_ssize_t` CPython takes with a
bare `@intCast`, and nothing said why that could not wrap. The bounds scanner
ranked it `medium` and the allowlist carried it, because at the time nothing
called it: every list-returning native function reached past the wrapper and
wrote `c.PyList_New(@intCast(n))` at its own site, each with its own local
argument about why `n` fits. Twelve sites, twelve separate arguments, and the
moment a request-reachable function called the wrapper the scanner would have
promoted the unproved cast to `high` — the rank that may not be allowlisted.

Two of the last packages to add a list-returning surface wrote the cast at
their own call rather than through the wrapper, which is the shape of a rule
nobody can use: the general proof belongs once, where the conversion happens.
It is there now. A list is created to hold objects this process already has,
and each of those occupies at least one byte of an address space a
`Py_ssize_t` indexes, so a count of them cannot exceed `MAX_PY_SEQUENCE_LEN`;
and because that is an argument about callers rather than about this line, a
size past the bound is refused with a `ValueError` instead of cast down into a
shorter list that the fill loop would then write past the end of.

What this proves: `py.zig::newList` is now reachable from the request path and
carries no unjustified cast, the wrapper is gone from the allowlist, no call
site casts around it any more, the conversion refuses one over the bound it
names rather than wrapping, and the surfaces that were converted still answer
exactly what they answered before. Putting the bare `@intCast` back makes the
wrapper a `high` unjustified site and fails the first checks by name; putting
a cast back at a call site fails the ones about sidestepping.

Peak RSS from the run JSON: 63 MB over 1 sample. The largest input is a list
of 1665 integers, about 13 KiB.
"""

import pathlib
import re
import sys

from hyperdjango._hyperdjango_native import _db_result_formats

from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: This file scans one source tree and builds one list of 1665 ints. 512 MiB is
#: far above that and far below the host, so a regression that starts
#: allocating is stopped here rather than by the runner.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

import check_native_bounds as gate  # noqa: E402

ZIG_SRC = _ROOT / "zig" / "src"

#: The sidestep this closes: a list length cast at the call instead of in the
#: wrapper that owns the argument about list lengths.
_RE_SIDESTEP = re.compile(r"PyList_New\(\s*@intCast")

#: PostgreSQL's per-relation column ceiling, which `_db_result_formats` refuses
#: above. One of the converted call sites builds its answer, so asking for a
#: legal list and an illegal one exercises the wrapper from Python.
MAX_RESULT_FORMAT_OIDS = 1664

#: text's OID, the one type in the driver's table that asks for text format.
OID_TEXT = 25
#: int4 and uuid, two of its neighbours, which ask for binary.
OID_INT4 = 23
OID_UUID = 2950


def _zig_sources() -> list[pathlib.Path]:
    return sorted(p for p in ZIG_SRC.rglob("*.zig"))


def check_the_wrapper_owns_the_conversion() -> None:
    """The argument about list lengths is made once, in `newList`."""
    src = (ZIG_SRC / "py.zig").read_text(encoding="utf-8")
    check(
        "newList converts through the checked cast, not @intCast",
        "sequenceLen(size)" in src and "bounds.castSize(Py_ssize_t, size)" in src,
        "zig/src/py.zig::newList no longer routes its length through "
        "`sequenceLen` -> `bounds.castSize`. A bare `@intCast` there is a "
        "promise about every caller that the wrapper cannot keep: on a value "
        "past Py_ssize_t it traps under Debug and wraps negative under "
        "ReleaseFast, and PyList_New reads a negative length as an error the "
        "caller then returns with no exception set.",
    )
    check(
        "a size past the bound is refused with a ValueError",
        "MAX_PY_SEQUENCE_LEN" in src
        and "past the {d} a Python sequence can hold" in src,
        "zig/src/py.zig::newList no longer refuses a length past "
        "MAX_PY_SEQUENCE_LEN. Refusing is the point: a cast down is a shorter "
        "list than the caller's fill loop is about to write into.",
    )


def check_no_call_site_casts_around_the_wrapper() -> None:
    """No list-returning function argues about Py_ssize_t on its own."""
    offenders: list[str] = []
    for path in _zig_sources():
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if _RE_SIDESTEP.search(line):
                offenders.append(f"{path.relative_to(_ROOT)}:{lineno}: {line.strip()}")
    check(
        "no call site casts a list length before creating the list",
        not offenders,
        "These sites reach past `py.newList` and cast at their own call, which "
        "is how the wrapper came to carry an unproved cast nothing exercised. "
        "Call `py.newList(n)` with the count and let the one proof cover it:\n"
        + "\n".join(offenders),
    )


def check_the_scanner_ranks_the_wrapper_reachable() -> None:
    """The premise: a request-reachable function now calls it."""
    expo = gate.exposure_by_function()
    rank = expo.get(("py.zig", "newList"))
    check(
        "newList is ranked reachable from bytes entering the process",
        rank == "high",
        f"scripts/check_native_bounds.py ranks py.zig::newList {rank!r}, not "
        "'high'. It was 'medium' only while nothing called it; if it has "
        "fallen back the call sites have stopped using the wrapper and the "
        "proof it carries covers nothing.",
    )


def check_the_wrapper_is_no_longer_allowlisted() -> None:
    """A site that is fixed leaves the list; the ratchet only shrinks."""
    allow = gate.load_allowlist()
    listed = [k for k in allow if "py.zig::size_cast::newList" in k]
    check(
        "newList carries no allowlist entry",
        not listed,
        "scripts/native_bounds_allowlist.json still lists py.zig::newList: "
        f"{listed}. A `high` site may not be allowlisted at all, and this one "
        "is proved now, so the entry has to go with the fix.",
    )
    high, new, stale = gate.violations()
    check(
        "no high-exposure site is left without a bound",
        not high,
        "The bounds gate reports sites reachable from the request path with no "
        "bound it can see:\n" + "\n".join(high[:20]),
    )
    check(
        "no new unlisted medium or low site",
        not new,
        "The bounds gate reports unjustified sites with no allowlist entry:\n"
        + "\n".join(new[:20]),
    )
    check(
        "no stale allowlist entry",
        not stale,
        "The allowlist describes sites that no longer exist; re-record it with "
        "`uv run python scripts/check_native_bounds.py --write-allowlist`:\n"
        + "\n".join(stale[:20]),
    )


def check_a_converted_surface_still_answers() -> None:
    """`_db_result_formats` builds its list through the wrapper now."""
    codes = _db_result_formats([OID_TEXT, OID_INT4, OID_UUID, OID_TEXT])
    check(
        "the converted surface returns a list",
        isinstance(codes, list),
        f"_db_result_formats answered {type(codes).__name__}, not a list — the "
        "conversion to py.newList changed what the surface hands back.",
    )
    check(
        "each column gets its own type's format code",
        codes == [0, 1, 1, 0],
        f"_db_result_formats([text, int4, uuid, text]) answered {codes!r}, not "
        "[0, 1, 1, 0]. text asks for text format and its neighbours for "
        "binary; a change here means the Bind tail now asks the server for "
        "different bytes than it did.",
    )
    empty = _db_result_formats([])
    check(
        "a zero-length request yields an empty list",
        empty == [],
        f"_db_result_formats([]) answered {empty!r}. Zero is a length like any "
        "other and must survive the conversion unchanged.",
    )
    full = _db_result_formats([OID_INT4] * MAX_RESULT_FORMAT_OIDS)
    check(
        "a list exactly at the column ceiling is built",
        len(full) == MAX_RESULT_FORMAT_OIDS and set(full) == {1},
        f"_db_result_formats at {MAX_RESULT_FORMAT_OIDS} OIDs answered "
        f"{len(full)} codes. The ceiling is the largest legal request, not the "
        "first refused one.",
    )
    refused = False
    try:
        _db_result_formats([OID_INT4] * (MAX_RESULT_FORMAT_OIDS + 1))
    except ValueError, OverflowError, RuntimeError:
        refused = True
    check(
        "one column past the ceiling is refused, not truncated",
        refused,
        "_db_result_formats accepted a request one past the per-relation "
        "column ceiling. A list longer than the result can carry must be "
        "refused; the count goes on the wire as an i16.",
    )


def main() -> int:
    print(f"  native build under test: {build_mode}")
    check_the_wrapper_owns_the_conversion()
    check_no_call_site_casts_around_the_wrapper()
    check_the_scanner_ranks_the_wrapper_reachable()
    check_the_wrapper_is_no_longer_allowlisted()
    check_a_converted_surface_still_answers()
    return finish()


if __name__ == "__main__":
    run_main(main)
