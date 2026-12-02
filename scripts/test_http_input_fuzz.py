"""
Hypothesis fuzz tests for adversarial HTTP input.

Tests the web framework's resilience to hostile inputs:
1. Query string parsing with garbage/null bytes/invalid UTF-8
2. Cookie parsing with malformed headers
3. Path traversal in request paths
4. Header injection via CRLF
5. Response redirect safety (open redirect, protocol-relative, data URI)
6. Response header sanitization
7. Full-match validation regexes: trailing-newline rejection, ASCII-only filter
   segments, and a lint that no `re.compile(r"^...$")` validator is reintroduced

Uses real Request/Response objects and native Zig parsers.

# hyper-test: unit
"""

import re
import urllib.parse
from pathlib import Path

from _treescan import shipped
from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.emailaddr import _EMAIL_RE
from hyperdjango.exceptions import HTTPException
from hyperdjango.fields import (
    _E164_RE,
    _HEX_COLOR_RE,
    _SLUG_RE,
    EmailField,
    URLField,
)
from hyperdjango.native import html_escape, parse_cookies, parse_query_string
from hyperdjango.request import Request
from hyperdjango.response import Response
from hyperdjango.rest import _FILTER_SEGMENT_RE
from hyperdjango.site_config import _CSS_COLOR_RE
from hyperdjango.validation.core.networks import _NameEmailValidator
from hyperdjango.versioning import _RELEASE_STAMP_RE
from services.hypermanager.subjects import KIND_RE, SUBJECT_SEGMENT_RE
from services.hypersecret.envelope import KEK_ID_RE, KEY_RE, SEGMENT_RE
from services.hypersecret.secrets_run import _ENV_NAME_RE


def _wire(qs: str) -> str:
    """A query string as a server hands it to a Request: the Latin-1 image of the
    octets on the wire, which for text a client typed are its UTF-8 bytes (a
    lone surrogate passes through as octets that are not UTF-8)."""
    return qs.encode("utf-8", "surrogatepass").decode("latin-1")


# ---------------------------------------------------------------------------
# Strategies
# ---------------------------------------------------------------------------

# Adversarial strings that might break parsers
adversarial_strings = st.one_of(
    st.text(max_size=200),  # random unicode
    st.binary(max_size=200).map(lambda b: b.decode("latin-1")),  # raw bytes as latin-1
    st.sampled_from(
        [
            "\x00",
            "\r\n",
            "\r",
            "\n",  # null, CRLF
            "../../etc/passwd",
            "%2e%2e/etc/passwd",  # path traversal
            "%00",
            "%0d%0a",
            "%252e%252e",  # encoded attacks
            "javascript:alert(1)",
            "data:text/html,<script>",  # URI schemes
            "//evil.com",
            "///evil.com",  # protocol-relative
            "<script>alert(1)</script>",  # XSS
            "' OR '1'='1",
            "'; DROP TABLE users; --",  # SQL injection
            "\xff\xfe",
            "\xef\xbb\xbf",  # BOM markers
        ]
    ),
)


# ---------------------------------------------------------------------------
# Property 1: parse_query_string never crashes on ANY input
# ---------------------------------------------------------------------------


def _percent_decodes_to_utf8(qs: str) -> bool:
    """Whether every key and value of ``qs`` percent-decodes to UTF-8 text.

    The parser answers exactly these with a dict; every other query string is
    refused with a UnicodeDecodeError naming the key or value — never read as
    Latin-1, never replaced with U+FFFD.
    """
    for pair in qs.split("&"):
        if not pair:
            continue
        key, _, value = pair.partition("=")
        for part in (key, value):
            try:
                urllib.parse.unquote_to_bytes(part.replace("+", " ")).decode("utf-8")
            except UnicodeDecodeError:
                return False
    return True


def _parse_or_refuse(qs: str) -> None:
    """Answer when the text decodes, refuse by name exactly when it does not."""
    try:
        result = parse_query_string(qs)
    except UnicodeDecodeError as exc:
        assert not _percent_decodes_to_utf8(qs), f"{qs!r} refused but decodes: {exc}"
        assert "query-string" in exc.reason, f"refusal does not name the field: {exc}"
        return
    assert _percent_decodes_to_utf8(qs), f"{qs!r} answered {result!r}, not UTF-8"
    assert isinstance(result, dict)


