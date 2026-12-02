#!/usr/bin/env python3
"""CI watcher — small reusable wrapper around `gh` for monitoring this
repo's GitHub Actions runs.

Subcommands:
    latest              — print the latest run's id, status, conclusion, title
    watch [RUN_ID]      — stream "<job>: <conclusion>" lines as jobs complete;
                          exit when the run completes (RUN_ID defaults to latest)
    logs  [RUN_ID]      — save each failed job's log to logs/ci/<RUN_ID>/<job>.log
                          (also caches the FULL log for fast re-grepping)
    errors [RUN_ID]     — print the deduplicated error/traceback lines from
                          every failed job (the bits worth reading first)
    report [RUN_ID]     — one-shot: fetch + cache logs + summarise everything
                          worth knowing about a failed run: the development
                          commit it tested, every job, the file a --fail-fast
                          run stopped at, crash signatures, every failed file
                          with its first lines, and files grouped by how many
                          jobs they failed in. Use this after every CI failure
                          instead of inline grep pipelines.
    runs [--limit N]    — recent runs and which commit of `next` each tested
                          (the public branch is flattened; matched by tree)
    artifacts [RUN_ID]  — the run's artifact names (one test-log set per job)
    subproc FILE [RUN_ID] [--job FRAGMENT]
                        — one failed file's whole stderr from the artifacts

Logs come from the per-job REST endpoint, which answers for each job as soon as
that job finishes (a job still running has no log there yet), and are cleaned
(colour escapes and timestamps removed) into
logs/ci/<run>/<job>.log.

`watch` emits one stdout line per terminal event, so it composes cleanly with
the Monitor tool. Default polling interval is 20s — pass `--interval N` to
override.

Examples:
    uv run python scripts/ci_watch.py watch
    uv run python scripts/ci_watch.py logs 24959711657
    uv run python scripts/ci_watch.py errors        # latest run
"""

# hyper-test-scans: scratch

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

LOGS_DIR = Path(__file__).resolve().parent.parent / "logs" / "ci"

# Lines worth surfacing from failed-job logs. Add to this list rather than
# narrowing it — silence is more dangerous than noise.
ERROR_PATTERNS = re.compile(
    r"\b(error:|FAIL|Error|RuntimeError|Traceback|Failed|FAILED|Exception|"
    r"Connection|Refused|missing|not found|fatal|panic|HYPER\])",
    re.IGNORECASE,
)


@dataclass(slots=True, frozen=True)
class Job:
    name: str
    database_id: int
    status: str  # queued | in_progress | completed
    conclusion: str | None  # success | failure | cancelled | skipped | None


@dataclass(slots=True, frozen=True)
class Run:
    database_id: int
    status: str
    conclusion: str | None
    title: str
    head_sha: str
    jobs: list[Job]


def gh(*args: str, check: bool = True, retries: int = 3) -> str:
    """Run gh with simple retry. Transient TLS / API failures shouldn't kill
    a long-running watch — back off and try again."""
    last_err = ""
    for attempt in range(retries):
        r = subprocess.run(["gh", *args], capture_output=True, text=True, check=False)
        if r.returncode == 0:
            return r.stdout
        last_err = r.stderr
        time.sleep(2 * (attempt + 1))
    if check:
        sys.stderr.write(last_err)
        sys.exit(1)
    return ""


def latest_run_id() -> int:
    out = gh(
        "run",
        "list",
        "--limit",
        "1",
        "--json",
        "databaseId",
        "-q",
        ".[0].databaseId",
    )
    return int(out.strip())


def fetch_run(run_id: int) -> Run:
    raw = gh(
        "run",
        "view",
        str(run_id),
        "--json",
        "databaseId,status,conclusion,displayTitle,headSha,jobs",
    )
    data = json.loads(raw)
    return Run(
        database_id=data["databaseId"],
        status=data["status"],
        conclusion=data.get("conclusion"),
        title=data.get("displayTitle", ""),
        head_sha=data.get("headSha", ""),
        jobs=[
            Job(
                name=j["name"],
                database_id=j["databaseId"],
                status=j["status"],
                conclusion=j.get("conclusion"),
            )
            for j in data.get("jobs", [])
        ],
    )


@dataclass(slots=True, frozen=True)
class Annotation:
    job_name: str
    level: str  # "notice" | "warning" | "failure" | None (None = informational deprecation)
    title: str
    message: str
    path: str


