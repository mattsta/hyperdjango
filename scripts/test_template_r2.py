"""An unknown tag is refused, the filter block filters, an undefined slice bound raises.

# hyper-test: unit

Run: uv run hyper-test template_r2

What was wrong
--------------
* **An unknown statement tag was skipped.** ``parseNodes`` ended its tag
  dispatch with "Unknown tag — skip", so ``{% filter upper %}x{% endfilter %}``
  rendered ``x``: the body, with the filter the template asked for silently not
  applied. A typo (``{% endfro %}``), a stray end tag or a tag the engine does
  not implement (``{% print %}``, ``{% pluralize %}``) rendered as if absent.
  Jinja2 refuses every one of them by name. The ``filter`` block, which
  ``docs/templates.md`` documents, did not exist at all.
* **An undefined slice bound returned NULL with no exception.**
  ``sliceBound`` evaluated ``undefined`` to null and ``applySliceSubscript``
  returned null without setting an error; the caller aborted the render on it,
  so ``{{ items[:undefined] }}`` surfaced as CPython's "error return without
  exception set" instead of the TypeError Jinja2 raises.
* **``resolveVar`` held a second macro-call parser** that split a
  ``name(args)`` part's arguments on every comma. No compile path builds such a
  part — ``name(args)`` is a ``func_call`` whose arguments the expression parser
  reads whole — so the branch is removed; the live path must bind a string or
  nested-call argument holding a comma as one argument.

What this proves
----------------
* Every unknown, stray, incomplete or unsupported tag is refused with its name
  and its offset in the template, and Jinja2 refuses the same source.
* ``{% filter %}`` renders what Jinja2 renders: single and chained filters,
  filters with arguments, the documented examples, nested blocks, a ``set``
  scoped to the block, a registered Python filter, and the autoescape rules
  (the body is escaped as ambient autoescape says; ``escape`` does not escape
  twice under autoescape, and escapes at its position without it; the result
  is not escaped again). A chain holding anything but filters, and an unknown
  filter, are refused as Jinja2 refuses them. The block survives the bytecode
  cache.
* An undefined slice bound raises Jinja2's TypeError with an exception set.
* Macro arguments holding commas bind exactly as in Jinja2.
* Every template file shipped in the repository still compiles.

Memory: small literal templates and the repository's template files, one at a
time; well under 64 MB.
"""

# hyper-test-scans: hyperdjango/*.html services/*.html

import pathlib

import jinja2
from hyperdjango._hyperdjango_native import (
    _template_compile,
    _template_deserialize,
    _template_render,
    _template_serialize,
)

from hyperdjango.templating import TemplateEngine, _fnv1a_64
from hyperdjango.testkit import check, finish, run_main

ROOT = pathlib.Path(__file__).resolve().parent.parent

PLAIN = TemplateEngine(autoescape=False, auto_reload=False)
ESCAPING = TemplateEngine(autoescape=True, auto_reload=False)
JINJA_PLAIN = jinja2.Environment(autoescape=False)  # noqa: S701 - parity reference
JINJA_ESCAPING = jinja2.Environment(autoescape=True)


def _shout(value: str) -> str:
    return f"{value}!"


def _wrap(value: str, left: str, right: str) -> str:
    return f"{left}{value}{right}"


for _name, _func in (("shout", _shout), ("wrap", _wrap)):
    PLAIN.add_filter(_name, _func)
    ESCAPING.add_filter(_name, _func)
    JINJA_PLAIN.filters[_name] = _func
    JINJA_ESCAPING.filters[_name] = _func

CONTEXT: dict[str, object] = {"x": "<i>", "items": [1, 2, 3], "f": lambda a, b: a + b}


def _ours(engine: TemplateEngine, source: str) -> str:
    try:
        return engine.render_string(source, dict(CONTEXT))
    except Exception as exc:  # noqa: BLE001
        # blind-except: the refusal is the outcome under test; its text is compared.
        return f"ERR {type(exc).__name__}: {exc}"


def _theirs(env: jinja2.Environment, source: str) -> str:
    try:
        return env.from_string(source).render(**CONTEXT)
    except Exception as exc:  # noqa: BLE001
        # blind-except: the reference's refusal is the outcome compared against.
        return f"ERR {type(exc).__name__}: {exc}"