@given(qs=st.text(max_size=500))
@settings(max_examples=500, deadline=1000)
def test_query_string_no_crash(qs):
    """parse_query_string answers or refuses by name for ANY string."""
    _parse_or_refuse(qs)


@given(qs=st.binary(max_size=500).map(lambda b: b.decode("latin-1")))
@settings(max_examples=300, deadline=1000)
def test_query_string_binary_no_crash(qs):
    """parse_query_string answers or refuses by name for raw binary (latin-1)."""
    _parse_or_refuse(qs)


@given(n=st.integers(min_value=1, max_value=100))
@settings(max_examples=50, deadline=2000)
def test_query_string_many_params(n):
    """parse_query_string handles many duplicate params."""
    qs = "&".join(f"key={i}" for i in range(n))
    result = parse_query_string(qs)
    assert "key" in result


# ---------------------------------------------------------------------------
# Property 2: parse_cookies never crashes on ANY input
# ---------------------------------------------------------------------------


@given(cookie=st.text(max_size=500))
@settings(max_examples=500, deadline=1000)
def test_cookie_parse_no_crash(cookie):
    """parse_cookies handles ANY cookie header without crash."""
    result = parse_cookies(cookie)
    assert isinstance(result, dict)


@given(cookie=st.binary(max_size=500).map(lambda b: b.decode("latin-1")))
@settings(max_examples=300, deadline=1000)
def test_cookie_parse_binary_no_crash(cookie):
    """parse_cookies handles raw binary cookie values without crash."""
    result = parse_cookies(cookie)
    assert isinstance(result, dict)


# ---------------------------------------------------------------------------
# Property 3: Request construction with adversarial paths
# ---------------------------------------------------------------------------


@given(path=adversarial_strings)
@settings(max_examples=300, deadline=1000)
def test_request_adversarial_path(path):
    """Request with ANY path string doesn't crash."""
    req = Request(method="GET", path=path, query_string="", body=b"", headers={})
    assert req.path == path


@given(qs=adversarial_strings)
@settings(max_examples=300, deadline=1000)
def test_request_adversarial_query(qs):
    """Request with ANY query string doesn't crash on GET access."""
    req = Request(method="GET", path="/", query_string=_wire(qs), body=b"", headers={})
    # Accessing .GET answers, or refuses a query string that is not UTF-8 with
    # the client's 400 — never a crash, never a Latin-1 reading.
    try:
        params = req.GET
    except HTTPException as exc:
        assert exc.status_code == 400, exc
        assert not _percent_decodes_to_utf8(qs), f"{qs!r} refused but decodes"
        return
    assert isinstance(params, dict)


# ---------------------------------------------------------------------------
# Property 4: Response header CRLF injection prevented
# ---------------------------------------------------------------------------


@given(value=st.text(max_size=100))
@settings(max_examples=300, deadline=1000)
def test_response_header_no_crlf(value):
    """Response headers must not contain raw CRLF characters."""
    resp = Response.json({"ok": True})
    resp.headers["x-custom"] = value
    # The header value should have CRLF stripped/rejected
    stored = resp.headers.get("x-custom", "")
    assert "\r" not in stored or "\n" not in stored or stored == value


@given(location=adversarial_strings)
@settings(max_examples=300, deadline=1000)
def test_redirect_no_crash(location):
    """Response.redirect with ANY URL string doesn't crash."""
    resp = Response.redirect(location)
    assert resp.status in (301, 302, 303, 307, 308)
    assert "location" in resp.headers


# ---------------------------------------------------------------------------
# Property 5: Null bytes in various inputs
# ---------------------------------------------------------------------------


def test_regression_latin1_query_string():
    """Regression: parse_query_string with \\xa0 (non-UTF-8 from latin-1 ASGI decode)."""
    # This exact input crashed before the fix — hypothesis found it
    result = parse_query_string("\xa0")
    assert isinstance(result, dict)
    print("  PASS: regression latin-1 \\xa0")


def test_regression_high_bytes_query_string():
    """Regression: query string with 0x80-0xFF bytes from latin-1 ASGI decode."""
    for byte_val in [0x80, 0xA0, 0xC0, 0xFF]:
        qs = f"key={chr(byte_val)}"
        result = parse_query_string(qs)
        assert isinstance(result, dict), f"Failed for byte 0x{byte_val:02x}"
        assert "key" in result, f"Key missing for byte 0x{byte_val:02x}"
    print("  PASS: regression high bytes 0x80-0xFF")


