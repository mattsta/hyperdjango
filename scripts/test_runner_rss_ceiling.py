"""
A running test file has a hard memory ceiling, and the runner enforces it.

# hyper-test: unit
# hyper-test-timeout: 300

Run: uv run hyper-test runner_rss_ceiling

The runner admits a file against free memory before it starts. Nothing decided
what a file that had already started was allowed to GROW to, and one that grows
without bound takes the host with it: a single fuzz file was observed holding
twenty gigabytes, at which point the machine is swapping and the kernel is
choosing something to reap — as likely PostgreSQL as the test. Admission had
nothing to say about it, because by then the file was running.

The same half-second subtree sampler that records each file's peak now compares
it against a ceiling (``HYPER_TEST_MAX_RSS_MB``, 4096 by default, floored at
512) and the runner kills the file's process group by the harness's owned-signal
rule. The file counts as FAILED with the peak, the ceiling and the marker that
raises it; the run carries on. A file that genuinely needs more declares
``hyper-test-max-rss-mb`` (written as a comment line, not spelled here, so this
file declares nothing), capped at half the host's memory.

These checks drive real nested runs of a stub that allocates a gigabyte in
hundred-megabyte steps and TOUCHES every page, so the memory is resident rather
than merely mapped, and assert on the outcomes: under a 512 MB ceiling the stub
is killed, the run's .json says ``killed_rss`` with a peak at or above the
ceiling, and the file beside it in the same run still passes; with the marker
raised to 2048 the same stub completes and is not killed.

The sampler underneath is checked directly too. Three runs of a file elsewhere
reported ``peak_rss_mb`` of 0.0 and were read as a broken sampler; every one of
them had finished in under 350 milliseconds, so no tick ever covered them. A
peak of zero and a peak never taken are different statements, and the run now
says which by publishing ``rss_samples`` — a ballast file that holds 300 MB for
four seconds must read at least 300, and a file too short to sample must report
zero samples rather than an unexplained zero.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hyperdjango.test_runner import classify_test
from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    stub_scripts_dir,
)
from hyperdjango.testkit.memory import (
    MIN_MAX_RSS_MB,
    RssBreach,
    RssSampler,
    resolve_max_rss_mb,
)

_PROJECT = Path(__file__).resolve().parent.parent
#: The nested runs' discovery root: private scratch, never the repo's scripts/.
_STUBS = stub_scripts_dir("runner_rss_ceiling")
_SUBPROC_DIR = _PROJECT / "logs" / "test_runs" / "subprocess"

#: Markers assembled from parts so this file declares none of them itself.
_HASH = "# hyper-"
_KIND = f"{_HASH}test: unit"
_RSS_MARKER = f"{_HASH}test-max-rss-mb:"

_SUMMARY_RE = re.compile(r"→ Run summary: (\S+)")

#: Grows to a gigabyte in hundred-megabyte steps, touching every page so the
#: pages are resident and the subtree sampler can see them. Paced so several
#: half-second ticks fall inside its lifetime.
_GROWING = f'''"""A file that grows until something stops it.

{_KIND}
"""

import time

blocks = []
for step in range(10):
    block = bytearray(100 * 1024 * 1024)
    for i in range(0, len(block), 4096):
        block[i] = 1
    blocks.append(block)
    print(f"held {{100 * (step + 1)}} MB", flush=True)
    time.sleep(0.4)
print("1/1 passed, 0 failed")
'''

#: Holds a known amount for a known time. The sampler must read at least what
#: it holds — the point of the check is that the measurement is real, so the
#: assertion is a floor at the held amount and not "greater than zero".
_BALLAST_MB = 300
_BALLAST = f'''"""A file that holds a known amount of memory.

{_KIND}
"""

import time

block = bytearray({_BALLAST_MB} * 1024 * 1024)
for i in range(0, len(block), 4096):
    block[i] = 1
time.sleep(4.0)
print("held it")
print("1/1 passed, 0 failed")
'''

#: Starts and stops inside a single sampling tick.
_BRIEF = f'''"""A file over before the sampler looks.

{_KIND}
"""

print("1/1 passed, 0 failed")
'''

#: Runs alongside the file that gets killed, to prove the run continues.
_BYSTANDER = f'''"""A file that just passes.

