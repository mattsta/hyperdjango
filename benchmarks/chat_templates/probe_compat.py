"""
Compatibility probe: can the HyperDjango engine render real AI chat templates?

Run this before the benchmark. A throughput number is meaningless if the two
engines do not produce the same bytes, and a template that will not compile at
all is a feature-gap report rather than a benchmark row.

For each downloaded template x each conversation fixture this reports one of:

  OK          both engines rendered, byte-identical output -- or both raised,
              which for a template guarding its contract is equally correct
  MISMATCH    the two disagree: different output, or one rendered where the
              other raised
  HD_ERROR    HyperDjango failed to compile or render where the reference did
              not (the feature gap)
  N/A         the template does not support this input at all, which the
              capability manifest records so it stays a known fact

A reference error is NOT a skip. A template rejects bad input through
`raise_exception`, a branch no well-formed input reaches, and an engine that
quietly renders something there looks perfect to a probe that skips whenever
the reference produced no output to compare against. That was this probe until
the raise fixtures arrived: 68 of 504 pairs went unchecked in exactly the place
where a divergence is most damaging.

Usage:
    uv run --no-sync python benchmarks/chat_templates/probe_compat.py
    uv run --no-sync python benchmarks/chat_templates/probe_compat.py --dir <corpus>
"""

import argparse
import difflib
import os
import sys
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import jinja2  # noqa: E402
from conversations import ALL_FIXTURES, Fixture  # noqa: E402
from engine_setup import TemplateRejected, build_engine  # noqa: E402
from hf_reference import (  # noqa: E402
    compile_template,
    render,
    verify_against_clone,
)

from hyperdjango.templating import TemplateEngine  # noqa: E402

TEMPLATE_DIR = HERE / "templates"


def set_template_dir(path: Path) -> None:
    """Point the probe at a different corpus (e.g. templates_synthetic)."""
    global TEMPLATE_DIR
    TEMPLATE_DIR = path


@dataclass(slots=True)
class ProbeResult:
    template: str
    fixture: str
    status: str  # OK | MISMATCH | HD_ERROR | HF_ERROR
    detail: str = ""


def guard_message(exc: BaseException) -> str | None:
    """The template's OWN rejection text, or None for a structural error.

    A template rejects input by calling `raise_exception('...')`, and that text
    is the template's, not the engine's — it travels through both engines
    unchanged. So it says WHICH guard was reached, and two engines reaching
    different guards is a real divergence that "both raised" hides.

    Structural failures — an undefined value, a bad type — are phrased by the
    engine and always differ, so they are deliberately not comparable and
    return None.

    `TemplateError` is matched by EXACT type: jinja2's `UndefinedError` is a
    subclass of it, and treating that as template-authored would compare two
    engines' wording of the same structural failure and call it a divergence.
    """
    if type(exc) is TemplateRejected or type(exc) is jinja2.exceptions.TemplateError:
        return str(exc)
    # Our engine surfaces a native rejection wrapped in RuntimeError. The
    # wrapper is the engine's, the text inside it is the template's.
    if type(exc) is RuntimeError:
        text = str(exc)
        marker = "TemplateRejected: "
        if marker in text:
            return text.split(marker, 1)[1]
    return None


def context_for(fixture: Fixture) -> dict[str, object]:
    """The variable set chat templates read.

    Names match what `apply_chat_template` injects. Both engines get this same
    dict, so any output difference is the engine's.
    """
    ctx: dict[str, object] = {
        "messages": fixture.messages,
        "tools": list(fixture.tools) or None,
        "add_generation_prompt": fixture.add_generation_prompt,
        "bos_token": "",
        "eos_token": "",
        # Per fixture, not fixed: a reasoning template renders the same history
        # two entirely different ways depending on this, and pinning it to True
        # left half of every such template unreached.
        "enable_thinking": fixture.enable_thinking,
        "add_vision_id": False,
    }
    # Names beyond the standard set, which `apply_chat_template` passes through
    # from the tokenizer config and templates branch on freely.
    ctx.update(fixture.extra)
    # Some fixtures exist to leave a name UNDEFINED. `tools is defined` and
    # `tools` are different questions, and a context that always supplies every
    # key can only ever answer one of them.
    for name in fixture.omit:
        ctx.pop(name, None)
    return ctx


