"""Names for the global resources a test run creates — databases and scratch
directories — so that two runs on one machine never touch each other's state.

A test that spells a global name itself (``hyperdjango_introspect_test``, or a
fixed directory under ``.test_scratch/``) is fine alone and destructive in
company: two runner instances, or a full run overlapping a single file a
developer is re-running, drop each other's database and delete each other's
files mid-flight. The failure lands in whichever run happened to be reading at
the time, which is never the one that caused it.

A name a test mints carries the creating process id as its last segment, and
``--prune-dbs`` keys on that pid to reclaim orphans without disturbing a live
run elsewhere. This module is that discipline as an API, so a test needing a
resource of its own gets a name from the same scheme rather than inventing one:

- :func:`unique_db_name` mints a database name that MATCHES
  :data:`TEST_DB_NAME_RE`, so anything a crashed test leaves behind is reclaimed
  by the tool that already exists rather than needing a second mechanism.
- :func:`scratch_dir` mints a per-process directory under ``.test_scratch/``.

The databases the runner hands out are leased slots (``hd_slot_<tag>_<n>``,
see ``dbslots``): reset and reused across runs, never dropped, and deliberately
OUTSIDE the prunable pattern. The pattern covers what is left to reclaim:

- ``hd_x_{stem}_{pid}`` — a database a TEST created for itself, minted by
  :func:`unique_db_name`.
- ``hd_run_{pid}``, ``hd_t{index}_{pid}``, ``hd_e2e_{app}_{pid}`` — the shapes
  runners made per run before slots, still reclaimed wherever one was left.

Inside the run database files are separated by SCHEMA rather than by database,
which is why those names live here too. A schema costs a few catalogue rows; a
database costs a copy of the entire template catalogue — some three hundred
files on PostgreSQL 18 — so a run that mints one per file is by a wide margin
the largest thing the suite does to the filesystem. Schema names carry no pid
because the database holding them is leased by one run at a time and reset
between runs, so two runs never share one.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Final

from hyperdjango.immortal_compat import immortal

#: Every test database carries its creator's pid as the last segment. The
#: pruner captures that pid; a name that does not match is not ours to drop.
TEST_DB_NAME_RE: Final[re.Pattern[str]] = immortal(
    re.compile(r"^hd_(?:run|t\d+|e2e_[a-z0-9_]+|x_[a-z0-9_]+)_(\d+)\Z")
)

#: Longest PostgreSQL identifier, in bytes. A name over it is truncated by the
#: server rather than refused, which silently collapses two distinct names onto
#: one — so every minted name is trimmed to fit here, keeping the part that
#: makes it unique.
MAX_IDENT: Final[int] = 63

#: Directory holding on-disk fixtures a test generates. Gitignored; per-process
#: subdirectories live under it.
SCRATCH_ROOT: Final[Path] = Path(__file__).resolve().parents[2] / ".test_scratch"

#: The environment variable that names the directory ``hyper-test`` discovers
#: script tests in, instead of the repository's ``scripts/``. A test that drives
#: a nested run over stub files writes them under :func:`stub_scripts_dir` and
#: points this at it — never into ``scripts/``, where every tree-scanning gate
#: running beside it would read them.
SCRIPTS_DIR_ENV: Final[str] = "HYPER_TEST_SCRIPTS_DIR"

#: A per-process scratch directory, ``{stem}_{pid}`` — the filesystem
#: counterpart of the database pattern, and read by the same reclaimer.
_SCRATCH_DIR_RE: Final[re.Pattern[str]] = immortal(re.compile(r"^[a-z0-9_]+_(\d+)\Z"))

_DISALLOWED = immortal(re.compile(r"[^a-z0-9_]+"))


def normalize_stem(stem: str) -> str:
    """Reduce a caller's label to the character class the name pattern allows.

    Anything outside ``[a-z0-9_]`` becomes an underscore, so a stem taken from a
    module path or an app spec is usable without the caller sanitizing it.
    """
    cleaned = _DISALLOWED.sub("_", stem.strip().lower()).strip("_")
    if not cleaned:
        raise ValueError(f"stem {stem!r} has no usable characters")
    return cleaned


def runner_schema_name(index: int) -> str:
    """Name a per-file SCHEMA inside the run's database.

    The index counts every target the run assigns, schema or database, in file
    order, so two files of one run never share a schema name.
    """
    return f"t{index}"


def e2e_schema_name(app_tag: str) -> str:
    """Name the SCHEMA for one isolated end-to-end group.

    Group tags come from file names, so the obvious ``e2e_<tag>`` can exceed
    PostgreSQL's identifier limit — which truncates silently, letting two
    long-named groups collapse onto ONE schema and re-create the DDL races this
    isolation exists to remove. The tag is trimmed keeping its TAIL, the
    distinctive half of ``test_e2e_<something>``.
    """
    tag = normalize_stem(app_tag).removeprefix("test_")
    budget = MAX_IDENT - len("e2e_")
    if len(tag) > budget:
        tag = tag[-budget:]
    return f"e2e_{tag}"


def unique_db_name(stem: str) -> str:
    """Mint a database name private to THIS process, for a test that needs one.

    Use it wherever a test creates a database of its own — a fixture that runs
    ``createdb``/``dropdb`` around itself, a driver test that wants a schema no
    other file touches. The name carries this process's pid, so a concurrent run
    of the same test operates on a different database, and ``--prune-dbs``
    reclaims it if the process dies before dropping it.
    """
    name = f"hd_x_{normalize_stem(stem)}_{os.getpid()}"
    if TEST_DB_NAME_RE.match(name) is None:
        raise ValueError(f"minted name {name!r} is outside the prunable pattern")
    return name


def scratch_dir(stem: str) -> Path:
    """Path to a scratch directory private to THIS process.

    Returns the path without creating it — callers decide whether to wipe and
    recreate — so it is safe to evaluate at module scope. A generated app module
    imported by a subprocess should take its module name from ``.name`` of the
    returned path, so the directory and the import name stay in step.
    """
    return SCRATCH_ROOT / f"{normalize_stem(stem)}_{os.getpid()}"


def stub_scripts_dir(stem: str) -> Path:
    """The discovery root for stub test files a nested run is driven over.

    A ``scripts`` directory inside this process's :func:`scratch_dir`, so the
    stubs are reclaimed with it. Returned without creating it. A nested runner
    discovers the stubs when :data:`SCRIPTS_DIR_ENV` names this path; a stub
    that imports helpers from the repository's ``scripts/`` puts that directory
    on ``sys.path`` itself, because a script's own directory is what Python
    puts there.
    """
    return scratch_dir(stem) / "scripts"


def scratch_owner_pid(name: str) -> int | None:
    """Return the pid a scratch directory name carries, or None if it has none.

    The counterpart to :data:`TEST_DB_NAME_RE` for the filesystem: it lets the
    reclaimer decide whether a directory belongs to a run that is still going.
    A directory from before this scheme (no pid segment) answers None and is
    left alone.
    """
    match = _SCRATCH_DIR_RE.match(name)
    return int(match.group(1)) if match else None
