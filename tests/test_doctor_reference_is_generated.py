"""Gate: docs/doctor.md lists every registered doctor check.

What was wrong. Most of the checks a plain ``hyper doctor`` runs were named in
no doc, and the nav pointed at a ``checks.md`` for a checks framework that no
longer exists. Each result carries a hint, but an operator could not see what
a check reads, or what its WARN/FAIL means, before one fired.

What this holds: the marked region of ``docs/doctor.md`` is exactly what
``scripts/gen_doctor_reference.py`` renders from the check registry
(``hyperdjango.doctor.list_checks``, the listing ``hyper doctor --list``
prints) -- a check added, renamed, removed or re-described without
regenerating fails here.

Regenerate with ``uv run python scripts/gen_doctor_reference.py --write``.
"""

import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from gen_doctor_reference import DOC_PATH, render_reference, splice  # noqa: E402


def test_the_doctor_reference_matches_the_registry() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    assert splice(doc, render_reference()) == doc, (
        f"{DOC_PATH.relative_to(REPO_ROOT)} is out of date with the doctor check "
        "registry — run: uv run python scripts/gen_doctor_reference.py --write"
    )