def _repo_slug() -> str:
    """Return owner/repo for the current working tree."""
    return gh("repo", "view", "--json", "nameWithOwner", "-q", ".nameWithOwner").strip()


def fetch_annotations(run_id: int) -> list[Annotation]:
    """Fetch per-check-run annotations for every job in `run_id`.

    Annotations are run-level *banners* (deprecations, warnings, build
    metadata) — they don't appear in `gh run view --log` output but are
    visible in the GitHub UI and via the REST API. The deprecation
    notices for Node.js 20 actions (and similar runtime warnings) live
    here, not in the job logs. Returns one Annotation per (job, message).
    """
    slug = _repo_slug()
    raw = gh("api", f"repos/{slug}/actions/runs/{run_id}/jobs", "--paginate")
    jobs_data = json.loads(raw).get("jobs", [])
    out: list[Annotation] = []
    for j in jobs_data:
        check_run_id = j.get("check_run_url", "").rsplit("/", 1)[-1]
        if not check_run_id:
            continue
        try:
            ann_raw = gh(
                "api",
                f"repos/{slug}/check-runs/{check_run_id}/annotations",
                "--paginate",
                check=False,
            )
        except SystemExit:
            continue
        if not ann_raw.strip():
            continue
        for a in json.loads(ann_raw):
            out.append(
                Annotation(
                    job_name=j.get("name", "?"),
                    level=a.get("annotation_level") or "info",
                    title=a.get("title") or "",
                    message=a.get("message") or "",
                    path=a.get("path") or "",
                )
            )
    return out


def cmd_latest(_: argparse.Namespace) -> int:
    rid = latest_run_id()
    run = fetch_run(rid)
    print(f"{run.database_id}\t{run.status}\t{run.conclusion or '-'}\t{run.title}")
    return 0


def cmd_watch(args: argparse.Namespace) -> int:
    """Stream job completions to stdout until the run finishes.

    Always exits 0 on a successfully-completed watch — the CI conclusion
    (success / failure) is reported via the final RUN_COMPLETE line, not
    via this process's exit code. That way Monitor treats every completed
    watch as a successful watch, and the human / agent reads the
    conclusion from the event stream.
    """
    rid = args.run_id or latest_run_id()
    print(f"watching run {rid} (interval={args.interval}s)", file=sys.stderr)
    seen: set[str] = set()
    while True:
        run = fetch_run(rid)
        for job in run.jobs:
            if job.status == "completed" and job.name not in seen:
                print(f"{job.name}: {job.conclusion}", flush=True)
                seen.add(job.name)
        if run.status == "completed":
            print(f"RUN_COMPLETE: {run.conclusion}", flush=True)
            return 0
        time.sleep(args.interval)


def _failed_jobs(run: Run) -> Iterable[Job]:
    return (j for j in run.jobs if j.conclusion == "failure")


#: A terminal colour/style escape (the runner colours its output).
_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
#: The ISO timestamp GitHub puts at the head of every job-log line.
_LINE_STAMP = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z ")


def clean_log(raw: str) -> str:
    """A job log as the runner printed it: colour escapes and GitHub's
    per-line timestamps removed."""
    return "\n".join(
        _LINE_STAMP.sub("", _ANSI.sub("", line)) for line in raw.splitlines()
    )


def _job_log_path(run_id: int, job: Job) -> Path:
    safe = re.sub(r"[^A-Za-z0-9._-]+", "_", job.name).strip("_")
    return LOGS_DIR / str(run_id) / f"{safe}.log"


def _fetch_job_log(run_id: int, job: Job) -> Path:
    """One job's whole log, cleaned (:func:`clean_log`), at
    logs/ci/<run_id>/<job>.log.

    Read through the REST endpoint for the job (``actions/jobs/<id>/logs``),
    which answers for each job as soon as THAT job completes -- ``gh run view
    --log`` answers nothing until the whole run completes. A job still running
    has no log there yet (GitHub streams it only to the web UI). Cached only once
    the job has completed.
    """
    path = _job_log_path(run_id, job)
    # A cached log is used only when it holds something: one fetched while
    # the job ran is empty, and must not stand in for the finished log.
    if path.exists() and path.stat().st_size > 0 and job.status == "completed":
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = gh(
        "api",
        "--allow-escape-sequences",
        f"repos/{_repo_slug()}/actions/jobs/{job.database_id}/logs",
        check=False,
    )
    path.write_text(clean_log(raw))
    return path


