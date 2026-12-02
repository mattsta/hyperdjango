"""Template rendering — the two entry points, on a realistic template.

The engine was built so that a render touches nothing shared: every thread owns
its handle, its native config push and its output buffer. The two entry points
still differ by design — ``render_string`` must find the calling thread's state
on every call, while ``thread_renderer`` hands back a closure that already holds
it — so both are measured, and the gap between them is the cost of that lookup.

The template is a twenty-item loop with ``upper``, ``round``, ``join``,
``length``, ``default`` and ``divisibleby``, which is what a list page renders.
It was also the platform's longest-standing scaling finding, stuck at about
1.6x on twenty-four threads against a control of 5.9x. Splitting the compound
into one row per construct — the ``--constructs`` table in
``scripts/bench_template_scaling_matrix.py`` — put the whole of
it on ``round``: every other construct here reached 85% of control or better,
the bare loop reached 103%, and ``round`` alone measured 0.89x — it got
SLOWER as threads were added. Both of its shared touches are gone, and the
compound moved with it. Keep both entry points measured: the gap between them
is the cost of the per-call state lookup, and it is the thing that would grow
first if anything were put back on the shared path.
"""

import tempfile
from collections.abc import Callable
from pathlib import Path

from benchmarks.scaling.registry import ScalingWorkload, register
from hyperdjango.templating import TemplateEngine

SOURCE = """\
<ul>
{% for item in items %}
  <li class="{{ loop.index is divisibleby(2) and 'even' or 'odd' }}">
    {{ item.name|upper }} — {{ item.price|round(2) }}
    {% if item.tags %}[{{ item.tags|join(', ') }}]{% endif %}
  </li>
{% endfor %}
</ul>
<p>{{ items|length }} items for {{ user.name|default('guest') }}</p>
"""

_COVERS = ("hyperdjango/templating.py",)

# The two filters that used to reach into Python for a module on every
# application: `tojson` is what a page embeds a payload with and what a chat
# template writes a tool schema with, `groupby` is what a list page sections
# itself with. Each gets a row of its own because the compound above dilutes a
# per-application cost across everything else the template does, and because
# these two are the only filters in the engine whose cost was a shared import
# rather than the work they name.
TOJSON_SOURCE = "{% for item in items %}{{ item|tojson }}{% endfor %}"
GROUPBY_SOURCE = "{% for g in items|groupby('kind') %}{{ g.grouper }}{% endfor %}"


def _context() -> dict[str, object]:
    """A context whose every leaf this thread built for itself."""
    return {
        "items": [
            {
                "name": f"item-{i}",
                "price": i * 1.25,
                "tags": ["a", "b"] if i % 3 else [],
            }
            for i in range(20)
        ],
        "user": {"name": "alice"},
    }


# One engine for the process, as an application has: the compiled template and
# its cache entry are shared, and whether reaching them scales is the question.
_ENGINE = TemplateEngine(autoescape=True, auto_reload=False)
_ENGINE.render_string(SOURCE, _context())  # compile, cache and pin once

# The same template on disk, because `render(name)` is a different path and
# most applications take it: every page in a server-rendered app is a file.
# A directory rather than a checked-in fixture so the workload owns its input
# and nothing else can edit it out from under a measurement.
_TEMPLATE_DIR = Path(tempfile.mkdtemp(prefix="hyper-scaling-templates-"))
(_TEMPLATE_DIR / "list.html").write_text(SOURCE, encoding="utf-8")
_FILE_ENGINE = TemplateEngine(
    template_dir=str(_TEMPLATE_DIR), autoescape=True, auto_reload=False
)
_FILE_ENGINE.render("list.html", _context())  # compile, cache and pin once


def make_render_string(_index: int) -> Callable[[int], None]:
    render_string = _ENGINE.render_string
    source = SOURCE
    ctx = _context()

    def work(_i: int) -> None:
        render_string(source, ctx)

    return work


def make_thread_renderer(_index: int) -> Callable[[int], None]:
    render = _ENGINE.thread_renderer(SOURCE)
    ctx = _context()

    def work(_i: int) -> None:
        render(ctx)

    return work


