"""``escape`` escapes, filter arguments are values, every filter has one dispatcher.

# hyper-test: unit

Run: uv run hyper-test template_r3

What was wrong
--------------
* **``{{ x|e }}`` did not escape with autoescape off.** ``FILTER_ESCAPE`` handed
  its input back unchanged and left the escaping to the output's autoescape,
  so a template that escaped a value by hand — because it renders with
  autoescape off — wrote ``<script>`` verbatim. ``safe`` was an identity too,
  ``forceescape`` did not exist, a concatenation with an escaped value was
  escaped again as a whole, and the ``{{ }}`` chain treated ``safe`` anywhere in
  it as making the whole result safe. The reference's ``escape`` returns
  markup: escaped once, never twice, and not escaped again on output.
* **A filter argument with no text form reached the filter as ``''``.**
  ``serializeExprToArgString`` wrote ``''`` for a call or arithmetic, so
  ``{{ 'IN'|replace('IN', m()) }}`` rendered nothing; a keyword argument was a
  string literal ``name=<text>`` (``''`` for a computed value), and a string
  literal containing ``=`` was read back as a keyword argument.
* **A filter in an expression never reached a registered Python filter**, and
  ``{{ x|custom(a) }}`` never passed ``a``; a multi-argument filter was
  dispatched as a METHOD of the value, so native ``slice(3, 'x')`` looked for
  ``list.slice`` and rendered empty; a filter found nowhere passed its input
  through.
* **A registered filter's name was a borrowed pointer** into the argument
  ``str``, kept as the registry key after that string was gone.
* **Two documented forms never worked**: ``{% trans "Welcome" %}`` and a
  ``{% query_string request page=2 %}`` simple-tag statement, alongside
  ``register_filter``/``register_global``/``register_library`` methods the
  engine does not have.

What this proves
----------------
* With autoescape on AND off, over a corpus of hostile strings, ``escape``,
  ``forceescape``, ``safe``, markup through ``set``, ``~``, ``+``, ternaries and
  string-method filters render what Jinja2 renders (entity spelling aside:
  markupsafe writes ``&#34;``/``&#39;`` where this engine writes
  ``&quot;``/``&#x27;``, and the comparison maps one to the other).
  ``striptags``, ``urlize`` and ``xmlattr`` escape as the reference does.
* Computed and keyword filter arguments reach the filter as their values.
* Registered Python filters are reached from every position with their
  positional and keyword arguments; an unknown filter is refused by name.
* A filter registered under a name whose ``str`` has been released is still
  found by name.
* The corrected documentation examples render.

Memory: small literal templates, one at a time; well under 64 MB.
"""

import gc
import pathlib
import re
from dataclasses import dataclass

import jinja2
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_register_filter,
    _template_render,
)

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

ROOT = pathlib.Path(__file__).resolve().parent.parent

PLAIN = TemplateEngine(autoescape=False, auto_reload=False)
ESCAPING = TemplateEngine(autoescape=True, auto_reload=False)
JINJA_PLAIN = jinja2.Environment(autoescape=False)  # noqa: S701 - parity reference
JINJA_ESCAPING = jinja2.Environment(autoescape=True)

#: Values a template must never let through as markup.
HOSTILE: tuple[str, ...] = (
    "<script>\"'&",
    "<script>alert(1)</script>",
    "</title><img src=x onerror=alert('x')>",
    "a &amp; b < c",
    "\"'&<>",
    "plain text",
)


def _shout(value: object) -> str:
    return f"{value}!"


def _wrap(value: object, left: str, right: str = ")") -> str:
    return f"{left}{value}{right}"


def _percentage(value: float, total: float) -> str:
    if total == 0:
        return "0%"
    return f"{(value / total) * 100:.1f}%"


def _boom(value: object) -> str:
    raise ValueError(f"boom {value}")


FILTERS = {"shout": _shout, "wrap": _wrap, "percentage": _percentage, "boom": _boom}
for _name, _func in FILTERS.items():
    PLAIN.add_filter(_name, _func)
    ESCAPING.add_filter(_name, _func)
    JINJA_PLAIN.filters[_name] = _func
    JINJA_ESCAPING.filters[_name] = _func

_ENTITY = re.compile(r"&((?:amp;)*)#(34|39);")


def _normalize(text: str) -> str:
    """markupsafe's entity spelling, rewritten to this engine's."""
    return _ENTITY.sub(
        lambda m: f"&{m.group(1)}{'quot' if m.group(2) == '34' else '#x27'};", text
    )


def _context(x: str) -> dict[str, object]:
    return {
        "x": x,
        "y": "<b>",
        "n": 3,
        "total": 4,
        "xs": ["a", "b"],
        "seps": ["-", "+"],
        "k": 1,
        "d": {"k": [1, 2]},
        "attrs": {"title": x},
        "m": lambda: "<OUT>",
    }


