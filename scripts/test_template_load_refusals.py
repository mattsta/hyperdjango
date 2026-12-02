"""Every template a compile loads is brought in or refused by name; no render stops silently.

# hyper-test: unit

Run: uv run hyper-test template_load_refusals

What was wrong
--------------
A static ``{% include "x.html" %}`` is resolved at compile time by walking the
template's node tree. The walk named the containers it entered and dropped the
rest through an ``else``, and macro, ``{% call %}`` and ``{% set %}`` bodies
were among the rest: an include inside a macro was never loaded, and every call
to that macro rendered the include as nothing.

When the include WAS reached, a loader that raised (the template does not
exist) was cleared, and an included template that did not compile was skipped:
the include compiled as an empty node, the page rendered with a hole in it, and
the nested compile's error was left pending for whatever native call ran next
to trip over. ``{% extends %}`` did the same with a missing parent (the child
rendered as its bare blocks with no layout), and ``{% import %}`` /
``{% from %}`` with a missing or broken macro source, or a name the source
does not define (every call to the macro rendered nothing). A dynamic include
of a template that was found and did not compile returned over its pending
error too.

At render time two stops ended output without a word: ``renderNodes`` returned
past 64 nested blocks of one tree (a chain of static includes nests each
included tree one level deeper, so an ordinary page could reach it), and the
engine's 250-call nesting limit returned outside a recursive include, so a
self-recursive macro rendered some prefix of its output and reported success.
Hoisting stopped at 32 nested blocks, so a macro defined deeper was never
callable.

Every one of those refusals formats its message through ``py.setError``,
which formatted into a fixed 1024-byte buffer and raised the bare words
"internal error" when the message did not fit — so a long template path (or a
long route pattern, a long header name: any text argument, in any module)
turned the one message that named the problem into one that said nothing.

What the fix is
---------------
The include walk names every node type (a compile error when one is added and
not classified), so macro, call and set bodies are walked. An include, extends
or import that cannot be brought in is refused at compile time naming the
template that asked, the template it named, and the reason (the loader's
exception, or the nested compile's error). ``ignore missing`` tolerates
exactly the loader not finding the template; a template that was found and
does not compile is refused either way. The per-tree nesting stops are gone —
the total render-call guard bounds every frame and now refuses by name,
naming its constant, inside a recursive include or not. ``py.setError`` and
its siblings size their buffer at compile time from the format string and the
argument types, and quote each text argument by at most 256 bytes cut on a
UTF-8 boundary and marked ``...``, so every message fits by construction.

What this proves
----------------
* An include inside a macro, a ``{% call %}`` body, a ``{% set %}`` block, a
  macro hoisted out of an ``{% if %}`` and an imported macro renders the
  included template.
* A missing static include, a broken one, a missing extends parent, a missing
  or broken import and an unknown ``from`` name each refuse naming both
  templates and why; a nested one names the innermost pair; ``ignore missing``
  still skips a missing template and still refuses a broken one; after a
  refusal the next compile succeeds (nothing left pending).
* A dynamic include of a broken template ends the render by name; a dynamic
  include of a missing one is refused by name too, unless it says `ignore missing`.
* 80 nested blocks across an include chain render in full; a macro 40 blocks
  deep is hoisted; a self-recursive macro and a self-including dynamic include
  are refused naming the render nesting limit (250) rather than truncated.
* A 5000-byte missing include name, a name at 256 bytes, one byte over, a
  multi-byte name cut at the boundary, and a 2000-byte malformed route pattern
  each raise a message carrying its sentence and a quoted prefix — never
  "internal error", never a replacement character from a split sequence.

Runs under the release and the Debug build (``--build=debug``).

Memory: every template is under 8 KB and built one at a time. The run JSON
records a peak RSS of 40 MB for this file.
"""

import shutil

from hyperdjango.router import Router
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main, scratch_dir

#: The most bytes of one text argument an exception message quotes
#: (``py.MESSAGE_TEXT_MAX``).
MESSAGE_TEXT_MAX = 256

#: The engine's render nesting limit (``MAX_RENDER_CALL_DEPTH``).
RENDER_CALL_LIMIT = 250

TEST_DIR = scratch_dir("template_load_refusals")


def write(name: str, content: str) -> None:
    path = TEST_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def engine() -> TemplateEngine:
    return TemplateEngine(template_dir=str(TEST_DIR), bytecode_cache=False)


def refusal(fn) -> str:
    """The message ``fn`` raised, or "" when it returned."""
    try:
        fn()
    except (RuntimeError, ValueError) as exc:
        return str(exc)
    return ""