def cmd_logs(args: argparse.Namespace) -> int:
    rid = args.run_id or latest_run_id()
    run = fetch_run(rid)
    failed = list(_failed_jobs(run))
    if not failed:
        print(
            f"no failed jobs in run {rid} (status={run.status} conclusion={run.conclusion})"
        )
        return 0
    paths: list[Path] = []
    for job in failed:
        paths.append(_fetch_job_log(rid, job))
    print(f"saved {len(paths)} failed-job log(s) under {LOGS_DIR / str(rid)}/")
    for p in paths:
        try:
            print(f"  {p.relative_to(Path.cwd())}")
        except ValueError:
            print(f"  {p}")
    return 0


def cmd_errors(args: argparse.Namespace) -> int:
    rid = args.run_id or latest_run_id()
    run = fetch_run(rid)
    failed = list(_failed_jobs(run))
    if not failed:
        print(
            f"no failed jobs in run {rid} (status={run.status} conclusion={run.conclusion})"
        )
        return 0
    seen: set[str] = set()
    for job in failed:
        print(f"\n=== {job.name} ===")
        log_path = _fetch_job_log(rid, job)
        for raw in log_path.read_text().splitlines():
            payload = raw.strip()
            if not ERROR_PATTERNS.search(payload) or payload in seen:
                continue
            seen.add(payload)
            print(f"  {payload}")
    return 0


# Patterns the report subcommand looks for in test_runner output. Each entry
# is (label, regex). Labels are shown in the summary in this order.
_REPORT_METRICS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "Tests passed/total",
        re.compile(r"Total:\s+(\d+/\d+\s+tests passed,\s+\d+\s+failed)"),
    ),
    ("Files passed/total", re.compile(r"Files:\s+(\d+/\d+\s+passed,\s+\d+\s+failed)")),
    ("Run wall time", re.compile(r"Time:\s+([\d.]+s)")),
    ("DBs created", re.compile(r"Created\s+(\d+/\d+\s+test databases\s+in\s+\d+ms)")),
)


# ── What the test runner's output says, parsed ────────────────────────────


@dataclass(slots=True, frozen=True)
class FailedFile:
    """One entry of the runner's closing "Failed files:" section."""

    name: str
    failures: int
    exit_code: int
    detail: tuple[str, ...]


@dataclass(slots=True, frozen=True)
class FailFastStop:
    """The runner's --fail-fast line: which file ended the run."""

    name: str
    stopped: int
    not_started: int


#: "  <file>: <n> failures (exit <code>)" -- one failed file's header.
_FAILED_FILE = re.compile(
    r" -   (?P<name>\S+): (?P<failures>\d+) failures \(exit (?P<exit>-?\d+)\)\s*$"
)
#: The runner's --fail-fast line.
_FAIL_FAST = re.compile(
    r"--fail-fast: (?P<name>\S+) failed; (?:stopped (?P<stopped>\d+) running "
    r"file\(s\)|cancelled (?P<cancelled>\d+) unfinished file\(s\) \(running or "
    r"waiting for a lane\)) and started (?P<skipped>\d+) fewer"
)
#: Lines inside a failed file's block that only point elsewhere.
_POINTER_LINES = ("→ subprocess log:", "Full output:")
#: How many detail lines of each failed file a report shows.
DETAIL_LINES = 8

#: Crash signatures worth counting across a whole job log: (label, text).
SIGNATURES: tuple[tuple[str, str], ...] = (
    ("thread-local data abort", "cannot allocate memory for thread-local data"),
    ("can't start new thread", "can't start new thread"),
    ("server died during startup", "Server died during startup"),
    ("server not ready", "Server not ready"),
    ("timeout", "TIMEOUT"),
    ("MemoryError", "MemoryError"),
    ("native extension not built", "native extension is not built"),
    ("ConnectionRefused", "ConnectionRefused"),
    ("too many clients", "too many clients"),
    ("PostgreSQL FATAL", "FATAL:"),
)


