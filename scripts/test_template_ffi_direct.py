"""
Drive the native template FFI directly — compile, render, serialize,
deserialize — and prove none of it crashes.

`TemplateEngine` is the supported entry point, but it also hides the raw API
behind caching, config resolution and a threadlocal render context. Anything
that measures or reuses the engine at a lower level (the per-stage benchmark,
a future template pre-compiler, an embedder) touches `_template_compile` and
`_template_render` directly, and a segfault there is invisible to every test
that goes through the engine.

Which is exactly what happened: this file exists because
`benchmarks/chat_templates/bench_stages.py` hit SIGSEGV on a real model
template while the whole engine-level suite was green.

Each case is a separate assertion so a crash names the operation that caused
it rather than just failing the file.

# hyper-test: unit
"""

# hyper-test-scans: scratch

import os
import sys
from pathlib import Path

BENCH = Path(__file__).resolve().parent.parent / "benchmarks" / "chat_templates"
sys.path.insert(0, str(BENCH))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine as build_chat_engine  # noqa: E402
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)
from probe_compat import context_for  # noqa: E402

from hyperdjango.templating import TemplateEngine, _fnv1a_64

# Constructs drawn from real chat templates, smallest first so a crash points
# at the simplest thing that reproduces it.
CASES: tuple[tuple[str, str], ...] = (
    ("text only", "hello"),
    ("variable", "{{ x }}"),
    ("filter", "{{ x | upper }}"),
    ("if block", "{% if x %}a{% else %}b{% endif %}"),
    ("for block", "{% for i in items %}{{ i }}{% endfor %}"),
    ("macro", "{% macro m(v) %}<{{ v }}>{% endmacro %}{{ m(x) }}"),
    (
        "macro in if",
        "{% if true %}{% macro m(v) %}<{{ v }}>{% endmacro %}{% endif %}{{ m(x) }}",
    ),
    (
        "nested macro call",
        "{% macro a(v) %}[{{ v }}]{% endmacro %}"
        "{% macro b(v) %}{{ a(v) }}{% endmacro %}{{ b(x) }}",
    ),
    (
        "namespace",
        "{% set ns = namespace(v=0) %}{% for i in items %}"
        "{% set ns.v = ns.v + i %}{% endfor %}{{ ns.v }}",
    ),
    ("set block", "{% set cap %}body {{ x }}{% endset %}{{ cap }}"),
    ("loop filter", "{% for i in items if i > 1 %}{{ i }}{% endfor %}"),
    ("slice", "{% for i in items[1:] %}{{ i }}{% endfor %}"),
)

CTX: dict[str, object] = {"x": "val", "items": [1, 2, 3], "true": True}


def _render_ctx(engine: TemplateEngine) -> dict[str, object]:
    ctx = dict(engine._globals)
    ctx.update(CTX)
    return ctx


def test_compile_render_roundtrip() -> None:
    """Compile and render each construct through the raw FFI."""
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})  # push render config into the native TLS
    ctx = _render_ctx(engine)
    for name, source in CASES:
        capsule = _template_compile(source, "<ffi-test>")
        assert capsule is not None, f"{name}: compile returned None"
        out = _template_render(capsule, ctx)
        assert out is not None, f"{name}: render returned None"
    print(f"  PASS: compile+render {len(CASES)} constructs via raw FFI")


def test_repeated_compile_same_source() -> None:
    """Recompiling one source many times must not corrupt anything.

    The per-stage benchmark does exactly this to time the compiler, so a
    double-free or shared-state bug shows up as a crash there.
    """
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = _render_ctx(engine)
    # Every construct, so a crash names the construct rather than just the
    # file. Each iteration DROPS the capsule, exercising the destructor --
    # the path TemplateEngine almost never takes, because it holds compiled
    # templates in an LRU.
    for name, source in CASES:
        print(f"      cycling {name}", flush=True)
        for _ in range(50):
            capsule = _template_compile(source, "<ffi-test>")
            assert capsule is not None, name
            assert _template_render(capsule, ctx) is not None, name
            del capsule
    print(f"  PASS: 50x compile+free cycle for {len(CASES)} constructs")


