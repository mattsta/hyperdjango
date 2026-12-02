"""A template's Python filters are an immutable snapshot, read once per render.

# hyper-test: unit

Run: uv run hyper-test template_filter_registry

What was wrong
--------------
``TemplateEngine.add_filter`` walked every cached compiled template and called
``_template_register_filter`` on each, which inserted into the template's own
``py_filters`` hash map and patched the Python callable pointer into every
matching compiled filter spec in the node tree. Other threads were rendering
those same templates at the same moment, reading that map and those pointers
with no synchronisation: on the free-threaded build a render could read a map
mid-rehash, or apply a filter spec whose pointer changed between two uses in
one render. The render also re-read the map for every filter application, so a
render that overlapped a replacement could apply the old callable at one site
and the new one at the next. A replaced callable was never released, although
the template's teardown said the map's callables were borrowed.

Why it mattered
---------------
Registration happens while an application is being set up — which on a
threaded server is also while its first requests render — and a torn hash map
read is a crash or a wrong filter, not a slow one.

What this proves
----------------
* 24 threads render a template that applies two registered filters twice each
  while another thread replaces both filters and adds new ones in a loop:
  every render completes, both applications of one filter in one render come
  from the SAME registration, and the pair of filters seen together is a pair
  that existed together in one published registry state — never a mix.
* A render that triggers a replacement mid-render finishes with the callable it
  started with; the next render uses the new one.
* The number of retained registry snapshots is bounded, the registration past
  the bound is refused, and the registry keeps serving its last snapshot.
* A replaced callable stays alive while a retained snapshot still names it,
  even after the engine's Python side has let go of it, and is released when
  the registry is.

Peak RSS: the run JSON records peak_rss_mb 0.0 — the file finishes in ~0.2 s,
under the runner's sampling interval; it builds no large input.
"""

import gc
import threading
import weakref
from collections.abc import Callable

from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_filter_registry_info,
    _template_register_filter,
    _template_render,
)

from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main

RENDER_THREADS = 24
# Two replacements and one new name per round keeps the engine's registry
# (2 initial + 3 per round) inside the retention bound.
ROUNDS = 300
SOURCE = "{{ v|fa }},{{ v|fb }},{{ v|fa }},{{ v|fb }}"


def _tagged(tag: str, generation: int) -> Callable[[object], str]:
    def apply(value: object) -> str:
        return f"{tag}{generation}"

    return apply


def _text(result: bytes | str) -> str:
    return result.decode("utf-8") if isinstance(result, bytes) else result


def test_concurrent_replacement_never_mixes() -> None:
    engine = TemplateEngine(bytecode_cache=False)
    engine.add_filter("fa", _tagged("a", 0))
    engine.add_filter("fb", _tagged("b", 0))
    # Compiled and cached before the race starts, so every thread renders the
    # one shared compiled template while it is being registered against.
    first = engine.render_string(SOURCE, {"v": 1})
    check("initial render uses the first registration", first == "a0,b0,a0,b0", first)

    start = threading.Barrier(RENDER_THREADS + 1)
    done = threading.Event()
    bad: list[str] = []
    errors: list[str] = []
    renders = [0] * RENDER_THREADS
    seen_generations: list[set[int]] = [set() for _ in range(RENDER_THREADS)]

    def renderer(index: int) -> None:
        start.wait()
        own = seen_generations[index]
        while True:
            finished = done.is_set()
            try:
                out = engine.render_string(SOURCE, {"v": index})
            # blind-except: collected and reported as a failed check below
            except Exception as exc:
                errors.append(repr(exc))
                return
            renders[index] += 1
            parts = out.split(",")
            if (
                len(parts) != 4
                or parts[0] != parts[2]
                or parts[1] != parts[3]
                or not parts[0].startswith("a")
                or not parts[1].startswith("b")
            ):
                bad.append(out)
            else:
                ga = int(parts[0][1:])
                gb = int(parts[1][1:])
                # fa of round k is published before fb of round k, so a
                # snapshot holds either (k, k) or (k, k - 1).
                if gb not in (ga, ga - 1):
                    bad.append(out)
                own.add(ga)
            if finished:
                return

    def registrar() -> None:
        start.wait()
        for k in range(1, ROUNDS + 1):
            engine.add_filter("fa", _tagged("a", k))
            engine.add_filter("fb", _tagged("b", k))
            engine.add_filter(f"extra{k}", _tagged("x", k))
        done.set()

    threads = [
        threading.Thread(target=renderer, args=(i,)) for i in range(RENDER_THREADS)
    ]
    threads.append(threading.Thread(target=registrar))
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    check("no render raised", not errors, str(errors[:3]))
    check(
        "every render applied one registration per filter, from one snapshot",
        not bad,
        str(bad[:5]),
    )
    check("every thread rendered", all(n > 0 for n in renders), str(renders))
    last = engine.render_string(SOURCE, {"v": 0})
    check(
        "a render after the loop uses the last registration",
        last == f"a{ROUNDS},b{ROUNDS},a{ROUNDS},b{ROUNDS}",
        last,
    )
    extra = engine.render_string("{{ v|extra7 }}", {"v": 0})
    check("a filter added during the race is found", extra == "x7", extra)


