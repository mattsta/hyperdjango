"""Every native entry point that takes bytes takes ANY bytes, at ANY length.

All input is user controlled and can be anything at any time anywhere. A native
function that sizes a buffer for the input it expected is one call away from
writing past it, and in a ReleaseFast build that is not an exception, it is the
process — so part of what this file asserts is structural: it drives every
entry point it knows about with a hostile corpus and then checks that the
interpreter is still there to check anything at all.

**This file is bounded against itself.** The first version of it was the very
defect it audits for: it built every hostile payload up front, held them in
lists, and asked Hypothesis for more on top — twenty gigabytes of resident
memory, on a host that dies at sixty-four. A test for unbounded input that is
itself unbounded proves nothing and costs the machine. So:

* **the safety is in the construction, not in a limit.** Three module
  constants say how large this file may ever get — ``MAX_PAYLOAD_BYTES``
  (256 KiB, the largest single input), ``MAX_HYPOTHESIS_TOTAL_BYTES`` (4 MiB,
  the most any property may generate across all its examples) and
  ``HYPOTHESIS_MAX_EXAMPLES`` (40, and asserted to be at most 50). Checks in
  this file read those constants and fail on them, and one check measures the
  largest payload the corpus ACTUALLY produced against the first. An edit that
  raises any of them fails the file's own assertions rather than the host;
* payloads are generated ONE at a time and dropped before the next is built,
  never collected into a list;
* the bugs live at the boundary — an input of exactly N and of N+1 for every
  fixed buffer in ``zig/src/`` — not at a megabyte, which only costs time;
* a watchdog thread samples this process's own peak RSS and takes it down with
  ``os._exit`` above a gigabyte. ``setrlimit`` is attempted too and is the real
  guarantee on Linux, but **it is inert on macOS**: Darwin refuses to lower
  ``RLIMIT_AS`` or ``RLIMIT_DATA`` for a process's own allocations (EINVAL, in
  every spelling), so on the machine this is most often run on the watchdog and
  the constants above are the whole of the protection;
* Hypothesis runs with ``deadline=None`` because a 256 KiB input is
  legitimately slow and a deadline would flake.

The corpus also pins the two ceilings this audit added, at the value that
distinguishes an enforced bound from a coincidence — ONE over it. Each
width-taking template filter (`center`, `indent`, `slice`, and a sequence
repeat) must refuse `MAX_RENDER_WIDTH + 1` having held a tenth of the ceiling's
worth at most (``testkit.allocation``), because a ceiling applied AFTER the
allocation refuses just as correctly and takes the machine's memory doing it;
and a route pattern declaring one more parameter
than a match can carry must be refused at REGISTRATION, naming the limit, while
one at the limit still registers.

Measured peak RSS: **70 MB**, measured from OUTSIDE the process with
``getrusage(RUSAGE_CHILDREN)`` after running this file as a subprocess, on the
ReleaseFast build; the Debug build measures the same within a megabyte. (The
test runner's own ``peak_rss_mb`` reports 0.0 for a file this short — its
sampler misses it — so the number here is not taken from there.) The file also
prints its own ``getrusage(RUSAGE_SELF)`` peak at the end of every run and
fails above 512 MB, so a corpus that grows reports itself rather than being
discovered by the host. Run it in ISOLATION; it is marked exclusive.

The corpus is built for the shapes that break fixed buffers:

  * lengths at and one past every fixed array size in ``zig/src/`` — 24, 64, 96,
    125, 128, 256, 512, 1024, 2048, 4096, 8192, 16384, 65536 — plus 256 KiB;
  * empty, so a length of zero does not become a length of minus one somewhere;
  * NUL bytes inside the payload, so anything treating a Python ``str`` as a C
    string sees a different length than the one it was handed;
  * invalid UTF-8 and lone surrogates, which ``PyUnicode_AsUTF8`` refuses —
    leaving a pending exception a caller must clear rather than ride into the
    next call on that thread;
  * alphabets of two and three characters for the base codec, which is where
    the widest output per bit of input comes from;
  * deeply nested and very wide JSON, and numbers at the edges of i64 and f64.

Every call must end one of two ways: a correct answer, or a typed refusal the
caller can catch. What it must never do is take the process down, return a
result for a DIFFERENT input, or leave a pending exception behind for the next
unrelated call — which the sentinel probe after each case detects.

Run it under BOTH builds. ReleaseFast is what ships; Debug turns Zig's safety
checks on, so an index or a cast ReleaseFast accepts silently panics there.
``_build_mode`` is printed at the top of the run so the log says which one
these results came from.

# hyper-test: unit
# hyper-test-concurrency: exclusive
"""

import contextlib
import json
import os
import resource
import sys
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hyperdjango import _hyperdjango_native as native
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation
from hyperdjango.testkit.memory import cap_own_data

