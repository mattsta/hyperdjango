# hyper-test: unit
"""A thread's templating state lives in its native thread slot.

What was wrong, and why it mattered: every render found its thread's
``_ThreadSlot`` in ``_thread_slots``, a module dict keyed by ``get_ident()``,
and a thread's first render swept the dict for dead threads' entries once it
held 1024. That is the shape the free-threading rules ban on a request path —
a module table keyed by thread id (a read of a container every render thread
shares) with a dead-thread reaper beside it — and it made the slot a property
of the IDENT rather than of the thread: a thread that reused a finished
thread's ident (the OS reuses them; on this host every one of two hundred
fresh threads did) inherited that thread's slot, including the record of which
engine's configuration was installed in the native render state, while its
own native state was fresh. A sandboxed engine's warm render on such a thread
trusted the inherited record and rendered under the native defaults — no
sandbox.

Now ``_slot()`` reads the slot through ``hyperdjango.threadstate``'s native
thread slot (``_tls_get``: one C call, the thread's own storage) and a thread
with none builds its own. No table, no sweep.

What this proves: the slot ``_slot()`` answers is the object in this thread's
native slot and the same object on every call; the module keeps no
thread-keyed table; every new thread starts with an empty native slot and a
new ``_ThreadSlot``, including threads that reuse a finished thread's ident;
and a sandboxed engine that rendered on a finished thread still refuses
``{{ x.__class__ }}`` on the next thread with the same ident, cold and warm.

Bounded: templates under 100 bytes, one thread at a time.

Run: uv run hyper-test templating_thread_slot
"""

import threading

from hyperdjango import templating
from hyperdjango.native import _tls_get
from hyperdjango.templating import TemplateEngine, _slot
from hyperdjango.testkit import check, finish, run_main

DUNDER = "{{ x.__class__ }}"
_THREADS = 50


def _render(engine: TemplateEngine, source: str, context: dict[str, str]) -> str:
    """Render, reporting a refusal as text so a check compares outcomes."""
    try:
        return engine.render_string(source, context)
    # blind-except: a sandbox refusal is an outcome this file compares, not a
    # failure of the test.
    except Exception as exc:
        return f"refused: {type(exc).__name__}"


def _on_a_thread(fn):
    out: list = []
    worker = threading.Thread(target=lambda: out.append(fn()))
    worker.start()
    worker.join()
    return out[0]


def test_the_slot_is_the_threads_own() -> None:
    print("\n== _slot() is this thread's native slot ==")
    slot = _slot()
    check(
        "the slot is the object in the native thread slot",
        _tls_get(templating._TEMPLATING_SLOT) is slot,
    )
    check("and the same object on every call", _slot() is slot)
    check(
        "the module keeps no thread-keyed table",
        "_thread_slots" not in vars(templating)
        and "_MAX_THREAD_SLOTS" not in vars(templating),
    )


def test_a_new_thread_starts_with_its_own_slot() -> None:
    print("\n== every new thread builds its own slot, ident reused or not ==")
    seen: list[templating._ThreadSlot] = [_slot()]
    idents: list[int] = []
    empty_at_start: list[bool] = []

    def first_touch() -> templating._ThreadSlot:
        idents.append(threading.get_ident())
        empty_at_start.append(_tls_get(templating._TEMPLATING_SLOT) is None)
        return _slot()

    for _ in range(_THREADS):
        # `seen` keeps every slot alive, so no two can share an address.
        seen.append(_on_a_thread(first_touch))
    reused = len(idents) - len(set(idents))
    check(
        "every thread's native slot was empty before its first render",
        all(empty_at_start),
        f"{empty_at_start.count(False)} were not",
    )
    check(
        "and every thread built a slot of its own",
        len({id(slot) for slot in seen}) == len(seen),
        f"{len({id(s) for s in seen})} distinct of {len(seen)}",
    )
    check(
        "threads reused finished threads' idents (the case the table got wrong)",
        reused > 0,
        f"{reused} of {len(idents)} idents reused",
    )


def test_a_reused_ident_does_not_inherit_a_sandbox_record() -> None:
    print("\n== a sandboxed engine on a thread with a finished thread's ident ==")
    sandboxed = TemplateEngine(template_dir=".", sandboxed=True)
    first_ident = _on_a_thread(
        lambda: (_render(sandboxed, DUNDER, {"x": "s"}), threading.get_ident())
    )
    check(
        "the first thread's render refused the dunder",
        first_ident[0] == "" or first_ident[0].startswith("refused"),
        repr(first_ident[0]),
    )
    outcomes: list[tuple[str, str]] = []
    for _ in range(_THREADS):

        def render_twice() -> tuple[int, str, str]:
            cold = _render(sandboxed, DUNDER, {"x": "s"})
            warm = _render(sandboxed, DUNDER, {"x": "s"})
            return threading.get_ident(), cold, warm

        ident, cold, warm = _on_a_thread(render_twice)
        if ident == first_ident[1]:
            outcomes.append((cold, warm))
    leaked = [o for o in outcomes if "str" in o[0] or "str" in o[1]]
    check(
        "some later thread had the first thread's ident",
        len(outcomes) > 0,
        f"{len(outcomes)} of {_THREADS}",
    )
    check(
        "and on every such thread the sandbox refused, cold and warm",
        not leaked,
        str(leaked[:3]),
    )


def main() -> bool:
    test_the_slot_is_the_threads_own()
    test_a_new_thread_starts_with_its_own_slot()
    test_a_reused_ident_does_not_inherit_a_sandbox_record()
    return finish()


if __name__ == "__main__":
    run_main(main)
