"""
`hyper-test --build=<mode>` reaches the children, and the run says which build it was.

# hyper-test: unit

Run: uv run hyper-test runner_build_flag

The suite had never been run against a native build that keeps Zig's safety
checks, so nothing in it had ever asked what an out-of-range index does. Making
that possible needs three things to be true at once, and the dangerous failure
of each is silent:

  - the mode reaches the CHILDREN (the runner imported its own extension before
    any flag was parsed, so a flag that only changed the runner's environment
    after that import would look like it worked and change nothing);
  - the mode is RECORDED, because "the suite passed" is a different claim under
    ReleaseFast than under Debug and a run that does not say which cannot be
    quoted as either;
  - a misspelled mode is REFUSED, because falling back to production would hand
    back a full green run under exactly the build the operator was trying to
    stop using.

This drives the real runner end to end for each variant built in this checkout,
against a child that reports the build it actually loaded, and reads the answer
back out of the run's own `.json`. It also drives the doctor's reader, which
must name the newest FULL run and ignore pattern-filtered ones — otherwise
running one file under Debug would let the doctor report the platform as
last exercised under Debug.

Peak RSS from the run JSON: 0.0 MB over 0 samples — each nested run is a single
unit child, and this file holds only their JSON summaries.
"""

import json
import os
import subprocess
import sys
from pathlib import Path

# The child that reports its build is a sibling in scripts/, which is sys.path[0]
# for a runner-launched test file; the prefix it prints is owned there.
from test_native_build_propagation import LOADED_LINE_PREFIX

from hyperdjango._native_variant import (
    BUILD_ENV_VAR,
    RELEASE_VARIANT,
    VARIANT_OPTIMIZE_MODES,
    extension_suffix,
    variant_filename,
)
from hyperdjango.doctor._checks_build import read_last_full_run
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: This file spawns short runner processes and parses their JSON; 256 MiB of
#: data segment for itself is far above that and far below the host.
SELF_DATA_BUDGET_BYTES = 256 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

_PROJECT = Path(__file__).resolve().parent.parent
_PACKAGE = _PROJECT / "hyperdjango"
_LOG_DIR = _PROJECT / "logs" / "test_runs"

#: The child that reports which native build it loaded. Selected by pattern, so
#: each nested run is one unit file and a couple of seconds.
_CHILD_PATTERN = "native_build_propagation"


def _built_variants() -> list[str]:
    suffix = extension_suffix()
    return [
        variant
        for variant in sorted(VARIANT_OPTIMIZE_MODES)
        if (_PACKAGE / variant_filename(variant, suffix)).is_file()
    ]


def _run_runner(*args: str) -> subprocess.CompletedProcess:
    """Drive the real runner in a child, with this run's own variable cleared.

    HYPER_NATIVE_BUILD is removed from the inherited environment so a nested
    run inherits nothing from the run executing this file — otherwise a suite
    run under `--build=debug` would be testing the inheritance path every time
    and the explicit-flag path never.
    """
    env = dict(os.environ)
    env.pop(BUILD_ENV_VAR, None)
    env["HYPER_TEST_PARALLEL"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", *args],
        cwd=str(_PROJECT),
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )


def _announced_path(stdout: str, prefix: str) -> Path | None:
    """A path the run announced on one of its own lines, newest first."""
    for line in reversed(stdout.splitlines()):
        if line.startswith(prefix):
            return Path(line.removeprefix(prefix).strip())
    return None


def _loaded_variant(transcript: Path) -> str | None:
    """The variant the nested run's CHILD said it had loaded.

    Read out of the child's own raw output rather than from the runner's
    summary. The runner computes its summary line and its JSON from the value
    it INTENDED to export, so both stay right even if the export never
    happened; and the child on its own cannot tell "nothing was propagated"
    from "production was propagated", because either leaves it asking for and
    loading production. Only the outer process, which asked for something else,
    can see the difference — so it has to read what the child loaded.
    """
    if not transcript.is_file():
        return None
    for line in transcript.read_text(encoding="utf-8", errors="replace").splitlines():
        marker = line.find(LOADED_LINE_PREFIX)
        if marker >= 0:
            return line[marker + len(LOADED_LINE_PREFIX) :].split()[0]
    return None