def test_includes_inside_bodies() -> None:
    write("part.html", "[p:{{ who }}]")
    eng = engine()
    got = eng.render_string(
        '{% macro m(who) %}[{% include "part.html" %}]{% endmacro %}{{ m("macro") }}',
        {},
    )
    check("include inside a macro body renders", got == "[[p:macro]]", repr(got))
    got = eng.render_string(
        "{% macro wrap() %}({{ caller() }}){% endmacro %}"
        '{% call wrap() %}{% include "part.html" %}{% endcall %}',
        {"who": "call"},
    )
    check("include inside a call body renders", got == "([p:call])", repr(got))
    got = eng.render_string(
        '{% set captured %}{% include "part.html" %}{% endset %}<{{ captured }}>',
        {"who": "set"},
    )
    check("include inside a set block renders", got == "<[p:set]>", repr(got))
    got = eng.render_string(
        '{% if true %}{% macro h(who) %}{% include "part.html" %}{% endmacro %}{% endif %}{{ h("hoisted") }}',
        {},
    )
    check("include inside a hoisted macro renders", got == "[p:hoisted]", repr(got))
    write("lib.html", '{% macro card(who) %}#{% include "part.html" %}#{% endmacro %}')
    got = eng.render_string(
        '{% import "lib.html" as lib %}{{ lib.card("imported") }}', {}
    )
    check(
        "include inside an imported macro renders", got == "#[p:imported]#", repr(got)
    )
    got = eng.render_string('{% from "lib.html" import card %}{{ card("from") }}', {})
    check(
        "include inside a from-imported macro renders", got == "#[p:from]#", repr(got)
    )


def test_static_refusals() -> None:
    eng = engine()
    write("host.html", 'a{% include "absent.html" %}b')
    msg = refusal(lambda: eng.render("host.html", {}))
    check(
        "missing static include is refused naming both templates",
        '"host.html" includes "absent.html"' in msg and "could not be loaded" in msg,
        msg,
    )
    check(
        "the loader's reason is carried",
        "FileNotFoundError" in msg and "Template not found" in msg,
        msg,
    )
    got = eng.render_string("ok {{ 1 + 1 }}", {})
    check("nothing is left pending after a refusal", got == "ok 2", repr(got))

    write("broken.html", "{% if x %}never closed")
    write("host_broken.html", 'a{% include "broken.html" %}b')
    msg = refusal(lambda: eng.render("host_broken.html", {}))
    check(
        "broken static include is refused naming both templates",
        '"host_broken.html" includes "broken.html", which does not compile' in msg,
        msg,
    )
    write("host_broken_ignore.html", 'a{% include "broken.html" ignore missing %}b')
    msg = refusal(lambda: eng.render("host_broken_ignore.html", {}))
    check(
        "ignore missing does not tolerate a broken template",
        "does not compile" in msg,
        msg,
    )
    got = eng.render_string('Before{% include "absent.html" ignore missing %}After', {})
    check(
        "ignore missing still skips a missing template", got == "BeforeAfter", repr(got)
    )

    write("middle.html", 'm{% include "deepest_absent.html" %}m')
    write("outer.html", 'o{% include "middle.html" %}o')
    msg = refusal(lambda: eng.render("outer.html", {}))
    check(
        "a nested refusal names the innermost pair",
        '"middle.html" includes "deepest_absent.html"' in msg,
        msg,
    )

    write("child.html", '{% extends "no_layout.html" %}{% block body %}x{% endblock %}')
    msg = refusal(lambda: eng.render("child.html", {}))
    check(
        "missing extends parent is refused by name",
        '"child.html" extends "no_layout.html", which could not be loaded' in msg,
        msg,
    )
    msg = refusal(
        lambda: eng.render_string('{% import "no_lib.html" as m %}{{ m.x() }}', {})
    )
    check(
        "missing import is refused by name",
        'imports "no_lib.html", which could not be loaded' in msg,
        msg,
    )
    write("broken_lib.html", "{% macro x() %}unclosed")
    msg = refusal(
        lambda: eng.render_string('{% from "broken_lib.html" import x %}{{ x() }}', {})
    )
    check(
        "broken import is refused by name",
        'imports "broken_lib.html", which does not compile' in msg,
        msg,
    )
    write("lib2.html", "{% macro present() %}p{% endmacro %}")
    msg = refusal(
        lambda: eng.render_string(
            '{% from "lib2.html" import absent %}{{ absent() }}', {}
        )
    )
    check(
        "a from-import of a name the source does not define is refused",
        'imports "absent" from "lib2.html", which defines no macro by that name' in msg,
        msg,
    )


