"""
What does EVERY operation do with an undefined operand?

Jinja has one `Undefined` object. It flows through every operation and answers
every question consistently: falsy, empty when printed, iterable but empty,
compared by equality, refused by `tojson`, raising when something is read off
it. One object, one set of answers.

This engine has no such object. Undefined is a Zig `null` returned from a
lookup — an ABSENCE, not a value — and an absence cannot travel through an
operation. So every operator has had to be told separately what a missing
operand means, and each rule was discovered the same way: a corpus template
rendered differently, someone chased it to a one-line reproduction, one more
`orelse` appeared. Eight were found that way. Enumerating instead found 57.

    uv run hyper-test undefined_matrix
    uv run --no-sync python scripts/test_undefined_matrix.py --group filter --mode strict

Every case runs in each undefined mode — silent, strict and debug — against
Jinja2's Undefined, StrictUndefined and DebugUndefined.

WHY PROCESSES AND NOT THREADS
-----------------------------
The first version of this ran the cases in a ThreadPoolExecutor and it was
unusable: a case that hangs inside the native engine cannot be interrupted —
there is no GIL to preempt it and a Zig loop that does not return never
returns — so `pool.map` waited on it forever, printed nothing, and named
nothing. A test that can hang without saying where is worse than no test,
because the failure looks identical to slowness.

So each shard of cases runs in its own PROCESS, and every case writes a
`start` record before the work and a `done` record after, flushed immediately.
The parent never blocks on a child: it waits until a deadline, kills whatever
is still alive, and reads the files. A case with a start and no done is
reported HUNG, by name, along with the source that hung. Partial results
survive, which is the whole point — the 140 cases that finished still tell you
what they found.

Exit code is non-zero when any case diverges or hangs, so this works as a gate.

Peak RSS: 657 MB (measured, Debug build; one process per shard, 430 cases).
Each case is one line in the tally, so a case that stops being generated is
visible as a smaller run rather than as the same single `ok` it was before.
"""

# hyper-test: unit

import argparse
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.testkit import check, finish, run_main

HERE = Path(__file__).resolve().parent
BENCH = HERE.parent / "benchmarks" / "chat_templates"
sys.path.insert(0, str(BENCH))

# Everything the snippets may reference EXCEPT `nope`, which is the undefined
# one. Deliberately small: the point is the shape of the operand, not the data.
CTX: dict[str, object] = {
    "d": {"k": 1},
    "xs": [1, 2, 3],
    "s": "text",
    "n": 3,
    "t": True,
}

# Filters that take the undefined as their INPUT and produce a VALUE, which
# the case prints.
INPUT_FILTERS: tuple[str, ...] = (
    "abs",
    "attr('k')",
    "capitalize",
    "center(9)",
    "count",
    "default('D')",
    "dictsort",
    "escape",
    "first",
    "float",
    "forceescape",
    "format('%s')",
    "groupby('k')",
    "indent(2)",
    "int",
    "join(',')",
    "last",
    "length",
    "list",
    "lower",
    "max",
    "min",
    "pprint",
    "random",
    "replace('a','b')",
    "round",
    "safe",
    "sort",
    "string",
    "striptags",
    "sum",
    "title",
    "tojson",
    "trim",
    "truncate(3)",
    "upper",
    "urlencode",
    "urlize",
    "wordcount",
    "wordwrap(3)",
    "xmlattr",
)

# Filters that produce a LAZY sequence. Printing one prints a generator repr
# with a memory address in it, which cannot match between two processes and is
# not what a template does with them anyway — it iterates them. So these cases
# iterate, which compares the thing that actually matters: how many items come
# out, and which.
LAZY_FILTERS: tuple[str, ...] = (
    "batch(2)",
    "map('upper')",
    "reject('odd')",
    "rejectattr('k')",
    "reverse",
    "select('odd')",
    "selectattr('k')",
    "slice(2)",
    "unique",
)

# Tests applied to the undefined.
TESTS: tuple[str, ...] = (
    "boolean",
    "callable",
    "defined",
    "divisibleby(2)",
    "eq(1)",
    "escaped",
    "even",
    "false",
    "float",
    "ge(1)",
    "gt(1)",
    "in(xs)",
    "integer",
    "iterable",
    "le(1)",
    "lower",
    "lt(1)",
    "mapping",
    "ne(1)",
    "none",
    "number",
    "odd",
    "sameas(none)",
    "sequence",
    "string",
    "true",
    "undefined",
    "upper",
)


