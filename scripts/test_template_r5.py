"""Wide macro calls, a call block to a macro without ``caller``, and urlize, against Jinja2.

# hyper-test: unit

Run: uv run hyper-test template_r5

What was wrong
--------------
* **A macro call wider than twelve arguments lost the rest.** The expression
  path split a call's arguments into stack arrays of twelve positional and
  twelve keyword slots; at the thirteenth it set an ``overflowed`` flag that
  nothing read and stopped, so every later parameter rendered undefined. The
  ``{% call %}`` path held sixteen inline and skipped the rest when its heap
  block could not be had, and a global call dropped a positional argument its
  list could not append. A keyword naming a parameter a positional argument
  had filled won over it, and an argument no parameter took was ignored, where
  the reference refuses both.
* **A ``{% call %}`` to a macro that never reads ``caller``** rendered the
  macro with the block thrown away; the reference raises TypeError ("was
  invoked with two values for the special caller argument"). ``varargs`` and
  ``kwargs`` were never bound.
* **urlize found links its own way**: it stopped a link at ``<``/``>``, cut a
  trailing ``!``/``?``, never gave a closing parenthesis back to a link that
  opened one, left ``&gt;`` on the link, linked any ``http://`` word whatever
  followed, and called any word with an ``@`` and a later dot an address.

What this proves
----------------
Macros of 13, 20 and 64 parameters called positionally, by keyword and mixed,
from ``{{ }}``, inside an expression, and as a ``{% call %}`` block render what
Jinja2 renders; so does a global called with 64 arguments. Every argument shape
the reference refuses (too many, an unknown keyword, a keyword for a filled
parameter, a call block to a macro without ``caller``) is refused, with the
reference's caller message; ``varargs``, ``kwargs`` and an explicit ``caller``
parameter bind as the reference binds them. A corpus of urlize inputs (Jinja2's
own test cases plus the punctuation, bracket, address, port, IDNA, email and
Unicode-whitespace edges of its patterns) renders byte-for-byte what Jinja2
renders, with autoescape off and on and with each option.

Memory: small literal templates, one at a time; measured peak_rss_mb 72.
"""

import re
from dataclasses import dataclass

import jinja2
import markupsafe

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

PLAIN = TemplateEngine(autoescape=False, auto_reload=False)
ESCAPING = TemplateEngine(autoescape=True, auto_reload=False)
JINJA_PLAIN = jinja2.Environment(autoescape=False)  # noqa: S701 - parity reference
JINJA_ESCAPING = jinja2.Environment(autoescape=True)


def _show(*args: object, **kwargs: object) -> str:
    return f"{len(args)}:{','.join(str(a) for a in args)}|{sorted(kwargs.items())}"


for _engine in (PLAIN, ESCAPING):
    _engine.add_global("show", _show)
for _env in (JINJA_PLAIN, JINJA_ESCAPING):
    _env.globals["show"] = _show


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

_ENTITY = re.compile(r"&((?:amp;)*)#(34|39);")


def _normalize(text: str) -> str:
    """markupsafe's entity spelling for a quote, rewritten to this engine's."""
    return _ENTITY.sub(
        lambda m: f"&{m.group(1)}{'quot' if m.group(2) == '34' else '#x27'};", text
    )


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


def _same(source: str, context: dict[str, object], label: str = "") -> None:
    for mode in MODES:
        want = _theirs(mode.theirs, source, context)
        got = _ours(mode.ours, source, context)
        shown = label or repr(source)
        check(
            f"[{mode.name}] {shown} with {context!r} renders {want!r}",
            got == want,
            f"-> {got!r}",
        )


# ── 1. wide macro calls ──────────────────────────────────────────────────────


def _macro(n: int, *, caller: bool = False) -> str:
    params = ", ".join(f"p{i}" for i in range(n))
    body = ",".join(f"{{{{ p{i} }}}}" for i in range(n))
    tail = "[{{ caller() }}]" if caller else ""
    return f"{{% macro m({params}) %}}{body}{tail}{{% endmacro %}}"


def _positional(n: int) -> str:
    return ", ".join(f"v[{i}]" for i in range(n))


def _keywords(n: int) -> str:
    # Reversed, so binding by name is what puts each one in place.
    return ", ".join(f"p{i}=v[{i}]" for i in reversed(range(n)))


def _mixed(n: int) -> str:
    half = n // 2
    head = ", ".join(f"v[{i}]" for i in range(half))
    rest = ", ".join(f"p{i}=v[{i}]" for i in reversed(range(half, n)))
    return f"{head}, {rest}"


