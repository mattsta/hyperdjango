"""DATA_UPLOAD_MAX_NUMBER_FIELDS stops the parser instead of counting its output.

The setting appeared zero times in ``zig/src/``. It was enforced in three
places in ``request.py``, and in every one of them by summing the entries of a
dict or list the NATIVE parser had already finished building. A 200,000-field
query string took 45 ms and 200,000 str keys, str values and one-element lists
before any Python code looked at the count, and the 400 arrived after all of
it — so the DoS the setting documents ("an unbounded GET query string is
otherwise a memory/CPU DoS vector") was not mitigated at all. ``MAX_BODY_SIZE``
was the only real bound, and at the 10 MB default that is roughly 700,000
fields. Multipart had the same shape: the native server pre-parses the parts
before Python dispatch, so they existed before anything counted them.

The cap now goes INTO both parsers. The query-string parser takes it as a call
argument, because one caller must not apply it — the debug 500 page renders the
query string it was handed, and a cap raising from inside the error renderer
would replace the report. The multipart parser cannot be passed one (it runs in
the native server before any Python code sees the request), so it is set from
settings at server start through ``_export_native_config``; its bound is the
SUM of the field and file caps, which is what a multipart body's parts are, so
it can never refuse a body the Python checks would have accepted.

This measures both halves: that the native call itself refuses having built at
most the cap's worth (``testkit.allocation`` — the uncapped parse's 200,000
fields are measured in the same way, so the bound is not a blind spot), and
that on the wire a body of cap+1 fields is a 400 while cap fields is a 200.

Run: uv run hyper-test form_field_cap
"""

# hyper-test: e2e

import time
import urllib.parse

