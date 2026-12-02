"""A query string has one parser, and the debug page shows what the handler saw.

``hyperdjango/native/_strings.py`` carried a second, pure-Python
``parse_query_string`` built on ``urllib.parse.parse_qs``, under a docstring
saying it would be "replaced by SIMD-accelerated versions when the Zig native
extension is available" — a replacement mechanism that does not exist anywhere
in the tree. ``request.py`` and ``websocket.py`` imported the native parser;
``app.py`` imported that one, and used it for the debug 500 page.

So two implementations ran in one process and disagreed on exactly the inputs
that reach an error page. ``?a=%80`` is ``{'a': ['\\x80']}`` to the handler and
``{'a': ['�']}`` to the page whose entire job is to show what the request
contained; ``?%80=1`` differs in the KEY, which is also what the
sensitive-parameter masking compares against, so a declared-sensitive name
could fail to match its own spelling and print the value it was declared to
hide.

The platform is native-only, so the twin is gone — along with its JSON
sibling, ``native/_json.py``, whose only remaining callers were tests using it
as a reference implementation — and ``app.py`` uses the one parser. The debug page still bypasses ``request.query_params`` — the
field-count cap must not raise from inside the error renderer — but it bypasses
the CAP, not the PARSER.

This asserts that every importer resolves to the same function object, that the
twin cannot be imported at all, that the handler's view and the debug page's
view of the same query string are identical, and that the one parser agrees
with ``urllib.parse.parse_qs`` wherever the bytes decode as UTF-8. The one
place it deliberately does not — a key or value that percent-decodes to bytes
that are not UTF-8 — is refused by name (a UnicodeDecodeError saying which
field), where ``parse_qs`` replaces the bytes with U+FFFD. The handler answers
that refusal with a 400, and the debug page shows the same refusal as its one
row. It was once read as Latin-1 instead, which made ``%FF`` and ``%C3%BF``
the same answer; both of those are pinned here.

Run: uv run hyper-test query_string_one_parser
"""

# hyper-test: unit

import importlib
import urllib.parse

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import hyperdjango.app as app_mod
import hyperdjango.request as request_mod
import hyperdjango.websocket as websocket_mod
from hyperdjango.exceptions import HTTPException
from hyperdjango.native import parse_query_string
from hyperdjango.request import Request
from hyperdjango.testkit import check, finish, run_main

# The inputs where the two implementations gave different answers, with the
# field the refusal must name; urllib's unquote yields U+FFFD.
UNDECODABLE: tuple[tuple[str, str], ...] = (
    ("a=%80", "query-string value"),
    ("%80=1", "query-string key"),
    ("a=%FF%FE", "query-string value"),
    ("a=%C3", "query-string value"),
    ("secret=%80", "query-string value"),
)

# Shapes where the two implementations agree and must keep agreeing.
AGREEING: tuple[str, ...] = (
    "",
    "a=1",
    "a=1&a=2&b=3",
    "a",
    "a=",
    "=1",
    "&&a=1&&",
    "a+b=c+d",
    "a%20b=c%20d",
    "a=%2B",
    "a=100%25",
    "a=1;b=2",
    "a=%",
    "a=%4",
    "a=%zz",
    "k%C3%A9=v%C3%A4",
    "a=1=2",
    "a=&b=",
)


def _decode(part: str) -> str:
    """The native parser's rule: UTF-8, else refused (UnicodeDecodeError)."""
    return urllib.parse.unquote_to_bytes(part.replace("+", " ")).decode("utf-8")


