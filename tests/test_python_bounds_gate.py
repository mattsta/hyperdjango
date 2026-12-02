"""Validation gate: THE bounds rule holds across ``hyperdjango/``, by exposure.

All input is user controlled and can be anything at any time anywhere. The
native gate (``tests/test_native_bounds_gate.py``) asks every place an external
LENGTH meets a fixed BUFFER to say why it cannot be written past. Python has no
fixed buffers to overrun; it has NUMBERS and SIZES a client chooses and the
process then obeys. ``?limit=2147483648`` is not a wrong answer, it is a result
set the process has no memory for. ``?offset=999999999999`` is a scan the
planner cannot short-circuit. ``?ordering=id,id,…`` ten thousand times is an
ORDER BY with ten thousand sort keys. A hundred thousand ids in one ``__in``
are one statement and one plan. None of those need a bug to hurt; they only
need the process to do exactly what it was asked.

``scripts/check_python_bounds.py`` enumerates every site where a
request-derived value becomes an ``int()``, a query window, a collection whose
length is the input's length, a repeat count, a slice bound, or a regex
subject. It then works out, by walking the call graph forward from a declared
set of entry points, which of those a client can actually reach:

``high``
    Reachable from a request — dispatch, a registered route handler, a
    middleware hook, a viewset action, an accessor on ``Request``, form or
    serializer input, the context a view renders.
``medium``
    Reachable from configuration, the CLI, a management command or the
    database's own catalogue.
``low``
    Internal only, including the test runner and the harness.

A ``high`` site must be FIXED or JUSTIFIED — a ceiling the scanner can see
(``bounded_int`` / ``bounded_len`` from ``hyperdjango.limits``, a ``min()``
clamp, a comparison naming a maximum, matched to the value it bounds) or a
``# bounded: <why>`` comment naming the constant that holds it. It may NOT be
allowlisted; that is the whole point of ranking them. ``medium`` and ``low``
sites may remain in ``scripts/python_bounds_allowlist.json``, which RATCHETS:
it only ever shrinks, a site that gains a ceiling must leave it, and a site
added without one fails this gate rather than quietly joining the list.
"""

# The whole-tree scan with its call-graph walk: 69 s on a developer machine
# (2026-12-01), past the default 180 s budget on a four-core CI runner.
# hyper-test-timeout: 600

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

import bounds_proofs  # noqa: E402
import check_python_bounds as gate  # noqa: E402


def test_no_high_exposure_sites_without_a_ceiling():
    """A number a request can reach must show the ceiling that holds it."""
    high, _new, _stale = gate.violations()
    assert not high, (
        f"{len(high)} site(s) reachable from a request where a request-derived "
        "number or size drives an allocation, a loop, a regex or a query plan with "
        "no ceiling the scanner can see. Refuse above a declared ceiling with "
        "bounded_int/bounded_len from hyperdjango.limits, or state why the bound "
        "already holds with a `# bounded: <why>` comment naming the constant. "
        "These may not be allowlisted. "
        "`uv run python scripts/check_python_bounds.py --report` shows where they "
        "are.\n" + "\n".join(high[:60]) + ("\n…" if len(high) > 60 else "")
    )


def test_no_unlisted_medium_or_low_sites():
    """A new request-derived number must show its ceiling, not join the list."""
    _high, new, _stale = gate.violations()
    assert not new, (
        f"{len(new)} site(s) with no ceiling the scanner can see and no allowlist "
        "entry. Bound it, or justify why it is already bounded.\n"
        + "\n".join(new[:60])
        + ("\n…" if len(new) > 60 else "")
    )


