"""Validation gate: every native entry point has a caller.

``main.zig``'s method table is the whole surface the Zig extension offers
Python. Two hundred entries, and nothing checked that anything called them — so
fourteen had no caller anywhere in the tree, and the interesting thing about
them was not that they were unused but WHAT they were.

``_server_configure_cors`` wrote a pre-rendered CORS header block and set a flag
that the request loop reads: with it on, every OPTIONS request is answered 204
with a fixed header block, before Python, without consulting the allowed-origin
list ``CORSMiddleware`` enforces. Nothing could turn it on, so it never fired —
a second CORS authority sitting one call away from overriding the first.
``_db_set_active_pinned`` routed EVERY query on EVERY thread through one pinned
connection, which under free-threading means one request's transaction
capturing every other thread's queries. ``_server_add_middleware`` accepted a
middleware and returned None, having stored nothing.

Unreferenced is what let those sit. The fix was to delete them; this is what
stops the next one accumulating.

The rule: an entry point must be named by shipped Python — a file under
``hyperdjango/``, or the bootstrap shim inside ``main.zig`` that defines the
``HyperServer`` and ``ResponseView`` classes the framework uses. An entry point
reachable only from ``scripts/``, ``tests/`` or ``benchmarks/`` is a probe, and
a probe has to say so in ``_PROBES`` with a reason. An entry point named by
nothing at all fails outright, and there is no list for it.
"""

import functools
import re
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import shipped  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
MAIN_ZIG = REPO_ROOT / "zig/src/main.zig"
PACKAGE = REPO_ROOT / "hyperdjango"

#: Trees that are NOT shipped Python: a reference from one of these makes an
#: entry point a probe, not a caller.
_PROBE_TREES = ("scripts", "tests", "benchmarks", "services")

_METHOD_NAME = re.compile(r'\.ml_name\s*=\s*"(?P<name>[A-Za-z_][A-Za-z0-9_]*)"')

# Entry points that exist for tests, benchmarks and developer tooling, with the
# reason each is not reachable from the framework itself. A new entry needs a
# reason of the same kind — something the platform deliberately does not use on
# its own behalf, never something that has simply not been wired yet.
_PROBES: dict[str, str] = {
    # Lock primitives, proven not to be silently-degraded no-ops.
    "_test_mutex_stress": "a free-threading lock-correctness probe",
    "_test_rwlock_stress": "a free-threading lock-correctness probe",
    # A name service that never answers, injected into the connect path so a
    # test can prove resolution ends at the connect budget.
    "_test_resolver_stall": "a resolver-deadline probe for its test",
    # The GSSAPI mechanism swapped for an in-process stand-in (or withheld),
    # so a scripted server can drive the GSS exchange and packet framing
    # without a KDC (scripts/test_db_connect_gssapi.py).
    "_test_gss_mechanism": "a GSSAPI stand-in-mechanism probe for its test",
    # A cancel held after it decided to send, so a test can prove the
    # connection is not handed on until the cancel resolves
    # (scripts/test_db_query_cancel.py).
    "_test_cancel_hold": "a finished-before-cancel race probe for its test",
    # The cancellation counters: what a test (and an operator's shell) reads
    # to see a cancel was sent, refused or waited for; the framework acts on
    # each cancel's own outcome, never on the totals.
    "_db_cancel_stats": "cancellation counters read by its test and by hand",
    # Allocation failure injected into the template engine's allocator, so a
    # test can prove a failed allocation anywhere in a render is a MemoryError
    # and never output with a fragment missing
    # (scripts/test_template_render_oom.py).
    "_test_template_fail_allocs_after": "a render allocation-failure probe for its test",
    # A production native lock held on the calling thread, so a test can prove
    # a thread contending for it through the real path does not hold up a
    # stop-the-world pause (scripts/test_native_lock_waiters_detached.py).
    "_test_lock_hold": "a lock-waiter-detached probe for its test",
    "_test_lock_release_on": "a lock-waiter-detached probe for its test",
    "_test_ws_register": "a lock-waiter-detached probe for its test",
    # Races the first use of each lazily registered native metric from many
    # native threads at once (scripts/test_native_metric_first_use.py).
    "_test_metric_first_use": "a metric first-use race probe for its test",
    # The template engine's branch-coverage instrumentation, driven by
    # scripts/template_coverage.py.
    "_template_coverage": "template branch-coverage tooling",
    "_template_coverage_ids": "template branch-coverage tooling",
    "_template_coverage_reset": "template branch-coverage tooling",
    # The filter registry's retained-snapshot count and bound, read by the
    # registry's own test to assert the retention bound holds.
    "_template_filter_registry_info": "filter-registry retention probe for its test",
    "_template_branch_ids": "template branch-coverage tooling",
    "_template_branch_labels": "template branch-coverage tooling",
    "_template_branch_chains": "template branch-coverage tooling",
    # Whether a render wrote through to the root context — the context-isolation
    # regression probe.
    "_template_writes_root_scope": "the template context-isolation probe",
    # The reason-phrase table, walked against Python's `http.HTTPStatus` by the
    # status-line test. The framework never asks for a phrase: the native server
    # writes it into the status line itself.
    "_status_reason": "the native reason-phrase table, compared against http.HTTPStatus",
    # Span-ring internals a test drives directly to force wrap and drop.
    "_span_dropped_count": "span ring drop accounting, asserted by the fuzz suite",
    "_span_reset_for_tests": "span ring teardown between test cases",
    # The per-column result format codes the driver puts in a Bind message.
    # Every query path writes them as a side effect of binding; nothing in the
    # framework has a reason to ask for them, and a test does, because a
    # selection that matched nothing looked exactly like one that worked.
    "_db_result_formats": "the result format codes a query asks for, asserted by a parity test",
    # Metric registry size, asserted by the primitive benchmarks.
    "_metric_registry_size": "registry size, asserted by the metric benchmarks",
    # Native time surface: the framework formats through the stdlib, and these
    # exist to prove the native versions agree with it instant for instant.
    "_time_format_iso": "native time, held to stdlib parity by a differential test",
    "_time_monotonic_ns": "native time, held to stdlib parity by a differential test",
    "_time_utc_parts": "native time, held to stdlib parity by a differential test",
    "_time_utc_datetime_from_ns": (
        "native time, held to stdlib parity by a differential test"
    ),
    # The one-pass JSON->model path, benchmarked against loads+init.
    "json_loads_model": "the fused JSON-to-model path, exercised by its benchmark",
    # Content hashing for the static pipeline's tests.
    "_hash_file_md5": "file hashing, exercised by the static-files test",
    # Server internals a lifecycle test drives without going through HyperApp.
    "_server_pool_stats": "worker-pool counters, asserted by the lifecycle tests",
    "_server_reactor_shard_stats": (
        "per-shard placement counters, asserted by the reactor placement tests"
    ),
    "_server_route_registry_stats": (
        "route-table counters, asserted by the registry tests"
    ),
    "_router_bridge_stats": (
        "router-registry counters and reader-slot accounting, asserted by the "
        "lock-free resolve test"
    ),
    # The scalar validators. The framework validates in batches — the batch
    # entry points are what validation/core calls — and these single-value
    # forms exist so a differential test can check one value at a time.
    "validate_int_range": "the scalar validator, held to the batch one by a test",
    "validate_string_length": "the scalar validator, held to the batch one by a test",
    # Prepared-statement warmup, measured by its own test.
    "_db_warmup_statements": "statement warmup, measured by its own test",
}


