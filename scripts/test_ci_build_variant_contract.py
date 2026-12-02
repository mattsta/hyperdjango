"""
Every CI job builds a native variant and then loads the one it built.

# hyper-test: unit

Run: uv run hyper-test ci_build_variant_contract

The three optimize modes install under distinct filenames, which is what lets
them coexist — and it means a job that builds ReleaseSafe and does not say so
has installed `_hyperdjango_native.releasesafe<suffix>` and left nothing at the
name an unconfigured interpreter looks for. Two facts now have to agree in
every job: the mode it BUILDS and the variant it NAMES through
HYPER_NATIVE_BUILD. They are set by two separate shell `case` statements in the
toolchain action, which is exactly the shape that drifts: a mode added to one
and not the other compiles fine and tests the wrong extension, or nothing.

This reads the workflows and asserts the agreement structurally, rather than
waiting for a CI run to discover it — a CI-only defect costs a full push-wait
cycle to see and another to confirm, and a job silently exercising the
production build while its name says ReleaseSafe costs nothing visible at all.

It also asserts the ladder still HAS a Debug rung. That rung exists because the
suite had never once run against a build that keeps Zig's bounds, overflow and
illegal-behaviour checks; the first Debug run trapped two template-parser
faults at once that ReleaseFast had been surviving. A rung that quietly
disappears takes that coverage with it and no test would otherwise notice.

Peak RSS from the run JSON: 0.0 MB over 0 samples — it parses four YAML files.
"""

import re
from pathlib import Path

import yaml

from hyperdjango._native_variant import VARIANT_OPTIMIZE_MODES
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: Parsing four small YAML files needs nothing; the ceiling is a formality that
#: keeps this file unable to hurt the host.
SELF_DATA_BUDGET_BYTES = 256 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

_PROJECT = Path(__file__).resolve().parent.parent
_WORKFLOWS = _PROJECT / ".github" / "workflows"
_TOOLCHAIN = _PROJECT / ".github" / "actions" / "setup-toolchain" / "action.yml"

#: `release) variant=release ;;` and `release) flag= ;;` (ReleaseFast is the
#: build script's default: no flag) — the two
#: case statements whose arms have to cover the same set of modes.
_VARIANT_ARM = re.compile(r"^\s*(\w+)\)\s*variant=(\S+)\s*;;", re.MULTILINE)
_FLAG_ARM = re.compile(r"^\s*(\w+)\)\s*flag=(?:--(\S+))?\s*;;", re.MULTILINE)

#: What each `build-mode:` input is expected to produce, on both sides.
EXPECTED_MODES: dict[str, tuple[str, str]] = {
    "release": ("release", ""),
    "safe": ("releasesafe", "safe"),
    "debug": ("debug", "debug"),
}


def _toolchain_text() -> str:
    return _TOOLCHAIN.read_text(encoding="utf-8")


def _check_toolchain_arms_agree() -> None:
    """The variant-selection and build-flag case statements cover one set."""
    text = _toolchain_text()
    variants = dict(_VARIANT_ARM.findall(text))
    flags = dict(_FLAG_ARM.findall(text))
    check(
        "the toolchain action selects a variant for each build mode",
        set(variants) == set(EXPECTED_MODES),
        f"variant arms: {sorted(variants)}",
    )
    check(
        "the toolchain action builds each build mode",
        set(flags) == set(EXPECTED_MODES),
        f"flag arms: {sorted(flags)}",
    )
    check(
        "every mode that is built is also named",
        set(flags) == set(variants),
        f"built {sorted(flags)}, named {sorted(variants)}",
    )
    for mode, (variant, flag) in EXPECTED_MODES.items():
        check(
            f"build-mode {mode} names the {variant} variant",
            variants.get(mode) == variant,
            f"names {variants.get(mode)}",
        )
        spelled = f"--{flag}" if flag else "no flag (ReleaseFast, the default)"
        check(
            f"build-mode {mode} builds with {spelled}",
            flags.get(mode) == flag,
            f"builds with {flags.get(mode)!r}",
        )
    for variant in variants.values():
        check(
            f"the named variant {variant} is one the loader accepts",
            variant in VARIANT_OPTIMIZE_MODES,
            f"loader accepts {sorted(VARIANT_OPTIMIZE_MODES)}",
        )
    check(
        "the variant is exported job-wide so later steps load it",
        'echo "HYPER_NATIVE_BUILD=$variant" >> "$GITHUB_ENV"' in text,
        "no GITHUB_ENV export of HYPER_NATIVE_BUILD in the toolchain action",
    )