def _check_flag_reaches_children() -> None:
    """Each built variant, driven through the flag, is the one the child loads."""
    for variant in _built_variants():
        result = _run_runner(_CHILD_PATTERN, f"--build={variant}")
        check(
            f"--build={variant} runs the suite green",
            result.returncode == 0,
            result.stdout[-600:] + result.stderr[-600:],
        )
        expected = VARIANT_OPTIMIZE_MODES[variant]
        check(
            f"--build={variant} reports the optimize mode on the summary line",
            f"Build: {expected} ({variant})" in (result.stdout + result.stderr),
            (result.stdout + result.stderr)[-600:],
        )
        transcript = _announced_path(result.stdout, "→ Run transcript: ")
        loaded = _loaded_variant(transcript) if transcript else None
        check(
            f"--build={variant} is the build the CHILD actually loaded",
            loaded == variant,
            f"child loaded {loaded}, transcript {transcript}",
        )

        path = _announced_path(result.stdout, "→ Run summary: ")
        check(
            f"--build={variant} writes a run summary",
            path is not None and path.is_file(),
            f"summary path {path}",
        )
        if path is None or not path.is_file():
            continue
        run = json.loads(path.read_text(encoding="utf-8"))["run"]
        check(
            f"--build={variant} records the variant in the run JSON",
            run.get("native_build") == variant,
            f"native_build={run.get('native_build')}",
        )
        check(
            f"--build={variant} records the optimize mode in the run JSON",
            run.get("native_optimize") == expected,
            f"native_optimize={run.get('native_optimize')}",
        )
        check(
            f"--build={variant} records a pattern run as not full",
            run.get("full") is False and run.get("patterns") == [_CHILD_PATTERN],
            f"full={run.get('full')}, patterns={run.get('patterns')}",
        )


def _check_inherited_variable_is_honoured() -> None:
    """With no flag, the run follows HYPER_NATIVE_BUILD rather than overriding it.

    A CI job that selected a variant for the whole job must not have it reset to
    production by a runner that treats "no flag" as "release".
    """
    built = _built_variants()
    variant = next((v for v in built if v != RELEASE_VARIANT), RELEASE_VARIANT)
    env = dict(os.environ)
    env[BUILD_ENV_VAR] = variant
    env["HYPER_TEST_PARALLEL"] = "1"
    result = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", _CHILD_PATTERN],
        cwd=str(_PROJECT),
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )
    expected = VARIANT_OPTIMIZE_MODES[variant]
    check(
        f"an inherited {BUILD_ENV_VAR}={variant} run is green",
        result.returncode == 0,
        result.stdout[-600:] + result.stderr[-600:],
    )
    check(
        f"an inherited {BUILD_ENV_VAR}={variant} is not reset to production",
        f"Build: {expected} ({variant})" in (result.stdout + result.stderr),
        (result.stdout + result.stderr)[-600:],
    )
    transcript = _announced_path(result.stdout, "→ Run transcript: ")
    loaded = _loaded_variant(transcript) if transcript else None
    check(
        f"an inherited {BUILD_ENV_VAR}={variant} reaches the child",
        loaded == variant,
        f"child loaded {loaded}, transcript {transcript}",
    )


def _check_bad_mode_is_refused() -> None:
    """A misspelled or valueless `--build` exits 2 without starting a run."""
    for args in (("--build=relesefast",), ("--build",), ("--build=",)):
        result = _run_runner(*args)
        check(
            f"{' '.join(args)} exits 2",
            result.returncode == 2,
            f"rc={result.returncode}: {result.stdout[-300:]}",
        )
        check(
            f"{' '.join(args)} names the accepted modes",
            all(v in result.stderr for v in VARIANT_OPTIMIZE_MODES),
            result.stderr[:400],
        )
        check(
            f"{' '.join(args)} starts no run",
            "Session log:" not in result.stdout,
            result.stdout[:300],
        )


def _check_doctor_reads_the_newest_full_run() -> None:
    """The doctor's reader answers from a FULL run, or says it has none."""
    last = read_last_full_run(_LOG_DIR)
    if last.found:
        check(
            "the recorded full run names a known variant",
            last.variant in VARIANT_OPTIMIZE_MODES,
            f"variant={last.variant}",
        )
        check(
            "the recorded full run names that variant's optimize mode",
            last.optimize == VARIANT_OPTIMIZE_MODES[last.variant],
            f"{last.variant} -> {last.optimize}",
        )
    else:
        print("  no full suite run recorded yet on this machine")

    empty = read_last_full_run(_LOG_DIR / "does-not-exist")
    check(
        "an absent run directory is reported as no run, not a crash",
        empty.found is False and empty.variant == "",
        str(empty),
    )

    filtered = [
        path
        for path in sorted(_LOG_DIR.glob("*.json"), reverse=True)[:40]
        if _is_filtered_run(path)
    ]
    check(
        "this file's own pattern-filtered runs exist to be ignored",
        bool(filtered),
        "no filtered run summaries found",
    )
    check(
        "the reader never answers from a pattern-filtered run",
        not last.found or last.path not in {p.name for p in filtered},
        f"answered from {last.path}",
    )


def _is_filtered_run(path: Path) -> bool:
    try:
        run = json.loads(path.read_text(encoding="utf-8"))["run"]
    except OSError, ValueError, KeyError:
        # blind-except: a summary from an interrupted run is one file to skip.
        return False
    return run.get("full") is False


def main() -> int:
    print(f"  variants built in this checkout: {', '.join(_built_variants())}")
    _check_flag_reaches_children()
    _check_inherited_variable_is_honoured()
    _check_bad_mode_is_refused()
    _check_doctor_reads_the_newest_full_run()
    return finish()


if __name__ == "__main__":
    run_main(main)