def failed_files(log: str) -> list[FailedFile]:
    """Every file the runner's closing "Failed files:" section names, with
    the first :data:`DETAIL_LINES` lines of what it said about each."""
    lines = log.splitlines()
    try:
        start = next(
            i for i, line in enumerate(lines) if line.endswith("Failed files:")
        )
    except StopIteration:
        return []
    found: list[FailedFile] = []
    current: dict[str, str] | None = None
    detail: list[str] = []

    def close() -> None:
        if current is not None:
            found.append(
                FailedFile(
                    name=current["name"],
                    failures=int(current["failures"]),
                    exit_code=int(current["exit"]),
                    detail=tuple(detail[:DETAIL_LINES]),
                )
            )

    for line in lines[start + 1 :]:
        head = _FAILED_FILE.search(line)
        if head is not None:
            close()
            current, detail = head.groupdict(), []
            continue
        if line.startswith("=====") or line.startswith("##["):
            break
        text = line.strip()
        if current is not None and text and not text.startswith(_POINTER_LINES):
            detail.append(text)
    close()
    return found


def fail_fast_stop(log: str) -> FailFastStop | None:
    """The file that ended a --fail-fast run, or None (no stop, or no flag)."""
    m = _FAIL_FAST.search(log)
    if m is None:
        return None
    return FailFastStop(
        name=m["name"],
        stopped=int(m["stopped"] or m["cancelled"]),
        not_started=int(m["skipped"]),
    )


def signature_counts(log: str) -> list[tuple[str, int]]:
    """How often each crash signature appears in a log; only the non-zero."""
    counts = [(label, log.count(text)) for label, text in SIGNATURES]
    return [(label, n) for label, n in counts if n]


def failure_matrix(per_job: dict[str, list[FailedFile]]) -> list[tuple[str, list[str]]]:
    """Each failed file and the jobs it failed in, most widespread first --
    a file failing in every job is a different problem from one failing on
    one platform."""
    jobs_by_file: dict[str, list[str]] = {}
    for job, files in per_job.items():
        for f in files:
            jobs_by_file.setdefault(f.name, []).append(job)
    return sorted(jobs_by_file.items(), key=lambda kv: (-len(kv[1]), kv[0]))


def commit_for_tree(
    tree: str, history: list[tuple[str, str, str]]
) -> tuple[str, str] | None:
    """The newest (commit, subject) in ``history`` -- (commit, tree, subject)
    newest first -- whose tree is ``tree``, or None.

    The public branch is flattened (one root commit per release), so a run's
    commit is never in the development history; its TREE is, and that is
    what says which local commit was tested."""
    for commit, commit_tree, subject in history:
        if commit_tree == tree:
            return commit, subject
    return None


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", *args], capture_output=True, text=True, check=False
    ).stdout.strip()


#: The development branch a run's tree is looked up in.
DEV_BRANCH = "next"
#: How far back the lookup goes.
HISTORY_DEPTH = 400


def tested_commit(run: Run) -> str:
    """One line: which commit of DEV_BRANCH this run tested, and what has
    been committed there since (what the next push would add)."""
    if not run.head_sha:
        return "the run names no commit"
    tree = (
        _git("rev-parse", f"{run.head_sha}^{{tree}}")
        or gh(
            "api",
            f"repos/{_repo_slug()}/commits/{run.head_sha}",
            "--jq",
            ".commit.tree.sha",
            check=False,
        ).strip()
    )
    raw = _git("log", f"-{HISTORY_DEPTH}", "--format=%H %T %s", DEV_BRANCH)
    history = [
        (parts[0], parts[1], parts[2] if len(parts) > 2 else "")
        for parts in (line.split(" ", 2) for line in raw.splitlines())
        if len(parts) >= 2
    ]
    match = commit_for_tree(tree, history)
    if match is None:
        return (
            f"commit {run.head_sha[:12]} (tree {tree[:12]}) is not the tree of any "
            f"of the last {HISTORY_DEPTH} commits on {DEV_BRANCH}"
        )
    commit, subject = match
    ahead = _git("rev-list", "--count", f"{commit}..{DEV_BRANCH}")
    return (
        f"commit {run.head_sha[:12]} is {DEV_BRANCH}'s {commit[:12]} ({subject}); "
        f"{DEV_BRANCH} has {ahead} commit(s) since, not in this run"
    )


def run_artifacts(run_id: int) -> list[str]:
    """The names of a run's artifacts (each test job uploads its logs as one,
    test-logs-<rung>-<os>[-<shard>] or test-logs-debug; a fragment without
    the shard matches every part)."""
    out = gh(
        "api",
        f"repos/{_repo_slug()}/actions/runs/{run_id}/artifacts",
        "--jq",
        ".artifacts[].name",
        check=False,
    )
    return [line for line in out.splitlines() if line.strip()]