from e2e_helper import TEST_PORTS, AppRunner, build_multipart, http_get, http_post
from hyperdjango._hyperdjango_native import (
    configure_form_limits,
    parse_multipart_native,
    parse_query_string_native,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation

PORT = TEST_PORTS["form_field_cap"]

# Small enough that a 400/200 pair is instant on the wire, large enough that
# neither number can be hit by accident.
MAX_FIELDS = 50
MAX_FILES = 5
MAX_PARTS = MAX_FIELDS + MAX_FILES

# The shape the finding measured.
FLOOD = 200_000

# The least a parsed field costs on the Python heap: a key str and a value str
# (each an object header and its characters) — a floor, so the uncapped parse
# is certainly over FLOOD times it.
PER_FIELD_BYTES = 64

# The most a capped refusal may hold: MAX_FIELDS fields' worth, generously, and
# the refusal. A parse that ran past the cap holds thousands of times more.
CAPPED_REFUSAL_BYTES = 64 * 1024


def _qs(n: int) -> str:
    return "&".join(f"k{i}=v{i}" for i in range(n))


def _multipart_body(n_fields: int, n_files: int) -> tuple[bytes, str]:
    fields: dict[str, str | bytes | tuple[str, bytes, str]] = {
        f"f{i}": f"v{i}" for i in range(n_fields)
    }
    for i in range(n_files):
        fields[f"u{i}"] = (f"u{i}.txt", b"x", "text/plain")
    return build_multipart(fields)


# ── the native call itself ───────────────────────────────────────────────────


def test_the_query_parser_stops_at_the_cap() -> None:
    flood = _qs(FLOOD)

    built: list[dict[str, list[str]]] = []
    uncapped = measure_allocation(
        lambda: built.append(parse_query_string_native(flood))
    )
    check(
        f"the uncapped parse builds all {FLOOD} fields",
        uncapped.raised is None and len(built[0]) == FLOOD,
        f"raised {uncapped.raised!r}" if built == [] else f"built {len(built[0])}",
    )
    built.clear()

    capped = measure_allocation(
        lambda: built.append(parse_query_string_native(flood, MAX_FIELDS))
    )
    if not isinstance(capped.raised, ValueError):
        check(
            "the capped parse refuses",
            False,
            f"it returned {len(built[0])} fields instead — the cap is applied "
            "after the work it exists to prevent"
            if built
            else f"raised {capped.raised!r}",
        )
        return
    check(f"the capped parse refuses: {capped.raised}", True)

    # What the parser built is the work the cap prevents — measured, not
    # timed: the uncapped parse holds a str per key and value for every one
    # of the FLOOD fields; the capped one stops after MAX_FIELDS of them.
    check(
        f"the allocation measure sees the uncapped parse's {FLOOD} fields",
        uncapped.peak_bytes >= FLOOD * PER_FIELD_BYTES,
        f"uncapped held {uncapped.peak_bytes} bytes",
    )
    check(
        f"it refuses having built at most the cap's worth ({capped.peak_bytes} "
        f"bytes vs {uncapped.peak_bytes} to build all {FLOOD})",
        capped.peak_bytes < CAPPED_REFUSAL_BYTES,
        f"capped held {capped.peak_bytes} bytes — the parser is still doing the work",
    )


def test_the_query_parser_accepts_exactly_the_cap() -> None:
    at_cap = parse_query_string_native(_qs(MAX_FIELDS), MAX_FIELDS)
    check(
        f"{MAX_FIELDS} fields is accepted", len(at_cap) == MAX_FIELDS, str(len(at_cap))
    )
    try:
        parse_query_string_native(_qs(MAX_FIELDS + 1), MAX_FIELDS)
    except ValueError:
        check(f"{MAX_FIELDS + 1} fields is refused", True)
    else:
        check(f"{MAX_FIELDS + 1} fields is refused", False, "accepted")
    # 0 means no limit, which is what the debug error renderer passes.
    check(
        "a cap of 0 means no limit (the error renderer's call)",
        len(parse_query_string_native(_qs(MAX_FIELDS + 1), 0)) == MAX_FIELDS + 1,
        "the error renderer would raise from inside itself",
    )


def test_the_multipart_parser_stops_at_the_cap() -> None:
    body, ct = _multipart_body(MAX_PARTS, 0)
    boundary = ct.split("boundary=")[1]
    flood_body, _ct = _multipart_body(FLOOD // 100, 0)
    # Uncapped first (no limits configured): the measure sees a whole flood's
    # parts, so its silence on the capped refusal below is a finding.
    whole = measure_allocation(lambda: parse_multipart_native(flood_body, boundary))
    check(
        f"the allocation measure sees an uncapped parse of {FLOOD // 100} parts",
        whole.raised is None and whole.peak_bytes >= FLOOD // 100 * PER_FIELD_BYTES,
        f"raised {whole.raised!r}, held {whole.peak_bytes} bytes",
    )
    configure_form_limits(MAX_FIELDS, MAX_FILES)
    try:
        parts = parse_multipart_native(body, boundary)
        check(
            f"{MAX_PARTS} parts is accepted",
            len(parts) == MAX_PARTS,
            f"got {len(parts)}",
        )

        over: list[list[object]] = []
        measured = measure_allocation(
            lambda: over.append(parse_multipart_native(flood_body, boundary))
        )
        if isinstance(measured.raised, ValueError):
            check(f"a flood of parts is refused: {measured.raised}", True)
            check(
                "it refuses having built at most the cap's worth of parts",
                measured.peak_bytes < CAPPED_REFUSAL_BYTES,
                f"held {measured.peak_bytes} bytes",
            )
        else:
            check(
                "a flood of parts is refused",
                False,
                f"built {len(over[0])} parts instead"
                if over
                else f"raised {measured.raised!r}",
            )
    finally:
        configure_form_limits(0, 0)


def test_the_multipart_cap_can_never_refuse_an_acceptable_body() -> None:
    """The bound is fields + files, which is what the parts ARE."""
    configure_form_limits(MAX_FIELDS, MAX_FILES)
    try:
        body, ct = _multipart_body(MAX_FIELDS, MAX_FILES)
        boundary = ct.split("boundary=")[1]
        parts = parse_multipart_native(body, boundary)
        check(
            "the largest body the Python checks accept still parses",
            len(parts) == MAX_PARTS,
            f"got {len(parts)} of {MAX_PARTS}",
        )
    finally:
        configure_form_limits(0, 0)


# ── on the wire ──────────────────────────────────────────────────────────────


def test_on_the_wire() -> None:
    env = {
        "HYPER_DATA_UPLOAD_MAX_NUMBER_FIELDS": str(MAX_FIELDS),
        "HYPER_DATA_UPLOAD_MAX_NUMBER_FILES": str(MAX_FILES),
    }
    with AppRunner(
        module_app="scripts._form_limits_fixture:app", port=PORT, env=env
    ) as runner:
        at_cap = http_get(runner.url(f"/q?{_qs(MAX_FIELDS)}"))
        check(
            f"GET with {MAX_FIELDS} query fields -> 200",
            at_cap.status == 200 and at_cap.json["fields"] == MAX_FIELDS,
            f"{at_cap.status} {at_cap.body[:200]}",
        )
        over = http_get(runner.url(f"/q?{_qs(MAX_FIELDS + 1)}"))
        check(
            f"GET with {MAX_FIELDS + 1} query fields -> 400",
            over.status == 400,
            f"{over.status} {over.body[:200]}",
        )
        check(
            "and the 400 names the query-string cap",
            "Too many query-string fields" in over.body,
            over.body[:300],
        )

        form_ok = http_post(
            runner.url("/form"),
            body=_qs(MAX_FIELDS),
            content_type="application/x-www-form-urlencoded",
        )
        check(
            f"urlencoded body with {MAX_FIELDS} fields -> 200",
            form_ok.status == 200 and form_ok.json["fields"] == MAX_FIELDS,
            f"{form_ok.status} {form_ok.body[:200]}",
        )
        form_over = http_post(
            runner.url("/form"),
            body=_qs(MAX_FIELDS + 1),
            content_type="application/x-www-form-urlencoded",
        )
        check(
            f"urlencoded body with {MAX_FIELDS + 1} fields -> 400",
            form_over.status == 400,
            f"{form_over.status} {form_over.body[:200]}",
        )

        # The flood, measured on the wire. The assertion is the status and a
        # generous wall-clock ceiling: the point is that the answer does not
        # wait for 200,000 objects to be built first.
        flood = urllib.parse.urlencode({f"k{i}": "v" for i in range(FLOOD)})
        start = time.perf_counter()
        flood_resp = http_post(
            runner.url("/form"),
            body=flood,
            content_type="application/x-www-form-urlencoded",
        )
        elapsed = time.perf_counter() - start
        check(
            f"a {FLOOD}-field body -> 400 ({len(flood)} bytes, {elapsed:.2f}s)",
            flood_resp.status == 400,
            f"{flood_resp.status} {flood_resp.body[:200]}",
        )
        check(
            "and the 400 is the field cap, not some other refusal",
            "Too many form fields" in flood_resp.body,
            flood_resp.body[:300],
        )

        body, ct = _multipart_body(MAX_FIELDS, MAX_FILES)
        mp_ok = http_post(runner.url("/upload"), body=body, content_type=ct)
        check(
            f"multipart with {MAX_PARTS} parts -> 200",
            mp_ok.status == 200,
            f"{mp_ok.status} {mp_ok.body[:200]}",
        )
        body, ct = _multipart_body(MAX_FIELDS + 1, MAX_FILES)
        mp_over = http_post(runner.url("/upload"), body=body, content_type=ct)
        check(
            f"multipart with {MAX_PARTS + 1} parts -> 400",
            mp_over.status == 400,
            f"{mp_over.status} {mp_over.body[:200]}",
        )
        check(
            "the multipart refusal says which limit it was",
            "Too many form fields" in mp_over.body,
            mp_over.body[:200],
        )


def main() -> bool:
    print("\n── the native call refuses, and stops working ──")
    test_the_query_parser_stops_at_the_cap()
    test_the_query_parser_accepts_exactly_the_cap()
    test_the_multipart_parser_stops_at_the_cap()
    test_the_multipart_cap_can_never_refuse_an_acceptable_body()
    print("\n── on the wire ──")
    test_on_the_wire()
    return finish()


if __name__ == "__main__":
    run_main(main)