{_KIND}
"""

import time

time.sleep(2.0)
print("2/2 passed, 0 failed")
'''


def _write(name: str, source: str) -> Path:
    _STUBS.mkdir(parents=True, exist_ok=True)
    path = _STUBS / f"test_{name}.py"
    path.write_text(source)
    return path


def _forget(path: Path) -> None:
    """Remove a scratch file and the failure log a nested run filed for it.

    A stub that is SUPPOSED to be killed leaves a per-file log behind, and that
    directory is meant to describe the latest run's real failures — a log named
    after a file that no longer exists reads as an unexplained one.
    """
    path.unlink(missing_ok=True)
    (_SUBPROC_DIR / f"{path.stem.removeprefix('test_')}.log").unlink(missing_ok=True)


def _run_nested(pattern: str, env: dict[str, str] | None = None) -> dict[str, object]:
    """Run the runner over the scratch files; return the run summary payload."""
    child_env = os.environ.copy()
    child_env.update(env or {})
    child_env[SCRIPTS_DIR_ENV] = str(_STUBS)
    res = subprocess.run(
        [sys.executable, "-m", "hyperdjango.test_runner", pattern, "--scripts-only"],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=280,
        env=child_env,
    )
    found = _SUMMARY_RE.search(res.stdout + res.stderr)
    if found is None:
        return {}
    return json.loads(Path(found.group(1)).read_text())


def _entry(payload: dict[str, object], name: str) -> dict[str, object] | None:
    files = payload.get("files", [])
    return next((f for f in files if f["name"] == name), None)


def _check_ceiling_resolution() -> None:
    """The number a file runs under, before anything is spawned."""
    check(
        "a file declaring nothing gets the run default",
        resolve_max_rss_mb(0, host_total_mb=0) >= MIN_MAX_RSS_MB,
        f"got {resolve_max_rss_mb(0, host_total_mb=0)}",
    )
    check(
        "a declared ceiling is honoured",
        resolve_max_rss_mb(2048, host_total_mb=65536) == 2048,
        f"got {resolve_max_rss_mb(2048, host_total_mb=65536)}",
    )
    check(
        "a declared ceiling is capped at half the host",
        resolve_max_rss_mb(999999, host_total_mb=8192) == 4096,
        f"got {resolve_max_rss_mb(999999, host_total_mb=8192)}",
    )
    check(
        "the cap never falls below the floor on a tiny host",
        resolve_max_rss_mb(4096, host_total_mb=256) == MIN_MAX_RSS_MB,
        f"got {resolve_max_rss_mb(4096, host_total_mb=256)}",
    )
    check(
        "an unreadable host applies no share",
        resolve_max_rss_mb(8192, host_total_mb=0) == 8192,
        f"got {resolve_max_rss_mb(8192, host_total_mb=0)}",
    )

    path = _write("zz_rss_marker", f'"""x\n\n{_KIND}\n{_RSS_MARKER} 2048\n"""\n')
    try:
        check(
            "the marker is read off the file",
            classify_test(path).max_rss_mb == 2048,
            f"got {classify_test(path).max_rss_mb}",
        )
    finally:
        path.unlink(missing_ok=True)

    low = _write("zz_rss_marker", f'"""x\n\n{_KIND}\n{_RSS_MARKER} 16\n"""\n')
    try:
        classify_test(low)
    except ValueError as exc:
        check("a ceiling below the floor is refused", "floor" in str(exc), str(exc))
    else:
        check("a ceiling below the floor is refused", False, "no error raised")
    finally:
        low.unlink(missing_ok=True)


def _check_breach_detection() -> None:
    """The sampler reports a breach once, not on every tick while it dies."""
    tree_mb = [100.0]

    class _Tree:
        def subtree_mb(self, root: int) -> float:
            return tree_mb[0]

    sampler = RssSampler(reader=lambda: _Tree())
    sampler.track("grower", 1234, limit_mb=512)
    sampler.sample()
    check("under the ceiling reports nothing", sampler.take_breaches() == [])
    tree_mb[0] = 900.0
    sampler.sample()
    breaches = sampler.take_breaches()
    check("over the ceiling reports a breach", len(breaches) == 1, str(breaches))
    if breaches:
        check(
            "the breach carries the peak and the ceiling",
            breaches[0] == RssBreach(name="grower", peak_mb=900.0, limit_mb=512),
            str(breaches[0]),
        )
    sampler.sample()
    check(
        "a file already reported is not reported again",
        sampler.take_breaches() == [],
        "a dying process would be asked to die once per tick",
    )
    check(
        "the sample count says the peak was measured",
        sampler.sample_count("grower") == 3,
        f"got {sampler.sample_count('grower')}",
    )
    check(
        "a file never sampled says so",
        sampler.sample_count("never_ran") == 0,
    )


def _check_kill_and_continue() -> None:
    """A growing file is killed at the ceiling; its neighbour still passes."""
    grower = _write("zz_rss_grower", _GROWING)
    bystander = _write("zz_rss_bystander", _BYSTANDER)
    try:
        payload = _run_nested("zz_rss_", {"HYPER_TEST_MAX_RSS_MB": "512"})
        check("the nested run produced a summary", bool(payload))
        if not payload:
            return
        killed = _entry(payload, "zz_rss_grower")
        check("the growing file is in the summary", killed is not None, str(payload))
        if killed is None:
            return
        check(
            "it was killed for memory",
            killed["killed_rss"] is True,
            f"got {killed}",
        )
        check(
            "and counts as a failure",
            killed["status"] == "fail",
            f"got {killed['status']}",
        )
        check(
            "its recorded peak is at least the ceiling it broke",
            killed["peak_rss_mb"] >= 512,
            f"got {killed['peak_rss_mb']} MB",
        )
        check(
            "the ceiling it ran under is recorded",
            killed["rss_limit_mb"] == 512,
            f"got {killed['rss_limit_mb']}",
        )
        check(
            "the run counts the kill",
            payload["run"]["memory"]["killed_rss"] == 1,
            f"got {payload['run']['memory']}",
        )

        peer = _entry(payload, "zz_rss_bystander")
        check("the other file in the run also ran", peer is not None, str(payload))
        if peer is not None:
            check(
                "and it passed — one file's kill does not end the run",
                peer["status"] == "pass" and peer["killed_rss"] is False,
                f"got {peer}",
            )
    finally:
        _forget(grower)
        _forget(bystander)


def _check_marker_raises_the_ceiling() -> None:
    """The same file, with a ceiling it declared for itself, completes."""
    source = _GROWING.replace(f"{_KIND}\n", f"{_KIND}\n{_RSS_MARKER} 2048\n")
    grower = _write("zz_rss_allowed", source)
    try:
        payload = _run_nested("zz_rss_allowed", {"HYPER_TEST_MAX_RSS_MB": "512"})
        check("the nested run produced a summary", bool(payload))
        if not payload:
            return
        entry = _entry(payload, "zz_rss_allowed")
        check("the file is in the summary", entry is not None, str(payload))
        if entry is None:
            return
        check(
            "a declared ceiling of 2048 is the one it ran under",
            entry["rss_limit_mb"] == 2048,
            f"got {entry['rss_limit_mb']}",
        )
        check(
            "so it was not killed",
            entry["killed_rss"] is False,
            f"got {entry}",
        )
        check(
            "and it passed",
            entry["status"] == "pass",
            f"got {entry['status']}",
        )
    finally:
        _forget(grower)


def _check_sampler_reads_real_memory() -> None:
    """A file holding 300 MB reads at least 300, through the real runner path.

    Strict, and a floor rather than "greater than zero": a sampler that
    attributed a fraction of the subtree, or the wrong process, would still
    pass a loose check and would still miss the file the ceiling exists for.
    """
    ballast = _write("zz_rss_ballast", _BALLAST)
    brief = _write("zz_rss_brief", _BRIEF)
    try:
        payload = _run_nested("zz_rss_")
        check("the nested run produced a summary", bool(payload))
        if not payload:
            return
        held = _entry(payload, "zz_rss_ballast")
        check("the ballast file is in the summary", held is not None, str(payload))
        if held is not None:
            check(
                f"its peak is at least the {_BALLAST_MB} MB it held",
                held["peak_rss_mb"] >= _BALLAST_MB,
                f"got {held['peak_rss_mb']} MB over {held['rss_samples']} sample(s)",
            )
            check(
                "and it was sampled while it ran",
                held["rss_samples"] >= 1,
                f"got {held['rss_samples']} sample(s)",
            )

        short = _entry(payload, "zz_rss_brief")
        check("the brief file is in the summary", short is not None, str(payload))
        if short is not None and short["peak_rss_mb"] == 0.0:
            check(
                "a file too short to sample says so instead of reading as zero cost",
                short["rss_samples"] == 0,
                f"peak 0.0 with {short['rss_samples']} sample(s)",
            )
    finally:
        _forget(ballast)
        _forget(brief)


def main() -> bool:
    try:
        _check_ceiling_resolution()
        _check_breach_detection()
        _check_sampler_reads_real_memory()
        _check_kill_and_continue()
        _check_marker_raises_the_ceiling()
    finally:
        shutil.rmtree(_STUBS.parent, ignore_errors=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
