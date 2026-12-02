"""
Which part of a template makes it render differently from Jinja2?

`probe_compat.py` says a template diverges; this says WHERE. It renders
progressively longer prefixes of the template against a fixture, closing any
blocks the prefix left open, and reports the first tag whose inclusion makes
the two engines disagree — or makes this engine raise.

    uv run --no-sync python scripts/bisect_render.py --template ai-sage_GigaChat3.1-Audio-10B-A1.8B
    uv run --no-sync python scripts/bisect_render.py --template X --fixture tools
    uv run --no-sync python scripts/bisect_render.py --file path/to.jinja --fixture simple

Hand-bisecting an 8 KB template by commenting things out is slow and gets the
wrong answer when the failure depends on a construct's context, which for chat
templates it usually does — a namespace written inside a loop inside a macro
behaves differently from the same three tags alone.

A prefix is only tested at a point where every block it opened can be closed,
so `{% if %}` bodies are never cut in half. Blocks are closed with the matching
end tag, which keeps the prefix compilable without changing what came before.
"""

import argparse
import re
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
    _template_render,
)

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"
CORPUS = BENCH / "templates_top"
sys.path.insert(0, str(BENCH))

from conversations import fixture_by_name  # noqa: E402
from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template as compile_hf  # noqa: E402
from hf_reference import render as render_hf  # noqa: E402
from probe_compat import context_for  # noqa: E402

TAG = re.compile(r"\{%-?\s*(\w+)[^%]*?-?%\}|\{\{.*?\}\}|\{#.*?#\}", re.DOTALL)

# Block tags that must be closed, and what closes them.
OPENERS: dict[str, str] = {
    "if": "endif",
    "for": "endfor",
    "macro": "endmacro",
    "call": "endcall",
    "filter": "endfilter",
    "with": "endwith",
    "block": "endblock",
    "set": "endset",
    "autoescape": "endautoescape",
    "raw": "endraw",
    "trans": "endtrans",
    "generation": "endgeneration",
}
# `{% set x = 1 %}` is not a block; only `{% set x %}...{% endset %}` is. The
# difference is whether the tag carries an `=`, which the scan checks.
CLOSERS = frozenset(OPENERS.values())
NEUTRAL = frozenset(
    {
        "elif",
        "else",
        "break",
        "continue",
        "do",
        "debug",
        "include",
        "import",
        "from",
        "extends",
    }
)


@dataclass(frozen=True, slots=True)
class Cut:
    """A prefix of the template that can be compiled on its own."""

    end: int
    closers: tuple[str, ...]
    tag: str

    def source(self, template: str) -> str:
        tail = "".join(
            "{{% end{} %}}".format(c.removeprefix("end")) for c in self.closers
        )
        return template[: self.end] + tail


@dataclass(slots=True)
class Outcome:
    """What the two engines did with one prefix."""

    ours: str | None = None
    theirs: str | None = None
    our_error: str | None = None
    their_error: str | None = None

    @property
    def diverges(self) -> bool:
        # A prefix both engines refuse is agreement, not divergence — a
        # truncated template can legitimately break its own contract.
        if self.our_error and self.their_error:
            return False
        if bool(self.our_error) != bool(self.their_error):
            return True
        return self.ours != self.theirs

    @property
    def our_error_kind(self) -> str:
        return (self.our_error or "").split(":", 1)[0]

    @property
    def their_error_kind(self) -> str:
        return (self.their_error or "").split(":", 1)[0]

    def reproduces(self, target: Outcome) -> bool:
        """Is this prefix showing the SAME failure the whole template shows?

        Not merely "diverges". Cutting a template short makes the reference
        raise on its own account — the tail it needed is missing — and a
        bisector that accepts any disagreement stops at the first truncation
        artifact and reports a line that has nothing to do with the bug. The
        whole template's failure defines what is being hunted.
        """
        if target.our_error:
            return self.our_error_kind == target.our_error_kind
        if target.their_error:
            # The same error KIND, not merely "the reference raised". A
            # truncated prefix makes it raise `TemplateSyntaxError` on its own
            # account at almost every cut, so accepting any reference error
            # stops at tag 2 of 100 every time and reports a line with nothing
            # wrong with it.
            return (
                self.their_error_kind == target.their_error_kind and not self.our_error
            )
        return self.diverges and not self.our_error and not self.their_error

    def describe(self) -> str:
        if self.our_error and self.their_error:
            # Both raised. Said plainly, because reading this as "outputs
            # differ" made a correctly-identified prefix look like a wrong
            # answer — the reference raising is expected once a template is cut
            # short, and it says nothing about OUR error, which is the hunt.
            return (
                f"we raised: {self.our_error}\n"
                f"  reference also raised (expected on a truncated "
                f"prefix): {self.their_error}"
            )
        if self.our_error:
            return f"we raised: {self.our_error}"
        if self.their_error:
            return f"reference raised, we rendered {len(self.ours or '')} bytes"
        return "outputs differ"