def test_render_keeps_its_starting_snapshot() -> None:
    engine = TemplateEngine(bytecode_cache=False)
    replacement = _tagged("new", 0)

    def replace_b(value: object) -> str:
        engine.add_filter("fb", replacement)
        return "A"

    engine.add_filter("fa", replace_b)
    engine.add_filter("fb", _tagged("old", 0))
    source = "{{ v|fa }}|{{ v|fb }}"
    during = engine.render_string(source, {"v": 1})
    check(
        "the render that replaced fb finished with the fb it started with",
        during == "A|old0",
        during,
    )
    after = engine.render_string(source, {"v": 1})
    check("the next render uses the replacement", after == "A|new0", after)


def test_retained_snapshots_are_bounded() -> None:
    capsule = _template_compile("{{ v|h }}", "<bound>")
    retained, bound = _template_filter_registry_info(capsule)
    check("an unregistered template retains nothing", retained == 0, str(retained))
    for k in range(bound):
        _template_register_filter(capsule, "h", _tagged("h", k))
    retained, _ = _template_filter_registry_info(capsule)
    check(
        "every accepted registration is one retained snapshot",
        retained == bound,
        f"{retained} != {bound}",
    )
    refused = False
    try:
        _template_register_filter(capsule, "h", _tagged("h", bound))
    except RuntimeError:
        refused = True
    check("the registration past the bound is refused", refused)
    retained, _ = _template_filter_registry_info(capsule)
    check("the refusal retains nothing more", retained == bound, str(retained))
    out = _text(_template_render(capsule, {"v": 0}))
    check(
        "the registry keeps serving its last accepted snapshot",
        out == f"h{bound - 1}",
        out,
    )


def test_callables_live_as_long_as_a_snapshot_names_them() -> None:
    engine = TemplateEngine(bytecode_cache=False)
    first = _tagged("one", 0)
    second = _tagged("two", 0)
    first_ref = weakref.ref(first)
    engine.add_filter("k", first)
    engine.add_filter("k", second)
    del first
    gc.collect()
    check(
        "the engine's Python side has let go of the replaced callable",
        "k" in engine._custom_filters and engine._custom_filters["k"] is second,
    )
    check(
        "a replaced callable is alive while a retained snapshot names it",
        first_ref() is not None,
    )
    out = engine.render_string("{{ v|k }}", {"v": 0})
    check("renders use the replacement", out == "two0", out)

    capsule = _template_compile("{{ v|k }}", "<lifetime>")
    old = _tagged("old", 0)
    new = _tagged("new", 0)
    old_ref = weakref.ref(old)
    new_ref = weakref.ref(new)
    _template_register_filter(capsule, "k", old)
    _template_register_filter(capsule, "k", new)
    del old, new
    gc.collect()
    check(
        "both callables are held by the template's registry",
        old_ref() is not None and new_ref() is not None,
    )
    out = _text(_template_render(capsule, {"v": 0}))
    check("the template renders with the newest", out == "new0", out)
    del capsule
    gc.collect()
    check(
        "releasing the registry releases every callable it held",
        old_ref() is None and new_ref() is None,
    )


def main() -> bool:
    test_render_keeps_its_starting_snapshot()
    test_retained_snapshots_are_bounded()
    test_callables_live_as_long_as_a_snapshot_names_them()
    test_concurrent_replacement_never_mixes()
    return finish()


if __name__ == "__main__":
    run_main(main)
