"""A template that includes itself compiles once and recurses on its data.

# hyper-test: unit

Run: uv run hyper-test template_recursive_include

What was wrong
--------------
A static ``{% include "x.html" %}`` is inlined at compile time: the engine
loads ``x.html``, compiles it, and makes its nodes the include's children.
Nothing looked at WHICH template was being loaded, so a template that includes
itself — the ordinary way to render a comment thread, a menu, a file tree — was
compiled with itself inlined inside itself, again inside that, and so on until
the interpreter's C-stack guard refused the loader call thousands of levels
down, the error was swallowed, and the deepest level was left empty. HyperNews'
comment partial compiled that way to a 15.8 MB bytecode file in a ~450 MB
compile, and the first HTMX reply of a server process timed out waiting for it.
A cycle A -> B -> A did the same, and a cycle through ``{% extends %}`` or
``{% import %}`` did it with no end at all but the stack.

Two more ways a compile could run away sat beside it: a template including a
partial twice, whose partial includes another twice, grows by a factor of two
per level with no ceiling; and a chain of distinct templates had no bound on
how deep it nested compiles on the native stack.

What the fix is
---------------
Each compile on a thread pushes its template's name onto a chain. An include
of a name already on the chain as a whole template is not loaded: it becomes a
``recursive_include`` node naming the template. At render time each template
the render is inside — the one rendered and every static include on the way
down — is a frame; the recursive include renders the nearest frame with its
name, one level deeper. The recursion therefore ends where the DATA ends, and
because the data comes from outside it is bounded and refused by name:
``TEMPLATE_MAX_INCLUDE_DEPTH`` levels (engine field ``max_include_depth``),
and inside a recursion the engine's render nesting limit is refused by name
too rather than silently truncating the tree. An include, extends or import
that would re-enter the chain through an extends parent or an import is
refused by name at compile time; a chain nested more than 32 templates deep is
refused; the source bytes static tags bring into one compile are held to
``TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES``. Engine renders compile a template
under its name (the spelling includes use), so a self-include of the rendered
template is recognised. The bytecode format is bumped: a cache written before
this holds the expanded tree.

What this proves
----------------
* HyperNews' original self-including comment partial and a two-template cycle
  compile to bytecode within a fixed multiple of their source size, and render
  a comment tree exactly as Jinja2 renders the same templates, and exactly as
  the recursive-for-loop form of the partial renders it.
* A tree ``max_include_depth`` levels deep renders; one level deeper is
  refused with a message naming ``TEMPLATE_MAX_INCLUDE_DEPTH`` — through the
  engine field and through the setting. A 10 000-level hostile tree is refused
  by name, never followed; a deep level under the setting's maximum is refused
  naming the render nesting limit, never truncated.
* The compiled template survives serialize/deserialize and the engine's disk
  cache, and editing the other half of a cycle invalidates the cached one.
* Cycles through extends and import are refused by name; a 32-deep chain of
  distinct templates compiles and 33 is refused; an expansion exactly at the
  byte ceiling compiles and one byte under it is refused.
* A recursive include reached through ``render_string``, through a dynamic
  include, with ``with`` bindings, and under a 250-character template name.

All of it runs under the release and the Debug build (``--build=debug``).

Reverting the fix fails this: the self-including partial compiles to megabytes
(the size checks) and the depth refusal never happens.

Memory: every template here is under 3 KB and every tree is built one at a time
(the 10 000-level one is a chain of small dicts); the largest compile is the
doubling tree refused at the 8 MB expansion ceiling. The run JSON records a
peak RSS of 69.4 MB for this file.
"""

import os
import shutil
import time

import jinja2
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)

from hyperdjango.templating import TemplateEngine, _engine_build_id, _fnv1a_64
from hyperdjango.testkit import check, finish, override_setting, run_main, scratch_dir
from hyperdjango.testkit.memory import cap_own_data

#: The largest input is a few kilobytes and the deepest tree a chain of small
#: dicts. 512 MiB is far above that and far below the host.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

#: A compiled template's bytecode is bounded by this multiple of its source.
#: The recursive-for form of the comment partial serializes at about 2x its
#: source; the inlined self-include was over 6000x.
BYTECODE_PER_SOURCE_BYTE = 8