@dataclass(frozen=True, slots=True)
class Case:
    """One operation, as a template, with `nope` standing in for undefined."""

    group: str
    name: str
    source: str
    #: The undefined mode both engines render in: silent (Jinja2's
    #: Undefined), strict (StrictUndefined) or debug (DebugUndefined).
    mode: str = "silent"

    @property
    def label(self) -> str:
        return f"{self.mode}:{self.group}/{self.name}"


#: Every undefined mode, with the Jinja2 class it is compared against.
MODES: tuple[str, ...] = ("silent", "strict", "debug")


def build_cases() -> tuple[Case, ...]:
    """Every operation, once per undefined mode."""
    return tuple(
        Case(case.group, case.name, case.source, mode)
        for mode in MODES
        for case in _operations()
    )


def _operations() -> tuple[Case, ...]:
    cases: list[Case] = [
        Case("print", "bare", "[{{ nope }}]"),
        Case("print", "in text", "a{{ nope }}b"),
        Case("access", "attribute", "[{{ nope.attr }}]"),
        Case("access", "subscript name", "[{{ nope['k'] }}]"),
        Case("access", "subscript index", "[{{ nope[0] }}]"),
        Case("access", "slice", "[{{ nope[1:] }}]"),
        Case("access", "call", "[{{ nope() }}]"),
        Case("access", "method", "[{{ nope.strip() }}]"),
        Case("access", "as index", "[{{ xs[nope] }}]"),
        Case("access", "as key", "[{{ d[nope] }}]"),
        Case("access", "receiver of defined attr", "[{{ nope.k }}]"),
        Case("truth", "if", "[{% if nope %}y{% else %}n{% endif %}]"),
        Case("truth", "if not", "[{% if not nope %}y{% else %}n{% endif %}]"),
        Case("truth", "and left", "[{{ nope and 1 }}]"),
        Case("truth", "and right", "[{{ 1 and nope }}]"),
        Case("truth", "or left", "[{{ nope or 'x' }}]"),
        Case("truth", "or right", "[{{ '' or nope }}]"),
        Case("truth", "ternary cond", "[{{ 'a' if nope else 'b' }}]"),
        Case("truth", "ternary true arm", "[{{ nope if t else 'b' }}]"),
        Case("truth", "ternary false arm", "[{{ 'a' if not t else nope }}]"),
        Case("compare", "eq str", "[{{ nope == 'x' }}]"),
        Case("compare", "eq none", "[{{ nope == none }}]"),
        Case("compare", "ne str", "[{{ nope != 'x' }}]"),
        Case("compare", "lt int", "[{{ nope < 1 }}]"),
        Case("compare", "eq undefined", "[{{ nope == nope }}]"),
        Case("membership", "in list", "[{{ nope in xs }}]"),
        Case("membership", "not in list", "[{{ nope not in xs }}]"),
        Case("membership", "in undefined", "[{{ 1 in nope }}]"),
        Case("membership", "not in undefined", "[{{ 1 not in nope }}]"),
        Case("membership", "in string", "[{{ nope in s }}]"),
        Case("concat", "tilde right", "[{{ 'a' ~ nope }}]"),
        Case("concat", "tilde left", "[{{ nope ~ 'b' }}]"),
        Case("concat", "tilde middle", "[{{ 'a' ~ nope ~ 'b' }}]"),
        Case("concat", "plus right", "[{{ 'a' + nope }}]"),
        Case("concat", "plus left", "[{{ nope + 'b' }}]"),
        Case("arith", "add", "[{{ nope + 1 }}]"),
        Case("arith", "sub", "[{{ nope - 1 }}]"),
        Case("arith", "mul", "[{{ nope * 2 }}]"),
        Case("arith", "div", "[{{ nope / 2 }}]"),
        Case("arith", "mod", "[{{ nope % 2 }}]"),
        Case("arith", "neg", "[{{ -nope }}]"),
        Case("loop", "iterate", "[{% for i in nope %}{{ i }}{% endfor %}]"),
        Case(
            "loop",
            "iterate with else",
            "[{% for i in nope %}{{ i }}{% else %}empty{% endfor %}]",
        ),
        Case("loop", "unpack", "[{% for a, b in nope %}{{ a }}{% endfor %}]"),
        Case(
            "loop",
            "filter clause reads it",
            "[{% for i in xs if nope %}{{ i }}{% endfor %}]",
        ),
        Case("loop", "body reads it", "[{% for i in xs %}{{ nope }}{% endfor %}]"),
        Case("set", "plain", "{% set v = nope %}[{{ v }}]"),
        Case(
            "set", "shadows a value", "{% set v = 'old' %}{% set v = nope %}[{{ v }}]"
        ),
        Case(
            "set",
            "shadows inside a loop",
            "{% for i in xs %}{% set v = nope %}[{{ v }}]{% endfor %}",
        ),
        Case(
            "set",
            "then tested",
            "{% set v = nope %}[{{ v is defined }}][{{ v is string }}]",
        ),
        Case("set", "through tojson", "{% set v = nope | tojson %}[{{ v }}]"),
        Case(
            "set",
            "namespace attribute",
            "{% set ns = namespace(v='old') %}{% set ns.v = nope %}[{{ ns.v }}]",
        ),
        Case(
            "macro", "argument", "{% macro m(a) %}[{{ a }}]{% endmacro %}{{ m(nope) }}"
        ),
        Case(
            "macro",
            "argument then tested",
            "{% macro m(a) %}[{{ a is defined }}]{% endmacro %}{{ m(nope) }}",
        ),
        Case(
            "macro",
            "argument shadows outer",
            "{% set a = 'outer' %}{% macro m(a) %}[{{ a }}]{% endmacro %}{{ m(nope) }}",
        ),
        Case(
            "macro",
            "argument attribute read",
            "{% macro m(a) %}[{{ a.k }}]{% endmacro %}{{ m(nope) }}",
        ),
        Case(
            "macro",
            "missing argument",
            "{% macro m(a) %}[{{ a }}]{% endmacro %}{{ m() }}",
        ),
        Case("container", "dict literal value", "[{{ {'k': nope} | tojson }}]"),
        Case("container", "list literal element", "[{{ [1, nope] | tojson }}]"),
        Case("container", "dict literal printed", "[{{ {'k': nope} }}]"),
        Case("container", "joined into a list", "[{{ [1, nope] | join(',') }}]"),
        Case("string", "as filter arg", "[{{ xs | join(nope) }}]"),
        Case("string", "as default arg", "[{{ nope | default(nope) }}]"),
        Case("string", "as format arg", "[{{ '%s' | format(nope) }}]"),
        Case("string", "as replace arg", "[{{ s | replace('t', nope) }}]"),
    ]

    cases += [
        Case("filter", spec.split("(")[0], "[{{ nope | " + spec + " }}]")
        for spec in INPUT_FILTERS
    ]
    cases += [
        Case(
            "lazy",
            spec.split("(")[0],
            "[{% for x in nope | " + spec + " %}<{{ x }}>{% endfor %}]",
        )
        for spec in LAZY_FILTERS
    ]
    cases += [
        Case("test", spec.split("(")[0], "[{{ nope is " + spec + " }}]")
        for spec in TESTS
    ]
    return tuple(cases)