def _filter_context() -> dict[str, object]:
    """A context for the two filter rows, built leaf by leaf by this thread.

    Separate from `_context` so the rows above keep measuring exactly the
    dictionaries they have always measured: `groupby` needs a key with
    repeating values, and adding one to the shared context would move three
    established baselines to add two new ones.
    """
    return {
        "items": [
            {"name": f"item-{i}", "price": i * 1.25, "kind": "abcd"[i % 4]}
            for i in range(20)
        ]
    }


_ENGINE.render_string(TOJSON_SOURCE, _filter_context())
_ENGINE.render_string(GROUPBY_SOURCE, _filter_context())


def make_filter_tojson(_index: int) -> Callable[[int], None]:
    render_string = _ENGINE.render_string
    source = TOJSON_SOURCE
    ctx = _filter_context()

    def work(_i: int) -> None:
        render_string(source, ctx)

    return work


def make_filter_groupby(_index: int) -> Callable[[int], None]:
    render_string = _ENGINE.render_string
    source = GROUPBY_SOURCE
    ctx = _filter_context()

    def work(_i: int) -> None:
        render_string(source, ctx)

    return work


def make_render_named(_index: int) -> Callable[[int], None]:
    render = _FILE_ENGINE.render
    ctx = _context()

    def work(_i: int) -> None:
        render("list.html", ctx)

    return work


@register
def _render_string() -> ScalingWorkload:
    return ScalingWorkload(
        name="template_render_string",
        area="templating",
        make_work=make_render_string,
        description="render a 20-item loop with six filters via render_string",
        covers=_COVERS,
    )


@register
def _thread_renderer() -> ScalingWorkload:
    return ScalingWorkload(
        name="template_thread_renderer",
        area="templating",
        make_work=make_thread_renderer,
        description="the same template through a thread-owned renderer closure",
        covers=_COVERS,
    )


@register
def _filter_tojson() -> ScalingWorkload:
    return ScalingWorkload(
        name="template_filter_tojson",
        area="templating",
        make_work=make_filter_tojson,
        description="twenty small dicts through the tojson filter",
        covers=_COVERS,
    )


@register
def _filter_groupby() -> ScalingWorkload:
    return ScalingWorkload(
        name="template_filter_groupby",
        area="templating",
        make_work=make_filter_groupby,
        description="a twenty-item list sectioned by the groupby filter",
        covers=_COVERS,
    )


@register
def _render_named() -> ScalingWorkload:
    return ScalingWorkload(
        name="template_render_named",
        area="templating",
        make_work=make_render_named,
        description="the same template from disk through render(name)",
        covers=_COVERS,
    )


# The loop helpers and the attribute-keyed filters: `loop.cycle`, `loop.changed`,
# `loop.previtem`, `sum`/`min`/`max`, `selectattr`, `sort(attribute=)` and a
# member read off a filter's result. Each of these looked its key up in a dict
# by a C string, building a new Python string per lookup (per ITEM for the
# filters, per iteration for the loop helpers), where the render's other
# lookups use an interned name. A row of their own, because the compound above
# uses none of them.
HELPERS_SOURCE = """\
{% for item in items %}{{ loop.cycle('odd', 'even') }}\
{% if loop.changed(item.kind) %}[{{ item.kind }}]{% endif %}\
{% if loop.previtem %}{{ loop.previtem.name }}{% endif %}{% endfor %}
{{ items|map(attribute='price')|sum }} {{ items|map(attribute='price')|min }} \
{{ items|map(attribute='price')|max }}
{% for item in items|selectattr('kind') %}{{ item.name }}{% endfor %}
{% for item in items|sort(attribute='name') %}{{ item.name }}{% endfor %}
{{ (items|first).name }}
"""

_ENGINE.render_string(HELPERS_SOURCE, _filter_context())


def make_loop_helpers(_index: int) -> Callable[[int], None]:
    render_string = _ENGINE.render_string
    source = HELPERS_SOURCE
    ctx = _filter_context()

    def work(_i: int) -> None:
        render_string(source, ctx)

    return work


@register
def _loop_helpers() -> ScalingWorkload:
    return ScalingWorkload(
        name="template_loop_helpers",
        area="templating",
        make_work=make_loop_helpers,
        description="loop.cycle/changed/previtem, sum/min/max, selectattr, sort(attribute=)",
        covers=_COVERS,
    )