def first_difference(a: str, b: str) -> str:
    for line in difflib.unified_diff(
        a.splitlines(), b.splitlines(), "huggingface", "hyperdjango", lineterm="", n=1
    ):
        if line.startswith(("+", "-")) and not line.startswith(("+++", "---")):
            return line[:200]
    return "(differ only in trailing whitespace)"


def probe_one(engine: TemplateEngine, path: Path) -> list[ProbeResult]:
    """Every fixture against one template. Self-contained, so it parallelises."""
    source = path.read_text(encoding="utf-8")
    name = path.stem
    try:
        hf_template = compile_template(source)
    except Exception as exc:  # noqa: BLE001 - reporting, not handling
        # The REFERENCE could not compile it. Some of what is published on the
        # Hub is not valid Jinja, and a template neither engine will compile is
        # not an engine error — it is an input both refuse. Charged to this
        # engine, one such template made the corpus gate red with nothing wrong
        # on this side of the comparison.
        try:
            engine.render_string(source, {})
        except Exception:  # noqa: BLE001 - refusing it too is the agreement
            return [
                ProbeResult(
                    name,
                    "-",
                    "N/A",
                    f"neither engine compiles it: {type(exc).__name__}",
                )
            ]
        return [
            ProbeResult(
                name,
                "-",
                "MISMATCH",
                f"reference will not compile it, engine renders: "
                f"{type(exc).__name__}: {exc}",
            )
        ]
    return [
        compare(engine, hf_template, source, name, fixture) for fixture in ALL_FIXTURES
    ]


def probe(engine: TemplateEngine, workers: int = 0) -> list[ProbeResult]:
    """The whole corpus, one template per worker.

    A template's comparisons share nothing with any other template's, so this
    is embarrassingly parallel and the interpreter is free-threaded — which is
    the point of running the check often rather than at the end. Results are
    re-sorted into corpus order so the report is identical however the work was
    scheduled; a check whose output depends on scheduling cannot be diffed
    between runs.
    """
    paths = sorted(TEMPLATE_DIR.glob("*.jinja"))
    if workers <= 1:
        return [r for path in paths for r in probe_one(engine, path)]

    by_template: dict[str, list[ProbeResult]] = {}
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(probe_one, engine, path): path for path in paths}
        for future in as_completed(futures):
            by_template[futures[future].stem] = future.result()
    return [r for path in paths for r in by_template.get(path.stem, [])]


