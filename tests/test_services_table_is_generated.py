"""Gate: the services table in docs/running-services.md is the registry's.

What was wrong. ``scripts/gen_services_table.py`` renders the bundled-services
table from ``hyperdjango/services_registry.py`` and has a ``--check`` mode
that fails when the doc is stale — and nothing ran it. The table drifted: no
marketplace row, five descriptions that were no longer the registry's.

What this holds: the marked region of ``docs/running-services.md`` is exactly
what the generator renders from the registry now. Regenerate with
``uv run python scripts/gen_services_table.py --write``.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from gen_services_table import DOC_PATH, render_table, splice  # noqa: E402


def test_the_services_table_matches_the_registry() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    assert splice(doc, render_table()) == doc, (
        f"{DOC_PATH.relative_to(REPO_ROOT)} is out of date with the service "
        "registry — run: uv run python scripts/gen_services_table.py --write"
    )