def _artifact_dir(run_id: int, name: str) -> Path:
    return LOGS_DIR / str(run_id) / "artifact" / name


def _ensure_artifact(run_id: int, name: str) -> Path:
    """Download (idempotently) the named artifact into its own directory."""
    out_dir = _artifact_dir(run_id, name)
    if out_dir.exists() and any(out_dir.iterdir()):
        return out_dir
    out_dir.mkdir(parents=True, exist_ok=True)
    gh("run", "download", str(run_id), "--name", name, "--dir", str(out_dir))
    return out_dir


def _artifacts_for(run_id: int, job: str | None) -> list[str]:
    """The test-log artifacts to look in: those whose name contains ``job``
    (a job-name fragment such as ``safe-ubuntu-latest`` or ``macos``), else
    every test-log artifact of the run."""
    names = [n for n in run_artifacts(run_id) if n.startswith("test-logs")]
    if job is None:
        return names
    fragment = re.sub(r"[^A-Za-z0-9.-]+", "-", job).strip("-")
    return [n for n in names if fragment in n]


def cmd_artifacts(args: argparse.Namespace) -> int:
    rid = args.run_id or latest_run_id()
    for name in run_artifacts(rid):
        print(name)
    return 0


def cmd_artifact(args: argparse.Namespace) -> int:
    rid = args.run_id or latest_run_id()
    for name in _artifacts_for(rid, args.job):
        print(f"artifact '{name}' available at {_ensure_artifact(rid, name)}/")
    return 0


def cmd_subproc(args: argparse.Namespace) -> int:
    """Print one file's whole subprocess log from the runner's artifact(s).

    The runner writes each failed file's full stdout+stderr under
    logs/test_runs/subprocess/<name>.log, and each test job uploads that
    directory as its artifact. The run summary keeps only a few lines; this
    is the rest. ``--job`` picks the job's artifact (a name fragment); without
    it every test-log artifact of the run is searched.
    """
    rid = args.run_id or latest_run_id()
    names = _artifacts_for(rid, args.job)
    found = 0
    for name in names:
        art_dir = _ensure_artifact(rid, name)
        for path in art_dir.rglob(f"subprocess/{args.test_name}.log"):
            found += 1
            print(f"# === {name}: {path.relative_to(art_dir)} ===")
            print(path.read_text(errors="replace"))
    if not found:
        print(f"no subprocess log for {args.test_name!r} in {names or 'no artifact'}")
        return 1
    return 0


def cmd_runs(args: argparse.Namespace) -> int:
    """The recent runs, and which commit of the development branch each one
    tested -- "did it go out?" answered from the trees."""
    raw = gh(
        "run",
        "list",
        "--limit",
        str(args.limit),
        "--json",
        "databaseId,status,conclusion,createdAt,headSha,displayTitle",
    )
    for entry in json.loads(raw):
        run = Run(
            database_id=entry["databaseId"],
            status=entry["status"],
            conclusion=entry.get("conclusion"),
            title=entry.get("displayTitle", ""),
            head_sha=entry.get("headSha", ""),
            jobs=[],
        )
        print(
            f"{run.database_id}  {entry['createdAt']}  {run.status}/"
            f"{run.conclusion or '-'}\n    {tested_commit(run)}"
        )
    return 0


_DIFF_BUCKETS: tuple[tuple[str, str], ...] = (
    ("Workflow", ".github/workflows/"),
    ("Build/Make", "Makefile"),
    ("CI tooling", "scripts/ci_watch.py"),
    ("Test runner", "hyperdjango/test_runner.py"),
    ("Doctor", "hyperdjango/doctor/"),
    ("CLI", "hyperdjango/cli.py"),
    ("DB extensions", "hyperdjango/db_extensions.py"),
    ("Database (Py)", "hyperdjango/database.py"),
    ("Zig core: connect", "zig/src/pg/stream.zig"),
    ("Zig core: db", "zig/src/db.zig"),
    ("Zig core: server", "zig/src/server.zig"),
    ("Zig core: file_watcher", "zig/src/file_watcher.zig"),
    ("Zig core: py FFI", "zig/src/py.zig"),
    ("Tests (pytest)", "tests/"),
    ("Tests (scripts)", "scripts/test_"),
)