def _ours(engine: TemplateEngine, source: str, context: dict[str, object]) -> str:
    try:
        return engine.render_string(source, dict(context))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the refusal is the outcome under test; its text is compared.
        return f"ERR {type(exc).__name__}: {exc}"


def _theirs(env: jinja2.Environment, source: str, context: dict[str, object]) -> str:
    try:
        return _normalize(env.from_string(source).render(**context))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        return f"ERR {type(exc).__name__}: {exc}"


@dataclass(frozen=True, slots=True)
class Mode:
    name: str
    ours: TemplateEngine
    theirs: jinja2.Environment


MODES: tuple[Mode, ...] = (
    Mode("autoescape off", PLAIN, JINJA_PLAIN),
    Mode("autoescape on", ESCAPING, JINJA_ESCAPING),
)


def _same(source: str, context: dict[str, object], label: str = "") -> None:
    for mode in MODES:
        want = _theirs(mode.theirs, source, context)
        got = _ours(mode.ours, source, context)
        check(
            f"[{mode.name}] {label}{source!r} renders {want!r}",
            got == want,
            f"-> {got!r}",
        )


#: Markup semantics, rendered for every hostile value in both modes.
MARKUP_SOURCES: tuple[str, ...] = (
    "{{ x|e }}",
    "{{ x|escape }}",
    "{{ x|e|e }}",
    "{{ x|safe|e }}",
    "{{ x|e|safe }}",
    "{{ x|forceescape }}",
    "{{ x|safe|forceescape }}",
    "{{ x|e|forceescape }}",
    "{{ (x|e) ~ y }}",
    "{{ y ~ (x|e) }}",
    "{{ (x|safe) ~ y }}",
    "{{ x|e + y }}",
    "{{ y + x|e }}",
    "{{ x|e if n else y }}",
    "{% set s = x|e %}{{ s }}",
    "{% set s = x|safe %}{{ s }}",
    "{% set s = x|e %}{{ s|e }}",
    "{{ [x, y]|join(', ')|e }}",
    "{{ missing|e }}",
    "{% filter e %}{{ x }}{% endfilter %}",
    "{% filter e|e %}{{ x }}{% endfilter %}",
    "{% filter forceescape %}<b>{{ x }}</b>{% endfilter %}",
    "{% filter safe|forceescape %}<b>{% endfilter %}",
)


#: Filters that transform escaped TEXT: the result depends on how a quote is
#: spelled once escaped, which is where the two engines differ by design, so
#: these run over the values without quotes.
TEXT_SOURCES: tuple[str, ...] = (
    "{{ x|e|upper }}",
    "{{ x|e|wordwrap }}",
    "{{ x|e|replace('&', '<') }}",
    "{{ x|safe|replace('<', y) }}",
    "{% set s = x|e %}{{ s|upper }}",
    "{% filter e|upper %}{{ x }}{% endfilter %}",
)


def test_escape_matches_jinja_in_both_modes() -> None:
    for x in HOSTILE:
        context = _context(x)
        for source in MARKUP_SOURCES:
            _same(source, context, f"x={x!r} ")
        if '"' in x or "'" in x:
            continue
        for source in TEXT_SOURCES:
            _same(source, context, f"x={x!r} ")
    # Markup survives `truncate`, whose result is markup too.
    _same("{{ x|e|truncate(5) }}", _context("<script>alert(1)</script>"))


def test_escape_escapes_with_autoescape_off() -> None:
    """The detector for the no-op: the raw payload never survives ``|e``."""
    for x in HOSTILE:
        for source in ("{{ x|e }}", "{{ x|escape }}", "{% set s = x|e %}{{ s }}"):
            got = _ours(PLAIN, source, _context(x))
            check(
                f"{source} with autoescape off does not emit {x!r} raw",
                "<" not in got and ">" not in got and '"' not in got and "'" not in got,
                f"-> {got!r}",
            )


def test_other_markup_filters() -> None:
    """striptags returns plain text; urlize and xmlattr escape in both modes."""
    context = _context("<script>\"'&")
    for source in (
        "{{ x|striptags }}",
        "{{ x|safe|striptags }}",
        "{{ x|urlize }}",
    ):
        _same(source, context)
    for mode in MODES:
        for x in HOSTILE:
            got = _ours(mode.ours, "{{ attrs|xmlattr }}", _context(x))
            check(
                f"[{mode.name}] xmlattr escapes {x!r}",
                "<" not in got and ">" not in got and "'" not in got,
                f"-> {got!r}",
            )
        got = _ours(mode.ours, "{{ 'go http://a.com/?q=<2>'|urlize }}", context)
        check(
            f"[{mode.name}] urlize escapes the link text and the href",
            "<2>" not in got and "&lt;2&gt;" in got,
            f"-> {got!r}",
        )


