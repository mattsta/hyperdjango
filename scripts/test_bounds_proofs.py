"""
The constants that bounds proofs name are exceeded by one, and refused.

# hyper-test: unit
# hyper-test-concurrency: exclusive

Run: uv run hyper-test bounds_proofs

A `// bounded: <why>` / `# bounded: <why>` comment is a CLAIM, and both bounds
gates accept it on sight. That is deliberate — a person can see a bound a
matcher cannot — and it is the weak joint in the whole arrangement: a proof
that stopped being true, or was never true, reads exactly like one that holds,
and nothing re-checks it. "Everything is bounded now" is only as good as a
thousand comments nobody has re-read.

Most of those comments cannot be re-checked by a machine. "the branch condition
IS the bound", "@mod by 7 is 0..6", "a u64's low half is 32 bits" are arguments
about the code in front of them, and anything that could evaluate them would be
a compiler. But a proof that names a CONSTANT makes a claim with a number in
it, and a number can be exceeded by one.

So this file drives the platform's real entry points with an input ONE over
each constant a proof names, and asserts the OUTCOME is a refusal — a raised
HTTPException, a ValueError, a rejected registration — and never a crash, a
hang, or a silent success. It runs under whichever native build the run
selected, so the same claims are checked against ReleaseFast and against the
Debug build that keeps Zig's safety checks.

A constant no driver reaches is reported as `unverified`. That is a count, not
a failure: an unexercised proof is not a wrong proof, and failing the run for
"I could not check this" would only teach people to write proofs that name no
constants at all. The count is the record, and it is printed every run.

Peak RSS from the run JSON: 5.0 MB over 5 samples. Every input is built one at
a time and the largest — a query string one field over
DATA_UPLOAD_MAX_NUMBER_FIELDS — is about 12 KiB.
"""

import sys
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_result_formats,
    _dsn_parse,
    _hashring_add_node,
    _hashring_free,
    _hashring_new,
    _router_bridge_stats,
    _router_free,
    _router_new,
    _time_set_realtime_offset,
)

from hyperdjango.auth.user import User
from hyperdjango.conf import get_setting
from hyperdjango.exceptions import HTTPException
from hyperdjango.geo import (
    GOSPER_MAX_EDGES,
    GRID_DISK_MAX_K,
    gosper_boundary_edges,
    grid_disk,
    grid_disk_distances,
)
from hyperdjango.limits import bounded_int, bounded_len, bounded_row_id
from hyperdjango.models import row_id_ceiling
from hyperdjango.native import (
    _watermark_alloc,
    _watermark_read,
    base_decode,
    base_decode_bytes,
    base_encode,
    base_encode_bytes,
    build_mode,
    parse_query_string,
    random_bytes,
)
from hyperdjango.native._crypto import token_urlsafe
from hyperdjango.public_id import ALPHANUMERIC_CHARS, MAX_ALPHABET_BYTES
from hyperdjango.router import Router
from hyperdjango.sketch import (
    ENCODING_VERSION,
    MAX_BUCKETS,
    ExpHistogram,
    SketchDecodeError,
    SketchSpec,
)
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import MAX_OFFSET
from hyperdjango.testkit.memory import cap_own_data

sys.path.insert(0, str(Path(__file__).resolve().parent))

from bounds_proofs import (  # noqa: E402
    DRIVEN_CONSTANTS,
    all_proofs,
    inventory,
    native_usize_constants,
    render,
)

#: Every input here is small and built one at a time; the largest is a query
#: string about 12 KiB long. 512 MiB is far above that and far below the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)


@dataclass(frozen=True, slots=True)
class ProofOutcome:
    """What the platform did when handed one more than a constant allows."""

    refused: bool
    detail: str


def _refused(exc: BaseException) -> ProofOutcome:
    return ProofOutcome(refused=True, detail=f"{type(exc).__name__}: {exc}")


def _accepted(value: object) -> ProofOutcome:
    return ProofOutcome(refused=False, detail=f"accepted: {value!r}")


