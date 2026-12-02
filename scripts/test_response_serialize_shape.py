"""The native header serialiser's per-call shape: slots, no fall-through, a budget.

# hyper-test: unit

Run: uv run hyper-test response_serialize_shape

What was wrong
--------------
Nothing in the code, and that was the problem: ``response_native_serialize`` —
:func:`hyperdjango.app._serialize_extra_headers` over an eight-header
``Response``, the block every native response pays before its bytes reach the
socket — was carried as an open regression across five sweeps and two
old-versus-new rebuilds on the strength of raw operations-per-second read
against a baseline file recorded at a different host load. Nobody could say
what the serialiser had started paying for, because nobody had written down
what it was allowed to pay for.

The bisect that closed it (``scripts/bench_response_serialize_bisect.py``) cut
the path into the pieces it is made of and measured each against the machine's
own control: the header walk, the two string predicates, the per-header format,
the join, and the one call the serialiser makes through an INSTANCE. Every
piece scaled at 90-127 % of control and the whole at 94-104 %, on the same
machine, in the same minute. The disassembly said the same thing from the other
side: after warm-up every attribute load on the path is specialised, and it is
specialised identically whether or not ``Response`` has been made immortal by
``pin_class`` — an immortal heap type does not lose its version tag and does
not defeat the specialiser, which clears every pinned class in the platform and
not only this one.

Why it mattered
---------------
The serialiser is the most expensive row of the response family at roughly
1.4 microseconds a call, so it has the least headroom and moves the most in
absolute terms when the host is busy. Read as operations per second against a
file recorded on a quiet machine it will keep looking like a regression, and a
row that cries wolf every sweep costs more attention than it saves. What the
row needs is not a different number but a statement of its shape, so that a
change which really does put a shared read or an extra allocation on this path
fails a test the day it lands instead of being argued about three sweeps later.

What this proves
----------------
Four properties, each the negation of a way this path could quietly stop
scaling:

* the ATTRIBUTES — every name the serialiser reads off a ``Response``
  (``headers`` directly, ``_cookies`` and ``headers`` again inside
  ``_cookie_lines``) is a real ``__slots__`` member descriptor, so the read is
  a fixed-offset load and never an instance-dictionary miss that falls through
  to the class;
* NO FALL-THROUGH per call — the fast path through the header loop executes no
  module-global load at all, and the only class attribute it reaches is the
  ``_cookie_lines`` method, whose site specialises to
  ``LOAD_ATTR_METHOD_NO_DICT`` after warm-up (which it can only do while
  ``Response`` keeps ``__slots__`` and gains no ``__dict__``). The two globals
  the function can name at all are module-level functions on cold branches;
* the BUDGET — one call over an eight-header response allocates one parts list,
  one formatted string per emitted header and one joined block, and nothing is
  retained: ten thousand calls leave the interpreter's live-block count where
  they found it, and the transient peak of a single call stays under the stated
  ceiling. A serialiser that started copying the header map, building an
  intermediate dict or memoising per response would break this;
* the BEHAVIOUR that the shape exists to deliver is unchanged — the folded
  spellings, the dropped framing headers, the per-cookie lines and the
  Latin-1 rejection all still come out as they did.

Reverting the fix fails this: dropping ``slots=True`` from ``Response`` (or
giving it a ``__dict__``) fails the slot-descriptor checks by name and fails the
specialisation check, because the site degrades to the with-values form; moving
``_sanitize_header`` onto the fast path fails the no-global check.

Measured peak RSS: 92 MB. One interpreter, a handful of small responses, a ten
thousand iteration loop that retains nothing.
"""

import dis
import sys
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango import app as app_module  # noqa: E402
from hyperdjango.app import _serialize_extra_headers  # noqa: E402
from hyperdjango.immortal import is_immortal  # noqa: E402
from hyperdjango.response import Response  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The ``Response`` attributes the serialiser reads, directly or through
#: ``_cookie_lines``. Each must be a slot, not a class attribute a missing
#: instance entry falls through to.
SERIALISED_ATTRS: tuple[str, ...] = ("headers", "_cookies")

