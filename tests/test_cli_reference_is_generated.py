"""Gate: docs/cli.md's command reference is the parser's and the registry's.

What was wrong. docs/cli.md's overview table of ``hyper`` verbs was a hand
copy of the argparse tree and the platform command groups, and the job
engine's own module docstrings listed its verbs by hand: one named a
``metrics`` verb that was never registered and left out ``stats``, ``web``,
``ws`` and ``version``.

What this holds: the overview table and the per-group command lists in
docs/cli.md are exactly what ``scripts/gen_cli_reference.py`` renders from
:func:`hyperdjango.cli.build_parser` and the ``@command`` registry now.
Regenerate with ``uv run python scripts/gen_cli_reference.py --write``.
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _generated_block import GeneratedBlock  # noqa: E402
from gen_cli_reference import BLOCKS  # noqa: E402


@pytest.mark.parametrize("block", BLOCKS, ids=lambda b: f"{b.where}:{b.name}")
def test_the_region_is_what_the_code_renders(block: GeneratedBlock) -> None:
    assert block.is_current(), (
        f"{block.where}: the generated {block.name} region is out of date "
        f"with the code — run: {block.regenerate}"
    )
