"""Tests for the urlize filter in the Zig template engine.

The parity section at the end exists because ``urlize`` marks its output safe,
so ambient autoescape does not run over it and whatever the filter writes is
what reaches the page. It used to do its own escaping inline at three sites
with three different character sets, none of which included the apostrophe the
engine's own escaper covers — so ``<a title='{{ bio|urlize }}'>`` let an
apostrophe close the attribute. All three sites now call the engine's escaper,
and these checks compare the filter's output against the engine's escaping of
the same bytes rather than against a hand-written expectation, so the two
cannot drift apart again.
"""

# hyper-test: unit

import re
import sys
import time

from hyperdjango.templating import TemplateEngine

passed = 0
failed = 0
errors: list[str] = []


def test(name: str, template: str, context: dict, expected: str) -> None:
    global passed, failed
    engine = TemplateEngine()
    try:
        result = engine.render_string(template, context)
        if result.strip() == expected.strip():
            print(f"  PASS: {name}")
            passed += 1
        else:
            print(f"  FAIL: {name}")
            print(f"    Expected: {expected!r}")
            print(f"    Got:      {result.strip()!r}")
            failed += 1
            errors.append(name)
    except Exception as e:
        print(f"  ERROR: {name}: {e}")
        failed += 1
        errors.append(name)


print("=" * 60)
print("TEST: urlize filter")
print("=" * 60)

# ── Basic HTTP URL ──
test(
    "http URL",
    "{{ text|urlize }}",
    {"text": "Visit http://example.com for info"},
    'Visit <a href="http://example.com" rel="noopener">http://example.com</a> for info',
)

# ── HTTPS URL ──
test(
    "https URL",
    "{{ text|urlize }}",
    {"text": "Go to https://example.com/path"},
    'Go to <a href="https://example.com/path" rel="noopener">https://example.com/path</a>',
)

# ── www. prefix ──
test(
    "www. prefix",
    "{{ text|urlize }}",
    {"text": "Check www.example.com today"},
    'Check <a href="https://www.example.com" rel="noopener">www.example.com</a> today',
)

# ── Email address ──
test(
    "email address",
    "{{ text|urlize }}",
    {"text": "Contact user@example.com for help"},
    'Contact <a href="mailto:user@example.com">user@example.com</a> for help',
)

# ── Multiple URLs in text ──
test(
    "multiple URLs",
    "{{ text|urlize }}",
    {"text": "http://a.com and http://b.com"},
    '<a href="http://a.com" rel="noopener">http://a.com</a> and <a href="http://b.com" rel="noopener">http://b.com</a>',
)

# ── URL with query string ──
test(
    "URL with query string",
    "{{ text|urlize }}",
    {"text": "See https://example.com/search?q=test&page=1"},
    'See <a href="https://example.com/search?q=test&amp;page=1" rel="noopener">https://example.com/search?q=test&amp;page=1</a>',
)

# ── URL at end of sentence ──
test(
    "URL followed by period",
    "{{ text|urlize }}",
    {"text": "Visit http://example.com."},
    'Visit <a href="http://example.com" rel="noopener">http://example.com</a>.',
)

# ── URL followed by comma ──
test(
    "URL followed by comma",
    "{{ text|urlize }}",
    {"text": "Go to http://a.com, then http://b.com"},
    'Go to <a href="http://a.com" rel="noopener">http://a.com</a>, then <a href="http://b.com" rel="noopener">http://b.com</a>',
)

# ── No URLs — plain text ──
test(
    "no URLs in text",
    "{{ text|urlize }}",
    {"text": "Just plain text here"},
    "Just plain text here",
)

# ── HTML entities in surrounding text ──
test(
    "HTML entities in text",
    "{{ text|urlize }}",
    {"text": "A & B at http://example.com"},
    'A &amp; B at <a href="http://example.com" rel="noopener">http://example.com</a>',
)

# ── URL with path and fragment ──
test(
    "URL with path and fragment",
    "{{ text|urlize }}",
    {"text": "See https://docs.example.com/api/v2#section"},
    'See <a href="https://docs.example.com/api/v2#section" rel="noopener">https://docs.example.com/api/v2#section</a>',
)