def _jobs(path: Path) -> dict[str, dict[str, object]]:
    doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    return jobs if isinstance(jobs, dict) else {}


#: A matrix reference in a step input: ``${{ matrix.<key> }}``.
_MATRIX_REF = re.compile(r"^\$\{\{\s*matrix\.(?P<key>[A-Za-z0-9_-]+)\s*\}\}$")


def _matrix_values(job: dict[str, object], key: str) -> tuple[str, ...]:
    """Every value a job's matrix gives ``key``: its list, and each include."""
    strategy = job.get("strategy")
    matrix = strategy.get("matrix") if isinstance(strategy, dict) else None
    if not isinstance(matrix, dict):
        return ()
    values: list[str] = []
    listed = matrix.get(key)
    if isinstance(listed, list):
        values.extend(str(v) for v in listed)
    for entry in matrix.get("include", []) or []:
        if isinstance(entry, dict) and key in entry:
            values.append(str(entry[key]))
    return tuple(dict.fromkeys(values))


def _build_modes_in(path: Path) -> dict[str, tuple[str, ...]]:
    """Job name -> every build-mode it asks the toolchain action for; a
    ``${{ matrix.<key> }}`` is each value that job's matrix gives the key."""
    out: dict[str, tuple[str, ...]] = {}
    for name, job in _jobs(path).items():
        if not isinstance(job, dict):
            continue
        for step in job.get("steps", []):
            if not isinstance(step, dict):
                continue
            uses = str(step.get("uses", ""))
            if "setup-toolchain" not in uses:
                continue
            with_block = step.get("with")
            mode = "release"
            if isinstance(with_block, dict):
                if str(with_block.get("build-native", "true")) != "true":
                    continue
                mode = str(with_block.get("build-mode", "release"))
            ref = _MATRIX_REF.match(mode)
            out[name] = _matrix_values(job, ref["key"]) if ref else (mode,)
    return out


def _check_every_declared_mode_is_known() -> None:
    """No workflow asks for a mode the toolchain action cannot produce."""
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        for job, modes in _build_modes_in(path).items():
            check(
                f"{path.name}:{job} asks for a build mode the action accepts",
                bool(modes) and all(m in EXPECTED_MODES for m in modes),
                f"build-mode(s): {modes}",
            )


def _check_the_ladder_has_a_debug_rung() -> None:
    """ci.yml still runs a job against the Debug build."""
    modes = _build_modes_in(_WORKFLOWS / "ci.yml")
    debug_jobs = sorted(job for job, built in modes.items() if "debug" in built)
    check(
        "the CI ladder has a Debug rung",
        bool(debug_jobs),
        f"build modes in ci.yml: {modes}",
    )
    safe_jobs = sorted(job for job, built in modes.items() if "safe" in built)
    release_jobs = sorted(job for job, built in modes.items() if "release" in built)
    check(
        "the CI ladder still has a ReleaseSafe rung",
        bool(safe_jobs),
        f"build modes in ci.yml: {modes}",
    )
    check(
        "the CI ladder still has a production rung",
        bool(release_jobs),
        f"build modes in ci.yml: {modes}",
    )
    print(
        f"  ci.yml rungs — debug: {debug_jobs}, safe: {safe_jobs}, "
        f"release: {release_jobs}"
    )


def _check_direct_builds_name_their_variant() -> None:
    """A job invoking the build script itself must still name the variant.

    The toolchain action is the usual path and exports the variable for you.
    A job that bypasses it — the ThreadSanitizer rung builds with its own
    interpreter — installs a tagged filename that nothing will import unless
    the job says which one it is.
    """
    for path in sorted(_WORKFLOWS.glob("*.yml")):
        for name, job in _jobs(path).items():
            if not isinstance(job, dict):
                continue
            steps = [s for s in job.get("steps", []) if isinstance(s, dict)]
            scripts = [str(s.get("run", "")) for s in steps]
            builds_directly = [
                run
                for run in scripts
                if "build_hyperdjango.py" in run
                and ("--safe" in run or "--debug" in run)
            ]
            if not builds_directly:
                continue
            check(
                f"{path.name}:{name} names the variant it builds directly",
                any("HYPER_NATIVE_BUILD=" in run for run in scripts),
                "builds a tagged variant without exporting HYPER_NATIVE_BUILD",
            )


def main() -> int:
    _check_toolchain_arms_agree()
    _check_every_declared_mode_is_known()
    _check_the_ladder_has_a_debug_rung()
    _check_direct_builds_name_their_variant()
    return finish()


if __name__ == "__main__":
    run_main(main)