# ── Worker ───────────────────────────────────────────────────────────────────
#
# One process, one slice of the cases, one JSONL file. Every case writes a
# `start` line BEFORE the work and a `done` line after, and both are flushed:
# the parent reconstructs a hang from a start with no done, so an unflushed
# buffer would lose exactly the record that matters.


def selected(group: str | None, mode: str | None) -> list[Case]:
    """The cases a run asked for (``--group``, ``--mode``), in case order."""
    return [
        c
        for c in build_cases()
        if (group is None or c.group == group) and (mode is None or c.mode == mode)
    ]


def run_worker(
    shard: int, of: int, out_path: str, group: str | None, mode: str | None
) -> int:
    import jinja2
    from engine_setup import build_engine
    from hf_reference import build_hf_environment

    classes = {
        "silent": jinja2.Undefined,
        "strict": jinja2.StrictUndefined,
        "debug": jinja2.DebugUndefined,
    }
    engines = {mode: build_engine(undefined=mode) for mode in MODES}
    for engine in engines.values():
        engine.render_string("warm", {})
    base_globals = dict(engines["silent"]._globals)
    envs = {mode: build_hf_environment(classes[mode]) for mode in MODES}

    cases = [c for i, c in enumerate(selected(group, mode)) if i % of == shard]

    with Path(out_path).open("w", encoding="utf-8", buffering=1) as fh:
        for case in cases:
            fh.write(json.dumps({"event": "start", "label": case.label}) + "\n")
            fh.flush()
            began = time.perf_counter()

            ours: str | None = None
            our_error: str | None = None
            ctx = dict(base_globals)
            ctx.update(CTX)
            try:
                ours = engines[case.mode].render_string(case.source, ctx)
            except Exception as exc:  # noqa: BLE001 - a refusal is a result
                our_error = type(exc).__name__

            theirs: str | None = None
            their_error: str | None = None
            try:
                # ONE environment for the shard. `compile_template` builds a
                # fresh sandboxed environment with its extensions on every
                # call, which paid for 143 environment constructions to compile
                # 143 one-line templates.
                theirs = envs[case.mode].from_string(case.source).render(**CTX)
            except Exception as exc:  # noqa: BLE001 - a refusal is a result
                their_error = type(exc).__name__

            fh.write(
                json.dumps(
                    {
                        "event": "done",
                        "group": case.group,
                        "name": case.name,
                        "mode": case.mode,
                        "source": case.source,
                        "label": case.label,
                        "ours": ours,
                        "theirs": theirs,
                        "our_error": our_error,
                        "their_error": their_error,
                        "ms": round((time.perf_counter() - began) * 1000, 2),
                    }
                )
                + "\n"
            )
            fh.flush()
    return 0