def _reference(qs: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for pair in qs.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        out.setdefault(_decode(key), []).append(_decode(value))
    return out


def _stdlib(qs: str) -> dict[str, list[str]]:
    return urllib.parse.parse_qs(qs, keep_blank_values=True)


def _decodes_cleanly(qs: str) -> bool:
    try:
        urllib.parse.unquote_to_bytes(qs.replace("+", " ")).decode("utf-8")
    except UnicodeDecodeError:
        return False
    return True


def test_every_importer_names_the_same_function() -> None:
    native = parse_query_string
    for label, module in (
        ("app.py (debug page)", app_mod),
        ("request.py (handlers)", request_mod),
        ("websocket.py", websocket_mod),
    ):
        check(
            f"{label} uses the native parser",
            module.parse_query_string is native,
            f"{module.parse_query_string!r} is not {native!r}",
        )


def test_the_python_twin_is_gone() -> None:
    try:
        importlib.import_module("hyperdjango.native._strings")
    except ModuleNotFoundError:
        check("hyperdjango.native._strings no longer exists", True)
    else:
        check(
            "hyperdjango.native._strings no longer exists",
            False,
            "a second live implementation of html_escape / url_encode / "
            "url_decode / parse_query_string is importable",
        )


def test_the_debug_page_sees_what_the_handler_sees() -> None:
    """The divergence at the site that motivated the finding."""
    for qs, _field in UNDECODABLE:
        try:
            handler = Request(query_string=qs).query_params
        except HTTPException as exc:
            refusal = exc.detail
            check(f"{qs!r}: the handler is answered 400", exc.status_code == 400)
        else:
            refusal = ""
            check(f"{qs!r}: the handler is answered 400", False, f"got {handler!r}")
        page = app_mod._parse_query_pairs(qs)
        check(
            f"{qs!r}: the debug page shows the handler's refusal",
            page == {app_mod.DEBUG_REFUSED_ROW: [refusal]},
            f"handler refusal={refusal!r} page={page!r} — the page whose job "
            "is to show the request would show something else",
        )
    for qs in AGREEING:
        handler = Request(query_string=qs).query_params
        page = app_mod._parse_query_pairs(qs) if qs else {}
        check(
            f"{qs!r}: the debug page and the handler agree",
            handler == page,
            f"handler={handler!r} page={page!r}",
        )


def test_agreeing_shapes_match_parse_qs() -> None:
    for qs in AGREEING:
        got = parse_query_string(qs)
        want = _stdlib(qs)
        check(f"{qs!r} == parse_qs", got == want, f"native={got!r} parse_qs={want!r}")


def test_the_undecodable_byte_is_the_one_pinned_divergence() -> None:
    for qs, field_name in UNDECODABLE:
        try:
            got = parse_query_string(qs)
        except UnicodeDecodeError as exc:
            check(
                f"{qs!r} is refused naming the {field_name}",
                exc.reason.startswith(field_name + ":"),
                f"reason {exc.reason!r}",
            )
        else:
            check(f"{qs!r} is refused naming the {field_name}", False, f"got {got!r}")
        stdlib = _stdlib(qs)
        check(
            f"{qs!r} is where parse_qs differs (pinned)",
            "\ufffd" in str(stdlib),
            f"parse_qs now gives {stdlib!r}; this pin is stale",
        )
    # Two different byte strings once gave one answer: %FF read as Latin-1 and
    # %C3%BF (UTF-8 for the same character) both came back as 'ÿ'.
    check(
        "%C3%BF decodes to 'ÿ'",
        parse_query_string("a=%C3%BF") == {"a": ["\xff"]},
    )


_QS = st.text(
    alphabet=st.sampled_from(list("abAB01=&+%:,/?#[]@!$'()*;~-_.é\x80 ")),
    max_size=40,
)


@given(_QS)
@settings(max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def _prop_parity(qs: str) -> None:
    _assert_matches_reference(qs)
    if _decodes_cleanly(qs):
        got = parse_query_string(qs)
        assert got == _stdlib(qs), f"{qs!r}: {got!r} != {_stdlib(qs)!r}"


def _assert_matches_reference(qs: str) -> None:
    """The parser answers what the reference answers and refuses what it refuses."""
    try:
        want = _reference(qs)
    except UnicodeDecodeError:
        try:
            got = parse_query_string(qs)
        except UnicodeDecodeError:
            return
        raise AssertionError(f"{qs!r}: answered {got!r}, the reference refuses")
    got = parse_query_string(qs)
    assert got == want, f"{qs!r}: {got!r} != {want!r}"


def test_hypothesis_parity_with_parse_qs() -> None:
    try:
        _prop_parity()
    except AssertionError as exc:
        check("Hypothesis: the one parser matches parse_qs semantics", False, str(exc))
    else:
        check("Hypothesis: the one parser matches parse_qs semantics", True)


@given(st.binary(max_size=30))
@settings(max_examples=300, deadline=None, suppress_health_check=[HealthCheck.too_slow])
def _prop_percent_encoded_bytes(raw: bytes) -> None:
    """Any byte string, percent-encoded, comes back under the same rule."""
    qs = "v=" + urllib.parse.quote(raw, safe="")
    _assert_matches_reference(qs)


def test_hypothesis_arbitrary_bytes() -> None:
    try:
        _prop_percent_encoded_bytes()
    except AssertionError as exc:
        check("Hypothesis: arbitrary percent-encoded bytes", False, str(exc))
    else:
        check("Hypothesis: arbitrary percent-encoded bytes", True)


def main() -> bool:
    print("\n── one implementation ──")
    test_every_importer_names_the_same_function()
    test_the_python_twin_is_gone()
    print("\n── the handler and the error page read the same request ──")
    test_the_debug_page_sees_what_the_handler_sees()
    print("\n── parse_qs semantics ──")
    test_agreeing_shapes_match_parse_qs()
    test_the_undecodable_byte_is_the_one_pinned_divergence()
    print("\n── Hypothesis ──")
    test_hypothesis_parity_with_parse_qs()
    test_hypothesis_arbitrary_bytes()
    return finish()


if __name__ == "__main__":
    run_main(main)