# HyperNews' comment partial as it was when it included itself for each reply.
COMMENT_SELF_INCLUDE = """<div class="comment" style="margin-left: {{ comment.depth * 20 }}px" id="comment-{{ comment.id }}">
    <div class="comment-header">
        {% if user %}
        <button class="vote-btn vote-sm upvote"
                hx-post="/vote"
                hx-vals='{"comment_id": "{{ comment.id }}", "direction": "up", "_csrf_token": "{{ csrf_token }}"}'
                hx-target="#score-comment-{{ comment.id }}"
                hx-swap="outerHTML"
                title="upvote">&#9650;</button>
        {% endif %}
        <a href="/user/{{ comment.author }}" class="comment-author">{{ comment.author }}</a>
        <span class="score" id="score-comment-{{ comment.id }}">{{ comment.score }} point{{ 's' if comment.score != 1 else '' }}</span>
        <span class="comment-time">{{ comment.time_ago }}</span>
    </div>
    <div class="comment-text">{{ comment.text }}</div>
    <div class="comment-actions">
        {% if user %}
        <a href="#" class="reply-link"
           hx-get="/reply-form?post_id={{ post.id }}&parent_id={{ comment.id }}"
           hx-target="#reply-{{ comment.id }}"
           hx-swap="innerHTML">reply</a>
        <a href="#" class="report-link"
           hx-post="/report"
           hx-vals='{"comment_id": "{{ comment.id }}", "reason": "spam", "_csrf_token": "{{ csrf_token }}"}'
           hx-target="#report-{{ comment.id }}"
           hx-swap="innerHTML"
           hx-confirm="Report this comment as spam?">flag</a>
        <span id="report-{{ comment.id }}"></span>
        {% endif %}
    </div>
    <div id="reply-{{ comment.id }}"></div>

    {% for child in comment.children %}
        {% set comment = child %}
        {% include "_partials/comment.html" %}
    {% endfor %}
</div>
"""

# The same partial as HyperNews renders it now: a recursive for-loop.
COMMENT_RECURSIVE_FOR = """{% for comment in [comment] recursive %}
<div class="comment" style="margin-left: {{ comment.depth * 20 }}px" id="comment-{{ comment.id }}">
    <div class="comment-header">
        {% if user %}
        <button class="vote-btn vote-sm upvote"
                hx-post="/vote"
                hx-vals='{"comment_id": "{{ comment.id }}", "direction": "up", "_csrf_token": "{{ csrf_token }}"}'
                hx-target="#score-comment-{{ comment.id }}"
                hx-swap="outerHTML"
                title="upvote">&#9650;</button>
        {% endif %}
        <a href="/user/{{ comment.author }}" class="comment-author">{{ comment.author }}</a>
        <span class="score" id="score-comment-{{ comment.id }}">{{ comment.score }} point{{ 's' if comment.score != 1 else '' }}</span>
        <span class="comment-time">{{ comment.time_ago }}</span>
    </div>
    <div class="comment-text">{{ comment.text }}</div>
    <div class="comment-actions">
        {% if user %}
        <a href="#" class="reply-link"
           hx-get="/reply-form?post_id={{ post.id }}&parent_id={{ comment.id }}"
           hx-target="#reply-{{ comment.id }}"
           hx-swap="innerHTML">reply</a>
        <a href="#" class="report-link"
           hx-post="/report"
           hx-vals='{"comment_id": "{{ comment.id }}", "reason": "spam", "_csrf_token": "{{ csrf_token }}"}'
           hx-target="#report-{{ comment.id }}"
           hx-swap="innerHTML"
           hx-confirm="Report this comment as spam?">flag</a>
        <span id="report-{{ comment.id }}"></span>
        {% endif %}
    </div>
    <div id="reply-{{ comment.id }}"></div>
    {{ loop(comment.children) }}
</div>
{% endfor %}
"""

