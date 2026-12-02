"""Filter signatures, call keywords, i18n extraction and the concat fallback, against Jinja2.

# hyper-test: unit

Run: uv run hyper-test template_r4

What was wrong
--------------
* **Native filters read one argument.** ``truncate``, ``indent``, ``center``
  and ``wordwrap`` parsed their argument text as a single integer and ignored
  the rest, so ``truncate(9, true)``, ``indent(2, first=true)`` and
  ``wordwrap(5, wrapstring='|')`` ran with the width alone; ``truncate``
  counted bytes and had no ``leeway``; ``indent`` indented the first line;
  ``wordwrap`` broke at the first space past the width. ``batch`` returned its
  input. ``map('upper')`` read a filter name as an attribute.
* **Four filters disagreed with the reference.** ``xmlattr`` wrote no leading
  space and dropped a bad key silently; ``striptags`` left entities escaped and
  whitespace uncollapsed; ``urlize`` escaped markup input a second time;
  ``title`` was ``str.title``.
* **A call's keyword arguments were recognised by an ``=`` in literal text**,
  so ``m('a=b')`` bound parameter ``a`` and ``'a=b'.replace('=', ':')``
  passed a keyword.
* **``extract_messages`` matched only the refused single-tag ``trans`` form**,
  so no block-form message was ever extracted; **``setup_template_i18n``** set a
  callback every ``TemplateEngine`` render overwrote.
* **A concatenation that was not all strings was evaluated twice.**

What this proves
----------------
Every filter case renders what Jinja2 renders, with autoescape off and on,
from the ``{{ }}`` chain, inside an expression, through ``set`` and a
``filter`` block, and with an undefined input; a case the reference refuses is
refused. Call keywords bind as the reference binds them. Extraction yields
exactly the keys the engine hands its translation function for the same
templates. ``setup_template_i18n`` makes an engine translate. A side-effecting
call in a mixed concatenation runs once.

Memory: small literal templates, one at a time; well under 64 MB.
"""

import pathlib
import re
import tempfile
from dataclasses import dataclass

import jinja2

from hyperdjango.i18n import (
    _get_engine,
    extract_messages,
    load_po_file,
    override,
    setup_template_i18n,
)
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

PLAIN = TemplateEngine(autoescape=False, auto_reload=False)
ESCAPING = TemplateEngine(autoescape=True, auto_reload=False)
JINJA_PLAIN = jinja2.Environment(autoescape=False)  # noqa: S701 - parity reference
JINJA_ESCAPING = jinja2.Environment(autoescape=True)


def _shout(value: object, mark: str = "!") -> str:
    return f"{value}{mark}"


def _show_call(*args: object, **kwargs: object) -> str:
    return f"{args}{sorted(kwargs.items())}"


for _engine in (PLAIN, ESCAPING):
    _engine.add_filter("shout", _shout)
    _engine.add_global("show", _show_call)
for _env in (JINJA_PLAIN, JINJA_ESCAPING):
    _env.filters["shout"] = _shout
    _env.globals["show"] = _show_call

_ENTITY = re.compile(r"&((?:amp;)*)#(34|39);")


def _normalize(text: str) -> str:
    """markupsafe's entity spelling, rewritten to this engine's."""
    return _ENTITY.sub(
        lambda m: f"&{m.group(1)}{'quot' if m.group(2) == '34' else '#x27'};", text
    )


@dataclass(frozen=True, slots=True)
class Mode:
    name: str
    ours: TemplateEngine
    theirs: jinja2.Environment


MODES: tuple[Mode, ...] = (
    Mode("autoescape off", PLAIN, JINJA_PLAIN),
    Mode("autoescape on", ESCAPING, JINJA_ESCAPING),
)

REFUSED = "<refused>"


def _ours(engine: TemplateEngine, source: str, context: dict[str, object]) -> str:
    try:
        return engine.render_string(source, dict(context))
    except Exception:  # noqa: BLE001
        # blind-except: a refusal is an outcome compared against the reference's.
        return REFUSED


