"""Validation gate: THE bounds rule holds across ``zig/src/``, by exposure.

All input is user controlled and can be anything at any time anywhere. Every
byte that reaches a native function came from outside the process — a request
line, a header, a cookie, a query string, a multipart part, a JSON document,
SQL text and its parameters, a database row, a column name, template source, a
template context value, a WebSocket frame, a route pattern, an env knob, a
Python string and the length that came with it. A native function that sizes a
stack buffer for the input it *expected* is one request away from writing past
it, and that is not a wrong answer, it is the process.

``scripts/check_native_bounds.py`` enumerates every site where an external
length meets a buffer: fixed-size arrays, writes into them, size casts on
parameter-derived values, discarded errors and ``unreachable`` on input paths,
and many-pointer walks. It then works out, by walking the call graph forward
from a declared set of entry points, which of those an attacker can reach:

``high``
    Reachable from bytes that enter the process — the HTTP request path, a
    WebSocket frame, a multipart body, a PostgreSQL wire read, or the arguments
    of any ``PyMethodDef``, which a caller chooses.
``medium``
    Reachable from configuration or from the database's own catalogue.
``low``
    Internal only, including test and benchmark scaffolding.

A ``high`` site must be FIXED or JUSTIFIED — a ``// bounded:`` / ``// checked:``
/ ``// unreachable:`` comment the scanner reads, or a bounds check it can see.
It may NOT be allowlisted; that is the whole point of ranking them. ``medium``
and ``low`` sites may remain in ``scripts/native_bounds_allowlist.json``, which
RATCHETS: it only ever shrinks, a site that is fixed must leave it, and a site
added without a justification fails this gate rather than quietly joining.
"""

import pathlib
import sys
import tempfile

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

import bounds_proofs  # noqa: E402
import check_native_bounds as gate  # noqa: E402


def test_no_high_exposure_sites_without_a_bound():
    """A buffer a request can reach must say why it cannot be overrun."""
    high, _new, _stale = gate.violations()
    assert not high, (
        f"{len(high)} native site(s) reachable from bytes that enter the process "
        "where an external length meets a buffer with no bound the scanner can see. "
        "Size the buffer from the input with an explicit ceiling (refuse above it), "
        "grow it, or state why the bound holds with a `// bounded: <why>` / "
        "`// unreachable: <why>` / `// checked: <where>` comment on the line above. "
        "These may not be allowlisted. The rule and its helpers are in "
        "zig/src/bounds.zig; `uv run python scripts/check_native_bounds.py --report` "
        "shows where they are.\n"
        + "\n".join(high[:60])
        + ("\n…" if len(high) > 60 else "")
    )


def test_no_unlisted_medium_or_low_sites():
    """A new buffer site must justify its bound, not join the allowlist."""
    _high, new, _stale = gate.violations()
    assert not new, (
        f"{len(new)} native site(s) with no bound the scanner can see and no "
        "allowlist entry. Justify the bound in a comment, or fix it.\n"
        + "\n".join(new[:60])
        + ("\n…" if len(new) > 60 else "")
    )


def test_allowlist_ratchets_down():
    """A fixed site must leave the allowlist, so the count can only fall."""
    _high, _new, stale = gate.violations()
    assert not stale, (
        f"{len(stale)} allowlist entry/entries no longer describe a real unjustified "
        "site. The allowlist ratchets: remove them with "
        "`uv run python scripts/check_native_bounds.py --write-allowlist` and commit "
        "the smaller list alongside the fix.\n" + "\n".join(stale[:60])
    )


def test_every_allowlisted_site_says_why_it_is_allowed():
    """An entry nobody has judged is indistinguishable from one nobody has read."""
    unreasoned = gate.unreasoned_entries()
    assert not unreasoned, (
        f"{len(unreasoned)} allowlist entry/entries carry an empty `reason`. The "
        "ratchet guarantees the list only shrinks; it guarantees nothing about "
        "whether anyone has judged what is on it. Write what bounds the site in "
        "fact, or fix the site and drop the entry.\n" + "\n".join(unreasoned[:60])
    )


def test_scanner_still_sees_the_categories_it_claims_to():
    """The scanner is the gate; a regex that matches nothing gates nothing."""
    sites = gate.scan_tree()
    found = {s.category for s in sites}
    missing = sorted(set(gate.CATEGORIES) - found)
    assert not missing, (
        "scripts/check_native_bounds.py found zero sites in "
        f"{missing} — the pattern stopped matching the tree, so the gate is blind "
        "in those categories."
    )