def test_wide_macro_calls_bind_every_argument() -> None:
    for n in (13, 20, 64):
        context: dict[str, object] = {"v": [f"a{i}" for i in range(n)]}
        for shape, args in (
            ("positional", _positional(n)),
            ("keyword", _keywords(n)),
            ("mixed", _mixed(n)),
        ):
            label = f"{n}-parameter macro, {shape}"
            _same(f"{_macro(n)}{{{{ m({args}) }}}}", context, f"{label}, {{{{ }}}}")
            _same(
                f"{_macro(n)}{{{{ m({args}) ~ '!' }}}}",
                context,
                f"{label}, in an expression",
            )
            _same(
                f"{_macro(n)}{{% set r = m({args}) %}}{{{{ r }}}}",
                context,
                f"{label}, through set",
            )
            _same(
                f"{_macro(n, caller=True)}{{% call m({args}) %}}body{{% endcall %}}",
                context,
                f"{label}, call block",
            )
            # Direct evidence the last parameter arrived, apart from the parity.
            got = _ours(PLAIN, f"{_macro(n)}{{{{ m({args}) }}}}", context)
            check(
                f"{label}: the last argument reaches the macro",
                got.endswith(f"a{n - 1}"),
                got,
            )
        # A global takes every one of 64 arguments, positional and keyword.
        _same(
            f"{{{{ show({_positional(n)}) }}}}", context, f"global with {n} positional"
        )
        _same(f"{{{{ show({_keywords(n)}) }}}}", context, f"global with {n} keywords")


REFUSAL_SOURCES: tuple[str, ...] = (
    # One positional too many.
    "{% macro m(a) %}[{{ a }}]{% endmacro %}{{ m(1, 2) }}",
    "{% macro m(a) %}[{{ a }}]{% endmacro %}{% call m(1, 2) %}x{% endcall %}",
    # A keyword naming no parameter, and one naming a filled parameter.
    "{% macro m(a) %}[{{ a }}]{% endmacro %}{{ m(1, b=2) }}",
    "{% macro m(a) %}[{{ a }}]{% endmacro %}{{ m(1, a=2) }}",
    "{% macro m(a, b) %}[{{ a }}{{ b }}]{% endmacro %}{{ m(1, b=2) }}",
    "{% macro m(a, b=5) %}[{{ a }}{{ b }}]{% endmacro %}{{ m(a=1) }}",
    "{% macro m(a, b=5) %}[{{ a }}{{ b }}]{% endmacro %}{{ m() }}",
    # varargs and kwargs, read by the body.
    "{% macro m(a) %}[{{ a }}|{{ varargs }}]{% endmacro %}{{ m(1, 2, 3) }}",
    "{% macro m(a) %}[{{ a }}|{{ varargs }}]{% endmacro %}{{ m(1) }}",
    "{% macro m(a) %}[{{ a }}|{{ kwargs|dictsort }}]{% endmacro %}{{ m(1, b=2, c=3) }}",
    "{% macro m(a) %}[{{ a }}|{{ kwargs|dictsort }}]{% endmacro %}{{ m(a=1, b=2) }}",
    "{% macro m() %}[{{ varargs }}|{{ kwargs|dictsort }}]{% endmacro %}{{ m(1, 2, x=3) }}",
    "{% macro m(a) %}[{{ a }}|{{ varargs }}]{% endmacro %}{% call m(1, 2) %}x{% endcall %}",
    "{% macro m(a) %}[{{ a }}|{{ kwargs|list }}]{% endmacro %}{% call m(1) %}x{% endcall %}",
    "{% macro m(a) %}[{{ a }}|{{ kwargs|list }}]{% endmacro %}{% call m(1, b=2) %}x{% endcall %}",
    # A 13-parameter macro still refuses the fourteenth argument.
    _macro(13) + "{{ m(" + _positional(14) + ") }}",
)