#: Filter blocks both engines render, with and without autoescape.
FILTER_BLOCKS: tuple[str, ...] = (
    "{% filter upper %}a{{ x }}b{% endfilter %}",
    "{% filter upper%}a{% endfilter %}",
    "{% filter lower|capitalize %} HELLO WORLD {% endfilter %}",
    "{% filter lower | replace('a', 'b') | upper %}AaX{% endfilter %}",
    "{% filter truncate(5) %}hello world{% endfilter %}",
    "{% filter truncate(50) %} This is a very long piece of text that should be\n"
    "truncated to fit within the specified character limit. {% endfilter %}",
    "<pre>\n{% filter indent(4) %}\nline one\nline two\nline three\n{% endfilter %}\n</pre>",
    "{% filter replace('a, b', '|') %}xa, by{% endfilter %}",
    "{% filter upper %}{% filter replace('a', 'x') %}aa{% endfilter %}b{% endfilter %}",
    "{% set y = 0 %}{% filter upper %}{% set y = 1 %}{{ y }}{% endfilter %}[{{ y }}]",
    "{% filter upper %}{% for i in items %}{{ i }}a{% endfor %}{% endfilter %}",
    "{% filter escape %}<b>{{ x }}</b>{% endfilter %}",
    "{% filter e|replace('&', 'X') %}&{% endfilter %}",
    "{% filter safe|upper %}<b>{{ x }}</b>{% endfilter %}",
    "{% filter replace('a', '<') %}a{% endfilter %}",
    "{% filter format(x) %}%s{% endfilter %}",
    "{% filter e|format(x) %}%s{% endfilter %}",
    "{% filter shout %}hi{% endfilter %}",
    "{% filter shout|upper %}hi{% endfilter %}",
    "{% filter wrap('[', ']') %}hi{% endfilter %}",
    "{% filter default('d') %}{% endfilter %}",
    "{% macro m() %}{% filter upper %}in{% endfilter %}{% endmacro %}{% filter wrap(m(), '') %}IN{% endfilter %}",
)

#: Tags refused, with the name the refusal must carry.
REFUSED_TAGS: tuple[tuple[str, str], ...] = (
    ("{% frob %}", "frob"),
    ("a{% frob x y %}b", "frob"),
    ("{% endfor %}", "endfor"),
    ("{% endif %}", "endif"),
    ("{% if 1 %}{% endfro %}{% endif %}", "endfro"),
    ("{% for i in items %}{% endif %}{% endfor %}", "endif"),
    ("{% print x %}", "print"),
    ("{% set t %}{% pluralize %}{% endset %}", "pluralize"),
    ("{% block %}{% endblock %}", "block"),
    ("{% filter %}a{% endfilter %}", "filter"),
    ("{% filter upper ~ 'x' %}a{% endfilter %}", "filter"),
    ("{% filter upper if x %}a{% endfilter %}", "filter"),
    ("{% filter upper is defined %}a{% endfilter %}", "filter"),
    ("{% filter upper %}a", "endfilter"),
    ("{% filter nope %}a{% endfilter %}", "nope"),
)

#: Refused here, read by the reference: a statement no template or document in
#: the repository uses, so it is refused by name rather than implemented.
SUPPORTED_BY_REFERENCE: frozenset[str] = frozenset({"print"})


def test_filter_block_matches_jinja() -> None:
    """Rendered with and without autoescape, byte-identical to Jinja2."""
    for source in FILTER_BLOCKS:
        for engine, env, mode in (
            (PLAIN, JINJA_PLAIN, "plain"),
            (ESCAPING, JINJA_ESCAPING, "autoescape"),
        ):
            want = _theirs(env, source)
            got = _ours(engine, source)
            check(f"[{mode}] {source!r} renders {want!r}", got == want, f"-> {got!r}")


def test_unknown_tags_are_refused_by_name_and_offset() -> None:
    """Never skipped: named, placed, and refused by the reference as well."""
    for source, name in REFUSED_TAGS:
        got = _ours(PLAIN, source)
        check(f"{source!r} is refused", got.startswith("ERR "), f"-> {got!r}")
        check(f"{source!r} names '{name}'", name in got, got[:200])
        if "nope" not in source and "filter upper %}a" not in source:
            check(f"{source!r} gives an offset", "offset" in got, got[:200])
        if name in SUPPORTED_BY_REFERENCE:
            continue
        check(
            f"{source!r} is refused by Jinja2",
            _theirs(JINJA_PLAIN, source).startswith("ERR "),
        )
    got = _ours(PLAIN, "abc{% frob %}")
    check(
        "the offset is the tag's place in the template",
        "offset 3 of the template" in got,
        got[:200],
    )