def compare(
    engine: TemplateEngine,
    hf_template: object,
    source: str,
    name: str,
    fixture: Fixture,
) -> ProbeResult:
    """One template against one input, in both engines.

    Both are run to completion before anything is judged, because the
    interesting cases are the asymmetric ones — one engine raising where the
    other does not — and those only exist if the second is attempted at all.
    """
    ctx = context_for(fixture)

    hf_error: str | None = None
    hf_exc: BaseException | None = None
    expected = ""
    try:
        expected = render(hf_template, **ctx)
    except Exception as exc:
        hf_exc = exc
        hf_error = f"{type(exc).__name__}: {exc}"

    hd_error: str | None = None
    hd_exc: BaseException | None = None
    actual = ""
    try:
        actual = engine.render_string(source, ctx)
    except Exception as exc:
        hd_exc = exc
        hd_error = f"{type(exc).__name__}: {str(exc).replace(chr(10), ' ')[:200]}"

    if hf_error is not None:
        if hd_error is not None:
            # Both refused — but refusing is not one fact. When the refusal is
            # the TEMPLATE's, the message is the template's own text and says
            # which guard was reached; two engines reaching different guards
            # agree only in the uselessly weak sense that neither rendered.
            hf_guard = guard_message(hf_exc)
            hd_guard = guard_message(hd_exc)
            comparable = hf_guard is not None and hd_guard is not None
            if comparable and hf_guard != hd_guard:
                return ProbeResult(
                    name,
                    fixture.name,
                    "MISMATCH",
                    f"different guard: reference {hf_guard!r}, engine {hd_guard!r}",
                )
            # A structural refusal on either side is phrased by that engine and
            # always will be, so agreeing to refuse is the whole claim there.
            if fixture.expects_raise:
                return ProbeResult(
                    name,
                    fixture.name,
                    "OK",
                    "guards agree" if comparable else "both raised",
                )
            return ProbeResult(
                name,
                fixture.name,
                "N/A",
                "guards agree" if comparable else "unsupported input",
            )
        # The reference refused and HyperDjango did not. For a raise fixture
        # that is a missed guard; otherwise it is a template that rejects the
        # input while HyperDjango invents an answer for it. Both are wrong, and
        # both were invisible while a reference error meant "skip".
        return ProbeResult(
            name,
            fixture.name,
            "MISMATCH",
            f"reference raised, engine rendered {len(actual)} bytes ({hf_error})",
        )

    if hd_error is not None:
        return ProbeResult(name, fixture.name, "HD_ERROR", hd_error)

    if fixture.expects_raise:
        # Neither raised: this template simply has no guard for this input,
        # which is its prerogative. Compare the output like any other pair.
        pass

    if actual == expected:
        return ProbeResult(name, fixture.name, "OK")
    return ProbeResult(
        name, fixture.name, "MISMATCH", first_difference(expected, actual)
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--transformers-src", default="")
    parser.add_argument("--dir", default="", help="template dir to probe")
    parser.add_argument(
        "--workers",
        type=int,
        default=min(16, (os.cpu_count() or 4)),
        help="templates compared at once; 1 is serial, for debugging a single "
        "template without interleaved output",
    )
    args = parser.parse_args()

    if args.dir:
        set_template_dir(Path(args.dir))
    verification = verify_against_clone(args.transformers_src)
    print(f"-> HF reference: {verification.describe()}")
    if verification.checked and not verification.ok:
        print("  WARNING: reference may not match upstream behaviour")

    if not TEMPLATE_DIR.is_dir() or not any(TEMPLATE_DIR.glob("*.jinja")):
        print(f"No templates in {TEMPLATE_DIR}. Run fetch_templates.py first.")
        return 1

    # autoescape MUST be off: chat templates emit raw control tokens like
    # <|im_start|>, and HTML-escaping them would corrupt every output.
    engine = build_engine()
    results = probe(engine, args.workers)

    counts: dict[str, int] = {}
    for r in results:
        counts[r.status] = counts.get(r.status, 0) + 1

    current = ""
    for r in results:
        if r.template != current:
            current = r.template
            print(f"\n{r.template}")
        mark = {
            "OK": "  ok  ",
            "MISMATCH": " DIFF ",
            "HD_ERROR": " FAIL ",
            "N/A": "  --  ",
        }[r.status]
        line = f"  [{mark}] {r.fixture:<22}"
        if r.detail:
            line += f" {r.detail}"
        print(line)

    print(f"\n{'=' * 70}")
    total = len(results)
    checked = total - counts.get("N/A", 0)
    print(
        f"OK {counts.get('OK', 0)}/{checked} checked   "
        f"MISMATCH {counts.get('MISMATCH', 0)}   "
        f"HD_ERROR {counts.get('HD_ERROR', 0)}   "
        f"N/A {counts.get('N/A', 0)} of {total} pairs"
    )
    # How many refusals were compared by their MESSAGE rather than merely
    # counted as refusals. A check whose firing is invisible is a check nobody
    # can tell is broken: if this reads 0, the guard comparison stopped
    # recognising one of the two engines' exceptions and the pairs it covers
    # silently went back to agreeing on nothing but the fact of refusing.
    guarded = sum(1 for r in results if r.detail.startswith("guards agree"))
    print(f"guard messages compared on {guarded} of the refusing pairs")
    # Non-zero on any disagreement, so this works as a gate on its own rather
    # than relying on a caller to read the numbers.
    return 1 if counts.get("MISMATCH", 0) or counts.get("HD_ERROR", 0) else 0


if __name__ == "__main__":
    raise SystemExit(main())
