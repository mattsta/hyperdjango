"""
The same template and the same input must render the same bytes. Every time.

Obvious, and not guaranteed. The render path carries per-thread state — a name
cache, a scope stack, an abort flag holding a template's rejection, an arena
pool that hands recycled memory to the next compile — and any of it surviving
into the next render makes the engine's output depend on what it rendered
before. That failure mode is invisible to a probe that renders each template
once: it needs the SECOND render to appear.

Two properties, and they fail differently:

  * REPEAT — the same capsule rendered again gives the same bytes. A template
    whose top-level `{% set %}` writes into the context it was handed will
    legitimately differ, so each render gets an equivalent FRESH context and
    any template that still differs is the engine remembering something.

  * INTERLEAVE — rendering template A, then B, then A again gives A the same
    bytes both times. This is the one that catches state keyed on something
    another template can disturb; the arena-address name-cache bug was exactly
    this shape, and it produced silently wrong output rather than a crash.

# hyper-test: unit
"""

import os
import sys
import threading
from dataclasses import dataclass
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent / "benchmarks" / "chat_templates"
sys.path.insert(0, str(BENCH))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hyperdjango._hyperdjango_native import (  # noqa: E402
    _template_compile,
)
from probe_compat import context_for  # noqa: E402

CORPUS = BENCH / "templates_top"

# Tried in order until one renders; no single input is accepted by every
# template in the corpus.
FIXTURES: tuple[str, ...] = ("plain_alt_8", "plain_1", "simple", "tools")


@dataclass(frozen=True, slots=True)
class Subject:
    """One template, with an input it accepts."""

    name: str
    source: str
    fixture: str


def _globals_of(engine) -> dict[str, object]:
    return dict(engine._globals)


def _context(engine, fixture: str) -> dict[str, object]:
    ctx = _globals_of(engine)
    ctx.update(context_for(fixture_by_name(fixture)))
    return ctx


def _render(subject: Subject, engine) -> str | None:
    """One render against a FRESH context, or None if the template refuses it.

    Through `engine.render_string`, the PUBLIC path, not the raw FFI call.
    Two things the engine does per thread are required for a render to mean
    anything, and calling the extension directly skips both: it aliases the
    compiled template per thread, and it installs the engine's configuration —
    `trim_blocks`, `lstrip_blocks`, autoescape — into thread-local state.

    Rendering through the FFI from a fresh worker therefore uses DEFAULT
    settings, not the engine's, and 195 of 225 templates then differ from the
    main thread. That is a usage requirement rather than an engine bug, and it
    is easy to trip over because the two calls look identical at the call site.
    """
    try:
        return engine.render_string(subject.source, _context(engine, subject.fixture))
    except Exception:  # noqa: BLE001 - a refusal is a result here
        return None


def _subjects(engine, limit: int) -> list[Subject]:
    subjects: list[Subject] = []
    for path in sorted(CORPUS.glob("*.jinja"))[:limit]:
        source = path.read_text(encoding="utf-8")
        for fixture in FIXTURES:
            probe = Subject(path.stem, source, fixture)
            if _render(probe, engine) is not None:
                subjects.append(probe)
                break
    return subjects


def test_repeated_renders_are_identical() -> None:
    """Rendering the same template three times gives the same bytes."""
    engine = build_engine()
    engine.render_string("warm", {})
    subjects = _subjects(engine, limit=400)
    if not subjects:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    unstable: list[str] = []
    for subject in subjects:
        first = _render(subject, engine)
        for _ in range(2):
            if _render(subject, engine) != first:
                unstable.append(f"{subject.name} [{subject.fixture}]")
                break
    for name in unstable[:8]:
        print(f"  UNSTABLE  {name}")
    assert not unstable, (
        f"{len(unstable)} of {len(subjects)} templates render differently on a "
        "repeat with an equivalent fresh context; the engine is carrying state "
        "between renders"
    )
    print(f"  PASS: {len(subjects)} templates render identically on repeat")


def test_interleaved_renders_are_identical() -> None:
    """Rendering another template in between does not change the result.

    The stronger property, and the one that catches state a DIFFERENT template
    can disturb — a recycled arena handing its address to the next compile, a
    cache keyed on something not unique to one template.
    """
    engine = build_engine()
    engine.render_string("warm", {})
    subjects = _subjects(engine, limit=400)
    if len(subjects) < 2:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    baseline = {s.name: _render(s, engine) for s in subjects}

    disturbed: list[str] = []
    for i, subject in enumerate(subjects):
        # Render every OTHER template once, then come back to this one.
        other = subjects[(i + 1) % len(subjects)]
        _render(other, engine)
        if _render(subject, engine) != baseline[subject.name]:
            disturbed.append(f"{subject.name} (after {other.name})")
    for name in disturbed[:8]:
        print(f"  DISTURBED  {name}")
    assert not disturbed, (
        f"{len(disturbed)} of {len(subjects)} templates render differently when "
        "another template is rendered in between; state is leaking across "
        "templates"
    )
    print(f"  PASS: {len(subjects)} templates survive interleaving")