def test_dynamic_include() -> None:
    eng = engine()
    write("broken_dyn.html", "{% for x in %}")
    msg = refusal(
        lambda: eng.render_string("a{% include tpl %}b", {"tpl": "broken_dyn.html"})
    )
    check(
        "dynamic include of a broken template ends the render by name",
        'includes "broken_dyn.html", which does not compile' in msg,
        msg,
    )
    msg = refusal(
        lambda: eng.render_string("a{% include tpl %}b", {"tpl": "absent_dyn.html"})
    )
    check(
        "dynamic include of a missing template is refused by name",
        'includes "absent_dyn.html", which could not be loaded' in msg,
        msg,
    )
    got = eng.render_string(
        "a{% include tpl ignore missing %}b", {"tpl": "absent_dyn.html"}
    )
    check(
        "dynamic include of a missing template with ignore missing renders nothing",
        got == "ab",
        repr(got),
    )
    got = eng.render_string("ok", {})
    check("nothing is left pending after a dynamic refusal", got == "ok", repr(got))


def test_render_nesting() -> None:
    eng = engine()
    # 40 nested ifs in each of two templates, one including the other: the
    # included tree renders 40 levels below the includer's 40. The old
    # per-tree stop returned at 64 and dropped the core.
    depth = 40
    opens = "{% if true %}" * depth
    closes = "{% endif %}" * depth
    write("inner_deep.html", f"{opens}CORE{closes}")
    write("outer_deep.html", f'{opens}{{% include "inner_deep.html" %}}{closes}')
    got = eng.render("outer_deep.html", {})
    check("80 nested blocks across an include render in full", got == "CORE", repr(got))

    got = eng.render_string(
        f"{opens}{{% macro deep() %}}D{{% endmacro %}}{closes}{{{{ deep() }}}}", {}
    )
    check("a macro defined 40 blocks deep is hoisted", got == "D", repr(got))

    msg = refusal(
        lambda: eng.render_string(
            "{% macro f() %}x{{ f() }}{% endmacro %}{{ f() }}", {}
        )
    )
    check(
        "a self-recursive macro is refused naming the render nesting limit",
        f"render nesting limit ({RENDER_CALL_LIMIT} nested calls)" in msg,
        msg,
    )
    write("self_dyn.html", "d{% include me %}")
    msg = refusal(lambda: eng.render("self_dyn.html", {"me": "self_dyn.html"}))
    check(
        "a self-including dynamic include is refused, not truncated",
        f"render nesting limit ({RENDER_CALL_LIMIT} nested calls)" in msg,
        msg,
    )


def test_long_messages() -> None:
    eng = engine()
    long_name = "n" * 5000 + ".html"
    msg = refusal(lambda: eng.render_string(f'{{% include "{long_name}" %}}', {}))
    check(
        "a 5000-byte include name is not 'internal error'",
        msg != "internal error" and msg != "",
        msg[:200],
    )
    check(
        "the sentence survives and the name is quoted by its prefix",
        'includes "' + "n" * MESSAGE_TEXT_MAX + '...", which could not be loaded'
        in msg,
        msg[:400],
    )
    at_limit = "a" * (MESSAGE_TEXT_MAX - len(".html")) + ".html"
    msg = refusal(lambda: eng.render_string(f'{{% include "{at_limit}" %}}', {}))
    check(
        "a name of exactly the limit is quoted whole",
        f'includes "{at_limit}", which' in msg,
        msg[:400],
    )
    one_over = "b" * (MESSAGE_TEXT_MAX + 1 - len(".html")) + ".html"
    msg = refusal(lambda: eng.render_string(f'{{% include "{one_over}" %}}', {}))
    check(
        "a name one byte over the limit is quoted by its prefix",
        f'includes "{one_over[:MESSAGE_TEXT_MAX]}...", which' in msg,
        msg[:400],
    )
    wide = "é" * 200 + ".html"
    msg = refusal(lambda: eng.render_string(f'{{% include "{wide}" %}}', {}))
    check(
        "a multi-byte name is cut on a character boundary",
        "�" not in msg
        and 'includes "' + "é" * (MESSAGE_TEXT_MAX // 2) + '...", which' in msg,
        msg[:400],
    )
    router = Router()
    pattern = "/" + "p" * 2000 + "/{x"
    msg = refusal(lambda: router.add("GET", pattern, lambda request: None))
    check(
        "a 2000-byte malformed route pattern names the defect",
        msg.startswith(
            "router: unclosed '{' in pattern: /" + "p" * (MESSAGE_TEXT_MAX - 1) + "..."
        ),
        msg[:200],
    )


def main() -> bool:
    shutil.rmtree(TEST_DIR, ignore_errors=True)
    TEST_DIR.mkdir(parents=True)
    try:
        test_includes_inside_bodies()
        test_static_refusals()
        test_dynamic_include()
        test_render_nesting()
        test_long_messages()
    finally:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
