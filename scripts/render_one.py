"""
Render one template and show exactly what came out — and what Jinja2 says.

The gates report that a case failed; this says why. It renders a source against
a context, prints the result with whitespace made visible, and by default
renders the same thing through Jinja2 so a mismatch reads as a diff rather than
as a bare "FAIL".

    uv run --no-sync python scripts/render_one.py '{{ items[0]|upper }}'
    uv run --no-sync python scripts/render_one.py '{{ a.b }}' --context '{"a": {"b": 1}}'
    uv run --no-sync python scripts/render_one.py --file path/to/template.jinja

The default context carries the names the engine's own tests use (`items`, `d`,
`s`, `n`, `msgs`), so most failing cases can be pasted in as-is; `--fixture`
passes exactly what the corpus harness passes, and `--context-file` reads a
JSON object for anything too awkward for a command line.

The reference is the one the corpus gate uses — HuggingFace's environment —
because a disagreement with any OTHER reference says nothing about whether this
engine is correct. `--plain-jinja` switches both sides to stock Jinja2 for the
rare question that is genuinely about it.

Exit code is non-zero on a mismatch, so it also works as a one-line check.
"""

import argparse
import difflib
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import _template_compile, _template_render

from hyperdjango.templating import TemplateEngine

BENCH = Path(__file__).resolve().parent.parent / "benchmarks" / "chat_templates"
sys.path.insert(0, str(BENCH))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine as build_chat_engine  # noqa: E402
from hf_reference import compile_template as compile_hf  # noqa: E402
from hf_reference import render as render_hf  # noqa: E402
from probe_compat import context_for  # noqa: E402

DEFAULT_CONTEXT: dict[str, object] = {
    "items": ["hello", "world", "third"],
    "d": {"role": "user", "content": "hi"},
    "s": "hello world",
    "n": 42,
    "msgs": [{"role": "user", "content": "hi"}, {"role": "assistant", "content": "yo"}],
    "messages": [
        {"role": "system", "content": "sys"},
        {"role": "user", "content": "hi"},
    ],
    "tools": None,
    "add_generation_prompt": True,
    "bos_token": "",
    "eos_token": "",
}


@dataclass(frozen=True, slots=True)
class Rendered:
    """One engine's output, or the error it raised."""

    text: str | None
    error: str | None = None

    @property
    def display(self) -> str:
        if self.error is not None:
            return f"<error: {self.error}>"
        # Whitespace is usually the difference, so make it visible rather than
        # leaving the reader to count spaces in two lines that look identical.
        return repr(self.text)


def render_hyper(source: str, ctx: dict[str, object]) -> Rendered:
    try:
        capsule = _template_compile(source, "<render-one>")
        out = _template_render(capsule, ctx)
        # The native renderer builds a UTF-8 buffer and hands back bytes; the
        # comparison is against Jinja2's str, so decode rather than report
        # every correct render as a mismatch.
        return Rendered(out.decode("utf-8") if isinstance(out, bytes) else out)
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        return Rendered(None, f"{type(exc).__name__}: {exc}")