def test_repeated_render_one_capsule() -> None:
    """One compiled template rendered many times — the serving hot path."""
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    ctx = _render_ctx(engine)
    capsule = _template_compile(CASES[5][1], "<ffi-test>")  # macro
    first = _template_render(capsule, ctx)
    for _ in range(500):
        assert _template_render(capsule, ctx) == first
    print("  PASS: 500x render of one capsule, stable output")


def test_serialize_deserialize_roundtrip() -> None:
    """Bytecode cache round-trip, including a DELIBERATELY WRONG hash.

    A mismatched hash must be REJECTED (returning None), never used to build a
    template from bytes that do not match the source — that is the path that
    silently produced wrong node types before CACHE_FORMAT_VERSION was bumped.
    """
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    for name, source in CASES:
        capsule = _template_compile(source, "<ffi-test>")
        blob = _template_serialize(capsule, source)
        if not blob:
            continue
        bogus = _template_deserialize(blob, 0)
        assert bogus is None, f"{name}: deserialize accepted a wrong source hash"
    print("  PASS: serialize + wrong-hash deserialize rejected")


def test_corpus_templates_via_ffi() -> None:
    """Every downloaded corpus template, compiled and rendered raw.

    Skipped when the corpus has not been fetched, so the suite stays green on
    a clean checkout; `fetch_top_models.py` populates it.
    """
    # Overridable so a single template can be isolated when this finds a
    # crash: HD_FFI_CORPUS=/path/to/dir
    corpus = Path(
        os.environ.get(
            "HD_FFI_CORPUS",
            str(
                Path(__file__).resolve().parent.parent
                / "benchmarks"
                / "chat_templates"
                / "templates_top"
            ),
        )
    )
    paths = sorted(corpus.glob("*.jinja")) if corpus.is_dir() else []
    if not paths:
        print("  SKIP: corpus not fetched (run fetch_top_models.py)")
        return

    # The chat environment, so a template guarding with `raise_exception` or
    # calling `strftime_now` behaves as it does in the correctness probe.
    engine = build_chat_engine()
    engine.render_string("warm", {})
    for path in paths:
        print(f"      {path.stem}", flush=True)
        source = path.read_text(encoding="utf-8")

        # A FRESH context per template, and the first fixture this template
        # accepts. Fresh because a top-level `{% set %}` writes into the
        # context it is handed, so one shared dictionary carries one template's
        # bindings into the next. Per-template because no single input is
        # accepted by all 226 — one demands a very particular user message and
        # refuses everything else, which is its right and not a failure here.
        def fresh() -> dict[str, object] | None:
            for name in ("plain_1", "plain_alt_8", "simple", "tools"):
                ctx = dict(engine._globals)
                ctx.update(context_for(fixture_by_name(name)))
                try:
                    _template_render(_template_compile(source, str(path)), dict(ctx))
                except Exception:  # noqa: BLE001 - a refusal is a result
                    continue
                return ctx
            return None

        accepted = fresh()
        if accepted is None:
            continue  # nothing this test can exercise; the fixture set is the gap
        # Repeat so each template exercises the COMPILE-then-FREE cycle many
        # times on its own. Through TemplateEngine a compiled template is held
        # in an LRU and effectively never freed, so the destructor path is
        # barely covered by the rest of the suite -- which is where this found
        # a double free.
        for _ in range(30):
            capsule = _template_compile(source, str(path))
            assert capsule is not None, f"{path.stem}: compile returned None"
            _template_render(capsule, dict(accepted))
            del capsule
    print(f"  PASS: {len(paths)} corpus templates compiled+rendered via raw FFI")