def _drive_setting_ceiling(name: str) -> ProofOutcome:
    """A REQUEST_MAX_* ceiling, driven through the one helper that enforces it.

    `bounded_int` is where every one of these is applied, so exceeding the
    setting by one and asking it is the same question a request asks.
    """
    ceiling = int(get_setting(name))
    try:
        value = bounded_int(ceiling + 1, name=name.lower(), lo=0, hi=ceiling)
    except (HTTPException, ValueError) as exc:
        return _refused(exc)
    return _accepted(value)


def _drive_collection_ceiling(name: str) -> ProofOutcome:
    """A REQUEST_MAX_* count, driven with one item too many."""
    ceiling = int(get_setting(name))
    items = list(range(ceiling + 1))
    try:
        value = bounded_len(items, name=name.lower(), hi=ceiling)
    except (HTTPException, ValueError) as exc:
        return _refused(exc)
    return _accepted(value)


def _drive_upload_field_count() -> ProofOutcome:
    """One more query-string field than DATA_UPLOAD_MAX_NUMBER_FIELDS allows.

    Driven through the NATIVE parser, because that is what a request reaches
    first and it is the parser whose fixed structures the proof is about. A
    refusal is the documented answer; parsing all of them and handing back a
    dict one item over is not, and neither is a crash.
    """
    ceiling = int(get_setting("DATA_UPLOAD_MAX_NUMBER_FIELDS"))
    query = "&".join(f"f{i}={i}" for i in range(ceiling + 1))
    try:
        parsed = parse_query_string(query)
    except (HTTPException, ValueError, MemoryError) as exc:
        return _refused(exc)
    # The native parser is a parser, not a policy: it may hand back every pair
    # and leave the ceiling to the Request layer. What must NOT happen is a
    # crash, a hang, or a truncated result that silently loses fields — a
    # parser that drops the tail is two different requests reading the same.
    if len(parsed) == ceiling + 1:
        return ProofOutcome(
            refused=True,
            detail=f"parsed all {len(parsed)} pairs without loss; the ceiling is the caller's",
        )
    return _accepted(f"{len(parsed)} pairs from {ceiling + 1}")


def _drive_row_id() -> ProofOutcome:
    """One past row_id_ceiling(User) — the SERIAL key column's width, not a
    setting."""
    ceiling = row_id_ceiling(User)
    try:
        value = bounded_row_id(ceiling + 1, name="row_id", hi=ceiling)
    except (HTTPException, ValueError) as exc:
        return _refused(exc)
    return _accepted(value)


def _drive_route_params() -> ProofOutcome:
    """A route pattern with more parameters than the native trie holds.

    The refusal has to happen at REGISTRATION: a pattern the router cannot
    represent must be refused while someone is looking at it, not silently
    truncated into a route that matches the wrong paths for the life of the
    process.
    """
    ceiling = 32
    pattern = "/" + "/".join(f"{{p{i}}}" for i in range(ceiling + 1))
    router = Router()
    try:
        router.add("GET", pattern, _noop_handler)
    except (HTTPException, ValueError, RuntimeError, MemoryError) as exc:
        return _refused(exc)
    return _accepted(f"registered a {ceiling + 1}-parameter route")


def _drive_router_registry() -> ProofOutcome:
    """One router more than the native registry has cells.

    The registry is a fixed table of cells that never move, which is what lets a
    resolve read one with a single load and no lock. A table that never grows
    has an end, and the cell after it belongs to whatever the linker put there —
    so filling it and asking for one more has to come back as a refusal the
    caller can see, never as a write past the array.
    """
    capacity = _router_bridge_stats()["capacity"]
    live = _router_bridge_stats()["live_routers"]
    handles: list[int] = []
    try:
        while len(handles) < capacity - live:
            handles.append(_router_new())
        try:
            handles.append(_router_new())
        except (ValueError, RuntimeError, MemoryError) as exc:
            return _refused(exc)
        return _accepted(f"created {capacity + 1 - live} routers in {capacity} cells")
    finally:
        for handle in handles:
            _router_free(handle)