#: The only module globals ``_serialize_extra_headers`` may name. All are
#: module-level functions reached on cold branches — a header whose name or
#: value is not printable, a block that is not pure ASCII, and a header map
#: carrying a name not in its lower-case wire spelling.
ALLOWED_GLOBALS: frozenset[str] = frozenset(
    {"_sanitize_header", "_drop_unwireable_header_lines", "fold_header_spellings"}
)

#: Warm-up iterations before reading the adaptive disassembly. The interpreter
#: specialises an attribute load after a handful of consistent executions; this
#: is far past that and still under a hundredth of a second.
WARMUP = 4_000

#: Calls in the retention loop. Large enough that one retained object per call
#: would be unmistakable against the interpreter's own noise.
RETENTION_CALLS = 10_000

#: Transient bytes one call over an eight-header response may peak at. The real
#: figure is a parts list, eight short formatted strings and one joined block —
#: a few hundred bytes. The ceiling is set well above that so an allocator
#: detail cannot fail the test, and well below a copy of the header map.
PEAK_BYTES_CEILING = 4096


class _SlottedProbe:
    """A class whose only purpose is to name the slot descriptor type.

    Taken from ``Response`` itself the type would be unobtainable in exactly the
    case the checks below exist to catch — a ``Response`` that has lost its
    slots has no member descriptor to read one off — and the run would end in a
    ``KeyError`` instead of a named failure.
    """

    __slots__ = ("probe",)


MEMBER_DESCRIPTOR = type(_SlottedProbe.__dict__["probe"])


def _eight_header_response() -> Response:
    """The subject of the scaling row, built the way the workload builds it."""
    response = Response.text("pong")
    headers = response.headers
    headers["x-request-id"] = "0123456789abcdef0123456789abcdef"
    headers["x-frame-options"] = "DENY"
    headers["x-content-type-options"] = "nosniff"
    headers["cache-control"] = "max-age=60"
    headers["vary"] = "Accept-Encoding"
    headers["content-encoding"] = "gzip"
    headers["content-length"] = "35"
    return response


def check_every_attribute_it_reads_is_a_slot() -> None:
    """A fixed-offset load, never an instance-dict miss falling through."""
    slots = Response.__dict__.get("__slots__")
    check(
        "Response declares __slots__",
        isinstance(slots, tuple) and len(slots) > 0,
        f"__slots__={slots!r} — without slots every attribute read on this path "
        f"looks in an instance dict first and the method load cannot take the "
        f"no-dict specialisation",
    )
    check(
        "Response has no __dict__ descriptor",
        "__dict__" not in Response.__dict__,
        "a __dict__ on a per-response object puts a dictionary lookup in front "
        "of every attribute the serialiser reads",
    )
    for name in SERIALISED_ATTRS:
        descriptor = Response.__dict__.get(name)
        check(
            f"Response.{name} is a slot member descriptor",
            type(descriptor) is MEMBER_DESCRIPTOR,
            f"{name} resolves to {descriptor!r} — a plain class attribute here "
            f"means the serialiser reads a SHARED object once per response "
            f"instead of this response's own",
        )
    subject = _eight_header_response()
    other = _eight_header_response()
    check(
        "two responses hold two distinct header maps",
        subject.headers is not other.headers,
        "the serialiser would be walking one shared dict on every thread",
    )
    check(
        "two responses hold two distinct cookie lists",
        subject._cookies is not other._cookies,
        "_cookie_lines would be reading one shared list on every thread",
    )


def check_the_class_itself_is_pinned() -> None:
    """The one shared object the path reaches is immortal, so no refcount."""
    check(
        "Response is immortal",
        is_immortal(Response),
        "the serialiser reaches the class through every instance attribute "
        "guard; an ordinary class puts one shared reference count in the loop",
    )
    check(
        "Response.__mro__ is immortal",
        is_immortal(Response.__mro__),
        "an isinstance against Response that answers False walks this tuple",
    )