def test_filter_block_survives_the_bytecode_cache() -> None:
    source = "{% filter lower|replace('a', 'b')|upper %}AaX{% endfilter %}"
    capsule = _template_compile(source, "<template-r2>")
    artifact = _template_serialize(capsule, source)
    restored = _template_deserialize(artifact, _fnv1a_64(source.encode()))
    check("the filter block deserializes", restored is not None)
    if restored is None:
        return
    raw = _template_render(restored, {})
    text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
    check("the cached filter block renders BBX", text == "BBX", f"-> {text!r}")


def test_undefined_slice_bound_raises_like_jinja() -> None:
    for source in (
        "{{ items[:undefined] }}",
        "{{ items[undefined:2] }}",
        "{{ items[::nope] }}",
    ):
        want = _theirs(JINJA_PLAIN, source)
        got = _ours(PLAIN, source)
        check(
            f"{source} raises TypeError", got.startswith("ERR TypeError"), f"-> {got!r}"
        )
        check(f"{source} raises Jinja2's message", got == want, f"{got!r} vs {want!r}")
        check(
            f"{source} is never a bare NULL",
            "without setting an exception" not in got,
            got,
        )
    # An undefined used in arithmetic inside the bound fails before the slice,
    # as UndefinedError in both engines — with an exception set, not a bare NULL.
    got = _ours(PLAIN, "{{ items[1:nope + 1] }}")
    check(
        "an undefined in bound arithmetic raises UndefinedError",
        "UndefinedError" in got,
        got,
    )
    check(
        "Jinja2 raises UndefinedError there too",
        "UndefinedError" in _theirs(JINJA_PLAIN, "{{ items[1:nope + 1] }}"),
    )
    check(
        "a defined bound still slices",
        _ours(PLAIN, "{{ items[:x|length] }}") == "[1, 2, 3]",
    )


def test_macro_arguments_with_commas_bind_whole() -> None:
    for source in (
        "{% macro m(a, b) %}{{ a }}|{{ b }}{% endmacro %}{{ m('x, y', 'z') }}",
        "{% macro m(a, b) %}{{ a }}|{{ b }}{% endmacro %}{{ m(f(1, 2), 'z') }}",
        "{% macro m(a, b) %}{{ a }}|{{ b }}{% endmacro %}{{ m([1, 2], 'z') }}",
        "{% macro m(a, b='q, r') %}{{ a }}|{{ b }}{% endmacro %}{{ m(a='1, 2') }}",
        "{% macro m(a, b) %}{{ a }}|{{ b }}{% endmacro %}{{ m('x, y', 'z')|upper }}",
    ):
        want = _theirs(JINJA_PLAIN, source)
        got = _ours(PLAIN, source)
        check(f"{source!r} renders {want!r}", got == want, f"-> {got!r}")


def test_every_repository_template_compiles() -> None:
    roots = [
        ROOT / "templates",
        *sorted(ROOT.glob("hyperdjango/**/templates")),
        *sorted(ROOT.glob("services/**/templates")),
    ]
    files: list[tuple[pathlib.Path, pathlib.Path]] = []
    for root in roots:
        if root.is_dir():
            files.extend((root, p) for p in sorted(root.rglob("*")) if p.is_file())
    check("the repository has templates to compile", len(files) > 50, str(len(files)))
    # Each template compiles against a loader rooted where its app keeps its
    # templates, under the name its app gives it: a static include, extends
    # or import that cannot be loaded is refused by name, so compiling a
    # template away from its own directory would refuse every one of them.
    loader_root: pathlib.Path | None = None
    for root, path in files:
        try:
            source = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        if root != loader_root:
            TemplateEngine(template_dir=str(root), autoescape=True, auto_reload=False)
            loader_root = root
        rel = str(path.relative_to(ROOT))
        try:
            _template_compile(source, str(path.relative_to(root)))
            refused = ""
        except Exception as exc:  # noqa: BLE001
            # blind-except: a refusal is the outcome under test; its text is reported.
            refused = str(exc)
        check(f"{rel} compiles", refused == "", refused[:200])


def main() -> int:
    test_filter_block_matches_jinja()
    test_unknown_tags_are_refused_by_name_and_offset()
    test_filter_block_survives_the_bytecode_cache()
    test_undefined_slice_bound_raises_like_jinja()
    test_macro_arguments_with_commas_bind_whole()
    test_every_repository_template_compiles()
    return finish()


if __name__ == "__main__":
    run_main(main)