# Constructs whose behaviour must survive a bytecode-cache round-trip.
#
# Serialization is field-by-field, so a node field added without a matching
# writeNode/readNode pair is silently DROPPED on every cache hit — the
# template still renders, just with that feature missing. `for_filter` (the
# `if` clause of `{% for x in xs if cond %}`) shipped that way: uncached it
# filtered, cached it returned every element.
CACHE_CASES: tuple[tuple[str, str, str], ...] = (
    ("loop filter", "{% for i in items if i > 1 %}{{ i }}{% endfor %}", "2345"),
    ("loop filter none pass", "{% for i in items if i > 99 %}{{ i }}{% endfor %}", ""),
    ("slice", "{% for i in items[2:] %}{{ i }}{% endfor %}", "2345"),
    ("reverse slice", "{% for i in items[::-1] %}{{ i }}{% endfor %}", "543210"),
    ("set block", "{% set cap %}A{{ items[0] }}{% endset %}[{{ cap }}]", "[A0]"),
    (
        "nested macro",
        "{% if true %}{% macro m(v) %}<{{ v }}>{% endmacro %}{% endif %}{{ m(1) }}",
        "<1>",
    ),
    (
        "loop nextitem",
        "{% for i in items %}{{ loop.nextitem if not loop.last }}{% endfor %}",
        "12345",
    ),
    ("multi-arg filter", "{{ 'a-b' | replace('-', '+') }}", "a+b"),
)

CACHE_CTX: dict[str, object] = {"items": [0, 1, 2, 3, 4, 5], "true": True}


def test_cache_roundtrip_preserves_behaviour() -> None:
    """Render, then render again from DESERIALIZED bytes, and compare.

    A field missing from the serializer shows up here as a behaviour change
    across the round-trip, which is the only symptom it has.
    """
    engine = TemplateEngine(autoescape=False, auto_reload=False)
    engine.render_string("warm", {})
    for name, source, expected in CACHE_CASES:
        # Fresh context per case: `{% set %}` writes into the context, so a
        # shared dict would let one case mask another's failure.
        ctx = dict(engine._globals)
        ctx.update(CACHE_CTX)
        capsule = _template_compile(source, "<cache-test>")
        # _template_render returns BYTES; the engine decodes. Compare in the
        # same domain rather than papering over it with str().
        direct = _template_render(capsule, ctx).decode("utf-8")
        assert direct == expected, (
            f"{name}: uncached gave {direct!r}, want {expected!r}"
        )

        blob = _template_serialize(capsule, source)
        assert blob, f"{name}: serialize produced no bytes"
        # The engine hashes the source itself; feed the same source back so the
        # hash matches and the blob is accepted.
        restored = _template_deserialize(blob, _source_hash(source))
        if restored is None:
            raise AssertionError(f"{name}: deserialize rejected its own output")
        cached = _template_render(restored, ctx).decode("utf-8")
        assert cached == expected, (
            f"{name}: CACHED gave {cached!r}, want {expected!r} — a node field "
            "is missing from writeNode/readNode"
        )
    print(f"  PASS: cache round-trip preserves {len(CACHE_CASES)} constructs")


def _source_hash(source: str) -> int:
    """The hash the serializer embeds — the engine's own function.

    Re-deriving FNV-1a here would let this test agree with itself
    while disagreeing with what the engine actually writes.
    """
    return _fnv1a_64(source.encode("utf-8"))


def run_tests() -> None:
    tests = [
        ("compile+render roundtrip", test_compile_render_roundtrip),
        ("repeated compile", test_repeated_compile_same_source),
        ("repeated render", test_repeated_render_one_capsule),
        ("serialize/deserialize", test_serialize_deserialize_roundtrip),
        ("corpus via ffi", test_corpus_templates_via_ffi),
        ("cache roundtrip", test_cache_roundtrip_preserves_behaviour),
    ]
    passed = 0
    failed = 0
    for name, test in tests:
        try:
            test()
            passed += 1
        except Exception as exc:
            print(f"  FAIL: {name}: {type(exc).__name__}: {exc}")
            failed += 1
    total = passed + failed
    print(f"\n{'=' * 60}")
    print(f"Template FFI direct: {passed}/{total} passed")
    if failed:
        raise SystemExit(1)
    print("ALL PASSED")


if __name__ == "__main__":
    run_tests()
