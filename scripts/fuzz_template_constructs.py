"""
Generate templates the corpus never wrote, and compare them to the reference.

Every divergence this project has found so far arrived the same way: a real
model shipped a template that used a construct in a way ours got wrong. That
makes the corpus a sample of what people HAPPEN to write, and it says nothing
about a construct nobody has shipped yet — `{{ -x | abs }}`, `{% set a, b =
p, q %}`, a filter applied to a concatenation. Three of those were real bugs,
and each waited for a template to arrive that used it.

This does not wait. It builds templates from the grammar the engine implements,
renders each through both engines, and compares the bytes. A generated template
is not realistic, and that is the point — realism is what the corpus already
provides.

    uv run --no-sync python scripts/fuzz_template_constructs.py
    uv run --no-sync python scripts/fuzz_template_constructs.py --iterations 20000
    uv run --no-sync python scripts/fuzz_template_constructs.py --seed 12345

Every run prints its seed and every finding prints the seed that produced it,
so a finding is a command rather than a story. Findings are SHRUNK before they
are reported: the generator emits deep nested things, and a divergence that
arrives as forty lines is one nobody acts on. The shrinker cuts it down to the
smallest source that still disagrees.

Agreement includes agreeing to REFUSE. A generated template can easily be
nonsense — dividing a string by a list — and both engines raising is a pass,
because a divergence is one engine rendering where the other does not, or the
two rendering different bytes.
"""

# hyper-test: unit

import argparse
import random
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# `<generator object select_or_reject at 0x7f9c...>` — a rendered object repr
# carrying a memory address. Nondeterministic in both engines, so it can never
# be part of a comparison.
_ADDRESS = re.compile(r"0x[0-9a-f]{6,}")

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"
sys.path.insert(0, str(BENCH))
sys.path.insert(0, str(HERE.parent))

from engine_setup import build_engine  # noqa: E402
from hf_reference import compile_template, render  # noqa: E402

# The names a generated expression may reference, and what they hold. Chosen so
# that the interesting SHAPES are all present — a string, an int, a float, a
# bool, none, an empty and a non-empty sequence, a mapping, a nested mapping,
# and a list of mappings — because the divergences found by hand all lived in
# how one shape behaved where another was expected.
#
# `missing` is deliberately absent: an undefined operand is the single richest
# source of divergence this engine has, and the name has to be unbound for a
# generator to reach it.
CONTEXT: dict[str, object] = {
    "s": "Hello",
    "blank": "",
    "n": 3,
    "zero": 0,
    "f": 1.5,
    "yes": True,
    "no": False,
    "nothing": None,
    "empty": [],
    "items": [1, 2, 3],
    "words": ["alpha", "beta"],
    "d": {"k": "v", "n": 2, "nested": {"deep": "value"}},
    "rows": [{"id": 1, "tag": "a"}, {"id": 2, "tag": "b"}],
}

NAMES: tuple[str, ...] = tuple(CONTEXT) + ("missing",)

LITERALS: tuple[str, ...] = (
    "'x'",
    '"y"',
    "''",
    "0",
    "1",
    "42",
    "-1",
    "1.5",
    "true",
    "false",
    "none",
    "[]",
    "[1, 2]",
    "['a', 'b']",
    "{'k': 'v'}",
)

# Filters that take no argument and are safe to apply to anything — "safe"
# meaning the two engines should AGREE, not that they cannot raise.
FILTERS_0: tuple[str, ...] = (
    "upper",
    "lower",
    "trim",
    "capitalize",
    "title",
    "length",
    "count",
    "list",
    "first",
    "last",
    "reverse",
    "sort",
    "unique",
    "sum",
    "min",
    "max",
    "abs",
    "int",
    "float",
    "string",
    "bool",
    "tojson",
    "safe",
    "escape",
    "striptags",
    "urlencode",
    "wordcount",
    "e",
)

FILTERS_1: tuple[tuple[str, str], ...] = (
    ("default", "'D'"),
    ("join", "'-'"),
    ("replace", "'l', 'L'"),
    ("truncate", "3"),
    ("indent", "2"),
    ("center", "9"),
    ("round", "1"),
    ("batch", "2"),
    ("slice", "2"),
    ("attr", "'k'"),
    ("map", "'upper'"),
    ("select", "'odd'"),
    ("reject", "'odd'"),
    ("groupby", "'tag'"),
    ("selectattr", "'tag', 'equalto', 'a'"),
    ("rejectattr", "'tag', 'equalto', 'a'"),
    ("format", "'z'"),
    ("wordwrap", "4"),
    ("pprint", ""),
)