def test_allowlist_ratchets_down():
    """A bounded site must leave the allowlist, so the count can only fall."""
    _high, _new, stale = gate.violations()
    assert not stale, (
        f"{len(stale)} allowlist entry/entries no longer describe a real unbounded "
        "site. The allowlist ratchets: remove them with "
        "`uv run python scripts/check_python_bounds.py --write-allowlist` and commit "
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
    """The scanner is the gate; a matcher that matches nothing gates nothing."""
    sites = gate.scan_tree()
    found = {s.category for s in sites}
    missing = sorted(set(gate.CATEGORIES) - found)
    assert not missing, (
        "scripts/check_python_bounds.py found zero sites in "
        f"{missing} — the matcher stopped seeing the tree, so the gate is blind "
        "in those categories."
    )


def test_the_exposure_walk_reaches_the_request_path():
    """The ranking is only worth having if the walk actually walks.

    ``HyperApp.handle`` is the function every request passes through on the
    ASGI path, ``filter_queryset`` is several calls downstream of a viewset
    action, and ``add_handler`` is a nested function the admin only ever
    registers through a factory — reaching it proves registration-by-argument
    is followed, not just decorators. If the walk stops reaching any of them,
    every site behind them silently drops to ``low`` and the gate stops asking
    about the code that matters most.
    """
    expo = gate.exposure_by_function()
    for path, fn in (
        ("app.py", "handle"),
        ("request.py", "GET"),
        ("rest.py", "filter_queryset"),
        ("rest.py", "paginate_queryset"),
        ("admin/__init__.py", "add_handler"),
        ("standalone_middleware.py", "__call__"),
    ):
        got = expo.get((path, fn))
        assert got == "high", (
            f"{path}::{fn} is {got!r}, not 'high', in the call-graph walk — the "
            "entry-point set or the callee resolution has drifted, and the request "
            "path is no longer being gated."
        )


def test_the_cli_is_not_ranked_as_reachable_from_a_request():
    """A management command's ``request`` is argv, and must not crowd the list.

    ``hyper orgs set-roles`` builds a *request* dataclass out of command-line
    arguments. Ranking it with the web request path would bury the sites a
    client can really reach under ones only an operator at a shell can.
    """
    expo = gate.exposure_by_function()
    for path, fn in (
        ("orgs/cli.py", "_cmd_set_roles"),
        ("orgs/cli.py", "_resolve_actor"),
    ):
        got = expo.get((path, fn), "low")
        assert got in ("low", "medium"), (
            f"{path}::{fn} is ranked {got!r}; a command-line surface must stay at "
            "'medium' or below so the high list is only code a request reaches."
        )


def test_the_recorded_one_hop_count_matches_the_sources():
    """The one-hop measurement is re-derived, not trusted.

    Taint used to stop at the function boundary: a helper handed the ids a
    handler parsed out of a form looked like it was working on numbers this
    process chose, so a missing ceiling inside it was invisible. Following the
    value one call hop finds those, and the count is recorded in the allowlist
    beside the sites — the doctor has milliseconds where the scan takes
    seconds, and a count nobody can see is a count nobody acts on.

    It is not yet a refusal: making it one means every site carrying a bound or
    a proof first. So this holds the weaker line that is still worth holding —
    the recorded number must be what the sources say TODAY. A stale record
    would let the measurement quietly stop measuring, which is the same failure
    as never taking it.
    """
    recorded = gate.load_one_hop_record()
    actual = gate.one_hop_record()
    assert recorded["unsatisfied"] == actual["unsatisfied"], (
        f"scripts/python_bounds_allowlist.json records "
        f"{recorded['unsatisfied']} one-hop site(s); the sources have "
        f"{actual['unsatisfied']}. Re-record it with "
        "`uv run python scripts/check_python_bounds.py --write-allowlist` and "
        "commit it with the change that moved the number."
    )
    assert recorded["by_file"] == actual["by_file"], (
        "the recorded per-file one-hop breakdown no longer matches the sources; "
        "re-record it with "
        "`uv run python scripts/check_python_bounds.py --write-allowlist`."
    )


def test_every_declared_ceiling_has_a_reader():
    """A ceiling nothing reads is a number that looks configurable and is not."""
    from hyperdjango import limits
    from hyperdjango.conf import SETTING_DEFINITIONS

    declared = {n for n in SETTING_DEFINITIONS if n.startswith("REQUEST_MAX_")}
    source = pathlib.Path(limits.__file__).read_text(encoding="utf-8")
    unread = sorted(n for n in declared if f'get_setting("{n}")' not in source)
    assert not unread, (
        "REQUEST_MAX_* ceiling(s) declared in conf.py with no reader in "
        f"hyperdjango/limits.py: {unread}. Every ceiling is enforced through one "
        "helper there, or it is not a ceiling."
    )


def test_the_recorded_proof_counts_match_the_sources():
    """The proofs this gate's zero rests on are counted, and the count is live.

    Every `# bounded:` is a claim this gate accepted on sight. The count lives
    beside the allowlist so the doctor can report it without re-scanning, and
    is re-derived here so it cannot drift: "no unbounded sites" alongside a
    stale tally of unchecked claims is worth less than no tally at all.
    """
    recorded = gate.load_proof_record()
    actual = bounds_proofs.record(
        bounds_proofs.python_proofs(), bounds_proofs.driven_constants()
    )
    assert recorded == actual, (
        f"scripts/python_bounds_allowlist.json records {recorded}; the sources "
        f"say {actual}. Re-record it with "
        "`uv run python scripts/check_python_bounds.py --write-allowlist`."
    )
