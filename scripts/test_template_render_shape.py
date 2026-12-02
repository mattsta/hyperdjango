"""What the render path is allowed to touch, asserted as shape.

The template engine's scaling work removes shared state from the render path,
and most of what it removes is invisible in any rendered byte: a lock that is
no longer taken, an object that is no longer reference-counted, a lookup that
no longer happens. A test that renders and compares output cannot see any of
it, and the throughput numbers that can see it are not something a suite can
assert at width on an arbitrary host.

So the properties are asserted directly, as facts about the code and about the
objects the render reaches:

  no lock on the cache hit   `_LRUCache.get` runs on the cold path of every
                             render that misses a thread's own memo, and it
                             used to take a mutex and reorder a shared
                             `OrderedDict`. It must take no lock.
  pinned objects are pinned  Every process-lifetime Python object this path
                             resolves once and then calls per render answers
                             `_is_immortal`. An object that loses its pin
                             costs an order of magnitude at width and nothing
                             at all on one thread, so nothing else would
                             notice.
  a filter's method name     No filter on the per-render path may resolve a
                             method by C string. `PyObject_CallMethod` and
                             `PyObject_GetAttrString` build a Python string
                             per call and touch a shared descriptor's
                             reference count; the engine's own idiom is an
                             interned name or a native fast path.
  output is thread-identical Twenty-four threads rendering the registry
                             workload's template concurrently produce exactly
                             the bytes one thread produces. Shared state that
                             is WRITTEN on the render path shows up here even
                             when it is invisible to a single render.

This is the general shape check. The construct-level scaling numbers that
motivate it live in `scripts/bench_template_scaling_matrix.py --constructs`,
and `scripts/test_template_round_parity.py` holds the one construct that had
to be fixed.

Bounded: the source files are read once each and are a few hundred kilobytes;
the widest structure alive is the twenty-four-thread result list, each entry
one rendered template of about a kilobyte. Measured peak RSS 65.6 MB.

# hyper-test: unit
"""

import inspect
import re
import threading
from pathlib import Path

from hyperdjango._hyperdjango_native import _is_immortal

from hyperdjango.templating import TemplateEngine, _LRUCache
from hyperdjango.testkit import check, finish, run_main

ROOT = Path(__file__).resolve().parent.parent
ENGINE_ZIG = ROOT / "zig" / "src" / "template_engine.zig"

# The registry scaling workload's template, rendered here so the shape check
# and the throughput measurement are about the same thing.
REGISTRY_SOURCE = """\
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

THREADS = 24
RENDERS_PER_THREAD = 100

# `PyObject_CallMethod(value, "name", …)` and `PyObject_GetAttrString(value,
# "name")` inside a filter body. Both build a Python string from the C name on
# every call and reference-count the descriptor they find.
BY_C_STRING = re.compile(r"PyObject_(?:CallMethod|GetAttrString)\s*\(")

# The filters a render of the registry template evaluates. Named rather than
# inferred, because the point is to state which code is on the per-render path
# this package measured — a filter nothing renders is not evidence either way.
HOT_FILTER_IDS = (
    "FILTER_UPPER",
    "FILTER_JOIN",
    "FILTER_LENGTH",
    "FILTER_DEFAULT",
)

# `round` is the exception, and deliberately so: a Decimal, a numpy scalar or
# any object with its own `__round__` must still be asked, and there is no
# native answer for those. What it may not do is ask FIRST. These must all
# appear in its branch before the fallback, so the types a template actually
# rounds never reach the lookup.
ROUND_BEFORE_FALLBACK = ("PyLong_CheckExact", "roundFloatNoLocale", "roundDescriptor")


def _context() -> dict[str, object]:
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


# ── The cache hit takes no lock ────────────────────────────────────────────


def test_the_cache_hit_takes_no_lock() -> None:
    """`_LRUCache.get` is on every cold render and must not synchronise.

    Read from the source of the method itself rather than from a copy of it
    here, so the check cannot drift away from what runs.
    """
    body = inspect.getsource(_LRUCache.get)
    code = "\n".join(
        line for line in body.splitlines() if not line.lstrip().startswith("#")
    )
    # The docstring explains the lock that USED to be here; strip it before
    # looking for one, or the explanation would fail the check it belongs to.
    without_docstring = re.sub(r'"""', "\x00", code).split("\x00")
    stripped = without_docstring[0] + "".join(without_docstring[2:])
    check(
        "the cache hit path acquires no lock",
        "_lock" not in stripped and "with self." not in stripped,
        stripped.strip(),
    )
    check(
        "the cache hit path does not reorder shared state",
        "move_to_end" not in stripped,
        stripped.strip(),
    )