def _theirs(env: jinja2.Environment, source: str, context: dict[str, object]) -> str:
    try:
        return _normalize(env.from_string(source).render(**context))
    except Exception:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        return REFUSED


def _same(source: str, context: dict[str, object]) -> None:
    for mode in MODES:
        want = _theirs(mode.theirs, source, context)
        got = _ours(mode.ours, source, context)
        check(
            f"[{mode.name}] {source!r} with {context!r} renders {want!r}",
            got == want,
            f"-> {got!r}",
        )


CONTEXT: dict[str, object] = {
    "s": "foo bar baz qux quux corge",
    "u": "héllo wörld ünïcode strïng ẞ",
    "lines": "one\n\ntwo\r\nthree\n",
    "long": "The quick brown fox jumps over a lazy dog, well-known pangram-ish text",
    "html": "<b>bold</b> & more",
    "n": 9,
    "w": ">>",
    "xs": [1, 2, 3, 4, 5],
    "names": ["ada", "grace", "linus"],
    "nums": [1.25, 2.5, 3.75],
    "people": [
        {"name": "Ada", "address": {"city": "London"}},
        {"name": "Grace", "address": {"city": "NYC"}},
        {"name": "Linus"},
    ],
    "attrs": {"class": "btn", "id": "go", "title": 'say "hi" & <bye>', "skip": None},
}

#: Item 1 — the integer-argument filters, every signature, every position.
SIGNATURE_SOURCES: tuple[str, ...] = (
    "{{ s|truncate(9) }}",
    "{{ s|truncate(9, true) }}",
    "{{ s|truncate(9, killwords=true) }}",
    "{{ s|truncate(12, false, '…') }}",
    "{{ s|truncate(12, end=' [more]') }}",
    "{{ s|truncate(20, leeway=0) }}",
    "{{ s|truncate(22) }}",
    "{{ s|truncate(22, leeway=0) }}",
    "{{ s|truncate(n) }}",
    "{{ u|truncate(10) }}",
    "{{ u|truncate(10, true) }}",
    "{{ s|truncate(2) }}",
    "{{ s|truncate(9, leeway=-1) }}",
    "{{ s|truncate(9, bogus=1) }}",
    "{{ s|truncate(9, true, '...', 0, 1) }}",
    "{% set t = s|truncate(9, killwords=true) %}[{{ t }}]",
    "{{ (s|truncate(9, true)) ~ '!' }}",
    "{% filter truncate(9, true) %}foo bar baz qux{% endfilter %}",
    "{{ html|e|truncate(12) }}",
    "{{ html|e|truncate(12, true, '<>') }}",
    "{{ nope|truncate(3) }}",
    "{{ lines|indent }}",
    "{{ lines|indent(2) }}",
    "{{ lines|indent(2, true) }}",
    "{{ lines|indent(2, first=true, blank=true) }}",
    "{{ lines|indent(width=w, blank=true) }}",
    "{{ lines|indent(w) }}",
    "{{ 'x'|indent(3, true) }}",
    "{{ (lines|indent(1, true)) ~ '|' }}",
    "{% filter indent(2, true) %}a\nb{% endfilter %}",
    "{{ 'hi'|center(10) }}",
    "{{ 'hi'|center(9) }}",
    "{{ 'abc'|center(8) }}",
    "{{ 'abc'|center(width=7) }}",
    "{{ u|center(40) }}",
    "{{ 42|center(6) }}",
    "{{ nope|center(5) }}",
    "{{ 'toolong'|center(3) }}",
    "{{ long|wordwrap(20) }}",
    "{{ long|wordwrap(20, false) }}",
    "{{ long|wordwrap(12, break_on_hyphens=false) }}",
    "{{ long|wordwrap(15, wrapstring='|') }}",
    "{{ 'aaaaaaaaaaaaaaaaaaaaaaaa bb'|wordwrap(10) }}",
    "{{ 'aaaaaaaaaaaaaaaaaaaaaaaa bb'|wordwrap(10, break_long_words=false) }}",
    "{{ 'first para here\nsecond para here'|wordwrap(10) }}",
    "{{ long|wordwrap(20, true, '<br>') }}",
)

