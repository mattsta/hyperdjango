#!/usr/bin/env python3
"""Sample one TCP port's listen queue and connection states over time (macOS).

For a server that sometimes stops completing handshakes under load (a client's
``connect()`` times out while the process is up): every ``--interval`` seconds
it records each listener's ``qlen/incqlen/maxqlen`` (``netstat -Lan``) and the
count of every TCP state among the port's sockets (``netstat -an``), one JSON
line per sample. When a listener's completed-connection queue reaches
``--full-ratio`` of its limit, it takes a native stack sample of the process
that owns the listener (``sample <pid>``) — at most once per ``--sample-gap``
seconds — so the accept thread's state is on record at the moment the queue
stopped draining.

Run beside a load test, stop with Ctrl-C (or ``--duration``):

    uv run python scripts/net_listen_sampler.py --port 18981

Prints the JSONL path first and last; stack samples are written next to it.
"""

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
LOGS = ROOT / "logs"

_LISTEN_LINE = re.compile(r"^\s*(\d+)/(\d+)/(\d+)\s+(\S+)\s*$")


@dataclass(frozen=True, slots=True)
class Listener:
    """One listen socket's queue: completed, incomplete, and the limit."""

    address: str
    qlen: int
    incqlen: int
    maxqlen: int


@dataclass(frozen=True, slots=True)
class Sample:
    """One instant: the port's listeners and its sockets by TCP state."""

    at: str
    monotonic: float
    listeners: list[Listener]
    states: dict[str, int]
    sockets: list[str]
    stack_file: str = ""


@dataclass(slots=True)
class Options:
    port: int
    interval: float
    duration: float
    full_ratio: float
    sample_gap: float
    sample_seconds: int
    few: int
    out: Path
    stacks: list[subprocess.Popen[bytes]] = field(default_factory=list)


def _run(argv: list[str]) -> str:
    done = subprocess.run(argv, capture_output=True, text=True, check=False)
    return done.stdout


def listeners(port: int) -> list[Listener]:
    """The port's listen sockets as ``netstat -Lan`` reports them."""
    suffix = f".{port}"
    found: list[Listener] = []
    for line in _run(["netstat", "-Lan", "-p", "tcp"]).splitlines():
        match = _LISTEN_LINE.match(line)
        if match is None or not match.group(4).endswith(suffix):
            continue
        found.append(
            Listener(
                match.group(4),
                int(match.group(1)),
                int(match.group(2)),
                int(match.group(3)),
            )
        )
    return found


def states(port: int, few: int) -> tuple[dict[str, int], list[str]]:
    """Every TCP state among the sockets whose local or foreign port is
    ``port``, counted — and, when there are at most ``few`` of them, each one
    as ``state local foreign`` (the quiet moments between loads, where one
    stuck handshake is the whole story)."""
    suffix = f".{port}"
    counts: dict[str, int] = {}
    lines: list[str] = []
    for line in _run(["netstat", "-an", "-p", "tcp"]).splitlines():
        parts = line.split()
        if len(parts) < 6 or not parts[0].startswith("tcp"):
            continue
        if not (parts[3].endswith(suffix) or parts[4].endswith(suffix)):
            continue
        counts[parts[5]] = counts.get(parts[5], 0) + 1
        lines.append(f"{parts[5]} {parts[3]} {parts[4]}")
    return counts, (lines if len(lines) <= few else [])


def listener_pid(port: int) -> int | None:
    """The process that owns the port's listen socket."""
    text = _run(["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"]).split()
    return int(text[0]) if text and text[0].isdigit() else None


def _stack(opts: Options, stamp: str) -> str:
    pid = listener_pid(opts.port)
    if pid is None:
        return ""
    path = opts.out.with_name(f"{opts.out.stem}_stack_{stamp}.txt")
    opts.stacks.append(
        subprocess.Popen(
            ["sample", str(pid), str(opts.sample_seconds), "-file", str(path)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    )
    return str(path)


def run(opts: Options) -> int:
    print(f"→ listen samples: {opts.out}", flush=True)
    start = time.monotonic()
    last_stack = -opts.sample_gap
    taken = 0
    full_seen = 0
    with opts.out.open("w", encoding="utf-8") as sink:
        try:
            while opts.duration <= 0 or time.monotonic() - start < opts.duration:
                tick = time.monotonic()
                now = datetime.now(UTC)
                held = listeners(opts.port)
                full = any(
                    l.maxqlen and l.qlen >= opts.full_ratio * l.maxqlen for l in held
                )
                stack_file = ""
                if full:
                    full_seen += 1
                    if tick - last_stack >= opts.sample_gap:
                        stack_file = _stack(opts, now.strftime("%H%M%S"))
                        if stack_file:
                            last_stack = tick
                            taken += 1
                counts, sockets = states(opts.port, opts.few)
                record = Sample(
                    now.isoformat(),
                    round(tick - start, 3),
                    held,
                    counts,
                    sockets,
                    stack_file,
                )
                sink.write(json.dumps(asdict(record)) + "\n")
                sink.flush()
                time.sleep(max(0.0, opts.interval - (time.monotonic() - tick)))
        except KeyboardInterrupt:
            pass
    for proc in opts.stacks:
        proc.wait()
    print(
        f"samples with a full queue: {full_seen}; stack samples taken: {taken}",
        flush=True,
    )
    print(f"→ listen samples: {opts.out}", flush=True)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, required=True)
    parser.add_argument("--interval", type=float, default=0.25)
    parser.add_argument(
        "--duration", type=float, default=0.0, help="seconds; 0 = until Ctrl-C"
    )
    parser.add_argument("--full-ratio", type=float, default=0.9)
    parser.add_argument("--sample-gap", type=float, default=30.0)
    parser.add_argument("--sample-seconds", type=int, default=3)
    parser.add_argument(
        "--few", type=int, default=400, help="list every socket when at most this many"
    )
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args()
    if sys.platform != "darwin":
        print("net_listen_sampler reads macOS netstat output", file=sys.stderr)
        return 2
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S")
    out = args.out or LOGS / f"net_listen_{args.port}_{stamp}.jsonl"
    out.parent.mkdir(parents=True, exist_ok=True)
    return run(
        Options(
            args.port,
            args.interval,
            args.duration,
            args.full_ratio,
            args.sample_gap,
            args.sample_seconds,
            args.few,
            out,
        )
    )


if __name__ == "__main__":
    sys.exit(main())