def cmd_diff(args: argparse.Namespace) -> int:
    """Print a categorized git-diff summary or a single file's diff.

    Without `path`: prints a per-bucket stat overview so you can see
    which areas changed and audit them one bucket at a time.
    With `path`: prints the full diff for that path (one file or directory).
    """
    if args.path:
        out = subprocess.run(
            ["git", "diff", f"{args.from_ref}..{args.to_ref}", "--", args.path],
            capture_output=True,
            text=True,
            check=False,
        )
        sys.stdout.write(out.stdout)
        return 0

    print(f"# Diff summary  {args.from_ref}..{args.to_ref}\n")
    out = subprocess.run(
        ["git", "diff", f"{args.from_ref}..{args.to_ref}", "--name-status"],
        capture_output=True,
        text=True,
        check=False,
    )
    files = [line.split("\t", 1) for line in out.stdout.splitlines() if line.strip()]

    bucketed: dict[str, list[tuple[str, str]]] = {
        label: [] for label, _ in _DIFF_BUCKETS
    }
    bucketed["Other"] = []
    for status, path in files:
        for label, prefix in _DIFF_BUCKETS:
            if path.startswith(prefix):
                bucketed[label].append((status, path))
                break
        else:
            bucketed["Other"].append((status, path))

    for label, _ in (*_DIFF_BUCKETS, ("Other", "")):
        entries = bucketed.get(label, [])
        if not entries:
            continue
        print(f"\n## {label}  ({len(entries)} files)")
        for status, path in entries:
            print(f"  {status}  {path}")
        print(f"  → uv run python scripts/ci_watch.py diff {entries[0][1]}")
    return 0


def _print_annotations(rid: int) -> None:
    anns = fetch_annotations(rid)
    if not anns:
        return
    # Group by (level, message) and list which jobs hit it. Most run-level
    # banners (deprecation notices, runner image warnings) repeat the same
    # message across every job — collapse them so the report stays compact.
    grouped: dict[tuple[str, str], list[str]] = {}
    for a in anns:
        grouped.setdefault((a.level, a.message), []).append(a.job_name)
    print(f"\n## Annotations  ({len(anns)} total, {len(grouped)} unique)")
    for (level, msg), jobs in grouped.items():
        # Truncate noisy URL trailers but keep the actionable head.
        head = msg.split("https://", 1)[0].rstrip(" .")
        if len(head) > 240:
            head = head[:237] + "…"
        joblist = ", ".join(sorted(set(jobs)))
        print(f"  [{level}] ({joblist})")
        print(f"    {head}")


def cmd_annotations(args: argparse.Namespace) -> int:
    """Print every annotation attached to a run's jobs.

    Annotations are GitHub-side banners — deprecation notices,
    image-update warnings, build metadata. They are visible in the
    Actions UI but NOT in `gh run view --log` output, so the rest
    of this watcher's commands miss them. Surface them here so a
    full audit covers both log content and run-level notices.
    """
    rid = args.run_id or latest_run_id()
    run = fetch_run(rid)
    print(f"# Run {rid}: {run.title}")
    print(f"  conclusion={run.conclusion}")
    _print_annotations(rid)
    return 0


@dataclass(slots=True, frozen=True)
class Progress:
    """How far a runner's log has got, and what it waited on."""

    passed: int
    failed: int
    load_holds: int
    load_held_s: float
    lane_waits: int
    lane_waited_s: float
    #: Files in the run, from the [done/total ...] a result line ends with;
    #: 0 for a log from before the runner printed it.
    total: int = 0


_PER_FILE = re.compile(r"^  (?P<status>pass|FAIL)  \S+")
_LOAD_HOLD = re.compile(r": held (?P<s>[\d.]+)s for load \(")
_LANE_WAIT = re.compile(r": waited (?P<s>[\d.]+)s for lane ")
#: The run's file count, as each result line ends: "[412/2014 (20%), ...]".
_RUN_TOTAL = re.compile(r"\[\d+/(\d+) \(\d+%\)")