#: Item 2 — batch.
BATCH_SOURCES: tuple[str, ...] = (
    "{{ xs|batch(2)|list }}",
    "{{ xs|batch(3, 'x')|list }}",
    "{{ xs|batch(5, 0)|list }}",
    "{{ xs|batch(linecount=2, fill_with='-')|list }}",
    "{% for row in xs|batch(2) %}[{{ row|join(',') }}]{% endfor %}",
    "{{ []|batch(2)|list }}",
    "{{ nope|batch(2)|list }}",
    "{{ xs|batch|list }}",
)

#: Item 3 — map names a filter; the attribute form is the keyword.
MAP_SOURCES: tuple[str, ...] = (
    "{{ names|map('upper')|join(',') }}",
    "{{ names|map('title')|list }}",
    "{{ nums|map('round', 1)|list }}",
    "{{ names|map('shout')|join(' ') }}",
    "{{ names|map('shout', '?')|join(' ') }}",
    "{{ names|map('shout', mark='.')|join(' ') }}",
    "{{ names|map('truncate', 3, true, '')|join(',') }}",
    "{{ names|map('center', 7)|join('|') }}",
    "{{ people|map(attribute='name')|join(',') }}",
    "{{ people|map(attribute='address.city')|list }}",
    "{{ people|map(attribute='nick', default='?')|join(',') }}",
    "{{ people|map(attribute='address.city', default='?')|join(',') }}",
    "{{ names|map(attribute='0')|join(',') }}",
    "{{ names|map('nope')|list }}",
    "{{ names|map()|list }}",
    "{{ names|map(attribute='x', bogus=1)|list }}",
    "{{ nope|map('upper')|list }}",
    "{{ []|map('upper')|list }}",
)

#: Item 4 — xmlattr, striptags, urlize, title.
MARKUP_FILTER_SOURCES: tuple[str, ...] = (
    "<div{{ attrs|xmlattr }}>",
    "<div {{ attrs|xmlattr(false) }}>",
    "<div{{ attrs|xmlattr(autospace=true) }}>",
    "<div{{ {}|xmlattr }}>",
    "<div{{ {'data-x': html|e}|xmlattr }}>",
    "<div{{ {'bad key': 1}|xmlattr }}>",
    "<div{{ {'a/b': 1}|xmlattr }}>",
    "<div{{ {'a=b': 1}|xmlattr }}>",
    "{{ '<p>a &amp; b</p>\n\n<p>c   d</p>'|striptags }}",
    "{{ 'x <!-- <b>hidden</b> --> y'|striptags }}",
    "{{ 'Main &raquo;\t<em>About</em>'|striptags }}",
    "{{ 'a < b and c > d'|striptags }}",
    "{{ 'open <tag never closes'|striptags }}",
    "{{ '<!<!-- x -->-- y -->z'|striptags }}",
    "{{ html|safe|striptags }}",
    "{{ 42|striptags }}",
    "{{ nope|striptags }}",
    "{{ 'a < b http://example.com/x'|urlize }}",
    "{{ 'a < b http://example.com/x'|e|urlize }}",
    "{{ html|e|urlize }}",
    "{{ 'see https://example.com/a?b=1&c=2 now'|urlize }}",
    "{{ 'visit www.example.com today'|urlize }}",
    "{{ 'mail ada@example.com'|urlize }}",
    "{{ 'go http://example.com/'|urlize(nofollow=true) }}",
    "{{ 'go http://example.com/'|urlize(rel='external') }}",
    "{{ 'go http://example.com/'|urlize(target='_blank') }}",
    "{{ 'go http://example.com/abcdefghij'|urlize(15) }}",
    "{{ 'hello world'|title }}",
    '{{ "they\'re here"|title }}',
    "{{ 'hello-world foo(bar) [baz] {qux} <x>'|title }}",
    "{{ 'HELLO wORLD a1b2c3 x_y'|title }}",
    "{{ 'élan vital ßtraße ǆemal'|title }}",
    "{{ 'a\x1cb c d'|title }}",
    "{{ nope|title }}",
)

