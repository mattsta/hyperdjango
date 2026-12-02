"""Gate: the job engine's pages carry the code's lists, not hand copies.

What was wrong. The deployment guide listed the tables an operator's database
role must be able to write by hand -- eighteen of the engine's tables, none of
the asset, log or stored-result tables added after it was written -- so a
role granted from the page could not run the monitor's retention. The ``jobs`` doctor checks were listed
by hand in four places, each incomplete: the module docstring, ``hyper jobs
doctor --help`` and its copy in ADMIN_TOOLS.md (fifteen of the registered
checks), and the troubleshooting table (seven missing).

What this holds: every marked region ``scripts/gen_jobs_doc_references.py``
declares is exactly what it renders from the code now. Regenerate with
``uv run python scripts/gen_jobs_doc_references.py --write``.
"""

import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _generated_block import GeneratedBlock  # noqa: E402
from gen_jobs_doc_references import BLOCKS  # noqa: E402


@pytest.mark.parametrize("block", BLOCKS, ids=lambda b: f"{b.where}:{b.name}")
def test_the_region_is_what_the_code_renders(block: GeneratedBlock) -> None:
    assert block.is_current(), (
        f"{block.where}: the generated {block.name} region is out of date "
        f"with the code — run: {block.regenerate}"
    )
