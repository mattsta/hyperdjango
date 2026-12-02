"""Tests for the xmlattr filter in the Zig template engine."""

# hyper-test: unit

import sys
import time

from hyperdjango.templating import TemplateEngine

passed = 0
failed = 0
errors: list[str] = []


def test_error(name: str, template: str, context: dict, fragment: str) -> None:
    """A render that must be REFUSED, identified by what it says.

    The reference reaches `d.items()` on whatever it is given, so a non-mapping
    raises there too. Refusing is the behaviour being asserted; the fragment
    keeps the assertion honest about WHICH refusal, so an unrelated failure
    cannot pass this.
    """
    global passed, failed
    engine = TemplateEngine()
    try:
        result = engine.render_string(template, context)
        print(f"  FAIL: {name} — expected a refusal, got {result[:60]!r}")
        failed += 1
        errors.append(name)
    except Exception as exc:  # noqa: BLE001 - the refusal IS the observation
        if fragment.lower() in str(exc).lower():
            print(f"  PASS: {name} ({type(exc).__name__})")
            passed += 1
        else:
            print(f"  FAIL: {name} — wrong refusal: {exc}")
            failed += 1
            errors.append(name)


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
print("TEST: xmlattr filter")
print("=" * 60)

# ── Basic dict → attributes ──
test(
    "basic dict to attributes",
    "{{ attrs|xmlattr }}",
    {"attrs": {"class": "btn", "id": "submit"}},
    'class="btn" id="submit"',
)

# ── Single attribute ──
test(
    "single attribute",
    "{{ attrs|xmlattr }}",
    {"attrs": {"href": "/home"}},
    'href="/home"',
)

# ── Empty dict ──
test("empty dict", "{{ attrs|xmlattr }}", {"attrs": {}}, "")

# ── HTML escaping in values ──
test(
    "html escape in values",
    "{{ attrs|xmlattr }}",
    {"attrs": {"title": "a<b>c&d"}},
    'title="a&lt;b&gt;c&amp;d"',
)

# ── Quote escaping ──
test(
    "quote escaping",
    "{{ attrs|xmlattr }}",
    {"attrs": {"data-val": 'say "hello"'}},
    'data-val="say &quot;hello&quot;"',
)

# ── None values skipped ──
test(
    "None values are skipped",
    "{{ attrs|xmlattr }}",
    {"attrs": {"class": "btn", "disabled": None, "id": "x"}},
    'class="btn" id="x"',
)

# ── Numeric values coerced to string ──
test(
    "numeric values coerced",
    "{{ attrs|xmlattr }}",
    {"attrs": {"tabindex": 1, "data-count": 42}},
    'tabindex="1" data-count="42"',
)

# ── Boolean values ──
test(
    "boolean values as strings",
    "{{ attrs|xmlattr }}",
    {"attrs": {"data-active": True}},
    'data-active="True"',
)

# ── Used in HTML context ──
test(
    "used in HTML tag",
    "<div {{ attrs|xmlattr }}>content</div>",
    {"attrs": {"class": "box", "id": "main"}},
    # Jinja2's leading space, after the one the template wrote.
    '<div  class="box" id="main">content</div>',
)

# ── Used with autoescape false (raw HTML output) ──
test(
    "with autoescape false",
    "{% autoescape false %}<input {{ attrs|xmlattr }}>{% endautoescape %}",
    {"attrs": {"type": "text", "name": "q", "value": "search"}},
    '<input  type="text" name="q" value="search">',
)

# ── Non-dict input is REFUSED, as the reference refuses it ──
# `xmlattr` calls `.items()` on its argument, so a string reaches an attribute
# it does not have and the render fails. This case previously expected the
# value to pass through unchanged, which quietly turned a template bug into
# output.
test_error(
    "non-dict input is refused", "{{ val|xmlattr }}", {"val": "hello"}, "mapping"
)

# ── Data attributes ──
test(
    "data attributes",
    "{{ attrs|xmlattr }}",
    {"attrs": {"data-toggle": "modal", "data-target": "#myModal"}},
    'data-toggle="modal" data-target="#myModal"',
)

# ── Special characters in attribute name ──
test(
    "aria attributes",
    "{{ attrs|xmlattr }}",
    {"attrs": {"aria-label": "Close", "role": "button"}},
    'aria-label="Close" role="button"',
)

# ── Un-encodable text is skipped, not fatal ──
# A lone surrogate is a legal str but has no UTF-8 encoding. The native filter
# has to skip that key/value AND clear the pending encode error, or the whole
# render fails at the next C-API call instead of just dropping one attribute.
test(
    "lone-surrogate key skipped",
    "{{ attrs|xmlattr }}",
    {"attrs": {"\ud800": "x", "ok": "yes"}},
    'ok="yes"',
)

test(
    "lone-surrogate value skipped",
    "{{ attrs|xmlattr }}",
    {"attrs": {"ok": "yes", "bad": "\ud800"}},
    'ok="yes"',
)

test(
    "lone-surrogate key and value skipped together",
    "{{ attrs|xmlattr }}",
    {"attrs": {"\udfff": "\ud800", "class": "btn"}},
    'class="btn"',
)

test(
    "render continues after a skipped surrogate",
    "<a {{ attrs|xmlattr }}>link</a>",
    {"attrs": {"bad": "\ud800", "href": "/home"}},
    '<a  href="/home">link</a>',
)

# ── Performance ──
print("\n── Performance ──")
engine = TemplateEngine()
tmpl = "{{ attrs|xmlattr }}"
ctx = {
    "attrs": {
        "class": "btn btn-primary",
        "id": "submit",
        "type": "button",
        "data-action": "save",
    }
}

for _ in range(100):
    engine.render_string(tmpl, ctx)

start = time.perf_counter_ns()
N = 10000
for _ in range(N):
    engine.render_string(tmpl, ctx)
elapsed = time.perf_counter_ns() - start
print(f"  xmlattr (4 attrs): {elapsed / N:.0f} ns/render ({N} iterations)")

print(f"\n{'=' * 60}")
print(f"Results: {passed} passed, {failed} failed out of {passed + failed}")
if errors:
    print(f"Failed: {', '.join(errors)}")
print(f"{'=' * 60}")
sys.exit(1 if failed else 0)