# A cycle: a folder lists its entries through b.html, an entry that is a
# folder lists itself through a.html.
CYCLE_A = """<ul data-name="{{ node.name }}">{% for entry in node.entries %}{% set node = entry %}{% include "b.html" %}{% endfor %}</ul>"""
CYCLE_B = (
    """<li>{{ node.name }}{% if node.entries %}{% include "a.html" %}{% endif %}</li>"""
)

# A minimal self-include with a text body, for the depth and size checks.
CHAIN = """[{{ node.n }}{% for child in node.kids %}{% set node = child %}{% include "chain.html" %}{% endfor %}]"""

TEST_DIR = scratch_dir("template_recursive_include")
CACHE_DIR = TEST_DIR / "__pycache__" / "hztc" / _engine_build_id()


def write(name: str, content: str) -> None:
    path = TEST_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # A rewrite must carry a newer stamp than the file it replaces, whatever
    # the filesystem's mtime resolution; set it explicitly.
    previous = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(content, encoding="utf-8")
    stamp = max(previous + 1_000_000, time.time_ns())
    os.utime(path, ns=(stamp, stamp))


def comment_tree(
    depth: int, fanout: int, next_id: list[int], level: int = 0
) -> dict[str, object]:
    """A comment and its replies, `depth` levels below it, `fanout` per level."""
    next_id[0] += 1
    cid = next_id[0]
    children: list[dict[str, object]] = []
    if depth > 0:
        children = [
            comment_tree(depth - 1, fanout, next_id, level + 1) for _ in range(fanout)
        ]
    return {
        "id": cid,
        "depth": level,
        "author": f"user{cid}",
        "score": cid % 3,
        "time_ago": f"{cid} minutes ago",
        # Markup and ampersands, so escaping is part of what is compared.
        "text": f"reply <b>{cid}</b> & more",
        "children": children,
    }


def chain(levels: int) -> dict[str, object]:
    """A node with `levels` descendants in a single line, built iteratively."""
    node: dict[str, object] = {"n": levels, "kids": []}
    for n in range(levels - 1, -1, -1):
        node = {"n": n, "kids": [node]}
    return node


def expected_chain(levels: int) -> str:
    return "".join(f"[{n}" for n in range(levels + 1)) + "]" * (levels + 1)


def engine(**kwargs: object) -> TemplateEngine:
    return TemplateEngine(template_dir=str(TEST_DIR), bytecode_cache=False, **kwargs)


def refusal(fn) -> str:
    """The message `fn` raises, or '' when it does not raise."""
    try:
        fn()
    # blind-except: the assertion is on WHICH error the engine raises; any exception type is captured and its message compared by the caller.
    except Exception as exc:
        return str(exc)
    return ""


def test_self_include_compiles_small_and_renders() -> None:
    write("_partials/comment.html", COMMENT_SELF_INCLUDE)
    write("_partials/comment_for.html", COMMENT_RECURSIVE_FOR)

    capsule = _template_compile(COMMENT_SELF_INCLUDE, "_partials/comment.html")
    data = _template_serialize(capsule, COMMENT_SELF_INCLUDE)
    check(
        "self-including partial compiles within a fixed multiple of its source",
        data is not None
        and len(data) <= BYTECODE_PER_SOURCE_BYTE * len(COMMENT_SELF_INCLUDE),
        f"bytecode {None if data is None else len(data)} bytes for {len(COMMENT_SELF_INCLUDE)} bytes of source",
    )

    tree = comment_tree(depth=5, fanout=2, next_id=[0])
    ctx: dict[str, object] = {
        "comment": tree,
        "user": "alice",
        "csrf_token": "tok",
        "post": {"id": 7},
    }
    eng = engine()
    got = eng.render("_partials/comment.html", dict(ctx))
    jenv = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEST_DIR)), autoescape=True
    )
    want = jenv.get_template("_partials/comment.html").render(**ctx)
    check(
        "self-include renders the tree exactly as Jinja2 does",
        got == want,
        _first_difference(got, want),
    )
    check(
        "every comment of the 63-comment tree is rendered",
        got.count('class="comment"') == 63,
        str(got.count('class="comment"')),
    )
    check(
        "comment text is escaped at every level",
        "&lt;b&gt;63&lt;/b&gt; &amp; more" in got and "<b>" not in got,
    )

    via_for = eng.render("_partials/comment_for.html", dict(ctx))
    check(
        "self-include renders the same markup as the recursive for-loop form",
        " ".join(got.split()) == " ".join(via_for.split()),
        _first_difference(" ".join(got.split()), " ".join(via_for.split())),
    )