def _exports() -> list[str]:
    return sorted(set(_METHOD_NAME.findall(MAIN_ZIG.read_text(encoding="utf-8"))))


def _bootstrap_shim() -> str:
    """The Python program ``main.zig`` runs at module import.

    It defines ``HyperServer`` and ``ResponseView``, the classes the framework
    drives the server through, so an entry point those classes call IS called by
    shipped Python — it simply lives in a .zig file. Only this block counts:
    the rest of main.zig is the method table, whose doc strings name sibling
    entry points in prose and would otherwise vouch for them.
    """
    text = MAIN_ZIG.read_text(encoding="utf-8")
    start = text.index("const bootstrap_code")
    end = text.index("\n;\n", start)
    return text[start:end]


def _shipped_python() -> str:
    """Every byte of Python the framework ships, including the native shim."""
    parts = [p.read_text(encoding="utf-8") for p in sorted(shipped(PACKAGE, "*.py"))]
    parts.append(_bootstrap_shim())
    return "\n".join(parts)


def _probe_sources() -> str:
    parts: list[str] = []
    for tree in _PROBE_TREES:
        base = REPO_ROOT / tree
        if not base.is_dir():
            continue
        parts.extend(
            p.read_text(encoding="utf-8", errors="replace")
            for p in shipped(base, "*.py")
        )
    return "\n".join(parts)


_WORD = re.compile(r"\w+")


@functools.cache
def _classify() -> tuple[list[str], list[str]]:
    """(named by nothing, named only by probes).

    Every export is an identifier, so "the text names it" is "it is one of the
    text's words": each source is split into its set of words once, instead of
    compiling a pattern per export and scanning megabytes of source with each.
    Computed once for the three tests that read it.
    """
    shipped = set(_WORD.findall(_shipped_python()))
    probes = set(_WORD.findall(_probe_sources()))
    orphans: list[str] = []
    probe_only: list[str] = []
    for name in _exports():
        if name in shipped:
            continue
        if name in probes:
            probe_only.append(name)
        else:
            orphans.append(name)
    return orphans, probe_only


def test_no_entry_point_is_called_by_nothing():
    orphans, _ = _classify()
    assert not orphans, (
        "these native entry points are named by no Python anywhere — wire them "
        "where they were meant to be used, or delete them along with the Zig "
        "they reach. An unreachable branch inside the request loop is how a "
        "second CORS policy and a process-global pinned connection came to "
        f"exist: {orphans}"
    )


def test_every_probe_says_why_it_is_only_a_probe():
    _, probe_only = _classify()
    undeclared = sorted(set(probe_only) - set(_PROBES))
    assert not undeclared, (
        "these native entry points are reachable only from tests, benchmarks or "
        "tooling. That is allowed, but it has to be stated: add each to _PROBES "
        f"with the reason the framework itself does not call it: {undeclared}"
    )


def test_every_probe_declaration_is_still_true():
    """A probe the framework has since started using must leave the list."""
    _, probe_only = _classify()
    stale = sorted(set(_PROBES) - set(probe_only))
    assert not stale, (
        "these entry points are no longer probe-only — either the framework "
        f"calls them now, or they are gone. Drop them from _PROBES: {stale}"
    )