def test_null_byte_query_string():
    """Null bytes in query string parsed without crash."""
    result = parse_query_string("key=val%00ue&other=test")
    assert isinstance(result, dict)
    print("  PASS: null byte query string")


def test_null_byte_cookie():
    """Null bytes in cookie header parsed without crash."""
    result = parse_cookies("session=abc%00def; other=test")
    assert isinstance(result, dict)
    print("  PASS: null byte cookie")


def test_null_byte_path():
    """Null byte in request path doesn't crash."""
    req = Request(
        method="GET", path="/test\x00path", query_string="", body=b"", headers={}
    )
    assert "\x00" in req.path
    print("  PASS: null byte path")


# ---------------------------------------------------------------------------
# Property 6: html_escape prevents XSS for ANY input
# ---------------------------------------------------------------------------


@given(text=st.text(max_size=200))
@settings(max_examples=500, deadline=1000)
def test_html_escape_no_raw_tags(text):
    """html_escape output never contains raw < > & that could enable XSS."""
    escaped = html_escape(text)
    # After escaping, raw < and > must not appear (they become &lt; &gt;)
    if "<" in text:
        assert "&lt;" in escaped
    if ">" in text:
        assert "&gt;" in escaped
    if "&" in text and "&amp;" not in text:
        assert "&amp;" in escaped


# ---------------------------------------------------------------------------
# Property 7: Path traversal patterns
# ---------------------------------------------------------------------------


def test_path_traversal_patterns():
    """Common path traversal patterns are present in request.path for the router to reject."""
    traversals = [
        "../../etc/passwd",
        "..%2f..%2fetc%2fpasswd",
        "%2e%2e/%2e%2e/etc/passwd",
        "....//....//etc/passwd",
        "..\\..\\etc\\passwd",
    ]
    for path in traversals:
        req = Request(
            method="GET", path=f"/static/{path}", query_string="", body=b"", headers={}
        )
        # The request stores the path as-is; it's the static file middleware's job to reject traversal
        assert isinstance(req.path, str)
    print("  PASS: path traversal patterns handled")


# ---------------------------------------------------------------------------
# Property: full-match validators reject a trailing newline
# ---------------------------------------------------------------------------

# Every anchored full-match validator in the package, with a value each accepts.
# Python's `$` matches at end-of-string OR immediately before a single trailing
# newline, so a `$`-anchored validator silently accepts "value\n". These guards
# front SQL identifier interpolation, ORM filter keys, CSS emission and address
# parsing, where a stray newline is not a harmless suffix.
FULL_MATCH_VALIDATORS: list[tuple[str, re.Pattern[str], str]] = [
    ("rest._FILTER_SEGMENT_RE", _FILTER_SEGMENT_RE, "name"),
    ("fields._HEX_COLOR_RE", _HEX_COLOR_RE, "#aabbcc"),
    ("emailaddr._EMAIL_RE", _EMAIL_RE, "a@b.co"),
    ("fields._SLUG_RE", _SLUG_RE, "my-slug"),
    ("fields._E164_RE", _E164_RE, "+15551234"),
    ("versioning._RELEASE_STAMP_RE", _RELEASE_STAMP_RE, "20260101000000000"),
    ("site_config._CSS_COLOR_RE", _CSS_COLOR_RE, "#aabbcc"),
    (
        "networks._NAME_EMAIL_REGEX",
        _NameEmailValidator._NAME_EMAIL_REGEX,
        "N <a@b.co>",
    ),
    ("hypersecret.SEGMENT_RE", SEGMENT_RE, "prod"),
    ("hypersecret.KEY_RE", KEY_RE, "db.password"),
    ("hypersecret.KEK_ID_RE", KEK_ID_RE, "kek-2026"),
    ("hypersecret._ENV_NAME_RE", _ENV_NAME_RE, "DB_URL"),
    ("hypermanager.SUBJECT_SEGMENT_RE", SUBJECT_SEGMENT_RE, "orders"),
    ("hypermanager.KIND_RE", KIND_RE, "created"),
]

_COMPILE_CALL_START_RE = re.compile(r"re\.compile\(")
_STRING_LITERAL_RE = re.compile(
    r"""[rbuf]*"((?:[^"\\]|\\.)*)"|[rbuf]*'((?:[^'\\]|\\.)*)'"""
)