def cuts(template: str) -> list[Cut]:
    """Every prefix boundary, with the end tags needed to close it."""
    stack: list[str] = []
    found: list[Cut] = []
    for match in TAG.finditer(template):
        name = match.group(1)
        if name in CLOSERS:
            if stack:
                stack.pop()
        elif (
            name in OPENERS
            and not (name == "set" and "=" in match.group(0))
            or name is not None
            and name not in NEUTRAL
            and name in OPENERS
        ):
            stack.append(OPENERS[name])
        found.append(
            Cut(match.end(), tuple(reversed(stack)), match.group(0).strip()[:100])
        )
    return found


def evaluate(
    source: str, fixture_ctx: dict[str, object], globals_ctx: dict[str, object]
) -> Outcome:
    """Render in both engines, each given what it actually receives.

    DIFFERENT dictionaries on purpose. Jinja supplies `namespace` and `range`
    itself and the reference environment supplies `raise_exception`; merging
    this engine's globals on top shadows Jinja's `namespace` with our class, so
    `{% set ns.x = ... %}` fails its isinstance check and every template using
    a namespace accumulator looks like it diverges everywhere, which hides the
    one place it actually does.
    """
    out = Outcome()
    ours_ctx = dict(globals_ctx)
    ours_ctx.update(fixture_ctx)
    try:
        rendered = _template_render(_template_compile(source, "<bisect>"), ours_ctx)
        out.ours = rendered.decode("utf-8") if isinstance(rendered, bytes) else rendered
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        out.our_error = f"{type(exc).__name__}: {str(exc)[:120]}"
    try:
        out.theirs = render_hf(compile_hf(source), **dict(fixture_ctx))
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        out.their_error = f"{type(exc).__name__}: {str(exc)[:120]}"
    return out


def leak_bytes(source: str, ctx: dict[str, object]) -> float:
    """Bytes a prefix retains per render, or 0 when it refuses to render.

    The same live-bytes drift the allocation gate measures, over a short window
    — enough to separate a per-render residue from the buffer pool reaching its
    steady state, which shows up once rather than per render.
    """
    try:
        capsule = _template_compile(source, "<bisect-leak>")
        for _ in range(20):  # let the pool settle first
            _template_render(capsule, dict(ctx))
        _template_alloc_reset()
        _a, _f, _ab, _fb, before, _p = _template_alloc_stats()
        for _ in range(60):
            _template_render(capsule, dict(ctx))
        _a2, _f2, _ab2, _fb2, after, _p2 = _template_alloc_stats()
    except Exception:  # noqa: BLE001 - a refusal retains nothing
        return 0.0
    return (after - before) / 60


def find_leak(
    template: str, ctx: dict[str, object], candidates: list[Cut]
) -> int | None:
    """The first prefix that retains memory per render.

    Separate from the divergence hunt because a leak is not a disagreement:
    both engines can produce identical bytes while one of them keeps some.
    """
    for index, candidate in enumerate(candidates):
        if leak_bytes(candidate.source(template), ctx) > 0:
            return index
    return None


# Tags that can be deleted without unbalancing the template: an output tag, a
# comment, or a one-line `{% set x = ... %}`. Block openers and closers cannot,
# and neither can `{% set x %}...{% endset %}`.
REMOVABLE = re.compile(
    r"\{\{.*?\}\}|\{#.*?#\}|\{%-?\s*set\s+[^%]*?=[^%]*?-?%\}", re.DOTALL
)