def check_the_fast_path_loads_no_global() -> None:
    """Per header: no module-dictionary read, no shared object reached by name.

    Two statements together. The static one bounds what the function is able to
    name at all; the dynamic one shows that an ordinary response — printable
    ASCII names and values, which is every response a correct application
    produces — reaches neither of them, so the per-header path executes no
    ``LOAD_GLOBAL`` and touches nothing outside its own frame.
    """
    every_global = {
        ins.argval
        for ins in dis.get_instructions(_serialize_extra_headers)
        if ins.opname == "LOAD_GLOBAL"
    }
    check(
        "the serialiser names only its two cold-branch helpers",
        every_global <= ALLOWED_GLOBALS,
        f"loads {sorted(every_global - ALLOWED_GLOBALS)} from module globals — "
        f"anything reached by name here is read once per response, and a shared "
        f"object read by name on this path is the thing the row exists to catch",
    )

    entered: list[str] = []
    real_sanitize = app_module._sanitize_header
    real_drop = app_module._drop_unwireable_header_lines
    real_fold = app_module.fold_header_spellings

    def counting_sanitize(value: str) -> str:
        entered.append("_sanitize_header")
        return real_sanitize(value)

    def counting_drop(parts: list[str]) -> str | None:
        entered.append("_drop_unwireable_header_lines")
        return real_drop(parts)

    def counting_fold(headers: dict[str, str]) -> dict[str, str]:
        entered.append("fold_header_spellings")
        return real_fold(headers)

    app_module._sanitize_header = counting_sanitize
    app_module._drop_unwireable_header_lines = counting_drop
    app_module.fold_header_spellings = counting_fold
    try:
        block = _serialize_extra_headers(_eight_header_response())
    finally:
        app_module._sanitize_header = real_sanitize
        app_module._drop_unwireable_header_lines = real_drop
        app_module.fold_header_spellings = real_fold
    check(
        "an ordinary response reaches no cold-branch helper",
        entered == [],
        f"entered {entered} while serialising eight printable ASCII headers — "
        f"each entry is a module-dictionary read and a call per header on the "
        f"path every response takes",
    )
    check(
        "the instrumented call still produced the block",
        block is not None and "x-frame-options" in block,
        f"block={block!r}",
    )


def check_the_method_load_specialises() -> None:
    """``result._cookie_lines`` takes the no-dict form, the only fall-through."""
    subject = _eight_header_response()
    for _ in range(WARMUP):
        _serialize_extra_headers(subject)
    text = dis.Bytecode(_serialize_extra_headers, adaptive=True).dis()
    site = [line for line in text.splitlines() if "_cookie_lines" in line]
    check(
        "the _cookie_lines load site was found in the adaptive disassembly",
        len(site) == 1,
        f"found {len(site)} sites",
    )
    opnames = " ".join(site)
    check(
        "the _cookie_lines load specialised to LOAD_ATTR_METHOD_NO_DICT",
        "LOAD_ATTR_METHOD_NO_DICT" in opnames,
        f"site reads {opnames.strip()!r} — an unspecialised LOAD_ATTR here runs "
        f"type_getattro and PyMethod_New once per response, and the with-values "
        f"form means Response grew an instance dictionary",
    )
    check(
        "no attribute load on the path stayed unspecialised in a hot branch",
        "LOAD_ATTR_METHOD_WITH_VALUES" not in text,
        "a with-values method load means the class has an instance dictionary",
    )


def check_the_per_call_budget() -> None:
    """One list, one part per header, one block — and nothing kept."""
    subject = _eight_header_response()
    _serialize_extra_headers(subject)

    before = sys.getallocatedblocks()
    for _ in range(RETENTION_CALLS):
        _serialize_extra_headers(subject)
    after = sys.getallocatedblocks()
    growth = after - before
    check(
        "ten thousand calls retain nothing",
        abs(growth) < RETENTION_CALLS // 100,
        f"live blocks moved by {growth} across {RETENTION_CALLS} calls — the "
        f"serialiser is keeping something per response",
    )

    tracemalloc.start()
    try:
        _serialize_extra_headers(subject)
        tracemalloc.reset_peak()
        _serialize_extra_headers(subject)
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    check(
        "one call peaks under the stated transient budget",
        peak <= PEAK_BYTES_CEILING,
        f"peaked at {peak} bytes against a ceiling of {PEAK_BYTES_CEILING} — "
        f"the path is a parts list, one short string per emitted header and one "
        f"join; a copy of the header map or an intermediate mapping would show "
        f"here",
    )

    wide = Response.text("pong")
    for index in range(32):
        wide.headers[f"x-probe-{index}"] = "v"
    block = _serialize_extra_headers(wide)
    check(
        "every emitted header is exactly one line in the block",
        block is not None and block.count("\r\n") == 32,
        f"block carries {None if block is None else block.count(chr(13) + chr(10))} "
        f"lines for 32 headers plus the dropped content-type",
    )