TESTS: tuple[str, ...] = (
    "defined",
    "undefined",
    "none",
    "string",
    "number",
    "integer",
    "float",
    "boolean",
    "sequence",
    "mapping",
    "iterable",
    "callable",
    "odd",
    "even",
    "true",
    "false",
    "lower",
    "upper",
    "escaped",
    "divisibleby(2)",
    "eq(1)",
    "ne(1)",
    "lt(2)",
    "gt(0)",
    "in(items)",
)

BINARY_OPS: tuple[str, ...] = ("+", "-", "*", "/", "//", "%", "~")
COMPARE_OPS: tuple[str, ...] = ("==", "!=", "<", ">", "<=", ">=")


@dataclass(slots=True)
class Finding:
    """One disagreement, already shrunk."""

    source: str
    ours: str
    theirs: str
    kind: str  # "output" | "one-sided"
    seed: int

    def describe(self) -> str:
        return (
            f"  seed {self.seed}  [{self.kind}]\n"
            f"    source  {self.source!r}\n"
            f"    ours    {self.ours!r}\n"
            f"    theirs  {self.theirs!r}"
        )


@dataclass(slots=True)
class Generator:
    """Random template source, from the grammar the engine implements."""

    rng: random.Random
    max_depth: int = 4

    def expression(self, depth: int = 0) -> str:
        """One expression, in any of the shapes the parser accepts."""
        if depth >= self.max_depth:
            return self.atom()
        choice = self.rng.randrange(11)
        if choice == 0:
            return self.atom()
        if choice == 1:
            return f"{self.expression(depth + 1)} {self.rng.choice(BINARY_OPS)} {self.expression(depth + 1)}"
        if choice == 2:
            return f"{self.expression(depth + 1)} {self.rng.choice(COMPARE_OPS)} {self.expression(depth + 1)}"
        if choice == 3:
            joiner = self.rng.choice(("and", "or"))
            return f"{self.expression(depth + 1)} {joiner} {self.expression(depth + 1)}"
        if choice == 4:
            return f"not {self.expression(depth + 1)}"
        if choice == 5:
            return f"-{self.expression(depth + 1)}"
        if choice == 6:
            return (
                f"{self.expression(depth + 1)} if {self.expression(depth + 1)}"
                f" else {self.expression(depth + 1)}"
            )
        if choice == 7:
            return f"{self.expression(depth + 1)} is {self.rng.choice(TESTS)}"
        if choice == 8:
            return f"{self.expression(depth + 1)} in {self.expression(depth + 1)}"
        if choice == 9:
            return f"({self.expression(depth + 1)})"
        return self.filtered(depth)

    def filtered(self, depth: int) -> str:
        """An expression with a filter chain on it."""
        base = self.expression(depth + 1)
        for _ in range(self.rng.randint(1, 2)):
            if self.rng.random() < 0.5:
                base = f"{base} | {self.rng.choice(FILTERS_0)}"
            else:
                name, args = self.rng.choice(FILTERS_1)
                base = f"{base} | {name}({args})" if args else f"{base} | {name}"
        return base

    def atom(self) -> str:
        """A leaf: a literal, a name, or a path into one."""
        choice = self.rng.randrange(6)
        if choice == 0:
            return self.rng.choice(LITERALS)
        if choice == 1:
            return self.rng.choice(NAMES)
        if choice == 2:
            return f"d['{self.rng.choice(('k', 'n', 'nested', 'absent'))}']"
        if choice == 3:
            return f"d.{self.rng.choice(('k', 'n', 'nested', 'absent'))}"
        if choice == 4:
            return f"items[{self.rng.choice(('0', '1', '-1', '5'))}]"
        return f"rows[0].{self.rng.choice(('id', 'tag', 'absent'))}"

    def statement(self, depth: int = 0) -> str:
        """One statement, or a small block of them."""
        if depth >= self.max_depth:
            return self.output()
        choice = self.rng.randrange(9)
        if choice <= 2:
            return self.output()
        if choice == 3:
            body = self.statement(depth + 1)
            alt = self.statement(depth + 1)
            return (
                f"{self._tag('if ' + self.expression(depth + 1))}{body}"
                f"{self._tag('else')}{alt}{self._tag('endif')}"
            )
        if choice == 4:
            body = self.statement(depth + 1)
            return (
                f"{self._tag('if ' + self.expression(depth + 1))}{body}"
                f"{self._tag('elif ' + self.expression(depth + 1))}"
                f"{self.statement(depth + 1)}{self._tag('endif')}"
            )
        if choice == 5:
            var = self.rng.choice(("i", "row", "w"))
            seq = self.rng.choice(("items", "words", "rows", "empty", "missing", "d"))
            clause = ""
            if self.rng.random() < 0.3:
                clause = f" if {var} is defined"
            return (
                f"{self._tag(f'for {var} in {seq}{clause}')}"
                f"{self.statement(depth + 1)}"
                f"{self._tag('else')}E{self._tag('endfor')}"
            )
        if choice == 6:
            name = self.rng.choice(("a", "b"))
            return (
                f"{self._tag(f'set {name} = {self.expression(depth + 1)}')}"
                f"{{{{ {name} }}}}"
            )
        if choice == 7:
            return (
                f"{self._tag('set p, q = ' + self.expression(depth + 1) + ', ' + self.expression(depth + 1))}"
                "{{ p }}|{{ q }}"
            )
        return (
            f"{self._tag('with x = ' + self.expression(depth + 1))}"
            f"{{{{ x }}}}{self._tag('endwith')}"
        )

    def output(self) -> str:
        """A `{{ }}` tag, with random whitespace control."""
        left = "-" if self.rng.random() < 0.25 else ""
        right = "-" if self.rng.random() < 0.25 else ""
        return f"{{{{{left} {self.expression(1)} {right}}}}}"

    def _tag(self, body: str) -> str:
        left = "-" if self.rng.random() < 0.25 else ""
        right = "-" if self.rng.random() < 0.25 else ""
        return f"{{%{left} {body} {right}%}}"

    def template(self) -> str:
        """A whole template: a few statements with text between them."""
        parts: list[str] = []
        for _ in range(self.rng.randint(1, 3)):
            parts.append(self.statement())
            if self.rng.random() < 0.4:
                parts.append(self.rng.choice(("\n", " ", "T", "\n  ")))
        return "".join(parts)