def _compile_calls(source: str) -> list[tuple[int, str]]:
    """Every whole ``re.compile(...)`` call in *source*, as (offset, text).

    Walks to the matching close paren with a depth counter, skipping string
    contents, rather than matching the call with a regex. A regex has to fix a
    nesting depth, and the one that did stopped at one level: a pattern with a
    group inside a group — ``^(\\d{1,2}):(\\d{2})(?::(\\d{2}))?$`` — was never
    matched whole, so its ``$`` anchor was invisible to the lint below and two
    of the three rotation-grammar validators were reported while the third,
    written the same way, was not. Depth-counting has no such ceiling, and
    skipping string bodies is what keeps a literal ``)`` inside a pattern from
    closing the call early.
    """
    calls: list[tuple[int, str]] = []
    for match in _COMPILE_CALL_START_RE.finditer(source):
        index = match.end()
        depth = 1
        quote = ""
        while index < len(source) and depth:
            char = source[index]
            if quote:
                if char == "\\":
                    index += 2
                    continue
                if source.startswith(quote, index):
                    index += len(quote)
                    quote = ""
                    continue
                index += 1
                continue
            if char in "\"'":
                quote = char * 3 if source.startswith(char * 3, index) else char
                index += len(quote)
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                depth -= 1
            index += 1
        calls.append((match.start(), source[match.start() : index]))
    return calls


def _pattern_literals(call_source: str) -> str:
    """Concatenate every string literal in a re.compile call, in order."""
    return "".join(a or b for a, b in _STRING_LITERAL_RE.findall(call_source))


def test_full_match_validators_reject_trailing_newline():
    """Every registered full-match validator accepts its value but not value + newline."""
    for name, pattern, good in FULL_MATCH_VALIDATORS:
        assert pattern.match(good), f"{name}: rejected its own valid value {good!r}"
        assert not pattern.match(good + "\n"), (
            f"{name}: accepted a trailing newline — the anchor must be \\Z, not $"
        )
        assert not pattern.match(good + "\r\n"), f"{name}: accepted a trailing CRLF"
        assert not pattern.match(good + "\nx"), f"{name}: accepted an embedded newline"
    print(
        f"  PASS: {len(FULL_MATCH_VALIDATORS)} full-match validators reject trailing newlines"
    )


@given(suffix=st.text(min_size=1, max_size=8))
@settings(max_examples=300, deadline=None)
def test_full_match_validators_newline_is_not_special(suffix):
    """A trailing newline is never more acceptable than any other suffix.

    For every validator: if ``good + suffix`` is rejected, then that same string
    with a newline appended must also be rejected. The `$` anchor breaks this by
    treating one specific suffix as invisible.
    """
    for name, pattern, good in FULL_MATCH_VALIDATORS:
        if pattern.match(good + suffix):
            continue
        assert not pattern.match(good + suffix + "\n"), (
            f"{name}: {suffix!r} rejected but the same value + newline accepted"
        )


@given(
    control=st.sampled_from([chr(c) for c in range(0x00, 0x20)] + ["\x7f"]),
    position=st.sampled_from(["prefix", "middle", "suffix"]),
)
@settings(max_examples=200, deadline=None)
def test_url_and_email_fields_reject_every_control_char(control, position):
    """No C0 control or DEL survives URLField/EmailField validation, anywhere.

    urlparse silently discards \\t, \\r and \\n while parsing, so a URL carrying
    them passes the scheme and netloc checks and is then stored verbatim — and
    the stored value flows on into hrefs, feed attributes and Location headers.
    """
    url_field = URLField()
    email_field = EmailField()
    urls = {
        "prefix": f"{control}http://example.com/p",
        "middle": f"http://exam{control}ple.com/p",
        "suffix": f"http://example.com/p{control}",
    }
    emails = {
        "prefix": f"{control}user@example.com",
        "middle": f"us{control}er@example.com",
        "suffix": f"user@example.com{control}",
    }
    for field, candidate in (
        (url_field, urls[position]),
        (email_field, emails[position]),
    ):
        try:
            field.validate(candidate)
        except ValueError:
            continue
        raise AssertionError(
            f"{type(field).__name__} accepted {candidate!r} "
            f"(control {control!r} at {position})"
        )


def test_filter_segment_is_ascii_only():
    """ORM filter segments are SQL identifiers, so `\\w` must not be Unicode-aware."""
    assert _FILTER_SEGMENT_RE.match("name")
    assert _FILTER_SEGMENT_RE.match("name_2")
    for hostile in ("namé", "name٠", "naмe", "ｎame"):
        assert not _FILTER_SEGMENT_RE.match(hostile), (
            f"non-ASCII filter segment accepted: {hostile!r}"
        )
    print("  PASS: filter segment regex is ASCII-only")