def isolate(
    template: str,
    target: Outcome,
    fixture_ctx: dict[str, object],
    globals_ctx: dict[str, object],
) -> list[tuple[int, str]]:
    """Tags whose REMOVAL makes the failure go away.

    The complement of prefix bisection, and the answer when a prefix cannot
    narrow anything — which happens whenever the failure needs the template's
    ending, as it does for every template whose message loop is the last thing
    in the file. Deleting one tag at a time and re-testing says which tags the
    failure DEPENDS on, wherever they sit.

    Only tags that can be deleted without unbalancing the template are tried:
    an output tag, a comment, a one-line `{% set %}`. Removing `{% if %}`
    without its `{% endif %}` would fail to compile and prove nothing.
    """
    implicated: list[tuple[int, str]] = []
    for match in REMOVABLE.finditer(template):
        without = template[: match.start()] + template[match.end() :]
        if not evaluate(without, fixture_ctx, globals_ctx).reproduces(target):
            line = template[: match.start()].count("\n") + 1
            implicated.append((line, match.group(0).strip()[:100]))
    return implicated


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--template", default=None, help="corpus template stem")
    parser.add_argument("--file", default=None, help="a template path instead")
    parser.add_argument("--fixture", default="tools")
    parser.add_argument(
        "--leak",
        action="store_true",
        help="find the first tag that RETAINS memory per render, "
        "rather than the first that renders differently",
    )
    args = parser.parse_args()

    if args.file:
        path = Path(args.file)
    elif args.template:
        path = CORPUS / f"{args.template}.jinja"
    else:
        parser.error("give --template or --file")
    if not path.is_file():
        print(f"no such template: {path}")
        return 1

    template = path.read_text(encoding="utf-8")
    engine = build_engine()
    engine.render_string("warm", {})
    fixture = fixture_by_name(args.fixture)

    def fixture_ctx() -> dict[str, object]:
        return dict(context_for(fixture))

    engine_globals = dict(engine._globals)

    if args.leak:
        ours = dict(engine_globals)
        ours.update(fixture_ctx())
        total = leak_bytes(template, ours)
        if total <= 0:
            print(f"{path.stem} / {args.fixture}: retains nothing per render")
            return 0
        print(f"{path.stem} / {args.fixture}: retains {total:.1f} bytes/render\n")
        candidates = cuts(template)
        first = find_leak(template, ours, candidates)
        if first is None:
            print(
                "no prefix retains anything, yet the whole template does — "
                "the leak needs the template's ending"
            )
            return 0
        cut = candidates[first]
        line = template[: cut.end].count("\n") + 1
        print(f"first retention at tag {first + 1}/{len(candidates)}, line {line}:")
        print(f"  {cut.tag}")
        print(f"  {leak_bytes(cut.source(template), ours):.1f} bytes/render")
        return 0

    whole = evaluate(template, fixture_ctx(), engine_globals)
    if not whole.diverges:
        print(f"{path.stem} / {args.fixture}: no divergence to bisect")
        return 0
    print(f"{path.stem} / {args.fixture}: {whole.describe()}\n")

    candidates = cuts(template)
    # LINEAR, deliberately. Binary search needs the predicate to be monotonic —
    # once a prefix reproduces the failure, every longer prefix must too — and
    # it is not: a later branch can guard the construct that fails, so a longer
    # prefix stops reproducing. Bisecting anyway lands on an arbitrary index and
    # reports a line with nothing wrong with it, which is exactly what this tool
    # exists to avoid. A few hundred renders costs about a second.
    first: int | None = None
    for index, candidate in enumerate(candidates):
        if evaluate(
            candidate.source(template), fixture_ctx(), engine_globals
        ).reproduces(whole):
            first = index
            break

    if first is None:
        # Prefixes cannot narrow this one, so ask the complementary question:
        # which tags does the failure DEPEND on?
        print(
            "no prefix reproduces it — the failure needs the template's\n"
            "ending, so isolating by REMOVAL instead:\n"
        )
        implicated = isolate(template, whole, fixture_ctx(), engine_globals)
        if not implicated:
            print(
                "  no single removable tag accounts for it; the failure needs\n"
                "  a block tag, which cannot be removed without unbalancing"
            )
            return 0
        for line, tag in implicated[:10]:
            print(f"  line {line}: {tag}")
        return 0

    cut = candidates[first]
    outcome = evaluate(cut.source(template), fixture_ctx(), engine_globals)
    line = template[: cut.end].count("\n") + 1
    print(f"first divergence at tag {first + 1}/{len(candidates)}, line {line}:")
    print(f"  {cut.tag}")
    print(f"  {outcome.describe()}")
    if outcome.ours is not None and outcome.theirs is not None:
        print(f"\n  ours   {outcome.ours[-160:]!r}")
        print(f"  theirs {outcome.theirs[-160:]!r}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
