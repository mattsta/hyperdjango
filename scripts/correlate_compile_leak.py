"""
Which construct do the leaking templates have that the clean ones don't?

When the synthetic ladder is clean but real templates still retain memory, the
responsible construct is one the ladder does not cover. Rather than guess at
it, this splits the corpus into leaking and clean sets and reports, for every
tag and filter appearing in either, how strongly it associates with leaking.

A construct present in most leakers and absent from most clean templates is the
suspect; one spread evenly across both is noise.

Usage:
    uv run --no-sync python scripts/correlate_compile_leak.py
"""

import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _template_alloc_reset,
    _template_alloc_stats,
    _template_compile,
)

CORPUS = (
    Path(__file__).resolve().parent.parent
    / "benchmarks"
    / "chat_templates"
    / "templates_top"
)

# Leading keyword of a {% %} tag, and the name after a `|` filter pipe.
TAG_RE = re.compile(r"\{%-?\s*(\w+)")
FILTER_RE = re.compile(r"\|\s*(\w+)")
TEST_RE = re.compile(r"\bis\s+(?:not\s+)?(\w+)")


@dataclass(slots=True, frozen=True)
class Association:
    """How lopsidedly one construct falls on the leaking side."""

    name: str
    in_leaking: int
    in_clean: int
    leaking_total: int
    clean_total: int

    @property
    def score(self) -> float:
        """Presence rate among leakers minus presence rate among clean ones."""
        leak_rate = self.in_leaking / self.leaking_total if self.leaking_total else 0.0
        clean_rate = self.in_clean / self.clean_total if self.clean_total else 0.0
        return leak_rate - clean_rate


def drift(source: str, repeats: int = 25) -> float:
    for _ in range(3):
        settle = _template_compile(source, "<correlate>")
        del settle
    _template_alloc_reset()
    _a, _f, _ab, _fb, before, _p = _template_alloc_stats()
    for _ in range(repeats):
        capsule = _template_compile(source, "<correlate>")
        del capsule
    _a2, _f2, _ab2, _fb2, after, _p2 = _template_alloc_stats()
    return (after - before) / repeats


def constructs(source: str) -> set[str]:
    found = {f"tag:{m}" for m in TAG_RE.findall(source)}
    found |= {f"filter:{m}" for m in FILTER_RE.findall(source)}
    found |= {f"test:{m}" for m in TEST_RE.findall(source)}
    return found


def main() -> int:
    paths = sorted(CORPUS.glob("*.jinja"))
    if not paths:
        print(f"No templates in {CORPUS}")
        return 1

    leaking: list[tuple[Path, float]] = []
    clean: list[Path] = []
    for path in paths:
        source = path.read_text(encoding="utf-8")
        if drift(source) > 0:
            leaking.append((path, drift(source)))
        else:
            clean.append(path)

    print(f"{len(leaking)} leaking / {len(paths)} templates\n")
    if not leaking:
        print("nothing to correlate")
        return 0
    if not clean:
        print("every template leaks — no clean set to contrast against")

    leak_counts: Counter[str] = Counter()
    for path, _ in leaking:
        leak_counts.update(constructs(path.read_text(encoding="utf-8")))
    clean_counts: Counter[str] = Counter()
    for path in clean:
        clean_counts.update(constructs(path.read_text(encoding="utf-8")))

    names = set(leak_counts) | set(clean_counts)
    assocs = [
        Association(n, leak_counts[n], clean_counts[n], len(leaking), len(clean))
        for n in names
    ]
    assocs.sort(key=lambda a: -a.score)

    print(f"{'construct':<24}{'in leaking':>12}{'in clean':>10}{'score':>8}")
    for a in assocs[:15]:
        if a.score <= 0:
            break
        print(
            f"{a.name:<24}{a.in_leaking:>7}/{len(leaking):<4}"
            f"{a.in_clean:>5}/{len(clean):<4}{a.score:>8.2f}"
        )

    smallest = min(leaking, key=lambda pair: len(pair[0].read_text(encoding="utf-8")))
    print(
        f"\nsmallest leaking template: {smallest[0].name} "
        f"({len(smallest[0].read_text(encoding='utf-8'))} bytes, "
        f"{smallest[1]:.0f} bytes/compile)"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
