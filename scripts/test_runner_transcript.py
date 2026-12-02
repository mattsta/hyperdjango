"""
One run transcript instead of ~700 per-file logs.

# hyper-test: unit

Run: uv run hyper-test runner_transcript

The runner used to write ``logs/test_runs/subprocess/<file>.log`` for EVERY
test file, pass or fail. A full run has over seven hundred files, so that is
seven hundred opens, truncates and writes per run, dozens of runs a day, across
as many checkouts as a developer has. The bytes are trivial — a few hundred
megabytes, retained. The filesystem EVENTS are not, and on macOS every one of
them is recorded by fseventsd, which accumulates without bound; the observed
end state was fseventsd holding tens of gigabytes of compressed memory and the
host on the edge of a crash.

What a reader actually opens is the per-file log of a file that FAILED. So the
raw output of every file now goes into one append-only transcript beside the
session log, indexed by byte offset and length in the run's ``.json``, and the
per-file path is materialised for exactly the failing, crashed and timed-out
files — the contract "the per-file transcript with the traceback is
logs/test_runs/subprocess/<file>.log" stays true where anyone relies on it. A
file that passes has any stale log from an earlier run removed, so that
directory describes the latest run rather than the union of every run since
someone last cleaned it out.

These checks drive a real nested run over two scratch files, one passing and
one failing, and assert on the artifacts a caller gets: the transcript holds
both files' output; the JSON offsets, read as bytes, land exactly on each
file's slice; the failing file has its own log and the passing one does not;
and a stale log planted before the run is gone after it.
"""

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

from hyperdjango.testkit import (
    SCRIPTS_DIR_ENV,
    check,
    finish,
    run_main,
    scratch_dir,
    stub_scripts_dir,
)

_PROJECT = Path(__file__).resolve().parent.parent
#: The nested run's discovery root: private scratch, never the repo's scripts/.
_SCRATCH = scratch_dir("runner_transcript")
_STUBS = stub_scripts_dir("runner_transcript")
_SUBPROC_DIR = _PROJECT / "logs" / "test_runs" / "subprocess"

#: Built from parts so the marker gate does not read them as THIS file's marker.
_MARKER = "# hyper-" + "test: unit"

_PASSING = f'''"""A file that passes.

{_MARKER}
"""

print("2/2 passed, 0 failed")
'''

_FAILING = f'''"""A file that fails.

{_MARKER}
"""

import sys

print("FAIL  the scratch failure this run is about")
print("1/2 passed, 1 failed")
sys.exit(1)
'''

_PATH_RE = re.compile(r"→ (Run transcript|Run summary): (\S+)")


def _write_scratch() -> dict[str, Path]:
    _STUBS.mkdir(parents=True, exist_ok=True)
    files = {
        "zz_transcript_pass": _STUBS / "test_zz_transcript_pass.py",
        "zz_transcript_fail": _STUBS / "test_zz_transcript_fail.py",
    }
    files["zz_transcript_pass"].write_text(_PASSING)
    files["zz_transcript_fail"].write_text(_FAILING)
    return files


def _run_nested() -> tuple[Path | None, Path | None, str]:
    """Run the runner over the scratch files; return (transcript, summary, out)."""
    res = subprocess.run(
        [
            sys.executable,
            "-m",
            "hyperdjango.test_runner",
            "zz_transcript",
            "--scripts-only",
        ],
        cwd=_PROJECT,
        capture_output=True,
        text=True,
        timeout=300,
        # env-boundary: the nested run inherits this environment and discovers
        # the stubs in their private root.
        env={**os.environ, SCRIPTS_DIR_ENV: str(_STUBS)},
    )
    out = res.stdout + res.stderr
    found = {kind: Path(path) for kind, path in _PATH_RE.findall(out)}
    return found.get("Run transcript"), found.get("Run summary"), out


def main() -> bool:
    files = _write_scratch()
    # A stale per-file log for the file that is about to PASS. The run must
    # clear it, or the directory keeps describing a failure that is long fixed.
    _SUBPROC_DIR.mkdir(parents=True, exist_ok=True)
    stale = _SUBPROC_DIR / "zz_transcript_pass.log"
    stale.write_text("stale output from an earlier run\n")
    failing_log = _SUBPROC_DIR / "zz_transcript_fail.log"
    failing_log.unlink(missing_ok=True)

    try:
        transcript, summary, out = _run_nested()
        check("the run names its transcript", transcript is not None, out[-800:])
        check("the run names its summary", summary is not None, out[-800:])
        if transcript is None or summary is None:
            return finish()

        check("the transcript exists", transcript.is_file(), str(transcript))
        raw = transcript.read_bytes()
        payload = json.loads(summary.read_text())
        by_name = {entry["name"]: entry for entry in payload["files"]}

        check(
            "the summary names the transcript",
            payload["run"].get("transcript") == str(transcript),
            f"got {payload['run'].get('transcript')!r}",
        )
        check(
            "both scratch files are in the summary",
            {"zz_transcript_pass", "zz_transcript_fail"} <= set(by_name),
            f"got {sorted(by_name)}",
        )
        if not {"zz_transcript_pass", "zz_transcript_fail"} <= set(by_name):
            return finish()

        for name in ("zz_transcript_pass", "zz_transcript_fail"):
            entry = by_name[name]
            offset, length = entry["transcript_offset"], entry["transcript_bytes"]
            check(
                f"{name} has a transcript slice",
                offset >= 0 and length > 0,
                f"offset={offset} bytes={length}",
            )
            slice_text = raw[offset : offset + length].decode("utf-8", "replace")
            check(
                f"{name}'s slice is exactly its own record",
                slice_text.lstrip("=\n").startswith(f"# Test: {name}"),
                f"slice starts {slice_text[:120]!r}",
            )
            check(
                f"{name}'s slice carries its stdout",
                "=== STDOUT ===" in slice_text and "passed" in slice_text,
                f"slice {slice_text[:200]!r}",
            )

        check(
            "the failing file's slice carries the failure",
            "the scratch failure this run is about"
            in raw[
                by_name["zz_transcript_fail"]["transcript_offset"] : by_name[
                    "zz_transcript_fail"
                ]["transcript_offset"]
                + by_name["zz_transcript_fail"]["transcript_bytes"]
            ].decode("utf-8", "replace"),
        )

        # The per-file path: written for the failure, absent for the pass.
        check(
            "the failing file gets its own log",
            failing_log.is_file(),
            f"{failing_log} missing",
        )
        check(
            "and the summary points at it",
            by_name["zz_transcript_fail"]["output_log"] == str(failing_log),
            f"got {by_name['zz_transcript_fail']['output_log']!r}",
        )
        check(
            "the failing file's own log holds the traceback material",
            "the scratch failure this run is about" in failing_log.read_text(),
        )
        leftover = stale.read_text() if stale.exists() else ""
        check(
            "the passing file gets no per-file log",
            leftover == "",
            f"{stale} still present: {leftover[:120]!r}",
        )
        check(
            "and the summary offers no per-file log for it",
            by_name["zz_transcript_pass"]["output_log"] == "",
            f"got {by_name['zz_transcript_pass']['output_log']!r}",
        )
    finally:
        shutil.rmtree(_SCRATCH, ignore_errors=True)
        stale.unlink(missing_ok=True)
        failing_log.unlink(missing_ok=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