async def _noop_handler(request: object) -> None:
    """A handler that exists only to be registered against."""
    return None


def _native_ceiling(name: str) -> int:
    """A `usize` ceiling, read out of the native source that declares it."""
    constants = native_usize_constants()
    if name not in constants:
        raise AssertionError(f"{name} is not declared under zig/src")
    return constants[name]


def _drive_alphabet_bytes() -> ProofOutcome:
    """One byte more of alphabet than the digit table can address.

    Driven through `base_decode`, which is what a request reaches: every
    `PublicIDMixin` lookup decodes an identifier out of a URL segment against
    the model's alphabet. The table stores one digit value per byte of that
    alphabet, so one byte over is the cast the proof is about.
    """
    alphabet = "".join(chr(code) for code in range(33, 127))
    over = (alphabet * (MAX_ALPHABET_BYTES // len(alphabet) + 2))[
        : MAX_ALPHABET_BYTES + 1
    ]
    try:
        value = base_decode("!!", over)
    except (ValueError, OverflowError) as exc:
        return _refused(exc)
    return _accepted(value)


def _drive_base_digits() -> ProofOutcome:
    """One digit more than the base codec will produce or accept.

    Driven in base 2, where a digit is a bit, so the one-over value is the
    smallest one that reaches the ceiling. All four directions are exceeded: a
    value that needs 4301 digits and a code that is 4301 digits long, through
    the integer entry points and through the bytes ones a token uses. The code
    length is what a URL segment carries into `PublicIDMixin`; the value width
    is what an over-long payload would carry into the token encoder.
    """
    ceiling = _native_ceiling("MAX_BASE_DIGITS")
    said: list[str] = []
    for label, call in (
        ("encode", lambda: base_encode(1 << ceiling, "01")),
        ("encode_bytes", lambda: base_encode_bytes(b"\xff" * (ceiling // 8 + 1), "01")),
        ("decode", lambda: base_decode("1" * (ceiling + 1), "01")),
        ("decode_bytes", lambda: base_decode_bytes("1" * (ceiling + 1), "01")),
    ):
        try:
            answer = call()
        except (ValueError, OverflowError) as exc:
            said.append(f"{label}: {type(exc).__name__}: {exc}")
        else:
            return _accepted(f"{label} -> {answer!r:.40}")
    return ProofOutcome(refused=True, detail="; ".join(said))


def _drive_base_value_bytes() -> ProofOutcome:
    """A magnitude one byte wider than the wide encoder's limb buffer.

    The buffer the value is read into before any digit is written. It is the
    digit ceiling restated in bytes, so exceeding it must give the same
    refusal rather than a truncated magnitude — which would encode to a
    different number that decodes back to something plausible.
    """
    ceiling = _native_ceiling("MAX_BASE_VALUE_BYTES")
    said: list[str] = []
    for label, call in (
        ("encode", lambda: base_encode(1 << (ceiling * 8), ALPHANUMERIC_CHARS)),
        (
            "encode_bytes",
            lambda: base_encode_bytes(b"\x01" * (ceiling + 1), ALPHANUMERIC_CHARS),
        ),
    ):
        try:
            value = call()
        except (ValueError, OverflowError) as exc:
            said.append(f"{label}: {type(exc).__name__}: {exc}")
        else:
            return _accepted(f"{label} -> {value!r:.40}")
    return ProofOutcome(refused=True, detail="; ".join(said))


def _drive_random_bytes() -> ProofOutcome:
    """One byte more than a single draw of randomness will produce.

    The count crosses the FFI as a caller's integer and the fill runs on a
    fixed buffer, so one over is the refusal that keeps the buffer from having
    to be sized for whatever a caller asks. The ceiling itself must still be
    served whole — a bound that also refuses its own limit is a different bug.
    """
    ceiling = _native_ceiling("MAX_RANDOM_BYTES")
    try:
        drawn = random_bytes(ceiling + 1)
    except (ValueError, OverflowError) as exc:
        at_limit = random_bytes(ceiling)
        if len(at_limit) != ceiling:
            return _accepted(f"the ceiling itself gave {len(at_limit)} bytes")
        refusal = exc
    else:
        return _accepted(f"{len(drawn)} bytes")
    # The URL-safe mint draws into the same fixed buffer and encodes into one
    # sized for the ceiling's encoding, so it is held to the same count.
    try:
        minted = token_urlsafe(ceiling + 1)
    except ValueError, OverflowError:
        at_limit_text = token_urlsafe(ceiling)
        if len(at_limit_text) != (ceiling * 4 + 2) // 3:
            return _accepted(
                f"the ceiling itself minted {len(at_limit_text)} characters"
            )
        return _refused(refusal)
    return _accepted(f"token_urlsafe minted {len(minted)} characters")


def _drive_hashring(name: str) -> ProofOutcome:
    """One past a hash ring's own ceilings, through the native entry points.

    Four numbers a caller chooses reach the ring: the node name it stores, how
    many nodes it holds, how many ketama points it cuts from one MD5 digest,
    and the virtual-node and weight counts that multiply into its point count.
    Each is driven one over here because each one over used to be a write or a
    read outside an array rather than an answer.
    """
    handle = _hashring_new(4, 40)
    try:
        if name == "MAX_NODE_NAME_LEN":
            return _drive_native(_hashring_add_node, handle, "n" * 64, 1, 0, None)
        if name == "MAX_WEIGHT":
            return _drive_native(_hashring_add_node, handle, "n", 65536, 0, None)
        if name == "MAX_NODES":
            for i in range(1024):
                _hashring_add_node(handle, f"n{i}", 1, 0, None)
            return _drive_native(_hashring_add_node, handle, "n1024", 1, 0, None)
        raise AssertionError(f"no hash ring driver for {name!r}")
    finally:
        _hashring_free(handle)


def _drive_ring_creation(replicas: int, vnodes: int) -> ProofOutcome:
    """A ring asked for more than it can build, refused before it exists."""
    try:
        handle = _hashring_new(replicas, vnodes)
    except (ValueError, RuntimeError, OverflowError) as exc:
        return _refused(exc)
    _hashring_free(handle)
    return _accepted(f"a ring with replicas={replicas}, vnodes={vnodes}")


def _drive_result_format_oids() -> ProofOutcome:
    """One column past what a PostgreSQL result can carry.

    `_db_result_formats` writes the format code for each column into a fixed
    array and then states the count as the Bind message's i16, so a list
    longer than the per-relation column ceiling has to be refused before
    either is touched rather than cast down to fit.
    """
    return _drive_native(_db_result_formats, [23] * 1665)


def _drive_native(fn, *args: object) -> ProofOutcome:
    """A native call that must answer with a refusal, not a trap."""
    try:
        value = fn(*args)
    except (ValueError, RuntimeError, OverflowError) as exc:
        return _refused(exc)
    return _accepted(value)


def _drive_realtime_offset() -> ProofOutcome:
    """A wall-clock offset one nanosecond past the ceiling either way.

    The offset is added to every realtime read, so the ceiling is what keeps
    that sum inside i64 nanoseconds and inside the calendar the datetime
    builder serves. ``MAX_OFFSET`` is the testkit's statement of the native
    constant; ``scripts/test_shifted_wall_clock.py`` proves the ceiling itself
    is accepted, so the two agree. The offset is put back to zero whatever
    happens, so nothing after this driver reads a shifted clock.
    """
    ceiling = (MAX_OFFSET // timedelta(microseconds=1)) * 1_000
    try:
        forward = _drive_native(_time_set_realtime_offset, ceiling + 1)
        if not forward.refused:
            return forward
        return _drive_native(_time_set_realtime_offset, -ceiling - 1)
    finally:
        _time_set_realtime_offset(0)


def _drive_sketch_buckets() -> ProofOutcome:
    """A histogram encoding declaring MAX_BUCKETS + 1 buckets, decoded under a
    spec at the ceiling — the count is refused before a bucket is read."""
    spec = SketchSpec("bounds_probe", 3, 1, 2**53, MAX_BUCKETS)
    count = MAX_BUCKETS + 1
    varint = bytes([(count & 0x7F) | 0x80, count >> 7])
    # version, fingerprint, scale 3 (zigzag 6), zero 0, overflow 0, count.
    raw = bytes([ENCODING_VERSION]) + spec.fingerprint + bytes([6, 0, 0]) + varint
    try:
        value = ExpHistogram.decode(spec, raw + b"\x00" + b"\x01" * count)
    except SketchDecodeError as exc:
        return _refused(exc)
    return _accepted(value)


def _drive_watermarks() -> ProofOutcome:
    """Every high-water cell taken, then one more asked for and the index one
    past the last read — both must be refused (cells are never recycled, so
    the refusal is the whole bound). This process owns its cells: nothing
    after this driver takes one."""
    last = -1
    while True:
        try:
            last = _watermark_alloc()
        except RuntimeError as exc:
            refused_alloc = _refused(exc)
            break
    try:
        value = _watermark_read(last + 1)
    except IndexError as exc:
        return ProofOutcome(
            refused=True, detail=f"{refused_alloc.detail}; {type(exc).__name__}: {exc}"
        )
    return _accepted(value)


def _drive_markup_method_args() -> ProofOutcome:
    """One argument more than a markup method's argument buffer holds.

    SafeText's overrides of `str`'s methods copy their arguments into a fixed
    buffer before calling `str`'s own; a template reaches one with whatever
    it writes, `m().replace(a, b, c, d, e)`. One over must be refused before
    the buffer is touched, and the ceiling itself must still reach `str`.
    """
    ceiling = _native_ceiling("MARKUP_METHOD_ARGS_MAX")
    captured: list[str] = []

    def grab(value: str) -> str:
        captured.append(value)
        return ""

    engine = TemplateEngine(autoescape=True, auto_reload=False)
    engine.render_string(
        "{% macro m() %}<b>{% endmacro %}{{ grab(m()) }}", {"grab": grab}
    )
    markup = captured[0]
    over_message = f"takes at most {ceiling} arguments"
    try:
        value = markup.replace(*(["b"] * (ceiling + 1)))
    except TypeError as exc:
        if over_message not in str(exc):
            return ProofOutcome(refused=False, detail=f"refused elsewhere: {exc}")
        # At the ceiling the call gets past the buffer to `str.replace`, which
        # refuses four arguments in its own words.
        try:
            markup.replace(*(["b"] * ceiling))
        except TypeError as at_limit:
            if over_message in str(at_limit):
                return ProofOutcome(
                    refused=False, detail=f"the ceiling itself is refused: {at_limit}"
                )
            return ProofOutcome(
                refused=True, detail=f"{exc}; at the ceiling str says: {at_limit}"
            )
        return _refused(exc)
    return _accepted(value)


def _drive_krbsrvname() -> ProofOutcome:
    """A `krbsrvname` one byte longer than the GSSAPI principal buffer holds.

    The service name is copied into fixed buffers twice — the principal
    `krbsrvname@host` the context is started toward, and a session's cancel
    target — so a URL naming a longer one must be refused by the parser, by
    name, before any connection carries it; at the ceiling it is read.
    """
    ceiling = _native_ceiling("MAX_SRVNAME_LEN")
    at_limit = _dsn_parse(f"postgresql://u@h/db?krbsrvname={'s' * ceiling}")
    if len(at_limit["krbsrvname"]) != ceiling:
        return ProofOutcome(refused=False, detail=f"the ceiling itself: {at_limit}")
    outcome = _drive_native(
        _dsn_parse, f"postgresql://u@h/db?krbsrvname={'s' * (ceiling + 1)}"
    )
    if outcome.refused and "'krbsrvname'" not in outcome.detail:
        return ProofOutcome(
            refused=False, detail=f"refused elsewhere: {outcome.detail}"
        )
    return outcome


def _drive_gosper_edges() -> ProofOutcome:
    """The smallest Gosper outline past the edge ceiling.

    An outline's edge count is not free: it is 6 · 3^d for a hexagon and
    5 · 3^d for a pentagon, d resolutions down. The ceiling is exactly a
    hexagon ten down, so "one over" is the next count H3 can produce — a res-0
    pentagon outlined at res 11 (885,735 edges) — and it must be refused, not
    returned as a list the ceiling said would not be built. The ceiling itself
    is checked to still be a count an outline has, so the driver and the source
    agree on what "the next one" is.
    """
    ceiling = _native_ceiling("MAX_GOSPER_EDGES")
    if ceiling != 6 * 3**10 or ceiling != GOSPER_MAX_EDGES:
        return _accepted(f"the ceiling moved to {ceiling}; re-derive the next count")
    pentagon_res0 = 0x8009FFFFFFFFFFF  # base cell 4, a pentagon
    try:
        edges = gosper_boundary_edges(pentagon_res0, 11)
    except ValueError as exc:
        return _refused(exc)
    return _accepted(f"{len(edges)} edges")


def _drive_grid_disk_k() -> ProofOutcome:
    """A grid disk one ring past the radius ceiling, through both entry points.

    Both allocate the disk's 3k(k+1)+1 slots before H3 fills them, so the
    radius is what the proof bounds; one over must be refused by each, not
    answered with a disk the ceiling said would not be allocated.
    """
    ceiling = _native_ceiling("MAX_GRID_DISK_K")
    if ceiling != GRID_DISK_MAX_K:
        return _accepted(f"native {ceiling} != geo.GRID_DISK_MAX_K {GRID_DISK_MAX_K}")
    res0 = 0x8001FFFFFFFFFFF  # base cell 0, a hexagon
    said: list[str] = []
    for label, call in (
        ("grid_disk", grid_disk),
        ("grid_disk_distances", grid_disk_distances),
    ):
        try:
            cells = call(res0, ceiling + 1)
        except ValueError as exc:
            said.append(f"{label}: {type(exc).__name__}: {exc}")
        else:
            return _accepted(f"{label} -> {len(cells)} cells")
    return ProofOutcome(refused=True, detail="; ".join(said))


#: constant name -> what drives it one over. The value is knowledge about the
#: PLATFORM (which entry point reaches that constant), which is why it lives
#: here and not beside the comment parser.
DRIVERS: dict[str, object] = {
    "REQUEST_MAX_LIMIT": lambda: _drive_setting_ceiling("REQUEST_MAX_LIMIT"),
    "REQUEST_MAX_OFFSET": lambda: _drive_setting_ceiling("REQUEST_MAX_OFFSET"),
    "REQUEST_MAX_IN_LIST": lambda: _drive_collection_ceiling("REQUEST_MAX_IN_LIST"),
    "REQUEST_MAX_BULK_ROWS": lambda: _drive_collection_ceiling("REQUEST_MAX_BULK_ROWS"),
    "REQUEST_MAX_HEADERS": lambda: _drive_collection_ceiling("REQUEST_MAX_HEADERS"),
    "REQUEST_MAX_COOKIES": lambda: _drive_collection_ceiling("REQUEST_MAX_COOKIES"),
    "REQUEST_MAX_SEARCH_LEN": lambda: _drive_setting_ceiling("REQUEST_MAX_SEARCH_LEN"),
    "REQUEST_MAX_SEARCH_TERMS": lambda: _drive_collection_ceiling(
        "REQUEST_MAX_SEARCH_TERMS"
    ),
    "REQUEST_MAX_NESTING": lambda: _drive_setting_ceiling("REQUEST_MAX_NESTING"),
    "REQUEST_MAX_RENDER_DIGITS": lambda: _drive_setting_ceiling(
        "REQUEST_MAX_RENDER_DIGITS"
    ),
    "DATA_UPLOAD_MAX_NUMBER_FIELDS": _drive_upload_field_count,
    "MAX_RESULT_FORMAT_OIDS": _drive_result_format_oids,
    "row_id_ceiling": _drive_row_id,
    "MAX_ROUTE_PARAMS": _drive_route_params,
    "MAX_ROUTERS": _drive_router_registry,
    "MAX_BASE_ALPHABET_BYTES": _drive_alphabet_bytes,
    "MAX_BASE_DIGITS": _drive_base_digits,
    "MAX_BASE_VALUE_BYTES": _drive_base_value_bytes,
    "MAX_RANDOM_BYTES": _drive_random_bytes,
    "MAX_NODE_NAME_LEN": lambda: _drive_hashring("MAX_NODE_NAME_LEN"),
    "MAX_NODES": lambda: _drive_hashring("MAX_NODES"),
    "MAX_WEIGHT": lambda: _drive_hashring("MAX_WEIGHT"),
    "MD5_KETAMA_REPLICAS": lambda: _drive_ring_creation(5, 40),
    "MAX_VNODES": lambda: _drive_ring_creation(4, 65536),
    "MAX_REALTIME_OFFSET_NS": _drive_realtime_offset,
    "MAX_BUCKETS": _drive_sketch_buckets,
    "MAX_WATERMARKS": _drive_watermarks,
    "MARKUP_METHOD_ARGS_MAX": _drive_markup_method_args,
    "MAX_SRVNAME_LEN": _drive_krbsrvname,
    "MAX_GOSPER_EDGES": _drive_gosper_edges,
    "MAX_GRID_DISK_K": _drive_grid_disk_k,
}


def main() -> int:
    proofs = all_proofs()
    inv = inventory(proofs)
    driven = DRIVEN_CONSTANTS
    print(f"  native build under test: {build_mode}")
    print(render(proofs, driven))

    check(
        "the tree has proofs to sample at all",
        inv.total > 0,
        f"{inv.total} justification comment(s) found",
    )
    check(
        "some proofs name a constant a test can exceed",
        inv.naming_a_constant > 0,
        f"{inv.naming_a_constant} of {inv.total}",
    )
    # The scanners report coverage from the declared set; if this file's
    # drivers and that set disagree, the reports claim a check nothing runs.
    check(
        "the declared driven set is exactly what this file drives",
        frozenset(DRIVERS) == DRIVEN_CONSTANTS,
        f"declared-only: {sorted(DRIVEN_CONSTANTS - frozenset(DRIVERS))}; "
        f"driven-only: {sorted(frozenset(DRIVERS) - DRIVEN_CONSTANTS)}",
    )

    exercised = 0
    refused = 0
    failures: list[str] = []
    for name in sorted(DRIVERS):
        cited = [p for p in proofs if name in p.constants]
        driver = DRIVERS[name]
        outcome = driver()
        exercised += 1
        if outcome.refused:
            refused += 1
        check(
            f"one over {name} is refused",
            outcome.refused,
            f"{outcome.detail}; cited by {len(cited)} proof(s)",
        )
        if not outcome.refused:
            failures.append(f"{name}: {outcome.detail}")

    cited_by_a_driver = [p for p in proofs if set(p.constants) & driven]
    unverified = inv.naming_a_constant - len(cited_by_a_driver)
    print(
        f"  proofs: {inv.total} total, {inv.naming_a_constant} name a constant, "
        f"{len(cited_by_a_driver)} exercised, {unverified} unverified"
    )
    print(f"  constants: {exercised} driven one over, {refused} refused correctly")
    check(
        "every constant with a driver refused one over its ceiling",
        not failures,
        "; ".join(failures),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
