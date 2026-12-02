"""Validation gate: every declared setting is consumed (or explicitly waived).

A setting declared in SETTING_DEFINITIONS but read by no ``get_setting("NAME")``
call in hyperdjango/ is dead weight — it looks configurable but does nothing, the
exact "config that lies" class this codebase kept re-introducing.

This gate FAILS if a declared setting has no in-package reader AND is not in the
reviewed WAIVERS set below. WAIVERS documents WHY each currently-unconsumed
setting is acceptable (consumed off the hyperdjango/ path, or reserved) — so the
inert set is explicit and reviewed, and a NEWLY-orphaned setting can't slip in
silently. It also asserts the two setting registries stay congruent.
"""

import ast
import pathlib
import re
import sys
from pathlib import Path

from hyperdjango.conf import DEFAULTS, NATIVE_ENV_EXPORTS, SETTING_DEFINITIONS

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

_ROOT = pathlib.Path(__file__).resolve().parent.parent

# Declared-but-not-read-in-hyperdjango/ settings that are nonetheless legitimate.
# Each entry is (name -> reason). Reviewed; a new orphan NOT listed here fails.
WAIVERS = {
    # Consumed by the semantic_search example feature (not framework core).
    "EMBEDDINGS_API_KEY": "semantic_search example (embedding provider auth)",
    "EMBEDDINGS_API_URL": "semantic_search example (embedding provider URL)",
    "EMBEDDINGS_MODEL": "semantic_search example (embedding model id)",
    "EMBEDDINGS_VECTOR_DIM": "semantic_search example (vector dimension)",
    # Reserved: hot reload uses the native kqueue/inotify watcher; no poll mode.
    "HOT_RELOAD_POLL_INTERVAL_SECONDS": "reserved — native watcher has no poll fallback",
}


def _readers():
    rx = re.compile(r'get_setting\(\s*["\']([A-Z_][A-Z0-9_]*)["\']')
    out = set()
    for f in shipped((_ROOT / "hyperdjango"), "*.py"):
        out.update(m.group(1) for m in rx.finditer(f.read_text()))
    # The native server's knobs are read through the one settings→native
    # bridge, which walks this table with get_setting(name) — a consumer the
    # literal scan above cannot see.
    out |= {setting for _env, setting in NATIVE_ENV_EXPORTS}
    return out


def test_defaults_are_derived_from_the_definitions():
    """DEFAULTS is built from SETTING_DEFINITIONS, never a literal copy.

    It used to be a 320-entry dict literal beside the definitions, held equal
    only by comparing the two. The one declaration is the definition; this
    refuses a DEFAULTS assigned anything but a comprehension over
    SETTING_DEFINITIONS.
    """
    tree = ast.parse((_ROOT / "hyperdjango" / "conf.py").read_text())
    assigned = [
        node.value
        for node in tree.body
        if isinstance(node, (ast.Assign, ast.AnnAssign))
        and any(
            isinstance(t, ast.Name) and t.id == "DEFAULTS"
            for t in (node.targets if isinstance(node, ast.Assign) else [node.target])
        )
    ]
    assert len(assigned) == 1, f"DEFAULTS is assigned {len(assigned)} times"
    value = assigned[0]
    assert isinstance(value, ast.DictComp) and "SETTING_DEFINITIONS" in ast.unparse(
        value.generators[0].iter
    ), f"DEFAULTS is not derived from SETTING_DEFINITIONS: {ast.unparse(value)[:120]}"
    assert set(DEFAULTS) == set(SETTING_DEFINITIONS)


def test_no_dead_settings():
    readers = _readers()
    inert = {n for n in SETTING_DEFINITIONS if n not in readers}
    unexplained = sorted(inert - set(WAIVERS))
    assert not unexplained, (
        f"{len(unexplained)} declared setting(s) with no get_setting reader and no "
        "waiver — wire a consumer, delete the declaration, or add a reviewed WAIVERS "
        f"entry:\n  " + "\n  ".join(unexplained)
    )


def test_no_stale_waivers():
    # A waiver for a setting that now HAS a reader (or was deleted) is stale.
    readers = _readers()
    stale = sorted(n for n in WAIVERS if n not in SETTING_DEFINITIONS or n in readers)
    assert not stale, f"stale WAIVERS entries (now consumed or removed): {stale}"