def test_recompiled_renders_are_identical() -> None:
    """Recompiling a template gives a template that renders the same.

    The third property, and the one the other two cannot see: they compile once
    and render many times, while this recompiles between renders. Compiled
    templates live in POOLED ARENAS, so a recompile hands the next template the
    memory the last one occupied — and anything remembering a compiled
    template by address rather than by content is wrong from that moment. The
    per-thread name cache did exactly that and rendered silently wrong output.

    A server recompiles constantly: hot reload, cache eviction, a template
    rendered from source rather than from the LRU.
    """
    engine = build_engine()
    engine.render_string("warm", {})
    paths = sorted(CORPUS.glob("*.jinja"))[:400]
    if not paths:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    sources = {p.stem: p.read_text(encoding="utf-8") for p in paths}
    baseline: dict[str, tuple[str, str | None]] = {}
    for name, source in sources.items():
        for fixture in FIXTURES:
            out = _render(Subject(name, source, fixture), engine)
            if out is not None:
                baseline[name] = (fixture, out)
                break

    # Recompile everything once — every arena is now recycled at least once —
    # then compile and render each template again and compare. Only the
    # templates that rendered: the corpus also holds templates the engine
    # refuses (an unknown tag such as `{% generation %}`), and compiling one
    # raises the same refusal here.
    for name in baseline:
        _template_compile(sources[name], name)

    drifted: list[str] = []
    for name, (fixture, expected) in baseline.items():
        _template_compile(sources[name], name)  # force a fresh compile
        if _render(Subject(name, sources[name], fixture), engine) != expected:
            drifted.append(name)
    for name in drifted[:8]:
        print(f"  DRIFTED  {name}")
    assert not drifted, (
        f"{len(drifted)} of {len(baseline)} templates render differently after "
        "being recompiled; compiled state is being remembered by address rather "
        "than by content"
    )
    print(f"  PASS: {len(baseline)} templates survive recompilation")


def test_concurrent_renders_match_single_thread() -> None:
    """Threads rendering together produce what one thread produces alone.

    The property the whole concurrency effort rests on, and the one nothing
    checked. The render path is built out of per-thread caches — a name cache,
    a key cache, a scope stack, an output-buffer pool, an arena pool — and each
    was introduced to remove sharing. If any of them is not actually per-thread,
    or is keyed on something two threads can collide on, the symptom is not a
    crash: it is one thread rendering another thread's bytes. A prompt with the
    wrong conversation in it, served successfully.

    Every worker renders EVERY template, so a collision between two templates
    on one thread and a collision between two threads on one template both have
    to show up here.
    """
    engine = build_engine()
    engine.render_string("warm", {})
    subjects = _subjects(engine, limit=400)
    if not subjects:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    expected = {s.name: _render(s, engine) for s in subjects}

    workers = min(8, (os.cpu_count() or 4))
    wrong: list[str] = []
    lock = threading.Lock()

    def run_all(_index: int) -> None:
        mismatches: list[str] = []
        for _ in range(3):
            for subject in subjects:
                if _render(subject, engine) != expected[subject.name]:
                    mismatches.append(subject.name)
        if mismatches:
            with lock:
                wrong.extend(mismatches)

    threads = [threading.Thread(target=run_all, args=(i,)) for i in range(workers)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    for name in sorted(set(wrong))[:8]:
        print(f"  DIVERGED  {name}")
    assert not wrong, (
        f"{len(set(wrong))} templates rendered differently under {workers} "
        f"threads than on one; per-thread state is being shared"
    )
    print(
        f"  PASS: {len(subjects)} templates identical across "
        f"{workers} concurrent threads"
    )


def run_tests() -> None:
    tests = [
        ("repeated renders identical", test_repeated_renders_are_identical),
        ("interleaved renders identical", test_interleaved_renders_are_identical),
        ("recompiled renders identical", test_recompiled_renders_are_identical),
        ("concurrent renders identical", test_concurrent_renders_match_single_thread),
    ]
    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  FAIL: {name}: {exc}")
            failed += 1
    print(f"\n{'=' * 60}")
    print(f"Template determinism: {passed}/{passed + failed} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
