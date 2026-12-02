"""
Find the exact tags in a real chat template that the HyperDjango engine
cannot compile.

The engine reports compile failures as `Failed to compile template: <string>`
with no line number and no reason, so a failing 8 KB template gives you
nothing to act on. This walks the template tag by tag and compiles each one in
isolation, turning "this template fails" into "these five expressions fail".

Output tags (`{{ ... }}`) compile standalone. Block tags (`{% ... %}`) are
paired with a synthetic terminator so `if`/`for`/`macro` bodies are
well-formed; tags that only make sense inside a parent (`elif`, `else`,
`endfor`) are skipped rather than reported as false failures.

Usage:
    uv run --no-sync python benchmarks/chat_templates/bisect_template.py
    uv run --no-sync python benchmarks/chat_templates/bisect_template.py --template Qwen_Qwen3.8-Flash-Next
"""

import argparse
import re
import sys
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from engine_setup import build_engine  # noqa: E402

from hyperdjango.templating import TemplateEngine  # noqa: E402

TEMPLATE_DIR = HERE / "templates"


def set_template_dir(path: Path) -> None:
    """Point the bisector at a different corpus (e.g. templates_top)."""
    global TEMPLATE_DIR
    TEMPLATE_DIR = path


# Any Jinja tag, keeping the whitespace-control markers intact because they
# are themselves a candidate cause of failure.
_TAG = re.compile(r"\{\{-?.*?-?\}\}|\{%-?.*?-?%\}", re.DOTALL)

# Openers needing a terminator to form a compilable fragment.
_OPENERS: dict[str, str] = {
    "if": "{% endif %}",
    "for": "{% endfor %}",
    "macro": "{% endmacro %}",
    "filter": "{% endfilter %}",
    "with": "{% endwith %}",
    "block": "{% endblock %}",
    "generation": "{% endgeneration %}",
}
# Continuations and terminators: only valid inside a parent, so testing them
# alone would report failures that say nothing about engine support.
_DEPENDENT = frozenset(
    {
        "elif",
        "else",
        "endif",
        "endfor",
        "endmacro",
        "endfilter",
        "endwith",
        "endblock",
        "endgeneration",
        "break",
        "continue",
    }
)


@dataclass(slots=True)
class TagResult:
    template: str
    tag: str
    line: int
    error: str


def _keyword(tag: str) -> str:
    body = tag.strip("{}%-").strip()
    return body.split()[0] if body else ""


# `{% set ns.field = ... %}` assigns through a namespace created by an EARLIER
# tag. Compiled alone that tag has no `ns`, so it fails for a reason that has
# nothing to do with engine support — a false positive that would put 19
# phantom entries in the backlog. Detect the pattern and supply the missing
# definition as a preamble.
_NS_ASSIGN = re.compile(r"set\s+([A-Za-z_]\w*)\.\w+\s*=")


def _preamble(tag: str) -> str:
    m = _NS_ASSIGN.search(tag)
    return f"{{% set {m.group(1)} = namespace() %}}" if m else ""


def bisect(engine: TemplateEngine, name: str, source: str) -> list[TagResult]:
    failures: list[TagResult] = []
    seen: set[str] = set()
    for match in _TAG.finditer(source):
        tag = match.group(0)
        if tag in seen:
            continue
        seen.add(tag)
        line = source.count("\n", 0, match.start()) + 1

        if tag.startswith("{%"):
            kw = _keyword(tag)
            if kw in _DEPENDENT:
                continue
            fragment = _preamble(tag) + tag + _OPENERS.get(kw, "")
        else:
            fragment = tag

        try:
            # Undefined names render empty in silent mode, so a compile-clean
            # tag will not fail here for lack of context. Only SYNTAX and
            # unsupported-construct errors surface.
            engine.render_string(fragment, {})
        except Exception as exc:
            failures.append(
                TagResult(name, tag.replace("\n", " ")[:110], line, str(exc)[:80])
            )
    return failures


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", default="", help="stem to restrict to")
    parser.add_argument("--dir", default="", help="template dir to bisect")
    args = parser.parse_args()

    if args.dir:
        set_template_dir(Path(args.dir))
    engine = build_engine()
    paths = sorted(TEMPLATE_DIR.glob("*.jinja"))
    if args.template:
        paths = [p for p in paths if args.template in p.stem]
    if not paths:
        print(f"No templates matched in {TEMPLATE_DIR}")
        return 1

    all_failures: list[TagResult] = []
    for path in paths:
        source = path.read_text(encoding="utf-8")
        failures = bisect(engine, path.stem, source)
        all_failures.extend(failures)
        total_tags = len(set(_TAG.findall(source)))
        print(f"\n{path.stem}  ({total_tags} unique tags, {len(failures)} failing)")
        for f in failures:
            print(f"  line {f.line:>4}  {f.tag}")

    print(f"\n{'=' * 74}")
    if not all_failures:
        print("No individually-failing tags — the failure is structural, not per-tag.")
        return 0

    # Group by the leading construct so the backlog is ranked by blast radius.
    ranked = Counter(_keyword(f.tag) or "{{expr}}" for f in all_failures)
    print("failing tags by construct:")
    for kw, count in ranked.most_common():
        print(f"  {count:>3}x  {kw}")
    print(f"\n{len(all_failures)} failing tags across {len(paths)} templates")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
