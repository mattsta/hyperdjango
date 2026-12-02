"""An include inside an overriding block renders, along any extends chain.

# hyper-test: unit

Run: uv run hyper-test template_include_in_block

What was wrong
--------------
A static ``{% include %}`` is inlined by the compile's include pass, which runs
after the ``{% extends %}`` merge — but a template that extends another never
reaches it: the extends branch returns the merged parent from inside itself.
The child's overriding blocks were moved into the parent with every include in
them still unresolved, an include node with no children, so
``{% extends "base.html" %}{% block b %}{% include "_p/row.html" %}{% endblock %}``
rendered the base with an empty block. websocket_chat's room list rendered no
rooms for exactly this reason and had inlined its row partial to get them back.

Beside it, one level up the same chain: a block that a middle layout
introduces inside one of its own overrides (``{% block inner %}`` inside its
``{% block body %}``) was never indexed in the merged template, so a page
extending the middle layout and overriding ``inner`` had its override dropped
without a word.

What the fix is
---------------
The extends branch resolves the includes in the child's top-level blocks before
it compiles the parent — while the child is still the innermost template on
the compile chain, so a block that includes its own template is recognised as
recursive — and after moving the child's overrides into the parent it indexes
the blocks those overrides define, so the next template down the chain finds
them.

What this proves
----------------
* An include in an overriding block renders; beside ``super()`` both render;
  inside a loop in the block it renders per row; the two plain shapes render
  exactly as Jinja2 renders them.
* Along a three-level chain, an include in the middle layout's override and an
  include in the page's override of a block the middle introduced both render,
  and a plain override of that nested block renders as Jinja2 renders it.
* A block that includes its own extending template recurses on the data.

Memory: a dozen templates of a few dozen bytes; the run JSON records a peak RSS
of 0.0 MB for this file — it finishes inside the sampler's first tick.
"""

import os
import shutil
import time

import jinja2

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main, scratch_dir

TEST_DIR = scratch_dir("template_include_in_block")


def write(name: str, content: str) -> None:
    path = TEST_DIR / name
    path.parent.mkdir(parents=True, exist_ok=True)
    # A rewrite must carry a newer stamp than the file it replaces, whatever
    # the filesystem's mtime resolution; set it explicitly.
    previous = path.stat().st_mtime_ns if path.exists() else 0
    path.write_text(content, encoding="utf-8")
    stamp = max(previous + 1_000_000, time.time_ns())
    os.utime(path, ns=(stamp, stamp))


def render(name: str, ctx: dict[str, object]) -> str:
    return TemplateEngine(template_dir=str(TEST_DIR), bytecode_cache=False).render(
        name, ctx
    )


def jinja(name: str, ctx: dict[str, object]) -> str:
    env = jinja2.Environment(
        loader=jinja2.FileSystemLoader(str(TEST_DIR)), autoescape=True
    )
    return env.get_template(name).render(**ctx)


def test_include_in_an_overriding_block() -> None:
    write("_p/row.html", "<row {{ name }}>")
    write("base.html", "B{% block b %}{% endblock %}E")
    write(
        "child.html",
        '{% extends "base.html" %}{% block b %}{% include "_p/row.html" %}{% endblock %}',
    )
    got = render("child.html", {"name": "r"})
    check(
        "an include in a block of an extending template renders",
        got == "B<row r>E",
        got,
    )
    check("it renders as Jinja2 does", got == jinja("child.html", {"name": "r"}), got)

    write("base_default.html", "B{% block b %}<default>{% endblock %}E")
    write(
        "child_super.html",
        '{% extends "base_default.html" %}{% block b %}{{ super() }}{% include "_p/row.html" %}{% endblock %}',
    )
    got = render("child_super.html", {"name": "s"})
    check(
        "an include beside super() in an overriding block renders both",
        got == "B<default><row s>E",
        got,
    )
    check(
        "it renders as Jinja2 does",
        got == jinja("child_super.html", {"name": "s"}),
        got,
    )

    write(
        "rows.html",
        '{% extends "base.html" %}{% block b %}{% for r in rows %}{% include "_p/row.html" with name=r %}{% endfor %}{% endblock %}',
    )
    got = render("rows.html", {"rows": ["a", "b"]})
    check(
        "an include in a loop inside an overriding block renders per row",
        got == "B<row a><row b>E",
        got,
    )


def test_nested_extends_chain() -> None:
    write(
        "middle.html",
        '{% extends "base.html" %}{% block b %}[{% block inner %}{% endblock %}{% include "_p/row.html" %}]{% endblock %}',
    )
    write(
        "leaf_page.html",
        '{% extends "middle.html" %}{% block inner %}{% include "_p/row.html" with name="in" %}{% endblock %}',
    )
    got = render("leaf_page.html", {"name": "m"})
    check(
        "includes in blocks along a nested extends chain all render",
        got == "B[<row in><row m>]E",
        got,
    )

    write(
        "leaf_plain.html",
        '{% extends "middle.html" %}{% block inner %}<{{ name }}>{% endblock %}',
    )
    got = render("leaf_plain.html", {"name": "p"})
    check(
        "a page overrides a block its middle layout introduced",
        got == "B[<p><row p>]E",
        got,
    )
    check(
        "it renders as Jinja2 does", got == jinja("leaf_plain.html", {"name": "p"}), got
    )


def test_block_including_its_own_template() -> None:
    write(
        "tree_page.html",
        '{% extends "base.html" %}{% block b %}{{ node.n }}{% for c in node.kids %}{% set node = c %}{% include "tree_page.html" %}{% endfor %}{% endblock %}',
    )
    got = render("tree_page.html", {"node": {"n": 0, "kids": [{"n": 1, "kids": []}]}})
    check(
        "a block that includes its own extending template recurses on the data",
        got == "B0B1EE",
        got,
    )


def main() -> bool:
    if TEST_DIR.exists():
        shutil.rmtree(TEST_DIR)
    TEST_DIR.mkdir(parents=True)
    try:
        test_include_in_an_overriding_block()
        test_nested_extends_chain()
        test_block_including_its_own_template()
    finally:
        shutil.rmtree(TEST_DIR, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