def test_the_exposure_walk_reaches_the_request_path():
    """The ranking is only worth having if the walk actually walks.

    ``handleOneRequest`` is the function every HTTP request passes through and
    ``sendErrorResponse`` is several calls downstream of it. If the walk stops
    reaching either, every site behind them silently drops to ``low`` and the
    gate stops asking about the code that matters most.
    """
    expo = gate.exposure_by_function()
    for fn in ("handleOneRequest", "sendErrorResponse", "sendResponse"):
        got = expo.get(("server.zig", fn))
        assert got == "high", (
            f"server.zig::{fn} is {got!r}, not 'high', in the call-graph walk — the "
            "entry-point set or the callee resolution has drifted, and the request "
            "path is no longer being gated."
        )
    for path, fn in (
        ("pg/types/render.zig", "pgNumericToStr"),
        ("pg/types/render.zig", "writeIsoTime"),
    ):
        got = expo.get((path, fn))
        assert got == "high", (
            f"{path}::{fn} is {got!r}, not 'high' — the PostgreSQL wire path is no "
            "longer being gated."
        )


def test_test_scaffolding_is_not_ranked_as_reachable():
    """A fixture is not an attack surface, and must not crowd the report."""
    expo = gate.exposure_by_function()
    for path, fn in (("pg/t.zig", "scalar"), ("pg/pool.zig", "testPool")):
        got = expo.get((path, fn), "low")
        assert got == "low", (
            f"{path}::{fn} is ranked {got!r}; test scaffolding must stay 'low' so "
            "the high list is only code a request can reach."
        )


def test_a_parameter_is_tainted_whoever_filled_it():
    """Taint crosses the call boundary here, at every depth.

    The Python scanner decided a value was the client's from the function it
    sat in, so a helper handed request-derived ids looked like it was working
    on numbers this process chose — one hop of refactoring put a site out of
    sight. The native scanner does not have that gap, and this is the line that
    closes it: every parameter of every function is tainted on entry, and the
    exposure walk marks every callee of a reachable function reachable, so a
    value stays tainted across any number of boundaries.

    Asserted on the outcome — a function whose parameters are ordinary names,
    reached only by being called, still reports its parameters as tainted —
    because narrowing that seeding to parameters that "look like input" would
    quietly reintroduce the gap the other half just had to close.
    """
    # A narrowing cast on a plain parameter, and on a local derived from it.
    # Nothing here is named like input and nothing reads a socket; whether the
    # scanner records either site depends entirely on the parameter being
    # treated as a value some caller chose.
    source = "\n".join(
        [
            "pub fn widen(count: usize) void {",
            "    const narrowed: u16 = @intCast(count);",
            "    const doubled = count * 2;",
            "    const also: u8 = @truncate(doubled);",
            "    _ = narrowed;",
            "    _ = also;",
            "}",
        ]
    )
    with tempfile.TemporaryDirectory() as tmp:
        written = pathlib.Path(tmp) / "one_hop_fixture.zig"
        written.write_text(source, encoding="utf-8")
        sites = gate.scan_file(written)
    casts = [s for s in sites if s.category == "size_cast"]
    assert len(casts) == 2, (
        "a narrowing cast on a PARAMETER, and on a local derived from it, must "
        "both be recorded; the scanner has stopped treating a parameter as "
        "something a caller chose, which is exactly the cross-function gap the "
        f"Python half had. Recorded: {[s.render() for s in sites]}"
    )
    assert all(not s.satisfied for s in casts), (
        "the fixture's unbounded casts were reported as already satisfied; "
        f"nothing in it bounds `count`. Recorded: {[s.render() for s in casts]}"
    )


def test_the_recorded_proof_counts_match_the_sources():
    """The proofs this gate's zero rests on are counted, and the count is live.

    Every `// bounded:` is a claim this gate accepted on sight. How many there
    are, and how many name a constant something actually exceeds by one, is
    recorded beside the allowlist so `hyper doctor` can report it without
    re-scanning the tree — and re-derived here every run, because a recorded
    number nothing recomputes drifts into fiction. Reporting "no unbounded
    sites" while the count of unchecked claims silently changed is the failure
    this prevents.
    """
    recorded = gate.load_proof_record()
    actual = bounds_proofs.record(
        bounds_proofs.native_proofs(), bounds_proofs.driven_constants()
    )
    assert recorded == actual, (
        f"scripts/native_bounds_allowlist.json records {recorded}; the sources "
        f"say {actual}. Re-record it with "
        "`uv run python scripts/check_native_bounds.py --write-allowlist` and "
        "commit it with the change that moved the number."
    )
