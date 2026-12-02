"""Summarise a Tachyon collapsed-stack capture: where the samples went.

``hyper profile attach <pid> --format collapsed -o X`` (and
``scripts/profile_live_server.py``) write one line per distinct stack,
``tid:N;frame;frame;...;leaf <count>``. A flame graph shows the shape; this
prints the numbers a before/after comparison is argued from:

- samples per thread ROLE (the outermost recognisable frame: an event loop,
  an executor worker, the logger's writer), so "which threads were busy" is
  one table;
- the top SELF frames (the leaf of each stack) and the top INCLUSIVE frames
  (a frame counted once per stack it appears in), each as a share of the
  busy samples;
- idle leaves -- a thread parked in ``Condition.wait``, a selector's
  ``select``, an executor's queue ``get`` -- are counted apart as idle, so a
  pool of sleeping threads does not drown the work.

The numbers are sample COUNTS at the capture's rate, not wall-clock
durations, so they compare across captures taken on a loaded host: a share
of samples is what changes when a path gets cheaper, whatever else the
machine is doing.

    uv run scripts/profile_collapsed_summary.py logs/X.collapsed
    uv run scripts/profile_collapsed_summary.py logs/X.collapsed --top 40
    uv run scripts/profile_collapsed_summary.py logs/X.collapsed --match pj.py
"""

from __future__ import annotations

import argparse
import re
import sys
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

#: Leaf frames that mean the thread was waiting, not working. Matched on the
#: ``file:function`` part of a frame (the line number is dropped).
IDLE_LEAVES: frozenset[str] = frozenset(
    {
        "threading.py:Condition.wait",
        "threading.py:Event.wait",
        "threading.py:Lock.acquire",
        "selectors.py:KqueueSelector.select",
        "selectors.py:EpollSelector.select",
        "selectors.py:PollSelector.select",
        "queue.py:Queue.get",
        "thread.py:_worker",
        "_base.py:Future.result",
        "time.sleep",
    }
)

#: Outer frames that name a thread's role, first match wins (outermost first
#: is not enough: every thread starts in threading.py).
ROLES: tuple[tuple[str, str], ...] = (
    ("_core.py:Core._writer_loop", "logger writer"),
    ("threadstart.py:BlockingOffloader._serve", "offload thread"),
    ("thread.py:_worker", "executor worker"),
    ("base_events.py:BaseEventLoop.run_forever", "event loop"),
    ("threading.py:Thread._bootstrap", "other thread"),
)

_LINE = re.compile(r"\A(?P<stack>.+) (?P<count>\d+)\Z")
_LINE_NO = re.compile(r":\d+\Z")


def frame_name(frame: str) -> str:
    """``file.py:Qual.name:123`` -> ``file.py:Qual.name``."""
    return _LINE_NO.sub("", frame)


@dataclass(slots=True)
class Summary:
    total: int = 0
    idle: int = 0
    roles: Counter[str] = field(default_factory=Counter)
    roles_busy: Counter[str] = field(default_factory=Counter)
    self_frames: Counter[str] = field(default_factory=Counter)
    inclusive: Counter[str] = field(default_factory=Counter)

    @property
    def busy(self) -> int:
        return self.total - self.idle


def role_of(frames: list[str]) -> str:
    for marker, role in ROLES:
        if marker in frames:
            return role
    return "main"


def summarise(lines: list[str], match: str | None) -> Summary:
    summary = Summary()
    for raw in lines:
        parsed = _LINE.match(raw.strip())
        if parsed is None:
            continue
        count = int(parsed["count"])
        parts = parsed["stack"].split(";")
        frames = [frame_name(p) for p in parts if not p.startswith("tid:")]
        if not frames:
            continue
        if match is not None and not any(match in f for f in frames):
            continue
        summary.total += count
        role = role_of(frames)
        summary.roles[role] += count
        if frames[-1] in IDLE_LEAVES:
            summary.idle += count
            continue
        summary.roles_busy[role] += count
        summary.self_frames[frames[-1]] += count
        for name in set(frames):
            summary.inclusive[name] += count
    return summary


def share(count: int, of: int) -> str:
    return f"{100 * count / of:5.1f}%" if of else "  -  "


def render(summary: Summary, top: int) -> str:
    out = [
        f"samples {summary.total}  busy {summary.busy}  idle {summary.idle} "
        f"({share(summary.idle, summary.total).strip()} idle)",
        "",
        "thread role            samples    busy",
    ]
    for role, count in summary.roles.most_common():
        out.append(f"  {role:<20} {count:>7} {summary.roles_busy[role]:>7}")
    out += ["", f"top {top} self frames (share of busy)"]
    for name, count in summary.self_frames.most_common(top):
        out.append(f"  {share(count, summary.busy)} {count:>7}  {name}")
    out += ["", f"top {top} inclusive frames (share of busy)"]
    for name, count in summary.inclusive.most_common(top):
        out.append(f"  {share(count, summary.busy)} {count:>7}  {name}")
    return "\n".join(out)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("capture", type=Path)
    parser.add_argument("--top", type=int, default=25)
    parser.add_argument("--match", help="Only stacks with a frame containing this text")
    args = parser.parse_args()
    lines = args.capture.read_text(errors="replace").splitlines()
    print(render(summarise(lines, args.match), args.top))
    return 0


if __name__ == "__main__":
    sys.exit(main())
