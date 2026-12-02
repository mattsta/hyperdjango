"""
Process fan-out: what the engine does when the interpreter stops being shared.

Threads in one interpreter share an allocator, reference counts on every object
they both touch, and a set of per-thread caches that each perturbs the other.
Independent processes share none of it. Running the same work both ways is what
separates a ceiling that belongs to the ENGINE from one that belongs to the
INTERPRETER — and only one of those is ours to fix.

It is also the shape a real deployment takes. Serving fleets run workers, not
one process with a thread pool, so this is the number that describes capacity
per box; the thread measurement describes what one worker does inside itself.

Both engines are measured identically, each worker timing its own window so
that N interpreter startups do not land in a throughput figure.
"""

from __future__ import annotations

import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

from measure_threads import pick_template_names  # noqa: E402

REPO = HERE.parent.parent
WORKER = "benchmarks.chat_templates._proc_worker"


@dataclass(frozen=True, slots=True)
class ProcessSeries:
    """One engine's aggregate throughput at each worker count."""

    engine: str
    workers: tuple[int, ...]
    renders_per_sec: tuple[float, ...]

    @property
    def speedups(self) -> tuple[float, ...]:
        base = self.renders_per_sec[0] if self.renders_per_sec else 0.0
        return tuple(r / base if base else 0.0 for r in self.renders_per_sec)

    @property
    def efficiencies(self) -> tuple[float, ...]:
        base = self.renders_per_sec[0] if self.renders_per_sec else 0.0
        return tuple(
            (r / (base * n)) if base and n else 0.0
            for r, n in zip(self.renders_per_sec, self.workers)
        )


@dataclass(frozen=True, slots=True)
class ScenarioProcesses:
    """Both engines across worker counts, on one input shape."""

    scenario: str
    label: str
    templates: int
    hyperdjango: ProcessSeries
    jinja2: ProcessSeries

    def ahead_by(self, index: int) -> float:
        theirs = self.jinja2.renders_per_sec[index]
        return self.hyperdjango.renders_per_sec[index] / theirs if theirs else 0.0


@dataclass(frozen=True, slots=True)
class ProcessComparison:
    workers: tuple[int, ...]
    per_scenario: tuple[ScenarioProcesses, ...]

    def headline(self) -> ScenarioProcesses | None:
        if not self.per_scenario:
            return None
        return max(self.per_scenario, key=lambda s: s.hyperdjango.renders_per_sec[-1])


def _run_workers(
    engine: str, shape: str, names: list[str], workers: int, seconds: float
) -> float:
    """Aggregate renders/sec across `workers` independent interpreters.

    Each worker reports its own count and its own measured window, and the
    rates are SUMMED. Dividing a total by the parent's wall-clock would charge
    every worker's interpreter startup to the throughput.
    """
    cmd = [
        sys.executable,
        "-m",
        WORKER,
        "--engine",
        engine,
        "--shape",
        shape,
        "--templates",
        ",".join(names),
        "--seconds",
        str(seconds),
    ]

    def one(_i: int) -> float:
        proc = subprocess.run(cmd, capture_output=True, text=True, cwd=str(REPO))
        out = proc.stdout.strip().splitlines()
        if not out:
            return 0.0
        try:
            renders, elapsed = out[-1].split()
            return float(renders) / float(elapsed) if float(elapsed) > 0 else 0.0
        except ValueError:
            return 0.0

    # Threads only to WAIT on the subprocesses; the work is in the children.
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return sum(pool.map(one, range(workers)))


def measure_process_comparison(
    workers: tuple[int, ...] = (1, 2, 4, 8),
    seconds: float = 1.0,
    templates: int = 8,
    shapes: tuple[tuple[str, str, str], ...] = (
        ("single_turn", "Single turn", "plain_1"),
        ("multiturn_8", "Chat, 17 messages", "multiturn_8"),
    ),
) -> ProcessComparison:
    """Both engines across worker counts, on each shape."""
    per: list[ScenarioProcesses] = []
    for key, label, fixture in shapes:
        names = pick_template_names(templates, fixture)
        if not names:
            continue
        ours = tuple(
            _run_workers("hyperdjango", fixture, names, n, seconds) for n in workers
        )
        theirs = tuple(
            _run_workers("jinja2", fixture, names, n, seconds) for n in workers
        )
        per.append(
            ScenarioProcesses(
                scenario=key,
                label=label,
                templates=len(names),
                hyperdjango=ProcessSeries("hyperdjango", workers, ours),
                jinja2=ProcessSeries("jinja2", workers, theirs),
            )
        )
    return ProcessComparison(workers=workers, per_scenario=tuple(per))