#: Arguments with no text form, keyword arguments, and literals holding `=`.
ARGUMENT_SOURCES: tuple[str, ...] = (
    "{{ 'IN'|replace('IN', m()) }}",
    "{{ 'IN'|replace('IN', n + 1) }}",
    "{% macro mm() %}OUT{% endmacro %}{{ 'IN'|replace('IN', mm()) }}",
    "{{ 'IN'|replace('IN', x if n else y) }}",
    "{{ 'x == y'|replace('x == y', 'z') }}",
    "{{ 'a=b'|replace('=', ':') }}",
    "{{ xs|join(seps[k + 0]) }}",
    "{{ d|tojson(indent=n - 1) }}",
    "{{ '%(a)s|%(b)s'|format(a=x, b=n) }}",
    "{{ '%s'|format(n * 2) }}",
    "{{ [1, 2, 3, 4]|slice(3, 'x')|list }}",
    "{{ [1, 2, 3, 4]|slice(n, m())|list }}",
    "{{ missing|replace('', m()) }}",
    "{{ [1, 2, 3, 4]|slice(n)|list }}",
    "{{ 'ab'|center(n + 3) }}",
    "{{ 0|default('n', true) }}",
    "{{ ''|default(xs, true) }}",
    "{{ ''|default(missing, true) }}",
    "{{ missing|first|default('n', true) }}",
)


def test_computed_and_keyword_arguments() -> None:
    for x in HOSTILE[:2]:
        context = _context(x)
        for source in ARGUMENT_SOURCES:
            _same(source, context, f"x={x!r} ")


#: Registered Python filters from every position, and the refusal.
PYTHON_FILTER_SOURCES: tuple[str, ...] = (
    "{{ x|shout }}",
    "{{ (x|shout) ~ y }}",
    "{{ x|shout ~ y }}",
    "{{ x|wrap('[', ']') }}",
    "{{ x|wrap('[') }}",
    "{{ x|wrap('[', right=']') }}",
    "{{ x|wrap(left='<', right=m()) }}",
    "{{ (x|wrap(y, n)) ~ '.' }}",
    "{{ 3|percentage(total) }}",
    "{{ 3|percentage(n + 1) }}",
    "{% set s = x|shout %}{{ s }}",
    "{% for i in xs|wrap('[') %}{{ i }}{% endfor %}",
    "{{ missing|shout }}",
    "{{ x|shout(1) }}",
    "{% filter wrap('[', ']') %}{{ x }}{% endfilter %}",
)


def test_registered_python_filters() -> None:
    for x in HOSTILE[:2]:
        context = _context(x)
        for source in PYTHON_FILTER_SOURCES:
            for mode in MODES:
                want = _theirs(mode.theirs, source, context)
                got = _ours(mode.ours, source, context)
                if want.startswith("ERR "):
                    check(
                        f"[{mode.name}] {source!r} is refused as Jinja2 refuses it",
                        got.startswith("ERR "),
                        f"-> {got!r}",
                    )
                    continue
                check(
                    f"[{mode.name}] x={x!r} {source!r} renders {want!r}",
                    got == want,
                    f"-> {got!r}",
                )


def test_unknown_filter_is_refused_everywhere() -> None:
    for source in (
        "{{ x|nosuch }}",
        "{{ (x|nosuch) ~ y }}",
        "{{ x|nosuch(1, 2) }}",
        "{{ missing|nosuch }}",
        "{% set s = x|nosuch %}{{ s }}",
        "{% for i in xs|nosuch %}{{ i }}{% endfor %}",
        "{{ 'a,b'|split(',') }}",
        "{{ 'a,b'|split(',', 1) }}",
    ):
        for mode in MODES:
            got = _ours(mode.ours, source, _context("v"))
            check(
                f"[{mode.name}] {source!r} is refused by name",
                got.startswith("ERR ") and "No filter named" in got,
                f"-> {got!r}",
            )
            check(
                f"[{mode.name}] {source!r} is refused by Jinja2 too",
                _theirs(mode.theirs, source, _context("v")).startswith("ERR "),
            )
    got = _ours(PLAIN, "{{ x|boom }}", _context("v"))
    check(
        "an exception a Python filter raises stops the render",
        got.startswith("ERR ") and "boom v" in got,
        f"-> {got!r}",
    )


