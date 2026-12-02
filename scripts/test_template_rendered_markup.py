"""Text a template body rendered is markup under autoescape, as the reference makes it.

# hyper-test: unit

Run: uv run hyper-test template_rendered_markup

What was wrong
--------------
Three constructs render a piece of template into a value instead of onto the
page: a ``{% set x %}...{% endset %}`` capture, ``caller()`` inside a macro
invoked by ``{% call %}``, and a macro called as a value (``{% set y = m() %}``,
``m() ~ x``). Each rendered its body under the ambient autoescape — so every
variable in it was escaped once, as it should be — and then handed the text
back as a plain ``str``. Plain text is escaped on output like any other value,
so the body was escaped a SECOND time: ``{% set x %}<b>{{ v }}</b>{% endset %}
{{ x }}`` wrote ``&lt;b&gt;&amp;lt;i&amp;gt;`` where Jinja2 writes
``<b>&lt;i&gt;``, and a page showed its own markup as text.

The reference wraps each of these in ``Markup`` when autoescape is on
(``Markup(concat(...))`` for a set block and for a macro's return value, which
``caller()`` is), and returns plain text when it is off.

What the fix is
---------------
The three sites bind the rendered text through one helper that makes it a
``SafeText`` (the engine's markup value, carrying ``__html__``) under
autoescape and a plain ``str`` without it. Output writes markup as it stands,
filters that keep markup keep it, and ``~`` escapes the plain side against it —
all already the engine's markup rules. ``{% filter %}`` blocks, a macro written
straight to the page and ``{{ super() }}`` never passed through a value and
were already right; they are compared here too so the whole family is pinned.

What this proves
----------------
Every construct, with autoescape on and off, renders exactly what Jinja2
renders for the same source and context — compared against the real jinja2
package, not a transcription of it. The context value is hostile
(``<script>`` and ``&``), so each comparison also proves the variable inside
the body is escaped exactly once under autoescape: never zero times (an
injection) and never twice (the defect).
"""

import tempfile
from pathlib import Path

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

# No quote characters: the reference spells an escaped quote &#39; where this
# engine spells it &#x27; (the same character), and that is not what is compared.
HOSTILE = {"v": "<script>alert(1)</script>&"}

CASES: dict[str, str] = {
    "set block": "{% set x %}<b>{{ v }}</b>{% endset %}{{ x }}",
    "set block, upper": "{% set x %}<b>{{ v }}</b>{% endset %}{{ x|upper }}",
    "set block, escape": "{% set x %}<b>{{ v }}</b>{% endset %}{{ x|e }}",
    "set block ~ plain": "{% set x %}<b>{{ v }}</b>{% endset %}{{ x ~ v }}",
    "set block, length": "{% set x %}<b>{{ v }}</b>{% endset %}{{ x|length }}",
    "set block in macro arg": (
        "{% macro w(t) %}[{{ t }}]{% endmacro %}"
        "{% set x %}<b>{{ v }}</b>{% endset %}{{ w(x) }}"
    ),
    "caller()": (
        "{% macro m() %}[{{ caller() }}]{% endmacro %}"
        "{% call m() %}<b>{{ v }}</b>{% endcall %}"
    ),
    "caller(), upper": (
        "{% macro m() %}[{{ caller()|upper }}]{% endmacro %}"
        "{% call m() %}<b>{{ v }}</b>{% endcall %}"
    ),
    "caller() via set": (
        "{% macro m() %}{% set c = caller() %}[{{ c }}]{% endmacro %}"
        "{% call m() %}<b>{{ v }}</b>{% endcall %}"
    ),
    "caller() ~ plain": (
        "{% macro m() %}[{{ caller() ~ v }}]{% endmacro %}"
        "{% call m() %}<b>{{ v }}</b>{% endcall %}"
    ),
    "macro value via set": (
        "{% macro m() %}<b>{{ v }}</b>{% endmacro %}{% set y = m() %}{{ y }}"
    ),
    "macro value ~ plain": "{% macro m() %}<b>{{ v }}</b>{% endmacro %}{{ m() ~ v }}",
    "macro value, upper": "{% macro m() %}<b>{{ v }}</b>{% endmacro %}{{ m()|upper }}",
    "macro to page": "{% macro m() %}<b>{{ v }}</b>{% endmacro %}{{ m() }}",
    "filter block, upper": "{% filter upper %}<b>{{ v }}</b>{% endfilter %}",
    "filter block, title": "{% filter title %}<b>{{ v }}</b>{% endfilter %}",
    "filter block, escape": "{% filter e %}<b>{{ v }}</b>{% endfilter %}",
    # `join` under autoescape: markup on either side makes the join markup,
    # the plain items and a plain separator escaped once, the markup kept.
    "join, a markup item": (
        "{% macro m() %}<b>{{ v }}</b>{% endmacro %}{{ [m(), v] | join(', ') }}"
    ),
    "join, a markup separator": ("{% set s %}<br>{% endset %}{{ [v, v] | join(s) }}"),
    "join, plain items": "{{ [v, '<i>'] | join('<hr>') }}",
    "join, a markup item, plain separator with markup chars": (
        "{% macro m() %}<b>x</b>{% endmacro %}{{ [m(), v] | join('<hr>') }}"
    ),
    # A dict literal whose closing braces meet the tag's own `}}`.
    "nested dict literal": "{{ {'a': {'b': v}}['a']['b'] }}",
    "nested dict literal in set": ("{% set d = {'a': {'b': v}} %}{{ d['a']['b'] }}"),
}

BASE = "<p>{% block body %}<i>{{ v }}</i>{% endblock %}</p>"
CHILD = '{% extends "base.html" %}{% block body %}[{{ super() }}]{% endblock %}'


def main() -> bool:
    for autoescape in (True, False):
        reference = jinja2.Environment(autoescape=autoescape)
        ours = TemplateEngine(autoescape=autoescape)
        for name, source in CASES.items():
            want = reference.from_string(source).render(HOSTILE)
            got = ours.render_string(source, HOSTILE)
            check(
                f"{name}, autoescape={autoescape}: renders as Jinja2 does",
                got == want,
                f"jinja2={want!r} ours={got!r}",
            )

        with tempfile.TemporaryDirectory() as tmpdir:
            (Path(tmpdir) / "base.html").write_text(BASE)
            (Path(tmpdir) / "child.html").write_text(CHILD)
            reference_files = jinja2.Environment(
                autoescape=autoescape, loader=jinja2.FileSystemLoader(tmpdir)
            )
            ours_files = TemplateEngine(template_dir=tmpdir, autoescape=autoescape)
            want = reference_files.get_template("child.html").render(HOSTILE)
            got = ours_files.render("child.html", HOSTILE)
            check(
                f"super(), autoescape={autoescape}: renders as Jinja2 does",
                got == want,
                f"jinja2={want!r} ours={got!r}",
            )

    # The hostile value is escaped exactly once under autoescape: the tag the
    # template wrote survives, the script the context supplied does not.
    escaped_once = TemplateEngine(autoescape=True).render_string(
        CASES["set block"], HOSTILE
    )
    check(
        "set block under autoescape: the template's tag is written as markup",
        escaped_once.startswith("<b>") and escaped_once.endswith("</b>"),
        repr(escaped_once),
    )
    check(
        "set block under autoescape: the context's script is escaped once",
        "&lt;script&gt;" in escaped_once
        and "<script>" not in escaped_once
        and "&amp;lt;" not in escaped_once,
        repr(escaped_once),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