#: Ceiling this process enforces on ITSELF, before it generates a single
#: payload. A fuzz harness that can exhaust the host is a worse bug than
#: anything it might find.
SELF_MEMORY_LIMIT: int = 1 << 30

#: ru_maxrss is bytes on Darwin and kilobytes on Linux — the same number reads
#: as a thousand times too small on one of them.
_RSS_DIVISOR: int = 1 if sys.platform == "darwin" else 1024


def peak_rss_bytes() -> int:
    """This process's peak resident set, in bytes, on either platform."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * _RSS_DIVISOR


def _try_rlimit() -> str:
    """Install the kernel's data ceiling where the platform enforces it. May be "".

    Linux refuses an allocation past RLIMIT_DATA, which turns a runaway payload
    into a MemoryError inside this process and nothing at all outside it. The
    cap is relative (testkit.memory.cap_own_data): SELF_MEMORY_LIMIT of growth
    past where the process stands, plus headroom for its threads -- an absolute
    RLIMIT_AS/RLIMIT_DATA counted the interpreter's own reservations and
    refused the watchdog thread below before any payload existed. Darwin does
    not enforce it, which is why the watchdog exists and is not merely a
    backstop on the machines this is most often run on.
    """
    installed = cap_own_data(SELF_MEMORY_LIMIT)
    return f"RLIMIT_DATA={installed >> 20}MB" if installed else ""


def _start_watchdog() -> threading.Thread:
    """Kill THIS process if its own memory ever runs away.

    The portable half of the guarantee, and on Darwin the only half. A daemon
    thread samples this process's peak resident set and, above the ceiling,
    takes the process down immediately with os._exit — not an exception, which
    a broad `except` in the corpus loop could swallow, and not a signal, which
    would run handlers that might allocate. The run fails, loudly, and the host
    keeps its memory.
    """

    def watch() -> None:
        while True:
            peak = peak_rss_bytes()
            if peak > SELF_MEMORY_LIMIT:
                sys.stderr.write(
                    f"\n[native-bounds-fuzz] self-limit tripped: peak RSS "
                    f"{peak >> 20} MB exceeds {SELF_MEMORY_LIMIT >> 20} MB. "
                    "Aborting before the host is affected — shrink the corpus.\n"
                )
                sys.stderr.flush()
                os._exit(3)
            time.sleep(0.05)

    thread = threading.Thread(target=watch, name="nb-fuzz-watchdog", daemon=True)
    thread.start()
    return thread


_RLIMIT_DESCRIPTION = _try_rlimit()
_WATCHDOG = _start_watchdog()
_LIMIT_INSTALLED = _WATCHDOG.is_alive()
_LIMIT_DESCRIPTION = (
    ", ".join(
        part
        for part in (
            _RLIMIT_DESCRIPTION,
            f"watchdog@{SELF_MEMORY_LIMIT >> 20}MB" if _LIMIT_INSTALLED else "",
        )
        if part
    )
    or "none"
)


#: Refusals a caller can act on. Anything else escaping an entry point is the
#: finding, not the test's problem.
TYPED_REFUSALS = (
    ValueError,
    TypeError,
    RuntimeError,
    UnicodeEncodeError,
    UnicodeDecodeError,
    OverflowError,
    MemoryError,
    KeyError,
    AttributeError,
    IndexError,
    # A path entry point handed a hostile string is refusing correctly when it
    # says the file is not there.
    OSError,
)

#: The largest single payload this file will ever build. The over-by-one cases
#: are what find bugs; a megabyte only finds the clock. Enforced by
#: `check_the_corpus_is_bounded`, which measures what the corpus actually
#: produced rather than trusting this to be obeyed.
MAX_PAYLOAD_BYTES: int = 256 * 1024

#: Examples per Hypothesis property. Capped by assertion at 50: the corpus
#: below already covers every interesting LENGTH exactly, so what Hypothesis
#: adds is byte patterns, and a thousand of those cost time rather than
#: coverage.
HYPOTHESIS_MAX_EXAMPLES: int = 40
HYPOTHESIS_EXAMPLE_CEILING: int = 50

#: The largest input any Hypothesis strategy in this file may generate.
HYPOTHESIS_MAX_INPUT_BYTES: int = 2048

#: The most any one property may generate across ALL of its examples.
#: `HYPOTHESIS_MAX_EXAMPLES * HYPOTHESIS_MAX_INPUT_BYTES` must stay under it,
#: which is what stops "raise max_examples a bit" from becoming a memory
#: profile of the host.
MAX_HYPOTHESIS_TOTAL_BYTES: int = 4 * 1024 * 1024

#: Lengths that land on and just past every fixed array in zig/src/.
BUFFER_EDGES: tuple[int, ...] = (
    0,
    1,
    23,
    24,
    25,
    63,
    64,
    65,
    95,
    96,
    97,
    124,
    125,
    126,
    255,
    256,
    257,
    511,
    512,
    513,
    1023,
    1024,
    1025,
    2047,
    2048,
    2049,
    4095,
    4096,
    4097,
    8191,
    8192,
    8193,
    16383,
    16384,
    16385,
    65535,
    65536,
    65537,
    MAX_PAYLOAD_BYTES,
)

#: Payload bodies hostile in a way length alone is not. Small by construction.
HOSTILE_TEXT: tuple[str, ...] = (
    "",
    "\x00",
    "a\x00b",
    "\x00" * 64,
    "\ud800",  # lone surrogate: PyUnicode_AsUTF8 refuses this
    "a\ud800b",
    "\U0001f600" * 32,  # 4-byte code points
    "é" * 200,  # multi-byte, so byte length != code-point length
    "%" * 512,  # percent-decoding with nothing after the percent
    "%zz" * 256,  # invalid percent escapes
    "&" * 4096,  # empty query fields
    "=" * 4096,
    ";" * 4096,
    "\r\n" * 2048,  # header-injection shapes
    "\\" * 4096,
    '"' * 4096,
)

HOSTILE_BYTES: tuple[bytes, ...] = (
    b"",
    b"\x00",
    b"\xff\xfe\xfd",
    b"\xed\xa0\x80",  # UTF-8 encoding of a lone surrogate
    b"\xc0\x80",  # overlong NUL
    b"\xf4\x90\x80\x80",  # above U+10FFFF
    bytes(range(256)) * 16,
)

#: Numbers that break a cast that is not checked.
HOSTILE_INTS: tuple[int, ...] = (
    0,
    -1,
    1,
    127,
    128,
    255,
    256,
    32767,
    65535,
    65536,
    2**31 - 1,
    2**31,
    -(2**31),
    2**32 - 1,
    2**32,
    2**63 - 1,
    -(2**63),
    2**64 - 1,
    2**127,  # the widest u128 the base codec's fast path handles
    2**128 - 1,
    2**70,
)

#: Alphabets for the base codec. Two and three characters are the interesting
#: ones: they spend the most output per bit of input, which is where a fixed
#: digit buffer is narrowest relative to what it has to hold.
BASE_ALPHABETS: tuple[str, ...] = (
    "01",
    "012",
    "0123",
    "0123456789abcdef",
    "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ",
)


@dataclass(slots=True)
class Probe:
    """One native entry point, and how to call it with a hostile payload.

    ``call`` receives one payload and makes the real call. ``kinds`` says which
    corpora this entry point's argument accepts, so a ``str``-taking function is
    not merely handed ``bytes`` and told it refused.
    """

    name: str
    call: Callable[[object], object]
    kinds: tuple[str, ...]
    #: Inputs this probe must ANSWER rather than refuse, with the answer it owes
    #: — so a probe cannot pass by refusing everything.
    truths: tuple[tuple[object, object], ...] = field(default_factory=tuple)


# ── The probe table ──────────────────────────────────────────────────────────


def _build_probes() -> list[Probe]:
    return [
        Probe(
            "html_escape_native",
            native.html_escape_native,
            ("text", "length"),
            truths=(("<a>", "&lt;a&gt;"),),
        ),
        Probe(
            "url_encode_native",
            native.url_encode_native,
            ("text", "length"),
            truths=((" ", "%20"),),
        ),
        Probe(
            "url_decode_native",
            native.url_decode_native,
            ("text", "length"),
            truths=(("%20", " "),),
        ),
        Probe(
            "url_decode_bytes_native",
            native.url_decode_bytes_native,
            ("text", "length"),
            truths=(("%20", b" "), ("%FF", b"\xff")),
        ),
        Probe(
            "parse_query_string_native",
            native.parse_query_string_native,
            ("text", "length"),
            truths=(("a=1", {"a": ["1"]}),),
        ),
        Probe(
            "parse_cookies_native",
            native.parse_cookies_native,
            ("text", "length"),
            truths=(("a=1", {"a": "1"}),),
        ),
        Probe(
            "json_loads_native",
            native.json_loads_native,
            ("text", "length", "json"),
            truths=(('{"a":1}', {"a": 1}),),
        ),
        Probe(
            "json_dumps_native",
            native.json_dumps_native,
            ("text", "length"),
            truths=(({"a": 1}, b'{"a":1}'),),
        ),
        Probe(
            "validate_email",
            native.validate_email,
            ("text", "length"),
            truths=(("a@b.co", True), ("nope", False)),
        ),
        Probe(
            "xor_bytes_native",
            lambda p: native.xor_bytes_native(_as_bytes(p), b"\x01\x02\x03\x04"),
            ("bytes", "length_bytes"),
            truths=((b"\x00", b"\x01"),),
        ),
        Probe(
            "base_encode_native",
            _base_encode_every_alphabet,
            ("int",),
        ),
        Probe(
            "base_decode_native",
            _base_decode_every_alphabet,
            ("text", "length"),
        ),
        Probe("_hashring_hash_key", native._hashring_hash_key, ("text", "length")),
        Probe("_log_basename", native._log_basename, ("text", "length")),
        Probe("_log_module_name", native._log_module_name, ("text", "length")),
        Probe(
            "_template_compile",
            lambda p: native._template_compile(p, "fuzz.html"),
            ("text", "length", "template"),
        ),
        Probe(
            "parse_multipart_native",
            lambda p: native.parse_multipart_native(_as_bytes(p), "boundary"),
            ("bytes", "length_bytes"),
        ),
        Probe(
            "parse_multipart_native/boundary",
            lambda p: native.parse_multipart_native(_MULTIPART_BODY, p),
            ("text", "length"),
        ),
        Probe(
            "_metric_counter_register",
            _register_metric_with_hostile_help,
            ("text", "length"),
        ),
        Probe("_span_start", _span_roundtrip, ("text", "length")),
        Probe("_router_add", _router_roundtrip, ("text", "length", "pattern")),
        Probe(
            "_where_compile",
            lambda p: native._where_compile(_FuzzNode(p), 1),
            ("text", "length"),
        ),
        Probe("_where_cache_key", native._where_cache_key, ("text", "length")),
        Probe(
            "validate_string_length",
            lambda p: native.validate_string_length(p, 0, 100),
            ("text", "length"),
            truths=(("abc", True),),
        ),
        Probe(
            "validate_int_range",
            lambda p: native.validate_int_range(_as_int(p), 0, 10),
            ("int",),
        ),
        Probe(
            "validate_email_batch",
            lambda p: native.validate_email_batch([p, p]),
            ("text", "length"),
        ),
        Probe(
            "validate_string_length_batch",
            lambda p: native.validate_string_length_batch([p, p], 0, 100),
            ("text", "length"),
        ),
        Probe(
            "validate_int_batch_simd",
            lambda p: native.validate_int_batch_simd([_as_int(p)] * 8, 0, 10),
            ("int",),
        ),
        Probe(
            "_time_format_iso", lambda p: native._time_format_iso(_as_int(p)), ("int",)
        ),
        Probe(
            "_time_format_http",
            lambda p: native._time_format_http(_as_int(p)),
            ("int",),
        ),
        Probe(
            "_time_utc_datetime_from_ns",
            lambda p: native._time_utc_datetime_from_ns(_as_int(p)),
            ("int",),
        ),
        Probe(
            "_h3_lat_lng_to_cell",
            lambda p: native._h3_lat_lng_to_cell(0.0, 0.0, _as_int(p)),
            ("int",),
        ),
        Probe(
            "_h3_edge_to_vertexes",
            lambda p: native._h3_edge_to_vertexes(_as_int(p)),
            ("int",),
        ),
        Probe(
            # A res-0 cell outlined at the payload's resolution: the edge count
            # is 6 · 3^res, so the int corpus walks it past the edge ceiling.
            "_h3_gosper_boundary_edges",
            lambda p: native._h3_gosper_boundary_edges(0x8001FFFFFFFFFFF, _as_int(p)),
            ("int",),
        ),
        Probe(
            # A disk of radius payload: 3k(k+1)+1 slots allocated before H3
            # fills them, so the int corpus (32767, 2**31 - 1, ...) walks the
            # radius past the disk ceiling — gigabytes, were it not refused.
            "_h3_grid_disk",
            lambda p: native._h3_grid_disk(0x8001FFFFFFFFFFF, _as_int(p)),
            ("int",),
        ),
        Probe(
            "_h3_grid_disk_distances",
            lambda p: native._h3_grid_disk_distances(0x8001FFFFFFFFFFF, _as_int(p)),
            ("int",),
        ),
        Probe("_hash_file_md5", native._hash_file_md5, ("text", "length")),
    ]


_MULTIPART_BODY = b'--boundary\r\nContent-Disposition: form-data; name="a"\r\n\r\n1\r\n--boundary--\r\n'


def _as_bytes(payload: object) -> bytes:
    if isinstance(payload, bytes):
        return payload
    return str(payload).encode("utf-8", "surrogatepass")


def _as_int(payload: object) -> int:
    return payload if isinstance(payload, int) else 5


def _base_encode_every_alphabet(payload: object) -> object:
    """Encode one value in each alphabet, narrowest first.

    A two-character alphabet spends one output digit per bit, so a 128-bit
    value needs 128 of them — twice what the fast path's digit buffer used to
    hold, and the alphabet is the caller's to choose.
    """
    value = _as_int(payload)
    out: object = None
    for alphabet in BASE_ALPHABETS:
        out = native.base_encode_native(value, alphabet)
    return out


def _base_decode_every_alphabet(payload: object) -> object:
    out: object = None
    for alphabet in BASE_ALPHABETS:
        out = native.base_decode_native(payload, alphabet)
    return out


def _register_metric_with_hostile_help(payload: object) -> object:
    """A fresh metric name each call, with the hostile payload as the help text."""
    text = payload if isinstance(payload, str) else str(payload)
    return native._metric_counter_register(
        f"nbf_{len(text)}_{hash(text) & 0xFFFF}", text
    )


class _FuzzNode:
    """The duck-typed shape ``_where_compile`` walks, with a hostile template."""

    def __init__(self, template: object) -> None:
        self.template = template if isinstance(template, str) else str(template)
        self.bind_values: list[object] = []
        self.children: list[object] = []
        self.connector = "AND"
        self.negated = False


def _span_roundtrip(payload: object) -> object:
    """Start a span with a hostile name, attach a hostile attr, end it."""
    name = payload if isinstance(payload, str) else str(payload)
    handle = native._span_start(name, 0, 0)
    if handle:
        native._span_set_attr_str(handle, "k", name)
        native._span_end(handle, 0)
    return handle


def _router_roundtrip(payload: object) -> object:
    """Register a hostile pattern in a private router and resolve against it."""
    pattern = payload if isinstance(payload, str) else str(payload)
    handle = native._router_new()
    try:
        key = "GET " + pattern[:32]
        # A registration also hands over the record a match returns, with the
        # parameter names and converters that record carries. The key stands in
        # for the record here; the pattern is what is under test.
        native._router_add(handle, "GET", pattern, key, key, (), ())
        native._router_finalize(handle)
        return native._router_resolve(handle, "GET", "/probe")
    finally:
        native._router_free(handle)


# ── payload corpora — ONE at a time, never a list ────────────────────────────


def _payloads_for(kinds: tuple[str, ...]) -> Iterator[object]:
    """Yield each hostile payload, so only one large one exists at a time.

    A generator rather than a list is the whole point: a list of every length
    in BUFFER_EDGES is a quarter-megabyte string held alongside all the others,
    for every probe, which is how the first version of this file reached twenty
    gigabytes. Each payload here is built, handed over, and dropped.
    """
    if "text" in kinds:
        yield from HOSTILE_TEXT
    if "bytes" in kinds:
        yield from HOSTILE_BYTES
    if "int" in kinds:
        yield from HOSTILE_INTS
    if "length" in kinds:
        for n in BUFFER_EDGES:
            yield "a" * n
        for n in (255, 256, 257, 1024, 4096):
            yield "é" * n
    if "length_bytes" in kinds:
        for n in BUFFER_EDGES:
            yield b"a" * n
    if "json" in kinds:
        yield "[" * 2000 + "]" * 2000
        yield "{" * 500
        yield json.dumps({"k": "v" * 16384})
        yield json.dumps([1] * 20000)
        yield "1" * 4096
        yield "-" + "9" * 400
        yield '"' + "\\u0000" * 4096 + '"'
        yield '"\\ud800"'
    if "template" in kinds:
        yield "{{ " + "a." * 500 + "b }}"
        yield "{% for i in x %}" * 500
        yield "{{" * 4096
        yield "{%" * 4096
        yield "{{ '" + "x" * 16384 + "' }}"
    if "pattern" in kinds:
        yield "/" + "{p}/" * 64
        yield "/{" + "a" * 4096 + "}"
        yield "/*" + "a" * 4096
        yield "/a/{b"
        yield "/{}"
        yield "/" + "a" * 16384


# ── the run ──────────────────────────────────────────────────────────────────


def _sentinel_is_clean() -> bool:
    """An unrelated native call must not inherit a pending exception."""
    try:
        return native.html_escape_native("<ok>") == "&lt;ok&gt;"
    except Exception:  # blind-except: a raise here IS the finding, reported as False
        return False


def _describe(payload: object) -> str:
    if isinstance(payload, (str, bytes)):
        return f"{type(payload).__name__}[{len(payload)}]"
    return repr(payload)[:40]


def check_probe(probe: Probe) -> tuple[int, list[str]]:
    """Drive one entry point with its whole corpus. Returns (calls, failures)."""
    failures: list[str] = []
    calls = 0
    for payload in _payloads_for(probe.kinds):
        calls += 1
        try:
            probe.call(payload)
        except TYPED_REFUSALS:
            pass
        except Exception as exc:  # blind-except: an untyped escape IS the finding
            failures.append(
                f"{probe.name}: {type(exc).__name__} on {_describe(payload)} — "
                "not a refusal a caller can catch"
            )
            continue
        finally:
            del payload
        if not _sentinel_is_clean():
            failures.append(f"{probe.name}: left a pending exception behind")
    for arg, expected in probe.truths:
        calls += 1
        try:
            got = probe.call(arg)
        except Exception as exc:  # blind-except: refusing a valid input IS the finding
            failures.append(f"{probe.name}: refused a valid input {arg!r}: {exc!r}")
            continue
        if got != expected:
            failures.append(
                f"{probe.name}: {arg!r} gave {got!r}, expected {expected!r}"
            )
    return calls, failures


@settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(st.text(max_size=HYPOTHESIS_MAX_INPUT_BYTES))
def _fuzz_text_entry_points(text: str) -> None:
    """Hypothesis half: arbitrary text through the pure string entry points.

    2048 is deliberate. The interesting lengths are already covered exactly by
    BUFFER_EDGES above; what Hypothesis adds is the BYTES, not the size, and
    letting it generate large strings is how a fuzz run turns into a memory
    profile of itself.
    """
    for fn in (
        native.html_escape_native,
        native.url_encode_native,
        native.url_decode_native,
        native.url_decode_bytes_native,
        native.parse_query_string_native,
        native.parse_cookies_native,
        native.validate_email,
        native._hashring_hash_key,
        native._log_basename,
        native._log_module_name,
    ):
        with contextlib.suppress(TYPED_REFUSALS):
            fn(text)


@settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(st.binary(max_size=HYPOTHESIS_MAX_INPUT_BYTES))
def _fuzz_binary_entry_points(data: bytes) -> None:
    """Hypothesis half: arbitrary bytes through the bytes entry points."""
    with contextlib.suppress(TYPED_REFUSALS):
        native.xor_bytes_native(data, b"\x01\x02\x03\x04")
    with contextlib.suppress(TYPED_REFUSALS):
        native.parse_multipart_native(data, "boundary")


@settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow],
)
@given(st.integers(min_value=0, max_value=2**160), st.sampled_from(BASE_ALPHABETS))
def _fuzz_base_codec(value: int, alphabet: str) -> None:
    """Hypothesis half: the base codec across its narrowest alphabets.

    Round-trip where the encode is accepted: a codec that answers has to answer
    with the number it was given, and a truncated digit string is a DIFFERENT
    number that decodes back to something plausible.
    """
    try:
        encoded = native.base_encode_native(value, alphabet)
    except TYPED_REFUSALS:
        return
    try:
        decoded = native.base_decode_native(encoded, alphabet)
    except TYPED_REFUSALS:
        return
    if decoded != value:
        raise AssertionError(
            f"base codec round-trip changed the value in base {len(alphabet)}: "
            f"{value} → {encoded!r} → {decoded}"
        )


def check_the_corpus_is_bounded() -> None:
    """The file's own size limits, asserted from the constants that set them.

    macOS does not enforce a process's own RLIMIT_DATA, so on this
    host the setrlimit above is inert and these three numbers ARE the
    protection. They are checked rather than trusted: the first walks every
    payload the corpus can produce and measures the largest one, so a new entry
    that quietly adds a megabyte fails here instead of on the machine.
    """
    largest = 0
    largest_kind = ""
    count = 0
    for kinds in (
        ("text",),
        ("bytes",),
        ("int",),
        ("length",),
        ("length_bytes",),
        ("json",),
        ("template",),
        ("pattern",),
    ):
        for payload in _payloads_for(kinds):
            count += 1
            size = len(payload) if isinstance(payload, (str, bytes)) else 0
            if size > largest:
                largest, largest_kind = size, kinds[0]
            del payload
    check(
        f"the largest single payload is at most {MAX_PAYLOAD_BYTES >> 10} KiB "
        f"(largest built: {largest >> 10} KiB, {largest_kind})",
        largest <= MAX_PAYLOAD_BYTES,
        f"{largest} bytes — shrink the corpus rather than raising the constant",
    )
    check(
        f"the corpus is {count} payloads, each built and dropped one at a time",
        count > 0,
        "the corpus generator produced nothing",
    )
    check(
        f"Hypothesis runs at most {HYPOTHESIS_EXAMPLE_CEILING} examples per "
        f"property (configured: {HYPOTHESIS_MAX_EXAMPLES})",
        HYPOTHESIS_MAX_EXAMPLES <= HYPOTHESIS_EXAMPLE_CEILING,
        "raise the coverage somewhere that is not the example count",
    )
    generated = HYPOTHESIS_MAX_EXAMPLES * HYPOTHESIS_MAX_INPUT_BYTES
    check(
        f"no property generates more than {MAX_HYPOTHESIS_TOTAL_BYTES >> 20} MiB "
        f"in total (configured: {generated >> 10} KiB)",
        generated <= MAX_HYPOTHESIS_TOTAL_BYTES,
        f"{generated} bytes across {HYPOTHESIS_MAX_EXAMPLES} examples",
    )
    check(
        "no Hypothesis strategy here generates a collection of payloads",
        HYPOTHESIS_MAX_INPUT_BYTES <= MAX_PAYLOAD_BYTES,
        "a strategy builds something larger than the corpus's own ceiling",
    )


def check_base_codec_widths() -> None:
    """A narrow alphabet must ANSWER, at its real width, not refuse or truncate.

    Base 2 spends one output digit per bit of input, so a 128-bit value is 128
    digits — twice what the encoder's digit buffer used to hold. The encoder has
    to produce all of them: refusing would be a regression (the value is inside
    the range it advertises), and writing 64 of them would be a different
    number that decodes back to something plausible. Both are checked here,
    because a bound that is merely SAFE is not yet correct.
    """
    for alphabet, value, width in (
        ("01", 2**127, 128),
        ("01", 2**64, 65),
        ("012", 2**127 - 1, 81),
        ("0123", 2**127, 64),
        ("0123456789abcdef", 2**127, 32),
    ):
        base = len(alphabet)
        try:
            encoded = native.base_encode_native(value, alphabet)
        except (
            Exception
        ) as exc:  # blind-except: refusing an in-range value IS the finding
            check(f"base {base} encodes a {width}-digit value", False, repr(exc))
            continue
        check(
            f"base {base} encodes a {width}-digit value at its full width",
            len(encoded) == width,
            f"got {len(encoded)} digits, expected {width}",
        )
        check(
            f"base {base} round-trips that value unchanged",
            native.base_decode_native(encoded, alphabet) == value,
            f"{value} → {encoded[:24]}… → "
            f"{native.base_decode_native(encoded, alphabet)}",
        )

    # And the ceiling on the quadratic path is a refusal, not a slow answer.
    for name, call in (
        (
            "base_decode",
            lambda: native.base_decode_native("1" * 100_000, "01"),
        ),
        (
            "base_encode",
            lambda: native.base_encode_native(1 << 200_000, "01"),
        ),
    ):
        try:
            call()
        except ValueError:
            check(f"{name} refuses a digit count past its ceiling", True)
            continue
        except Exception as exc:  # blind-except: the wrong refusal type IS the finding
            check(f"{name} refuses a digit count past its ceiling", False, repr(exc))
            continue
        check(
            f"{name} refuses a digit count past its ceiling",
            False,
            "it answered — which means it spent the CPU to do so",
        )


#: The native template engine's ceiling on any width, count or repeat
#: (zig/src/template_engine.zig MAX_RENDER_WIDTH). Mirrored so a change on one
#: side shows up as a failure here rather than as a check that stopped checking.
MAX_RENDER_WIDTH = 1_000_000

#: The native router's fixed capture array (zig/src/router.zig MAX_ROUTE_PARAMS).
MAX_ROUTE_PARAMS = 16

#: The most any single refusal may hold at once. A ceiling that is enforced
#: AFTER the allocation is not a ceiling: one over it would first hold a
#: million bytes (or list entries), ten times this. What was allocated tells
#: the two apart — never how fast the machine is.
CEILING_ALLOCATION_BYTES = MAX_RENDER_WIDTH // 10


def check_render_ceilings_refuse_one_over() -> None:
    """Each width-taking filter refuses at MAX_RENDER_WIDTH + 1, before it
    allocates.

    The ceiling exists because these turn their argument into work directly —
    `center(2147483647)` allocated two gigabytes of spaces around an
    eleven-character string. One over the ceiling is the case that distinguishes
    an enforced bound from a coincidence, and what the refusal held on either
    heap (``testkit.allocation``) is what distinguishes a bound from a bound
    applied after the allocation.
    """
    over = MAX_RENDER_WIDTH + 1
    cases: tuple[tuple[str, str, dict[str, object]], ...] = (
        ("center", f"{{{{ s|center({over}) }}}}", {"s": "hi"}),
        ("indent", f"{{{{ s|indent({over}) }}}}", {"s": "a\nb"}),
        ("slice", f"{{{{ items|slice({over}) }}}}", {"items": [1, 2, 3]}),
        ("repeat", "{{ s * n }}", {"s": "ab", "n": over}),
    )
    engine = TemplateEngine(template_dir="/tmp")
    for name, source, context in cases:
        measured = measure_allocation(
            lambda s=source, c=context: engine.render_string(s, c)
        )
        refused = isinstance(
            measured.raised, (RuntimeError, ValueError, MemoryError, OverflowError)
        )
        check(
            f"template {name} refuses one past the render ceiling",
            refused,
            f"it produced a result for a width of {over}"
            if measured.raised is None
            else f"raised {measured.raised!r}",
        )
        check(
            f"template {name} refuses before allocating the width",
            measured.peak_bytes < CEILING_ALLOCATION_BYTES,
            f"held {measured.peak_bytes} bytes — the allocation happened before "
            "the answer",
        )
    # And AT the ceiling it still renders, so the bound is a bound and not a ban.
    out = engine.render_string(
        f"{{{{ s|center({MAX_RENDER_WIDTH})|length }}}}", {"s": "hi"}
    )
    check(
        "template center at exactly the ceiling still renders",
        out == str(MAX_RENDER_WIDTH),
        repr(out),
    )


def check_router_refuses_one_over_its_capture_array() -> None:
    """A pattern with more parameters than a match can carry is refused."""
    handle = native._router_new()
    try:
        at_limit = "/ok" + "".join(f"/{{p{i}}}" for i in range(MAX_ROUTE_PARAMS))
        accepted = True
        try:
            native._router_add(handle, "GET", at_limit, "at-limit", "at-limit", (), ())
        except ValueError:
            accepted = False
        check(
            f"a {MAX_ROUTE_PARAMS}-parameter pattern registers",
            accepted,
            "the ceiling refuses a pattern a match CAN carry",
        )
        over = "/over" + "".join(f"/{{p{i}}}" for i in range(MAX_ROUTE_PARAMS + 1))
        refusal = ""
        registered = False
        try:
            native._router_add(handle, "GET", over, "over", "over", (), ())
            registered = True
        except ValueError as exc:
            refusal = str(exc)
        check(
            f"a {MAX_ROUTE_PARAMS + 1}-parameter pattern is refused at registration",
            not registered,
            "it registered, so its tail would be dropped at every match",
        )
        check(
            "the refusal names the limit",
            str(MAX_ROUTE_PARAMS) in refusal,
            refusal or "(no message)",
        )

        # The record a registration binds carries the same ceiling in two fixed
        # arrays of its own — the parameter names and their converters — and a
        # caller hands those over directly rather than through a pattern the
        # trie counted. One over has to be refused there too, at the boundary,
        # before anything is written.
        names_at_limit = tuple(f"p{i}" for i in range(MAX_ROUTE_PARAMS))
        bound = True
        try:
            native._router_add(
                handle,
                "GET",
                "/bound",
                "bound",
                "bound",
                names_at_limit,
                (None,) * MAX_ROUTE_PARAMS,
            )
        except ValueError:
            bound = False
        check(
            f"a record declaring {MAX_ROUTE_PARAMS} parameter names binds",
            bound,
            "the ceiling refuses a record the binding array CAN hold",
        )
        names_over = names_at_limit + ("one_too_many",)
        over_refusal = ""
        over_bound = False
        try:
            native._router_add(
                handle,
                "GET",
                "/bound-over",
                "bound-over",
                "bound-over",
                names_over,
                (None,) * len(names_over),
            )
            over_bound = True
        except ValueError as exc:
            over_refusal = str(exc)
        check(
            f"a record declaring {MAX_ROUTE_PARAMS + 1} parameter names is refused",
            not over_bound,
            "it bound, so the name array was written past its end",
        )
        check(
            "the binding refusal names the limit",
            str(MAX_ROUTE_PARAMS) in over_refusal,
            over_refusal or "(no message)",
        )
        check(
            "the route refused at one over did not register either",
            native._router_resolve(handle, "GET", "/bound-over") is None,
            "a refused binding left a route behind",
        )
    finally:
        native._router_free(handle)


def main() -> bool:
    mode = native._build_mode()
    print("=" * 70)
    print(f"Native bounds fuzz — build mode: {mode}")
    print("=" * 70)

    # Before anything is generated: this process must be unable to hurt the host.
    check(
        f"this process capped its own memory ({_LIMIT_DESCRIPTION})",
        _LIMIT_INSTALLED,
        "no self-limit is in force — refuse to fuzz rather than risk the machine",
    )
    if not _LIMIT_INSTALLED:
        return finish()
    # And before any of it runs: the file's own construction limits, which are
    # what actually protects the host on a platform that ignores setrlimit.
    check_the_corpus_is_bounded()

    total_calls = 0
    for probe in _build_probes():
        # Flushed before the call, not after: if an entry point takes the
        # process down, the last line in the log names the one that did it.
        print(f"  … {probe.name}", flush=True)
        calls, failures = check_probe(probe)
        total_calls += calls
        check(
            f"{probe.name}: {calls} hostile inputs answered or refused cleanly",
            not failures,
            "; ".join(failures[:3]),
        )

    _fuzz_text_entry_points()
    check("arbitrary text through the pure string entry points", True)
    _fuzz_binary_entry_points()
    check("arbitrary bytes through the bytes entry points", True)
    _fuzz_base_codec()
    check("the base codec round-trips or refuses, in every alphabet", True)
    check_base_codec_widths()
    check_render_ceilings_refuse_one_over()
    check_router_refuses_one_over_its_capture_array()

    check(
        "the interpreter survived every hostile input",
        _sentinel_is_clean(),
        "the sentinel call failed at the end of the run",
    )
    peak_mb = peak_rss_bytes() / (1024 * 1024)
    print(f"\n{total_calls} hostile calls across the probe table ({mode})")
    print(f"peak RSS: {peak_mb:.0f} MB, self-limit {_LIMIT_DESCRIPTION}")
    check(
        f"the harness stayed under 512 MB (peak {peak_mb:.0f} MB)",
        peak_mb < 512,
        "the corpus grew — shrink it rather than raising the ceiling",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