def test_cycle_compiles_small_and_renders() -> None:
    write("a.html", CYCLE_A)
    write("b.html", CYCLE_B)
    eng = engine()
    tree = {
        "name": "root",
        "entries": [
            {
                "name": "docs",
                "entries": [
                    {"name": "a.txt", "entries": []},
                    {"name": "deep", "entries": [{"name": "b.txt", "entries": []}]},
                ],
            },
            {"name": "readme", "entries": []},
        ],
    }
    # A render installs this engine's loader on the thread, which a direct
    # compile then loads the other half of the cycle through.
    eng.render_string("", {})
    for root, partner in (("a.html", "b.html"), ("b.html", "a.html")):
        source = (TEST_DIR / root).read_text(encoding="utf-8")
        partner_source = (TEST_DIR / partner).read_text(encoding="utf-8")
        capsule = _template_compile(source, root)
        data = _template_serialize(capsule, source)
        check(
            f"cycle rooted at {root} compiles within a fixed multiple of both sources",
            data is not None
            and len(data)
            <= BYTECODE_PER_SOURCE_BYTE * (len(source) + len(partner_source)),
            f"bytecode {None if data is None else len(data)} bytes",
        )
    got = eng.render("a.html", {"node": tree})
    jenv = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEST_DIR)), autoescape=True
    )
    want = jenv.get_template("a.html").render(node=tree)
    check(
        "A -> B -> A renders exactly as Jinja2 does",
        got == want,
        _first_difference(got, want),
    )
    check("the cycle reaches the deepest entry", "b.txt" in got, got)


def _first_difference(a: str, b: str) -> str:
    if a == b:
        return ""
    at = next(
        (i for i, (x, y) in enumerate(zip(a, b, strict=False)) if x != y),
        min(len(a), len(b)),
    )
    return f"lengths {len(a)} vs {len(b)}; first difference at {at}: {a[at : at + 60]!r} vs {b[at : at + 60]!r}"


def test_depth_limit_is_refused_by_name() -> None:
    write("chain.html", CHAIN)
    limit = 10
    eng = engine(max_include_depth=limit)
    at_limit = eng.render("chain.html", {"node": chain(limit)})
    check(
        "a tree exactly max_include_depth levels deep renders whole",
        at_limit == expected_chain(limit),
        at_limit,
    )
    message = refusal(lambda: eng.render("chain.html", {"node": chain(limit + 1)}))
    check(
        "one level deeper is refused naming TEMPLATE_MAX_INCLUDE_DEPTH",
        "TEMPLATE_MAX_INCLUDE_DEPTH" in message and "(10)" in message,
        message,
    )
    check(
        "the engine renders normally after a refusal",
        eng.render("chain.html", {"node": chain(2)}) == expected_chain(2),
    )

    with override_setting("TEMPLATE_MAX_INCLUDE_DEPTH", 3):
        from_setting = engine()
        check(
            "the setting's limit renders at its depth",
            from_setting.render("chain.html", {"node": chain(3)}) == expected_chain(3),
        )
        message = refusal(lambda: from_setting.render("chain.html", {"node": chain(4)}))
        check(
            "the setting's limit refuses one level past it, by name",
            "TEMPLATE_MAX_INCLUDE_DEPTH (3)" in message,
            message,
        )

    hostile = chain(10_000)
    message = refusal(
        lambda node=hostile: engine().render("chain.html", {"node": node})
    )
    check(
        "a 10 000-level hostile tree is refused by name, not followed",
        "TEMPLATE_MAX_INCLUDE_DEPTH (100)" in message,
        message,
    )
    del hostile

    # A level that nests a few calls of its own reaches the engine's render
    # nesting limit before 200 levels: refused, naming it, never truncated.
    write(
        "nested_chain.html",
        """{% if node %}{% for child in node.kids %}{% if child %}{% set node = child %}({{ node.n }}{% include "nested_chain.html" %}){% endif %}{% endfor %}{% endif %}""",
    )
    message = refusal(
        lambda: engine(max_include_depth=200).render(
            "nested_chain.html", {"node": chain(199)}
        )
    )
    check(
        "the render nesting limit inside a recursion is refused by name",
        "render nesting limit" in message
        and "TEMPLATE_MAX_INCLUDE_DEPTH is 200" in message,
        message,
    )