@dataclass(slots=True)
class Comparison:
    """What both engines did with one source."""

    ours: str | None
    theirs: str | None
    our_error: str = ""
    their_error: str = ""

    @property
    def diverges(self) -> bool:
        # Both refused: agreement. The messages differ between engines and
        # always will, so refusing together is the whole claim.
        if self.ours is None and self.theirs is None:
            return False
        if self.ours is None or self.theirs is None:
            return True
        # An output carrying an OBJECT ADDRESS is not comparable — not against
        # the other engine and not against the same engine on a second run.
        # `select` and its family return a lazy object in both, so printing one
        # gives `<generator object ... at 0x7f...>` there and
        # `<list_iterator object at 0x...>` here. Reporting that as a finding
        # buries the real ones under a difference no fix could remove.
        if _ADDRESS.search(self.ours) and _ADDRESS.search(self.theirs):
            return False
        return self.ours != self.theirs

    @property
    def kind(self) -> str:
        if self.ours is None or self.theirs is None:
            return "one-sided"
        return "output"

    def show(self, side: str) -> str:
        value = self.ours if side == "ours" else self.theirs
        error = self.our_error if side == "ours" else self.their_error
        return value if value is not None else f"<raised {error}>"


@dataclass(slots=True)
class Fuzzer:
    """Runs the campaign and holds what it found."""

    engine: object
    findings: list[Finding] = field(default_factory=list)
    rendered: int = 0
    refused: int = 0

    def compare(self, source: str) -> Comparison:
        ours: str | None = None
        our_error = ""
        try:
            ours = self.engine.render_string(source, dict(CONTEXT))
        except Exception as exc:  # noqa: BLE001 - a refusal is a result
            our_error = type(exc).__name__

        theirs: str | None = None
        their_error = ""
        try:
            theirs = render(compile_template(source), **dict(CONTEXT))
        except Exception as exc:  # noqa: BLE001 - same rule for the reference
            their_error = type(exc).__name__

        return Comparison(ours, theirs, our_error, their_error)

    def shrink(self, source: str) -> str:
        """The smallest source still disagreeing.

        Cuts rather than rewrites: a divergence in a generated template is
        usually one construct, and the surrounding scaffolding only makes the
        report longer. Tries removing whole tags, then trimming text, and keeps
        anything that still diverges.

        A cut that leaves the source MALFORMED is rejected, however loudly it
        then disagrees. Half a tag makes the reference raise a syntax error
        and this engine render the fragment as text — a real difference, and a
        separate question from what a construct MEANS. Left in, every shrink
        walked straight to `{% set` and reported that instead of the semantic
        divergence it started from.
        """
        best = source
        improved = True
        while improved:
            improved = False
            for candidate in self._candidates(best):
                if candidate == best or not candidate.strip():
                    continue
                if not self._parses(candidate):
                    continue
                try:
                    if self.compare(candidate).diverges:
                        best = candidate
                        improved = True
                        break
                except Exception:  # noqa: BLE001 - a broken cut is not a result
                    continue
        return best

    def _parses(self, source: str) -> bool:
        """Is this still a well-formed template, by the reference's reckoning?"""
        try:
            compile_template(source)
        except Exception:  # noqa: BLE001 - only well-formedness is being asked
            return False
        return True

    def _candidates(self, source: str) -> list[str]:
        """Smaller sources to try, largest cut first."""
        out: list[str] = []
        # Whole tags, from the outside in.
        for opener, closer in (("{%", "%}"), ("{{", "}}")):
            start = source.find(opener)
            while start != -1:
                end = source.find(closer, start)
                if end == -1:
                    break
                out.append(source[:start] + source[end + len(closer) :])
                start = source.find(opener, start + 1)
        # Halves, for a source that is mostly text.
        if len(source) > 8:
            out.append(source[: len(source) // 2])
            out.append(source[len(source) // 2 :])
        return out

    def run(self, iterations: int, seed: int, max_depth: int, stop_after: int) -> None:
        for step in range(iterations):
            case_seed = seed + step
            gen = Generator(random.Random(case_seed), max_depth=max_depth)
            try:
                source = gen.template()
            except RecursionError:
                continue
            # A generated source the reference cannot PARSE is a generator
            # bug, not an engine finding. Skipped rather than reported, so the
            # campaign's output is about meaning rather than about syntax.
            if not self._parses(source):
                continue
            try:
                result = self.compare(source)
            except Exception:  # noqa: BLE001 - a harness failure is not a finding
                continue
            if result.ours is None and result.theirs is None:
                self.refused += 1
                continue
            self.rendered += 1
            if not result.diverges:
                continue
            shrunk = self.shrink(source)
            final = self.compare(shrunk)
            self.findings.append(
                Finding(
                    source=shrunk,
                    ours=final.show("ours"),
                    theirs=final.show("theirs"),
                    kind=final.kind,
                    seed=case_seed,
                )
            )
            if len(self.findings) >= stop_after:
                return


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=4000)
    parser.add_argument(
        "--seed",
        type=int,
        default=0,
        help="0 picks one and prints it, so a campaign that "
        "finds something is repeatable",
    )
    parser.add_argument(
        "--max-depth",
        type=int,
        default=4,
        help="expression and statement nesting budget",
    )
    parser.add_argument(
        "--stop-after",
        type=int,
        default=10,
        help="stop once this many DISTINCT findings are in "
        "hand; ten unread findings are no more useful "
        "than ten thousand",
    )
    args = parser.parse_args()

    seed = args.seed or random.randrange(1, 2**31)
    print(f"seed {seed}  iterations {args.iterations}  depth {args.max_depth}")

    engine = build_engine()
    engine.render_string("warm", {})

    fuzzer = Fuzzer(engine=engine)
    fuzzer.run(args.iterations, seed, args.max_depth, args.stop_after)

    unique: dict[str, Finding] = {}
    for finding in fuzzer.findings:
        unique.setdefault(finding.source, finding)

    print(f"\n{'=' * 70}")
    print(
        f"{fuzzer.rendered} rendered by at least one engine, "
        f"{fuzzer.refused} refused by both"
    )
    if not unique:
        print("no divergence found")
        return 0
    print(f"{len(unique)} distinct divergence(s):\n")
    for finding in unique.values():
        print(finding.describe())
        print()
    return 1


if __name__ == "__main__":
    sys.exit(main())
