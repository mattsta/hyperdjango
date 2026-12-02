# hyper-test: unit
"""A template name built from request input cannot grow the engine's path cache.

What was wrong: ``TemplateEngine._resolved_template_paths`` was an unbounded
dict that recorded a name's resolved path BEFORE the file was looked at, so
rendering a stream of missing names (``/page/<anything>`` mapped onto a
template name) grew it without limit.

What this proves:

- missing names, and names that escape the template directory, leave the
  cache empty however many are asked for;
- a template that exists is cached once and renders from the cache;
- the cache never holds more than its bound, however many real templates
  are rendered.

Peak RSS: ~90 MB (1,100 one-line templates).

Run: uv run hyper-test template_path_cache_bounded
"""

from __future__ import annotations

import tempfile
from pathlib import Path

from hyperdjango.templating import _RESOLVED_PATH_CACHE_MAX, TemplateEngine
from hyperdjango.testkit import check, finish, run_main

#: Missing names asked for: well past the bound, so a leak would show.
MISSING = 3 * _RESOLVED_PATH_CACHE_MAX
#: Real templates rendered: past the bound by a margin.
REAL = _RESOLVED_PATH_CACHE_MAX + 76


def _refused(engine: TemplateEngine, name: str) -> bool:
    try:
        engine.render(name, {})
    except FileNotFoundError, OSError:
        return True
    return False


def test_missing_and_hostile_names_are_not_cached(root: Path) -> None:
    engine = TemplateEngine(template_dir=str(root), bytecode_cache=False)
    refused = all(_refused(engine, f"missing/page-{n}.html") for n in range(MISSING))
    escaping = all(
        _refused(engine, f"../outside-{n}.html")
        for n in range(_RESOLVED_PATH_CACHE_MAX)
    )
    check(
        f"{MISSING} missing names and {_RESOLVED_PATH_CACHE_MAX} escaping names "
        "are refused and leave the path cache empty",
        refused and escaping and len(engine._resolved_template_paths) == 0,
        f"cached={len(engine._resolved_template_paths)}",
    )


def test_real_templates_cached_within_the_bound(root: Path) -> None:
    for n in range(REAL):
        (root / f"t{n}.html").write_text(f"t{n}={{{{ v }}}}")
    engine = TemplateEngine(template_dir=str(root), bytecode_cache=False)
    first = engine.render("t0.html", {"v": 1})
    cached_once = len(engine._resolved_template_paths) == 1
    again = engine.render("t0.html", {"v": 2})
    check(
        "a template that exists is cached once and renders from the cache",
        first == "t0=1" and again == "t0=2" and cached_once,
        f"{first!r} {again!r}",
    )
    rendered = all(
        engine.render(f"t{n}.html", {"v": n}) == f"t{n}={n}" for n in range(REAL)
    )
    check(
        f"{REAL} templates render and the cache holds at most "
        f"{_RESOLVED_PATH_CACHE_MAX}",
        rendered and len(engine._resolved_template_paths) <= _RESOLVED_PATH_CACHE_MAX,
        f"cached={len(engine._resolved_template_paths)}",
    )


def run_tests() -> bool:
    with tempfile.TemporaryDirectory() as missing_root:
        test_missing_and_hostile_names_are_not_cached(Path(missing_root))
    with tempfile.TemporaryDirectory() as real_root:
        test_real_templates_cached_within_the_bound(Path(real_root))
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