def test_bytecode_and_disk_cache_roundtrip() -> None:
    write("chain.html", CHAIN)
    capsule = _template_compile(CHAIN, "chain.html")
    data = _template_serialize(capsule, CHAIN)
    restored = _template_deserialize(data, _fnv1a_64(CHAIN.encode("utf-8")))
    raw = _template_render(restored, {"node": chain(6)})
    rendered = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    check(
        "a deserialized self-include renders the recursion",
        rendered == expected_chain(6),
        rendered,
    )

    write("a.html", CYCLE_A)
    write("b.html", CYCLE_B)
    if CACHE_DIR.exists():
        shutil.rmtree(CACHE_DIR)
    tree = {
        "name": "r",
        "entries": [{"name": "x", "entries": [{"name": "y", "entries": []}]}],
    }
    first = TemplateEngine(template_dir=str(TEST_DIR))
    cold = first.render("a.html", {"node": tree})
    cached = CACHE_DIR / "a.html.hztc"
    check("the disk cache holds the cycle's bytecode", cached.exists())
    check(
        "the cached bytecode is small",
        cached.exists()
        and cached.stat().st_size
        <= BYTECODE_PER_SOURCE_BYTE * (len(CYCLE_A) + len(CYCLE_B)),
        str(cached.stat().st_size if cached.exists() else None),
    )
    second = TemplateEngine(template_dir=str(TEST_DIR))
    warm = second.render("a.html", {"node": tree})
    check(
        "a fresh engine loads the cycle from disk",
        second._disk_hits == 1 and second._compiles == 0,
        f"hits={second._disk_hits} compiles={second._compiles}",
    )
    check(
        "the disk-loaded cycle renders what the compiled one did",
        warm == cold,
        _first_difference(warm, cold),
    )

    write("b.html", CYCLE_B.replace("<li>", '<li class="e">'))
    third = TemplateEngine(template_dir=str(TEST_DIR))
    edited = third.render("a.html", {"node": tree})
    check(
        "editing the other half of the cycle invalidates the cache",
        third._compiles == 1 and '<li class="e">' in edited,
        f"compiles={third._compiles}",
    )
    write("b.html", CYCLE_B)


def test_cycles_through_extends_and_import_refused() -> None:
    write("ext_a.html", '{% extends "ext_b.html" %}')
    write("ext_b.html", '{% extends "ext_a.html" %}')
    message = refusal(lambda: engine().render("ext_a.html", {}))
    check(
        "an extends cycle is refused by name",
        "re-enters" in message and "ext_a.html" in message,
        message,
    )

    write("ext_self.html", '{% extends "ext_self.html" %}')
    message = refusal(lambda: engine().render("ext_self.html", {}))
    check(
        "a template extending itself is refused by name",
        "re-enters" in message,
        message,
    )

    write(
        "imp.html",
        '{% import "imp.html" as m %}{% macro f() %}x{% endmacro %}{{ m.f() }}',
    )
    message = refusal(lambda: engine().render("imp.html", {}))
    check(
        "a template importing itself is refused by name",
        "re-enters" in message and "'import'" in message,
        message,
    )

    write(
        "layout.html",
        '<main>{% block body %}{% endblock %}{% include "layout.html" %}</main>',
    )
    write("page.html", '{% extends "layout.html" %}{% block body %}p{% endblock %}')
    message = refusal(lambda: engine().render("page.html", {}))
    check(
        "an include that reaches an extends parent again is refused by name",
        "re-enters" in message and "layout.html" in message,
        message,
    )