CALLER_SOURCES: tuple[str, ...] = (
    # The reference refuses these: nothing in the macro takes the block.
    "{% macro m(a) %}[{{ a }}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    "{% macro m() %}plain{% endmacro %}{% call m() %}body{% endcall %}",
    "{% macro m(a) %}[{{ a }}]{% endmacro %}{% call m(1, b=2) %}body{% endcall %}",
    "{% macro m(a) %}[{{ a.caller }}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    # And renders these.
    "{% macro m(a) %}[{{ a }}{{ caller() }}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    "{% macro m(a) %}[{% if a %}{{ caller() }}{% endif %}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    "{% macro m(a) %}[{% for i in range(2) %}{{ caller() }}{% endfor %}]{% endmacro %}{% call m(1) %}b{% endcall %}",
    "{% macro m(a) %}[{{ a }}{{ caller()|upper }}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    "{% macro m(a, caller=none) %}[{{ a }}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    "{% macro m(a, caller=none) %}[{{ a }}{{ caller() }}]{% endmacro %}{% call m(1) %}body{% endcall %}",
    "{% macro m(a) %}[{{ a }}{{ caller is defined }}]{% endmacro %}{{ m(1) }}",
)


def test_caller_varargs_kwargs_match_jinja() -> None:
    for source in REFUSAL_SOURCES + CALLER_SOURCES:
        _same(source, {})
    source = CALLER_SOURCES[0]
    message = ""
    try:
        PLAIN.render_string(source, {})
    except Exception as exc:  # noqa: BLE001
        # blind-except: the message of the refusal is what is asserted on.
        message = str(exc)
    check(
        "a call block to a macro without caller gives the reference's message",
        "macro 'm' was invoked with two values for the special caller argument"
        in message,
        message,
    )


# ── 3. urlize ─────────────────────────────────────────────────────────────────

URLIZE_INPUTS: tuple[str, ...] = (
    # Jinja2's own filter and utils cases.
    "foo example.org bar",
    "foo http://www.example.com/ bar",
    "foo mailto:email@example.com bar",
    "foo email@example.com bar",
    "http://example.org",
    "https://example.org",
    "(https://example.org)",
    "<https://example.org>",
    "nomail@mastodon.social:80",
    "Hello, world, check www.example.com/x?y=1&z=2#f.",
    # Trailing and leading punctuation.
    "http://example.com!",
    "http://example.com?",
    "http://example.com.,",
    "see http://example.com/foo_(bar).",
    "(see http://example.com/foo_(bar)).",
    "((http://example.com/a))",
    "http://example.com/a)b",
    "&lt;http://example.com&gt;",
    "<http://a.com/<b>>",
    "http://a.com/<b",
    "x <b>http://example.com</b> y",
    # Hosts, ports and addresses.
    "example.com",
    "EXAMPLE.COM",
    "a.com",
    "example.io",
    "sub.example.org/path?q",
    "ex%41.com",
    "-ab.com",
    "ab..com",
    "http://example.com:8080/x",
    "http://example.com:123456",
    "http://example.com:",
    "example.com:80",
    "http://localhost",
    "http://a",
    "http://x.y.z.example",
    "http://127.0.0.1",
    "http://1.2.3.4:8080/p",
    "http://1.2.3",
    "http://1234.1.1.1",
    "http://1.2.3.4.5",
    "http://[::1]/",
    "http://[2001:db8::8a2e:370:7334]:8080/x",
    "http://[1:2:3:4:5:6:7:8]",
    "http://[1:2:3:4:5:6:7:8:9]",
    "http://[g::1]",
    "http://[12345::1]",
    "http://[::1",
    "HTTP://EXAMPLE.COM/",
    "Http://example.com",
    "WWW.EXAMPLE.COM",
    "www.com",
    "www.",
    "http://xn--bcher-kva.example",
    "http://example.xn--p1ai",
    "http://example.xn--a",
    "http://例え.jp",
    "http://ñandú.com",
    "http://example.ſe",
    "http://example.com/ünï?q=ß",
    "ftp://example.com",
    # Addresses.
    "foo@bar.com",
    "foo@bar.com.",
    "(foo@bar.com)",
    "mailto:foo@bar.com?cc=x@y.com",
    "@a@b.com",
    "a@b",
    "a@b.c-d",
    "a@-b.com",
    "a@b-.com",
    "x:y@b.com",
    "www.a@b.com",
    "a@b@c.com",
    "user+tag@example.co.uk",
    "ü@exämple.de",
    "a@b.",
    # Whitespace the reference splits on.
    "tab\thttp://x.com\nnext\r\nhttp://y.org",
    "a http://x.com b",
    "http://x.com\x1cy",
    "  lead and trail  ",
    "",
    "no links here & <none> either",
)


def test_urlize_matches_jinja() -> None:
    for text in URLIZE_INPUTS:
        for flt in (
            "urlize",
            "urlize(10)",
            "urlize(5, true)",
            "urlize(target='_blank')",
            "urlize(rel='me x')",
        ):
            _same(f"{{{{ x|{flt} }}}}", {"x": text})
        _same("{{ x|e|urlize }}", {"x": text})
        _same("{{ x|urlize }}", {"x": markupsafe.Markup(text)})


def main() -> int:
    test_wide_macro_calls_bind_every_argument()
    test_caller_varargs_kwargs_match_jinja()
    test_urlize_matches_jinja()
    return finish()


if __name__ == "__main__":
    run_main(main)
