"""Who calls a leaf symbol in a macOS `sample` call tree, aggregated by caller chain.

`sample`'s "Sort by top of stack" table says WHERE the samples land (writev,
__psynch_mutexwait, getpeername …) but not who asked. This walks the indented
call tree, finds every node whose symbol matches LEAF and that has no children
(the samples that ended there), and sums them by their nearest DEPTH callers.

    uv run python scripts/sample_callers.py logs/profiles/reactor-c256.sample.txt \\
        __psynch_mutexwait --depth 6

Prints the heaviest chains first, innermost caller at the right.
"""

import argparse
import re
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

_NODE = re.compile(r"^(?P<prefix>[ +!:|]*)(?P<count>\d+) (?P<symbol>\S+)")


@dataclass(slots=True)
class Node:
    depth: int
    count: int
    symbol: str
    detail: str


def _parse(text: str) -> list[Node]:
    nodes: list[Node] = []
    in_tree = False
    for line in text.splitlines():
        if line.startswith("Call graph:"):
            in_tree = True
            continue
        if in_tree and line.startswith("Total number in stack"):
            break
        if not in_tree:
            continue
        match = _NODE.match(line)
        if match is None:
            continue
        nodes.append(
            Node(
                depth=len(match["prefix"]),
                count=int(match["count"]),
                symbol=match["symbol"],
                detail=line[match.end() :].strip(),
            )
        )
    return nodes


def _short(node: Node) -> str:
    # Keep the Zig source line when the frame carries one: `server.zig:5285`.
    source = node.detail.rsplit("  ", 1)[-1] if ".zig:" in node.detail else ""
    return f"{node.symbol}{' ' + source if source else ''}"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("sample_file", type=Path)
    parser.add_argument("leaf")
    parser.add_argument("--depth", type=int, default=5)
    parser.add_argument("--top", type=int, default=15)
    args = parser.parse_args()

    nodes = _parse(args.sample_file.read_text())
    chains: Counter[tuple[str, ...]] = Counter()
    stack: list[Node] = []
    for index, node in enumerate(nodes):
        while stack and stack[-1].depth >= node.depth:
            stack.pop()
        is_leaf = index + 1 == len(nodes) or nodes[index + 1].depth <= node.depth
        if is_leaf and args.leaf in node.symbol:
            callers = tuple(_short(frame) for frame in stack[-args.depth :])
            chains[callers] += node.count
        stack.append(node)

    total = sum(chains.values())
    print(f"{args.leaf}: {total} samples in {len(chains)} chains")
    for chain, count in chains.most_common(args.top):
        print(f"{count:>7}  {' > '.join(chain)}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