# ── Result ───────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Outcome:
    group: str
    name: str
    mode: str
    source: str
    ours: str | None
    theirs: str | None
    our_error: str | None
    their_error: str | None
    ms: float

    @property
    def label(self) -> str:
        return f"{self.mode}:{self.group}/{self.name}"

    @property
    def ok(self) -> bool:
        # Agreement on REFUSING counts, whatever the messages say: the two
        # engines word their exceptions differently and always will.
        if self.their_error is not None:
            return self.our_error is not None
        return self.our_error is None and self.ours == self.theirs

    def describe(self) -> str:
        def show(text: str | None, err: str | None) -> str:
            return f"raised {err}" if err is not None else repr(text)

        return (
            f"ours {show(self.ours, self.our_error)}   "
            f"theirs {show(self.theirs, self.their_error)}"
        )


def collect(paths: list[Path]) -> tuple[list[Outcome], list[str]]:
    """Finished outcomes, and the labels of cases that started but never did."""
    done: list[Outcome] = []
    started: list[str] = []
    finished: set[str] = set()
    for path in paths:
        if not path.exists():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                record = json.loads(line)
            except json.JSONDecodeError:
                # A shard killed mid-write leaves a partial last line. That is
                # information, not corruption: the case it belongs to shows up
                # as hung via its start record.
                continue
            if record["event"] == "start":
                started.append(record["label"])
                continue
            finished.add(record["label"])
            done.append(
                Outcome(
                    record["group"],
                    record["name"],
                    record["mode"],
                    record["source"],
                    record["ours"],
                    record["theirs"],
                    record["our_error"],
                    record["their_error"],
                    record["ms"],
                )
            )
    hung = [label for label in started if label not in finished]
    return done, hung