#: Item 5 — a keyword is `name=expr` at the top level, never `=` in a literal.
CALL_SOURCES: tuple[str, ...] = (
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}]{% endmacro %}{{ m('a=b') }}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}]{% endmacro %}{{ m('b=q', b='r') }}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}]{% endmacro %}{{ m(b='x=y', a='k=v') }}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}]{% endmacro %}{{ m(1 == 1) }}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}]{% endmacro %}{{ m('a=b')|upper }}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}|{{ caller() }}]{% endmacro %}{% call m('k=v') %}C{% endcall %}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}|{{ caller() }}]{% endmacro %}{% call m(n == 9) %}C{% endcall %}",
    "{% macro m(a, b='z') %}[{{ a }}|{{ b }}|{{ caller() }}]{% endmacro %}{% call m('x', b='p=q') %}C{% endcall %}",
    "{{ show('a=b') }}",
    "{{ show('a=b', k='v=w') }}",
    "{{ show(n == 9, flag=n != 9) }}",
    "{{ 'a=b'.replace('=', ':') }}",
    "{{ 'k=v'.split('=') }}",
    "{{ 'x'.center(5, '=') }}",
    "{{ 'a=b=c'.split('=', 1) }}",
    "{% set ns = namespace(a=1, b='c=d') %}{{ ns.a }}{{ ns.b }}",
)

#: Item 8 — a mixed concatenation, including undefined and markup segments.
CONCAT_SOURCES: tuple[str, ...] = (
    "{{ n + 1 }}",
    "{{ 'a' ~ n ~ 'b' }}",
    "{{ 'a' + n }}",
    "{{ 'a' ~ nope ~ 'b' }}",
    "{{ 'a' + nope }}",
    "{{ nope + 1 }}",
    "{{ (html|e) ~ 'x' ~ n }}",
    "{{ 'x' ~ (html|e) + 'y' }}",
    "{{ xs + [6] }}",
)


def test_filters_match_jinja() -> None:
    for group in (SIGNATURE_SOURCES, BATCH_SOURCES, MAP_SOURCES, MARKUP_FILTER_SOURCES):
        for source in group:
            _same(source, CONTEXT)


def test_call_keywords_match_jinja() -> None:
    for source in CALL_SOURCES:
        _same(source, CONTEXT)


@dataclass(slots=True)
class Tick:
    """A global whose calls are counted."""

    calls: int = 0

    def __call__(self) -> int:
        self.calls += 1
        return self.calls


def test_concat_evaluates_each_segment_once() -> None:
    for source in CONCAT_SOURCES:
        _same(source, CONTEXT)
    for source, want in (
        ("{{ tick() + 1 }}", "2"),
        ("{{ 'a' ~ tick() ~ 'b' }}", "a1b"),
        ("{{ 'x' ~ (tick() + 1) }}", "x2"),
    ):
        tick = Tick()
        engine = TemplateEngine(autoescape=False, auto_reload=False)
        engine.add_global("tick", tick)
        got = engine.render_string(source, {})
        check(f"{source!r} renders {want!r}", got == want, f"-> {got!r}")
        check(f"{source!r} calls tick once", tick.calls == 1, f"{tick.calls} calls")
    tick = Tick()
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.add_global("tick", tick)
    refused = _ours(engine, "{{ 'x' + tick() }}", {})
    check("str + int is refused", refused == REFUSED, refused)
    check(
        "a refused concatenation called tick once",
        tick.calls == 1,
        f"{tick.calls} calls",
    )