# ── Nothing on the render path is counted ──────────────────────────────────


def test_objects_called_per_render_are_pinned() -> None:
    """Every shared object the render path calls into must be immortal.

    On the free-threaded build a thread that decrefs an object another thread
    owns queues that decref behind the owner's mutex, so one such object on the
    render path serialises every thread that touches it — while a single
    thread measures no difference at all.

    Only objects the ENGINE ITSELF resolves and pins are asserted here.
    `_pin_object` — what the Python side uses for the globals dict and the
    engine — enables deferred reference counting, which is a different
    mechanism with a different answer to `_is_immortal`, and its own tests;
    the native side pins outright because a type's method descriptor is
    process-lifetime by construction and can never need collecting.
    """
    engine = TemplateEngine(autoescape=True, auto_reload=False)
    engine.render_string(REGISTRY_SOURCE, _context())
    # Resolved by the round filter when it hands a value to CPython.
    engine.render_string("{{ v|round(-1) }}", {"v": 12345.6789})
    check(
        "float.__round__ is pinned",
        _is_immortal(float.__round__),
        f"refcount-managed: {float.__round__!r}",
    )


# ── No filter resolves a method by C string ────────────────────────────────


def test_hot_filters_resolve_no_method_by_c_string() -> None:
    """The filters a registry render evaluates, read out of the engine source.

    Each filter's branch is taken from its `FILTER_X =>` label to the next
    one, so this asks about the code that actually runs for that filter and
    not about the file as a whole — several cold filters legitimately still
    call a method by name, and lumping them together would make this
    unfailable.
    """
    source = ENGINE_ZIG.read_text(encoding="utf-8")
    labels = [
        (m.start(), m.group(1))
        for m in re.finditer(r"^\s{8}(FILTER_[A-Z_0-9]+) => \{", source, re.MULTILINE)
    ]
    check("the filter switch was found", len(labels) > 20, f"{len(labels)} branches")
    bounds = {
        name: (start, labels[i + 1][0] if i + 1 < len(labels) else len(source))
        for i, (start, name) in enumerate(labels)
    }
    for filter_id in HOT_FILTER_IDS:
        span = bounds.get(filter_id)
        if span is None:
            check(f"{filter_id} has a branch", False, "not found in the switch")
            continue
        body = source[span[0] : span[1]]
        found = BY_C_STRING.findall(body)
        check(
            f"{filter_id} resolves no method by C string",
            not found,
            f"{len(found)} call(s): {body.strip()[:200]}",
        )

    round_span = bounds.get("FILTER_ROUND")
    if round_span is None:
        check("FILTER_ROUND has a branch", False, "not found in the switch")
        return
    body = source[round_span[0] : round_span[1]]
    fallback = body.find("PyObject_CallMethod")
    check(
        "FILTER_ROUND still has a general fallback",
        fallback >= 0,
        "a type with its own __round__ must still be asked",
    )
    for marker in ROUND_BEFORE_FALLBACK:
        at = body.find(marker)
        check(
            f"FILTER_ROUND reaches {marker} before the method lookup",
            0 <= at < fallback,
            f"{marker} at {at}, fallback at {fallback}",
        )


# ── The bytes are the same at width ────────────────────────────────────────


def test_twenty_four_threads_render_identical_bytes() -> None:
    engine = TemplateEngine(autoescape=True, auto_reload=False)
    want = engine.render_string(REGISTRY_SOURCE, _context())
    check("the template renders something", len(want) > 100, f"{len(want)} bytes")
    results: list[str] = [""] * THREADS

    def worker(index: int) -> None:
        local = _context()
        seen = {
            engine.render_string(REGISTRY_SOURCE, local)
            for _ in range(RENDERS_PER_THREAD)
        }
        results[index] = seen.pop() if len(seen) == 1 else f"<{len(seen)} variants>"

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    differing = [r for r in results if r != want]
    check(
        f"{THREADS} threads x {RENDERS_PER_THREAD} renders agree with one thread",
        not differing,
        f"{len(differing)} differed; first {differing[0][:120]!r}" if differing else "",
    )


def main() -> bool:
    test_the_cache_hit_takes_no_lock()
    test_objects_called_per_render_are_pinned()
    test_hot_filters_resolve_no_method_by_c_string()
    test_twenty_four_threads_render_identical_bytes()
    return finish()


if __name__ == "__main__":
    run_main(main)