def progress(log: str) -> Progress:
    """Files finished so far, and the time spent held for load and waiting
    for a lane -- readable from a job that is still running."""
    passed = failed = load_holds = lane_waits = 0
    load_s = lane_s = 0.0
    for line in log.splitlines():
        m = _PER_FILE.match(line)
        if m is not None:
            if m["status"] == "pass":
                passed += 1
            else:
                failed += 1
            continue
        hold = _LOAD_HOLD.search(line)
        if hold is not None:
            load_holds += 1
            load_s += float(hold["s"])
            continue
        wait = _LANE_WAIT.search(line)
        if wait is not None and float(wait["s"]) > 0:
            lane_waits += 1
            lane_s += float(wait["s"])
    totals = _RUN_TOTAL.findall(log)
    total = int(totals[-1]) if totals else 0
    return Progress(passed, failed, load_holds, load_s, lane_waits, lane_s, total)


def cmd_job(args: argparse.Namespace) -> int:
    """One finished job's log, fetched, cleaned, and summed
    up: files passed and failed so far, the file a --fail-fast run stopped
    at, and time held for load and waiting for a lane."""
    rid = args.run_id or latest_run_id()
    run = fetch_run(rid)
    jobs = [j for j in run.jobs if args.fragment in j.name]
    if not jobs:
        print(
            f"no job of run {rid} matches {args.fragment!r}: {[j.name for j in run.jobs]}"
        )
        return 1
    for job in jobs:
        if job.status != "completed":
            print(
                f"## {job.name}: {job.status} -- GitHub serves a job's log only "
                "once the job completes; until then it is on the run's web page"
            )
            continue
        path = _fetch_job_log(rid, job)
        log = path.read_text()
        p = progress(log)
        print(f"## {job.name}: {job.conclusion or job.status}   ({path})")
        of = f" of {p.total}" if p.total else ""
        print(f"  files: {p.passed} passed, {p.failed} failed so far{of}")
        print(f"  held for load: {p.load_holds} file(s), {p.load_held_s:.0f}s")
        print(f"  waited for a lane: {p.lane_waits} file(s), {p.lane_waited_s:.0f}s")
        stop = fail_fast_stop(log)
        if stop is not None:
            print(f"  --fail-fast stopped at {stop.name}")
        for f in failed_files(log):
            print(f"  ✗ {f.name}: {f.failures} failure(s), exit {f.exit_code}")
            for text in f.detail:
                print(f"      {text[:300]}")
    return 0


def cmd_report(args: argparse.Namespace) -> int:
    """One-shot human-readable summary of a (typically failed) CI run.

    What it says, in order: which commit of the development branch the run
    tested (and what is newer); every job's conclusion; run-level
    annotations; then per failed job the runner's totals, the file a
    --fail-fast run stopped at, crash signatures, and every failed file with
    the first lines it reported; last, the files grouped by how many jobs
    they failed in. Logs are cached under logs/ci/<run>/ for re-reading.
    Use this after any CI failure instead of one-off greps.
    """
    rid = args.run_id or latest_run_id()
    run = fetch_run(rid)

    print(f"# Run {rid}: {run.title}")
    print(f"  status={run.status} conclusion={run.conclusion}")
    print(f"  {tested_commit(run)}")
    print()
    print("## Jobs")
    for job in run.jobs:
        marker = (
            "✓"
            if job.conclusion == "success"
            else "✗"
            if job.conclusion == "failure"
            else "·"
        )
        print(f"  {marker} {job.name}: {job.conclusion or job.status}")

    _print_annotations(rid)

    per_job: dict[str, list[FailedFile]] = {}
    for job in _failed_jobs(run):
        log = _fetch_job_log(rid, job).read_text()
        print(f"\n## {job.name}   ({_job_log_path(rid, job)})")
        for label, pattern in _REPORT_METRICS:
            m = pattern.search(log)
            if m:
                print(f"  {label}: {m.group(1)}")
        stop = fail_fast_stop(log)
        if stop is not None:
            print(
                f"  --fail-fast stopped at {stop.name} "
                f"({stop.stopped} cancelled, {stop.not_started} never started)"
            )
        signatures = signature_counts(log)
        if signatures:
            print("  signatures: " + ", ".join(f"{k} x{n}" for k, n in signatures))
        files = failed_files(log)
        per_job[job.name] = files
        if not files:
            # No runner summary: the job failed in a step before or around
            # the suite. Its error lines say where.
            seen: set[str] = set()
            for line in log.splitlines():
                text = line.strip()
                if ERROR_PATTERNS.search(text) and text not in seen:
                    seen.add(text)
                    print(f"  | {text[:300]}")
                    if len(seen) >= 15:
                        break
            continue
        for f in files:
            print(f"  ✗ {f.name}: {f.failures} failure(s), exit {f.exit_code}")
            for text in f.detail:
                print(f"      {text[:300]}")

    matrix = failure_matrix(per_job)
    if matrix:
        print(f"\n## Failed files across {len(per_job)} failed job(s)")
        for name, jobs in matrix:
            print(f"  {name}: {len(jobs)} job(s) -- {', '.join(jobs)}")
        print(
            "\n  full stderr of one file: uv run python scripts/ci_watch.py "
            f"subproc <file> {rid} [--job <fragment>]"
        )
    return 0