def test_compile_nesting_and_expansion_bounds() -> None:
    # A chain of distinct templates, each including the next.
    for i in range(34):
        write(
            f"n{i}.html",
            f"<{i}>" + (f'{{% include "n{i + 1}.html" %}}' if i < 33 else ""),
        )
    write("n33.html", "<33>")
    write("n32.html", "<32>")
    ok = engine().render("n0.html", {})
    check(
        "a chain nesting 32 templates deep compiles",
        ok == "".join(f"<{i}>" for i in range(33)),
        ok,
    )
    write("n32.html", '<32>{% include "n33.html" %}')
    message = refusal(lambda: engine().render("n0.html", {}))
    check(
        "nesting a 33rd template is refused by name",
        "more than 32 templates deep" in message and "n33.html" in message,
        message,
    )

    leaf = "x" * 1000
    write("leaf.html", leaf)
    write("many.html", '{% include "leaf.html" %}' * 70)
    exact = 70 * len(leaf)
    at_ceiling = engine(max_include_expansion_bytes=exact).render("many.html", {})
    check(
        "an expansion exactly at the byte ceiling compiles",
        at_ceiling == leaf * 70,
        str(len(at_ceiling)),
    )
    message = refusal(
        lambda: engine(max_include_expansion_bytes=exact - 1).render("many.html", {})
    )
    check(
        "one byte under the expansion is refused naming TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES",
        f"TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES ({exact - 1})" in message,
        message,
    )

    # Doubling per level: 2^16 copies of the leaf is 64 MB of expansion.
    for level in range(16):
        write(
            f"d{level}.html",
            f'{{% include "d{level + 1}.html" %}}{{% include "d{level + 1}.html" %}}',
        )
    write("d16.html", leaf)
    message = refusal(lambda: engine().render("d0.html", {}))
    check(
        "a doubling include tree is refused at the default ceiling",
        "TEMPLATE_MAX_INCLUDE_EXPANSION_BYTES (8388608)" in message,
        message,
    )


def test_recursion_reached_other_ways() -> None:
    write("chain.html", CHAIN)
    eng = engine()
    via_string = eng.render_string('<{% include "chain.html" %}>', {"node": chain(4)})
    check(
        "a self-include reached from render_string recurses",
        via_string == "<" + expected_chain(4) + ">",
        via_string,
    )

    via_dynamic = eng.render_string(
        "{% include name %}", {"name": "chain.html", "node": chain(4)}
    )
    check(
        "a self-include reached through a dynamic include recurses",
        via_dynamic == expected_chain(4),
        via_dynamic,
    )

    write(
        "bound.html",
        '{{ item.n }}{% for k in item.kids %}{% include "bound.html" with item=k %}{% endfor %}',
    )
    tree = {
        "n": 0,
        "kids": [{"n": 1, "kids": [{"n": 2, "kids": []}]}, {"n": 3, "kids": []}],
    }
    bound = eng.render("bound.html", {"item": tree})
    check(
        "a recursive include with `with` bindings renders each level's binding",
        bound == "0123",
        bound,
    )

    long_name = "t" * 245 + ".html"
    write(
        long_name,
        f'{{{{ node.n }}}}{{% for c in node.kids %}}{{% set node = c %}}{{% include "{long_name}" %}}{{% endfor %}}',
    )
    rendered = eng.render(long_name, {"node": chain(3)})
    check(
        "a 250-character self-including template recurses", rendered == "0123", rendered
    )
    message = refusal(
        lambda: engine(max_include_depth=2).render(long_name, {"node": chain(3)})
    )
    check(
        "its depth refusal names the setting with the name shortened",
        "TEMPLATE_MAX_INCLUDE_DEPTH (2)" in message and len(message) < 400,
        message,
    )


def main() -> bool:
    cap_own_data(SELF_DATA_BUDGET_BYTES)
    if TEST_DIR.exists():
        shutil.rmtree(TEST_DIR)
    TEST_DIR.mkdir(parents=True)
    try:
        test_self_include_compiles_small_and_renders()
        test_cycle_compiles_small_and_renders()
        test_depth_limit_is_refused_by_name()
        test_bytecode_and_disk_cache_roundtrip()
        test_cycles_through_extends_and_import_refused()
        test_compile_nesting_and_expansion_bounds()
        test_recursion_reached_other_ways()
    finally:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