def main() -> bool:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--group", default=None, help="only cases in this group")
    parser.add_argument(
        "--mode", default=None, choices=MODES, help="only cases in this undefined mode"
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=os.cpu_count() or 4,
        help="worker PROCESSES; cases are sharded round-robin",
    )
    parser.add_argument(
        "--deadline",
        type=float,
        default=120.0,
        help="seconds before the parent gives up on a shard and "
        "kills it. A case still running then is reported "
        "HUNG rather than waited on: a hang and a slow run "
        "look identical from the outside, and only one of "
        "them is worth waiting for",
    )
    parser.add_argument(
        "--slowest", type=int, default=5, help="how many of the slowest cases to name"
    )
    # Worker plumbing, not for humans.
    parser.add_argument("--shard", type=int, default=None)
    parser.add_argument("--of", type=int, default=None)
    parser.add_argument("--out", default=None)
    args = parser.parse_args()

    if args.shard is not None:
        # A shard writes records for the parent to read and has no tally of its
        # own; its exit status is the parent's only signal about it.
        return run_worker(args.shard, args.of, args.out, args.group, args.mode) == 0

    total = len(selected(args.group, args.mode))
    workers = max(1, min(args.workers, total))
    scratch = Path(os.environ.get("TMPDIR", "/tmp")) / f"undef_matrix_{os.getpid()}"
    scratch.mkdir(parents=True, exist_ok=True)
    paths = [scratch / f"shard{i}.jsonl" for i in range(workers)]

    began = time.perf_counter()
    procs: list[subprocess.Popen[bytes]] = []
    err_paths = [scratch / f"shard{i}.err" for i in range(workers)]
    err_files = [p.open("wb") for p in err_paths]
    for i, path in enumerate(paths):
        cmd = [
            sys.executable,
            str(HERE / "test_undefined_matrix.py"),
            "--shard",
            str(i),
            "--of",
            str(workers),
            "--out",
            str(path),
        ]
        if args.group:
            cmd += ["--group", args.group]
        if args.mode:
            cmd += ["--mode", args.mode]
        # stderr to a FILE, never a pipe. A pipe the parent does not read until
        # its deadline holds 64KB, and a child that fills it BLOCKS — which is
        # not a hang in anything being tested but looks exactly like one. This
        # harness spent two minutes per run in that state, and the deprecation
        # warning that filled the buffer was itself provoked by the very
        # behaviour under test.
        procs.append(
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=err_files[i])
        )

    # The parent NEVER blocks on a child. It polls until the deadline and then
    # kills whatever is left, which is what makes a hang reportable.
    deadline = began + args.deadline
    while time.perf_counter() < deadline:
        if all(p.poll() is not None for p in procs):
            break
        time.sleep(0.05)
    killed = 0
    for proc in procs:
        if proc.poll() is None:
            proc.kill()
            killed += 1
    for fh in err_files:
        fh.close()
    stderr_tails = []
    for path in err_paths:
        if not path.exists():
            continue
        text = path.read_text(encoding="utf-8", errors="replace").strip()
        if text:
            stderr_tails.append(text[-400:])
    elapsed = time.perf_counter() - began

    outcomes, hung = collect(paths)
    # Report order is the case order, not completion order, so two runs are
    # comparable line by line.
    order = {c.label: i for i, c in enumerate(build_cases())}
    outcomes.sort(key=lambda o: order.get(o.label, 1 << 30))

    failures = [o for o in outcomes if not o.ok]

    group = ""
    for outcome in outcomes:
        heading = f"{outcome.mode}:{outcome.group}"
        if heading != group:
            group = heading
            print(f"\n[{group}]")
        check(
            f"{outcome.name}: same answer as the reference",
            outcome.ok,
            f"{outcome.describe()[:160]} — {outcome.source}",
        )

    # A case that started and never finished is a hang in the engine, and the
    # shard holding it was killed. It gets its own failing line, named, with
    # the source that hung — the partial run stays readable.
    sources = {c.label: c.source for c in build_cases()}
    if hung:
        print(
            f"\n[hung — {killed} process(es) killed at the "
            f"{args.deadline:.0f}s deadline]"
        )
    for label in hung:
        check(
            f"{label}: finished",
            False,
            f"started and never finished: {sources.get(label, '?')}",
        )

    # The cases are generated, so a generator that quietly stops producing them
    # would shrink the run without failing anything. Assert the count.
    check(
        f"all {total} generated cases ran",
        len(outcomes) + len(hung) == total,
        f"{len(outcomes)} finished, {len(hung)} hung, {total} expected",
    )

    print(f"\n{'=' * 70}")
    print(
        f"{len(outcomes)}/{total} cases ran in {elapsed:.1f}s "
        f"across {workers} processes"
    )
    if outcomes:
        slowest = sorted(outcomes, key=lambda o: -o.ms)[: args.slowest]
        print("slowest: " + ", ".join(f"{o.label} {o.ms:.0f}ms" for o in slowest))
    for tail in stderr_tails:
        print(f"\nworker stderr:\n{tail}")
    if failures:
        print(
            f"\n{len(failures)} DIVERGE — each is a rule this engine has not been told:"
        )
        for outcome in failures:
            print(f"  {outcome.label}: {outcome.source}")
    return finish()


if __name__ == "__main__":
    run_main(main)