def test_registered_name_outlives_its_string() -> None:
    """The registry key is the template's own copy, not the caller's buffer."""
    capsule = _template_compile("{{ (x|dynamic_name_filter_7) ~ '.' }}", "<r3>")
    name = "".join(["dynamic_", "name_", "filter_", str(7)])
    _template_register_filter(capsule, name, _shout)
    del name
    gc.collect()
    # Churn the allocator so the released name's bytes are reused.
    churn = ["".join(["x", str(i), "y" * (i % 40)]) for i in range(20_000)]
    del churn
    gc.collect()
    for _ in range(3):
        raw = _template_render(capsule, {"x": "v"})
        text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
        check("the filter is still found by name", text == "v!.", f"-> {text!r}")
    _template_register_filter(capsule, "dynamic_name_filter_7", lambda v: f"({v})")
    raw = _template_render(capsule, {"x": "v"})
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    check("re-registering replaces the callable", text == "(v).", f"-> {text!r}")


def _python_block(doc: pathlib.Path, marker: str) -> str:
    text = doc.read_text(encoding="utf-8")
    for block in re.findall(r"```python\n(.*?)```", text, flags=re.DOTALL):
        if marker in block:
            return block
    raise AssertionError(f"no python block with {marker!r} in {doc}")


@dataclass(frozen=True, slots=True)
class FakeRequest:
    GET: dict[str, str]


def test_documented_examples_render() -> None:
    guide = ROOT / "docs" / "templates-guide.md"
    shop = TemplateEngine(autoescape=True, auto_reload=False)
    namespace: dict[str, object] = {"engine": shop}
    exec(_python_block(guide, 'register = Library("shop")'), namespace)  # noqa: S102 - the documented example itself
    got = shop.render_string(
        '{{ items|length|pluralize("item", "items") }} '
        "{{ completed|percentage(total) }} "
        "{{ query_string(request, page=2, sort='name') }}",
        {
            "items": [1, 2],
            "completed": 1,
            "total": 4,
            "request": FakeRequest(GET={"q": "a"}),
        },
    )
    check(
        "the Library example's filters and simple tag work as documented",
        got == "items 25.0% q=a&amp;page=2&amp;sort=name",
        f"-> {got!r}",
    )
    pricing = TemplateEngine(autoescape=True, auto_reload=False)
    namespace = {"engine": pricing}
    exec(_python_block(guide, 'register = Library("pricing")'), namespace)  # noqa: S102 - the documented example itself
    got = pricing.render_string('{{ price|currency("EUR ", 2) }}', {"price": 1234.5})
    check("a two-argument Python filter works", got == "EUR 1,234.50", f"-> {got!r}")

    i18n_doc = ROOT / "docs" / "i18n.md"
    html_blocks = re.findall(
        r"```html\n(.*?)```", i18n_doc.read_text(encoding="utf-8"), flags=re.DOTALL
    )
    trans_blocks = [block for block in html_blocks if "{% trans" in block]
    check("i18n.md shows a trans example", len(trans_blocks) == 1, str(trans_blocks))
    check(
        "no i18n.md example uses the refused single-tag form",
        all('{% trans "' not in block for block in html_blocks),
    )
    catalog = {
        "Welcome": "Bienvenue",
        "Hello, world!": "Bonjour, le monde !",
        "Hello, %(name)s!": "Bonjour, %(name)s !",
    }
    namespace = {}  # a fresh namespace for the second documented block
    exec(  # noqa: S102 - the documented example itself
        _python_block(i18n_doc, "i18n_callback=gettext"), namespace
    )
    documented = namespace["engine"]
    check(
        "the documented engine carries gettext",
        isinstance(documented, TemplateEngine)
        and documented.i18n_callback is namespace["gettext"],
    )
    translating = TemplateEngine(
        autoescape=True, auto_reload=False, i18n_callback=lambda key: catalog[key]
    )
    got = _ours(translating, trans_blocks[0], {"user": {"name": "Ada"}})
    # The template's final newline is dropped, as Jinja2 drops it.
    want = "<h1>Bienvenue</h1>\n<p>Bonjour, le monde !</p>\n<p>Bonjour, Ada !</p>"
    check("the documented trans example translates", got == want, f"-> {got!r}")
    got = _ours(translating, '<h1>{% trans "Welcome" %}</h1>', {})
    check("the single-tag trans form is refused", got.startswith("ERR "), got)
    i18n_env = jinja2.Environment(extensions=["jinja2.ext.i18n"], autoescape=True)
    try:
        i18n_env.from_string('{% trans "Welcome" %}')
        refused = False
    except jinja2.TemplateSyntaxError:
        refused = True
    check("Jinja2's i18n extension refuses the single-tag form too", refused)


def main() -> int:
    test_escape_matches_jinja_in_both_modes()
    test_escape_escapes_with_autoescape_off()
    test_other_markup_filters()
    test_computed_and_keyword_arguments()
    test_registered_python_filters()
    test_unknown_filter_is_refused_everywhere()
    test_registered_name_outlives_its_string()
    test_documented_examples_render()
    return finish()


if __name__ == "__main__":
    run_main(main)
