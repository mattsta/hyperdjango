"""Wrap module-level constant dict tables in ``frozendict(...)``.

The codemod behind ``tests/test_shared_tables_are_frozen.py``: that gate lists
every module-level dict table nothing writes, as ``path:line NAME``. This
rewrites each one in place — its value becomes ``frozendict(<value>)`` and a
``dict[K, V]`` annotation becomes ``frozendict[K, V]`` — using the AST to find
the assignment's exact span, so a multi-line literal or comprehension is
wrapped whole.

Usage:
    uv run python scripts/freeze_module_tables.py logs/findings.txt

where each line of the file is ``path:line NAME`` (the gate's own format).
Prints one line per table rewritten and exits non-zero naming any entry it
could not find.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


@dataclass(frozen=True, slots=True)
class Finding:
    path: Path
    line: int
    name: str


def parse_findings(text: str) -> list[Finding]:
    found: list[Finding] = []
    for raw in text.splitlines():
        entry = raw.strip()
        if not entry:
            continue
        location, _, name = entry.partition(" ")
        path, _, line = location.rpartition(":")
        found.append(Finding(ROOT / path, int(line), name.strip()))
    return found


def _offset(lines: list[str], line: int, col: int) -> int:
    """The character offset of (1-based ``line``, 0-based utf-8 ``col``)."""
    prefix = sum(len(text) for text in lines[: line - 1])
    head = lines[line - 1].encode("utf-8")[:col].decode("utf-8")
    return prefix + len(head)


def _target(tree: ast.Module, finding: Finding) -> ast.Assign | ast.AnnAssign | None:
    for node in tree.body:
        if node.lineno != finding.line:
            continue
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            if node.target.id == finding.name and node.value is not None:
                return node
        if isinstance(node, ast.Assign) and any(
            isinstance(t, ast.Name) and t.id == finding.name for t in node.targets
        ):
            return node
    return None


def freeze_file(path: Path, names: list[Finding]) -> list[str]:
    """Rewrite every finding of ``path``; returns what could not be found."""
    source = path.read_text(encoding="utf-8")
    lines = source.splitlines(keepends=True)
    tree = ast.parse(source)
    edits: list[tuple[int, int, str]] = []
    missing: list[str] = []
    for finding in names:
        node = _target(tree, finding)
        if node is None:
            missing.append(f"{path.relative_to(ROOT)}:{finding.line} {finding.name}")
            continue
        value = node.value
        start = _offset(lines, value.lineno, value.col_offset)
        end = _offset(lines, value.end_lineno, value.end_col_offset)
        edits.append((start, end, f"frozendict({source[start:end]})"))
        if isinstance(node, ast.AnnAssign):
            annotation = node.annotation
            a_start = _offset(lines, annotation.lineno, annotation.col_offset)
            a_end = _offset(lines, annotation.end_lineno, annotation.end_col_offset)
            text = source[a_start:a_end]
            if text.startswith("dict["):
                edits.append((a_start, a_end, "frozendict[" + text[len("dict[") :]))
            elif text == "dict":
                edits.append((a_start, a_end, "frozendict"))
    for start, end, replacement in sorted(edits, reverse=True):
        source = source[:start] + replacement + source[end:]
    path.write_text(source, encoding="utf-8")
    return missing


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print(__doc__)
        return 2
    findings = parse_findings(Path(argv[1]).read_text(encoding="utf-8"))
    by_path: dict[Path, list[Finding]] = {}
    for finding in findings:
        by_path.setdefault(finding.path, []).append(finding)
    missing: list[str] = []
    for path, names in sorted(by_path.items()):
        missing.extend(freeze_file(path, names))
        for finding in names:
            print(f"froze {path.relative_to(ROOT)}:{finding.line} {finding.name}")
    if missing:
        print("could not find:\n  " + "\n  ".join(missing))
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