def main() -> int:
    p = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = p.add_subparsers(dest="cmd")

    sub.add_parser("latest").set_defaults(fn=cmd_latest)

    pw = sub.add_parser("watch")
    pw.add_argument("run_id", nargs="?", type=int)
    pw.add_argument("--interval", type=float, default=20.0)
    pw.set_defaults(fn=cmd_watch)

    pl = sub.add_parser("logs")
    pl.add_argument("run_id", nargs="?", type=int)
    pl.set_defaults(fn=cmd_logs)

    pe = sub.add_parser("errors")
    pe.add_argument("run_id", nargs="?", type=int)
    pe.set_defaults(fn=cmd_errors)

    pr = sub.add_parser("report")
    pr.add_argument("run_id", nargs="?", type=int)
    pr.set_defaults(fn=cmd_report)

    pann = sub.add_parser(
        "annotations",
        help="Print run-level GitHub annotations (deprecations, runner warnings, etc).",
    )
    pann.add_argument("run_id", nargs="?", type=int)
    pann.set_defaults(fn=cmd_annotations)

    pa = sub.add_parser(
        "artifact",
        help="Download test-log artifacts into logs/ci/<run>/artifact/<name>/ "
        "(--job picks one job's; default every test-log artifact)",
    )
    pa.add_argument("run_id", nargs="?", type=int)
    pa.add_argument(
        "--job", default=None, help="Job-name fragment, e.g. safe-ubuntu-latest"
    )
    pa.set_defaults(fn=cmd_artifact)

    pas = sub.add_parser("artifacts", help="List a run's artifact names")
    pas.add_argument("run_id", nargs="?", type=int)
    pas.set_defaults(fn=cmd_artifacts)

    psub = sub.add_parser(
        "subproc",
        help="Print one failed file's whole subprocess log from the run's "
        "test-log artifacts (downloaded if needed)",
    )
    psub.add_argument("test_name", help="Test file stem, e.g. connection_timeout")
    psub.add_argument("run_id", nargs="?", type=int)
    psub.add_argument("--job", default=None, help="Job-name fragment, e.g. macos")
    psub.set_defaults(fn=cmd_subproc)

    pjob = sub.add_parser(
        "job",
        help="One finished job's log: files, load holds, lane waits, failures",
    )
    pjob.add_argument("fragment", help="Job-name fragment, e.g. 'test (ubuntu-latest)'")
    pjob.add_argument("run_id", nargs="?", type=int)
    pjob.set_defaults(fn=cmd_job)

    pruns = sub.add_parser(
        "runs",
        help="Recent runs and the development-branch commit each one tested",
    )
    pruns.add_argument("--limit", type=int, default=5)
    pruns.set_defaults(fn=cmd_runs)

    pd = sub.add_parser(
        "diff",
        help="Show a per-file slice of git diff between two refs. "
        "Categorizes by directory so you can audit big changesets one bucket "
        "at a time without manually piping git diff.",
    )
    pd.add_argument(
        "--from-ref", default="3f3b7f4", help="Base ref (default = root commit)"
    )
    pd.add_argument("--to-ref", default="HEAD", help="Tip ref (default = HEAD)")
    pd.add_argument(
        "path",
        nargs="?",
        default=None,
        help="Optional file/dir to limit the diff to. Without it, prints a "
        "categorized summary by directory bucket.",
    )
    pd.set_defaults(fn=cmd_diff)

    args = p.parse_args()
    if not hasattr(args, "fn"):
        # No subcommand → default to "watch" of the latest run
        args.run_id = None
        args.interval = 20.0
        args.fn = cmd_watch
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