#: Templates for extraction: every message a render can hand the translation
#: function, and the dynamic ones it cannot know.
TEMPLATES: dict[str, str] = {
    "page.html": (
        "<h1>{% trans %}Welcome{% endtrans %}</h1>\n"
        "<p>{% trans name=user %}Hello, %(name)s!{% endtrans %}</p>\n"
        "<p>{% trans -%}\n  Trimmed both ways\n{%- endtrans %}</p>\n"
        "<p>{% trans %}Multi\nline{% endtrans %}</p>\n"
        "<p>{% trans %}Kept {# a note #}text{% endtrans %}</p>\n"
        "<p>{% trans %}Hi {{ user }}{% endtrans %}</p>\n"
    ),
    "nested/other.jinja": (
        "{%- trans count=n -%} %(count)s items {%- endtrans -%}\n"
        "{% trans %}Welcome{% endtrans %}\n"
    ),
}

#: What extraction finds in expressions: gettext calls a template writes.
EXPRESSION_MESSAGES = {"From an expression", "Plural one", "Plural many"}
EXPRESSION_TEMPLATE = (
    '{{ _("From an expression") }}{{ my_("not a gettext call") }}'
    "{{ ngettext('Plural one', 'Plural many', 2) }}"
)


def test_extraction_yields_the_keys_the_engine_asks_for() -> None:
    with tempfile.TemporaryDirectory(prefix="r4_extract_") as tmp:
        root = pathlib.Path(tmp)
        for name, source in TEMPLATES.items():
            path = root / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(source, encoding="utf-8")
        (root / "expr.html").write_text(EXPRESSION_TEMPLATE, encoding="utf-8")
        extracted = set(extract_messages([str(root)]))

    asked: list[str] = []

    def record(key: str) -> str:
        asked.append(key)
        return key

    engine = TemplateEngine(autoescape=False, auto_reload=False, i18n_callback=record)
    for source in TEMPLATES.values():
        engine.render_string(source, {"user": "Ada", "n": 3})
    static = {key for key in asked if "Ada" not in key}
    check(
        "every static message the engine asks for is extracted",
        static <= extracted,
        f"missing {sorted(static - extracted)!r}",
    )
    check(
        "extraction yields nothing the engine never asks for, bar expression calls",
        extracted - EXPRESSION_MESSAGES == static,
        f"extra {sorted(extracted - EXPRESSION_MESSAGES - static)!r}",
    )
    check(
        "gettext calls in template expressions are extracted",
        extracted >= EXPRESSION_MESSAGES,
        f"missing {sorted(EXPRESSION_MESSAGES - extracted)!r}",
    )
    check(
        "a body with {{ }} in it is not extracted",
        all("{{" not in msg for msg in extracted),
        repr(sorted(extracted)),
    )
    check("my_() is not a gettext call", "not a gettext call" not in extracted)


PO_FILE = 'msgid ""\nmsgstr ""\n\nmsgid "Hello"\nmsgstr "Bonjour"\n'


def test_setup_template_i18n_reaches_the_engine() -> None:
    with tempfile.TemporaryDirectory(prefix="r4_po_") as tmp:
        po = pathlib.Path(tmp) / "locale" / "fr" / "LC_MESSAGES" / "django.po"
        po.parent.mkdir(parents=True)
        po.write_text(PO_FILE, encoding="utf-8")
        _get_engine().load_catalog("fr", load_po_file(po))
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    source = "{% trans %}Hello{% endtrans %}"
    with override("fr"):
        before = engine.render_string(source, {})
        setup_template_i18n(engine)
        after = engine.render_string(source, {})
    check("without a callback the body renders as written", before == "Hello", before)
    check("setup_template_i18n makes the engine translate", after == "Bonjour", after)


def main() -> int:
    test_filters_match_jinja()
    test_call_keywords_match_jinja()
    test_concat_evaluates_each_segment_once()
    test_extraction_yields_the_keys_the_engine_asks_for()
    test_setup_template_i18n_reaches_the_engine()
    return finish()


if __name__ == "__main__":
    run_main(main)