def render_jinja(source: str, ctx: dict[str, object], plain: bool) -> Rendered:
    """The reference rendering.

    By default this is the SAME environment the corpus gate compares against —
    the one HuggingFace installs: sandboxed, block-trimming, with the
    `loopcontrols` extension, the `raise_exception` / `strftime_now` globals and
    HF's replacement `tojson`. Anything else is a different reference, and
    disagreeing with it says nothing about whether the engine is correct.

    A stock `jinja2.Environment` used to be the default here, and it invented
    defects twice: it reported `{% break %}` as an unknown tag, and its built-in
    `tojson` sorts keys where HF's does not — which reads as the engine
    serialising every tool schema in the wrong order. `--plain-jinja` still asks
    for it, for the rare question that is actually about stock Jinja2.
    """
    try:
        if not plain:
            return Rendered(render_hf(compile_hf(source), **ctx))
        import jinja2  # noqa: PLC0415 - only for the stock comparison

        template = jinja2.Environment(autoescape=False).from_string(source)
        return Rendered(template.render(**ctx))
    except ImportError:
        return Rendered(None, "jinja2 not installed")
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        return Rendered(None, f"{type(exc).__name__}: {exc}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "source",
        nargs="?",
        default=None,
        help="template source; omit when using --file",
    )
    parser.add_argument("--file", default=None, help="read the source from a file")
    parser.add_argument(
        "--context", default=None, help="JSON object merged into the default context"
    )
    parser.add_argument(
        "--context-file",
        default=None,
        help="path to a JSON object, merged the same way — for "
        "contexts too awkward to pass on a command line",
    )
    parser.add_argument(
        "--no-compare", action="store_true", help="skip the Jinja2 comparison"
    )
    parser.add_argument(
        "--fixture",
        default=None,
        help="use a named corpus fixture as the context "
        "(plain_alt_8, tools_with_ids, reasoning_off, ...) "
        "so a harness failure can be reproduced exactly",
    )
    parser.add_argument(
        "--diff-lines",
        type=int,
        default=40,
        help="how many diff lines to print on a mismatch",
    )
    parser.add_argument(
        "--context-lines",
        type=int,
        default=2,
        help="lines of context around each difference",
    )
    parser.add_argument(
        "--plain-jinja",
        action="store_true",
        help="compare against a stock jinja2.Environment "
        "instead of the HuggingFace reference the corpus "
        "gate uses — a DIFFERENT reference, which disagrees "
        "about tojson key order and about the loop-control "
        "tags",
    )
    parser.add_argument(
        "--repeat",
        type=int,
        default=1,
        help="render this many times in each engine and report "
        "whether the output is STABLE across them — the "
        "question of whether one render leaks into the "
        "next, which a single render cannot answer",
    )
    parser.add_argument(
        "--ignore-rejections",
        action="store_true",
        help="render PAST every raise_exception guard instead "
        "of stopping at it, to see what the template "
        "would produce for input it refuses. Implies "
        "--no-compare: the reference has no such setting, "
        "so every guarded input would 'differ'",
    )
    args = parser.parse_args()

    if args.file:
        source = Path(args.file).read_text(encoding="utf-8")
    elif args.source is not None:
        source = args.source
    else:
        parser.error("give a source or --file")

    # Both sides move together: the chat engine pairs with the HuggingFace
    # reference, the stock engine with stock Jinja2. Mixing them compares two
    # unrelated configurations and calls the difference a defect.
    engine = (
        TemplateEngine(autoescape=False, auto_reload=False)
        if args.plain_jinja
        else build_chat_engine(ignore_rejections=args.ignore_rejections)
    )
    # Rendering past a guard is a QUESTION about this engine, not a comparison:
    # the reference stops at the guard and always will, so a diff here would
    # report the setting rather than a defect.
    if args.ignore_rejections:
        args.no_compare = True
    engine.render_string("warm", {})

    # The two engines get DIFFERENT dictionaries on purpose, matching what each
    # actually receives in the corpus probe. Jinja supplies `namespace` and
    # `range` itself and the reference environment supplies `raise_exception`;
    # merging ours on top shadowed Jinja's `namespace` with this engine's class,
    # so `{% set ns.x = ... %}` failed its isinstance check and every template
    # using a namespace accumulator looked like an engine bug.
    fixture_ctx: dict[str, object] = {}
    if args.fixture:
        # Exactly what the corpus harness passes, so a failure seen there
        # reproduces here rather than approximately reproducing.
        fixture_ctx.update(context_for(fixture_by_name(args.fixture)))
    else:
        fixture_ctx.update(DEFAULT_CONTEXT)
    if args.context_file:
        fixture_ctx.update(
            json.loads(Path(args.context_file).read_text(encoding="utf-8"))
        )
    if args.context:
        fixture_ctx.update(json.loads(args.context))

    ctx = dict(engine._globals)
    ctx.update(fixture_ctx)

    # Render REPEATEDLY, when asked, to answer a question one render cannot:
    # does anything leak from one render into the next? A template that
    # mutates a value it was handed, or an engine that shares something between
    # renders it should have rebuilt, shows up as a second render that differs
    # from the first — and stays invisible to every check that renders once.
    if args.repeat > 1:
        print(f"source     {source!r}")
        for engine_name, render in (
            ("hyper", lambda: render_hyper(source, dict(ctx))),
            (
                "jinja2",
                lambda: render_jinja(source, dict(fixture_ctx), args.plain_jinja),
            ),
        ):
            seen: list[str] = []
            for _ in range(args.repeat):
                seen.append(render().display)
            stable = len(set(seen)) == 1
            mark = "stable" if stable else "DRIFTS"
            print(f"{engine_name:<10} [{mark}] " + " | ".join(seen))
        return 0

    hyper = render_hyper(source, ctx)
    print(f"source     {source!r}")
    print(f"hyper      {hyper.display}")
    if args.no_compare:
        return 0 if hyper.error is None else 1

    jinja = render_jinja(source, fixture_ctx, args.plain_jinja)
    print(f"jinja2     {jinja.display}")
    if jinja.error == "jinja2 not installed":
        return 0 if hyper.error is None else 1
    if hyper.text == jinja.text:
        print("\nmatch")
        return 0

    print("\nMISMATCH")
    if hyper.text is not None and jinja.text is not None:
        # The DIFF, not just "they differ". For a 4 KB rendered prompt the
        # single differing line that `probe_compat` prints is rarely enough to
        # act on — what matters is the surrounding lines, because a chat
        # template's output is structured and the context says which branch
        # produced it.
        diff = list(
            difflib.unified_diff(
                jinja.text.splitlines(),
                hyper.text.splitlines(),
                "jinja2",
                "hyper",
                lineterm="",
                n=args.context_lines,
            )
        )
        for line in diff[: args.diff_lines]:
            print(f"  {line[:200]}")
        if len(diff) > args.diff_lines:
            print(f"  ... {len(diff) - args.diff_lines} more diff lines")

        # A rendered prompt is often one very long line, and a line diff then
        # says only "this 4 KB line differs". The first differing CHARACTER,
        # with a window either side, is the thing to act on.
        limit = min(len(hyper.text), len(jinja.text))
        at = next((i for i in range(limit) if hyper.text[i] != jinja.text[i]), limit)
        lo = max(0, at - 60)
        print(f"\n  first differing character at offset {at}:")
        print(f"    jinja2  ...{jinja.text[lo : at + 90]!r}")
        print(f"    hyper   ...{hyper.text[lo : at + 90]!r}")
    return 1


if __name__ == "__main__":
    sys.exit(main())