# ── Mixed URL and email ──
test(
    "mixed URL and email",
    "{{ text|urlize }}",
    {"text": "Visit http://example.com or email support@example.com"},
    'Visit <a href="http://example.com" rel="noopener">http://example.com</a> or email <a href="mailto:support@example.com">support@example.com</a>',
)

# ── Empty string ──
test("empty string", "{{ text|urlize }}", {"text": ""}, "")

# ── URL only ──
test(
    "URL only — no surrounding text",
    "{{ text|urlize }}",
    {"text": "https://example.com"},
    '<a href="https://example.com" rel="noopener">https://example.com</a>',
)

# ── The filter escapes exactly what the engine escapes ──
print("\n── escaping parity with the engine's own escaper ──")

# Every character `htmlEscapeAppend` covers. The apostrophe is the one all
# three urlize sites used to miss.
HOSTILE = "&<>\"'"


def _engine_escape(text: str) -> str:
    """What ambient autoescape writes for the same bytes."""
    return TemplateEngine().render_string("{{ t }}", {"t": text})


def _urlize(text: str) -> str:
    return TemplateEngine().render_string("{{ t|urlize }}", {"t": text})


def parity(name: str, got: str, want: str) -> None:
    global passed, failed
    if got == want:
        print(f"  PASS: {name}")
        passed += 1
    else:
        print(f"  FAIL: {name}")
        print(f"    Expected: {want!r}")
        print(f"    Got:      {got!r}")
        failed += 1
        errors.append(name)


# Text carrying no link at all must come out exactly as the engine would
# have written it, character for character.
for label, payload in (
    ("all hostile characters", HOSTILE),
    ("apostrophe in a word", "it's fine"),
    ("mixed prose", "plain 'text' & \"more\" <b>"),
):
    parity(f"plain text — {label}", _urlize(payload), _engine_escape(payload))

# Inside a link, both the href and the display text must carry the engine's
# escaping of the same source bytes.
LINKS = (
    # No `<` or `>` in a URL payload: the URL scan stops at either, so they
    # belong to the surrounding text. The plain-text cases above cover them.
    ("http URL", "http://ex.com/?q='x'&y=\"z\"", "", ""),
    ("https URL", "https://ex.com/a'b\"c", "", ""),
    ("www domain", "www.ex.com/a'b\"c", "https://", ""),
    ("email", "a'b@c.com", "mailto:", ""),
)
for label, payload, href_prefix, _unused in LINKS:
    out = _urlize(payload)
    href = re.search(r'href="([^"]*)"', out)
    body = re.search(r">([^<]*)</a>", out)
    if href is None or body is None:
        parity(f"{label} — produced a link", out, "<a href=...>...</a>")
        continue
    want = _engine_escape(payload)
    parity(f"{label} — href escaped like the engine", href.group(1), href_prefix + want)
    parity(f"{label} — link text escaped like the engine", body.group(1), want)

# The concrete consequence: a single-quoted attribute. The only apostrophes in
# the rendered markup must be the two delimiters the template itself wrote.
for label, payload in (
    ("plain text", "it's fine"),
    ("inside a URL", "http://ex.com/?q='x'"),
    ("inside a domain", "www.a'b"),
    ("inside an email", "a'b@c.com"),
):
    rendered = TemplateEngine().render_string(
        "<a title='{{ t|urlize }}'>", {"t": payload}
    )
    parity(
        f"single-quoted attribute — {label}: no apostrophe escapes the value",
        rendered.count("'"),
        2,
    )

# ── Performance ──
print("\n── Performance ──")
engine = TemplateEngine()
tmpl = "{{ text|urlize }}"
ctx = {
    "text": "Visit http://example.com and https://docs.example.com/api for info. Contact admin@example.com for help."
}

for _ in range(100):
    engine.render_string(tmpl, ctx)

start = time.perf_counter_ns()
N = 10000
for _ in range(N):
    engine.render_string(tmpl, ctx)
elapsed = time.perf_counter_ns() - start
print(f"  urlize (3 links in text): {elapsed / N:.0f} ns/render ({N} iterations)")

print(f"\n{'=' * 60}")
print(f"Results: {passed} passed, {failed} failed out of {passed + failed}")
if errors:
    print(f"Failed: {', '.join(errors)}")
print(f"{'=' * 60}")
sys.exit(1 if failed else 0)