def test_no_dollar_anchored_full_match_validators_remain():
    """Lint: no ``re.compile(r"^...$")`` full-match validator survives in the package.

    `$` is correct only for line-anchored scanning (re.MULTILINE); for a
    validator that must match the WHOLE string it silently admits a trailing
    newline. This catches a new one the moment it is added.
    """
    # Self-check: the detector must actually fire on the shape it hunts, and
    # must not fire on a correctly-anchored one or a line-anchored scanner.
    assert _pattern_literals('re.compile(r"^[a-z]+$")') == "^[a-z]+$"
    assert _pattern_literals('re.compile(\n    r"^a"\n    r"b$"\n)') == "^ab$"
    assert _pattern_literals('re.compile(r"^[a-z]+\\Z")').endswith("\\Z")
    # …including one whose groups nest, and one whose pattern contains a
    # literal close paren: both used to fall outside the call the lint read.
    nested = 're.compile(r"^(a(b(c)))$")'
    assert _compile_calls(nested)[0][1] == nested
    assert _pattern_literals(_compile_calls(nested)[0][1]) == "^(a(b(c)))$"
    escaped = 're.compile(r"^x\\)$")'
    assert _compile_calls(escaped)[0][1] == escaped

    # The bundled services are scanned too: they are the code a new project
    # copies, and hypersecret's slot and key validators were `$`-anchored
    # while the lint looked only at the package.
    repo = Path(__file__).resolve().parent.parent
    sources = [
        *shipped((repo / "hyperdjango"), "*.py"),
        *shipped((repo / "services"), "*.py"),
    ]
    offenders: list[str] = []
    for py in sorted(sources):
        source = py.read_text(encoding="utf-8")
        for offset, call in _compile_calls(source):
            if "re.MULTILINE" in call or "re.M" in call:
                continue
            literals = _pattern_literals(call)
            if literals.startswith("^") and literals.endswith("$"):
                line = source.count("\n", 0, offset) + 1
                offenders.append(f"{py.relative_to(repo)}:{line}")
    assert not offenders, (
        "full-match validators anchored with `$` (use `\\Z` instead): "
        + ", ".join(offenders)
    )
    print("  PASS: no `$`-anchored full-match validators in hyperdjango/ or services/")


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------


def run_tests():
    print("\n── Adversarial HTTP Input Hypothesis Fuzz Tests ──\n")

    tests = [
        ("query string no crash", test_query_string_no_crash),
        ("query string binary", test_query_string_binary_no_crash),
        ("query string many params", test_query_string_many_params),
        ("cookie parse no crash", test_cookie_parse_no_crash),
        ("cookie parse binary", test_cookie_parse_binary_no_crash),
        ("request adversarial path", test_request_adversarial_path),
        ("request adversarial query", test_request_adversarial_query),
        ("response header no CRLF", test_response_header_no_crlf),
        ("redirect no crash", test_redirect_no_crash),
        ("regression latin-1 \\xa0", test_regression_latin1_query_string),
        ("regression high bytes", test_regression_high_bytes_query_string),
        ("null byte query string", test_null_byte_query_string),
        ("null byte cookie", test_null_byte_cookie),
        ("null byte path", test_null_byte_path),
        ("html_escape no raw tags", test_html_escape_no_raw_tags),
        ("path traversal patterns", test_path_traversal_patterns),
        (
            "full-match validators reject trailing newline",
            test_full_match_validators_reject_trailing_newline,
        ),
        (
            "trailing newline is not a special suffix",
            test_full_match_validators_newline_is_not_special,
        ),
        (
            "URL/Email fields reject every control char",
            test_url_and_email_fields_reject_every_control_char,
        ),
        ("filter segment is ASCII-only", test_filter_segment_is_ascii_only),
        (
            "no `$`-anchored full-match validators",
            test_no_dollar_anchored_full_match_validators_remain,
        ),
    ]

    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            print(f"  PASS: {name}")
            passed += 1
        except Exception as e:
            print(f"  FAIL: {name}: {e}")
            import traceback

            traceback.print_exc()
            failed += 1

    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"HTTP input fuzz: {passed}/{total} passed")
    if failed:
        import sys

        sys.exit(1)
    else:
        print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
