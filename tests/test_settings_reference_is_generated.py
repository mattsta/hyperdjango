"""Gate: docs/settings.md lists every registered setting, and only those.

What was wrong. The settings page called itself the complete reference and
was hand-kept: a hundred registered settings had no entry (the scrape token,
the TCP keepalive knobs, every organization and change-feed setting), eight of
them were in no doc at all, and ``API_KEY`` -- retired from the registry --
was still documented as a setting that "must be set explicitly in production".

What this holds:

* the marked region of ``docs/settings.md`` is exactly what
  ``scripts/gen_settings_reference.py`` renders from
  ``hyperdjango.conf.SETTING_DEFINITIONS`` now -- so a registered setting
  without a row, or a row for a setting that is gone, fails here;
* every hand-written ``### NAME`` section above it names a registered setting,
  so prose for a retired setting cannot outlive it.

Regenerate with ``uv run python scripts/gen_settings_reference.py --write``.
"""

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from gen_settings_reference import (  # noqa: E402
    BEGIN,
    DOC_PATH,
    render_reference,
    splice,
)

from hyperdjango import conf  # noqa: E402

# A hand-written setting section: "### NAME" with an upper-case identifier.
_SECTION_HEADING = re.compile(r"^### `?([A-Z][A-Z0-9_]+)`?\s*$", re.MULTILINE)


def test_the_settings_reference_matches_the_registry() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    assert splice(doc, render_reference()) == doc, (
        f"{DOC_PATH.relative_to(REPO_ROOT)} is out of date with the settings "
        "registry — run: uv run python scripts/gen_settings_reference.py --write"
    )


def test_every_hand_written_setting_section_is_registered() -> None:
    doc = DOC_PATH.read_text(encoding="utf-8")
    hand_written = doc[: doc.index(BEGIN)]
    render_reference()  # loads the platform modules that register settings
    retired = sorted(
        name
        for name in _SECTION_HEADING.findall(hand_written)
        if name not in conf.SETTING_DEFINITIONS
    )
    assert not retired, (
        f"{DOC_PATH.relative_to(REPO_ROOT)} documents settings the registry "
        f"does not declare: {', '.join(retired)} — delete their sections"
    )