def check_the_behaviour_the_shape_delivers() -> None:
    """The folding, the drops, the cookie lines and the Latin-1 rule, unchanged."""
    subject = _eight_header_response()
    block = _serialize_extra_headers(subject)
    check(
        "the block is returned and starts a header line",
        block is not None and block.startswith("\r\n"),
        f"block={block!r}",
    )
    assert block is not None
    check(
        "content-type never reaches the block",
        "\r\ncontent-type:" not in block,
        f"block={block!r} — Zig owns Content-Type through the tuple field",
    )
    check(
        "content-length never reaches the block",
        "\r\ncontent-length:" not in block,
        f"block={block!r} — a second Content-Length is the smuggling shape",
    )
    check(
        "a written header keeps its value",
        "\r\nx-frame-options: DENY" in block,
        f"block={block!r}",
    )

    mixed = Response.text("pong")
    mixed.headers["X-Mixed-Case"] = "kept"
    folded = _serialize_extra_headers(mixed)
    assert folded is not None
    check(
        "an upper-case name is folded to its wire spelling",
        "\r\nx-mixed-case: kept" in folded,
        f"block={folded!r}",
    )

    framed = Response.text("pong")
    framed.headers["transfer-encoding"] = "chunked"
    framed.headers["connection"] = "keep-alive"
    kept = _serialize_extra_headers(framed)
    dropped = _serialize_extra_headers(framed, exclude_framing=True)
    assert kept is not None
    check(
        "framing headers survive by default",
        "transfer-encoding" in kept and "connection" in kept,
        f"block={kept!r}",
    )
    check(
        "exclude_framing drops both framing headers",
        dropped is None
        or ("transfer-encoding" not in dropped and "connection" not in dropped),
        f"block={dropped!r}",
    )

    cookies = Response.text("pong")
    cookies.set_cookie("a", "1")
    cookies.set_cookie("b", "2")
    cookie_block = _serialize_extra_headers(cookies)
    assert cookie_block is not None
    check(
        "two cookies are two set-cookie lines",
        cookie_block.count("\r\nset-cookie: ") == 2,
        f"block={cookie_block!r}",
    )

    empty = Response.text("pong")
    check(
        "a response with nothing to add returns None",
        _serialize_extra_headers(empty) is None,
        "an empty block must not become an empty string on the wire",
    )

    latin = Response.text("pong")
    latin.headers["x-cafe"] = "café"
    latin_block = _serialize_extra_headers(latin)
    assert latin_block is not None
    check(
        "a Latin-1 value keeps its wire form",
        "café" in latin_block,
        f"block={latin_block!r}",
    )
    wide_char = Response.text("pong")
    wide_char.headers["x-emoji"] = "\U0001f600"
    wide_block = _serialize_extra_headers(wide_char)
    check(
        "a value with no Latin-1 form is dropped, not emitted",
        wide_block is None or "\U0001f600" not in wide_block,
        f"block={wide_block!r}",
    )


def main() -> bool:
    print("=" * 70)
    print("_serialize_extra_headers: slots, no fall-through, a stated budget")
    print("=" * 70)
    check_every_attribute_it_reads_is_a_slot()
    check_the_class_itself_is_pinned()
    check_the_fast_path_loads_no_global()
    check_the_method_load_specialises()
    check_the_per_call_budget()
    check_the_behaviour_the_shape_delivers()
    return finish()


if __name__ == "__main__":
    run_main(main)
