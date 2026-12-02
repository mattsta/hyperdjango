"""Retire superseded runs of a suite into the diagnostics quarantine.

Iterating on a benchmark archives a run each time, and every one of them is
kept — the history is non-destructive on purpose, because a number nobody can
go back and check is not evidence. The cost lands on the reader: a run picker
holding seven entries with the same label, six of which were measured by code
that no longer exists, presents development iterations as if they were results.

The stale entries also carry stale WORDING. A column renamed after a run was
archived still reads the old way in that run, so a page showing the history
shows both names and the reader cannot tell which is current.

This retires them the way the system already handles a run that should not be
charted: it moves them into `diagnostics/`, which the dashboard, the index and
the merge-target lookup all skip. Nothing is deleted — the files stay on disk
with their measurements intact, and a run can be brought back by moving it the
other way.

    uv run python -m benchmarks.core.prune --suite templates --keep 1
    uv run python -m benchmarks.core.prune --suite templates --keep 1 --dry-run
"""

from __future__ import annotations

import argparse
import json
import pathlib

from benchmarks.core.results import (
    DIAGNOSTICS_DIR,
    HISTORY_DIR,
    read_index,
    write_index,
)


def _diag_index(outdir: str) -> tuple[pathlib.Path, list[dict]]:
    path = pathlib.Path(outdir) / DIAGNOSTICS_DIR
    path.mkdir(parents=True, exist_ok=True)
    idx = path / "index.json"
    if not idx.exists():
        return path, []
    try:
        rows = json.loads(idx.read_text())
        return path, rows if isinstance(rows, list) else []
    except Exception:  # noqa: BLE001 - an unreadable index is an empty one
        return path, []


def retire(outdir: str, suite: str, keep: int, dry_run: bool) -> int:
    """Move all but the newest `keep` runs whose ONLY suite is `suite`.

    A record carrying more than one suite is never touched: retiring it would
    take an HTTP or WebSocket measurement out of the history as collateral for
    tidying a template iteration.
    """
    index = read_index(outdir)

    def suites_of(row: dict) -> list[str]:
        """The suite keys a row covers.

        An index row records them as a LIST; a full entry keeps the suites
        themselves in a dict. Reading both means this works against a row
        whichever shape it was archived in.
        """
        value = row.get("suites")
        if isinstance(value, dict):
            return sorted(value.keys())
        if isinstance(value, list):
            return sorted(str(v) for v in value)
        return []

    single = [row for row in index if suites_of(row) == [suite]]

    retiring = single[:-keep] if keep > 0 else single
    if not retiring:
        print(f"nothing to retire: {len(single)} '{suite}'-only run(s), keeping {keep}")
        return 0

    hist = pathlib.Path(outdir) / HISTORY_DIR
    diag_dir, diag_rows = _diag_index(outdir)
    retired_ids = {row["id"] for row in retiring}

    for row in retiring:
        src = hist / f"{row['id']}.json"
        print(f"  retire {row['id']}  {row.get('label', '')}")
        if dry_run:
            continue
        if src.exists():
            src.rename(diag_dir / src.name)
        diag_rows.append(row)

    if dry_run:
        print(f"\n--dry-run: {len(retiring)} run(s) would move to {DIAGNOSTICS_DIR}/")
        return 0

    write_index(outdir, [r for r in index if r["id"] not in retired_ids])
    (diag_dir / "index.json").write_text(json.dumps(diag_rows, indent=2))
    print(
        f"\n{len(retiring)} run(s) moved to {DIAGNOSTICS_DIR}/ — files kept, "
        f"hidden from the dashboard"
    )
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--suite", required=True)
    parser.add_argument(
        "--keep",
        type=int,
        default=1,
        help="newest N runs of this suite to leave in history",
    )
    parser.add_argument("--outdir", default="benchmarks/out")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()
    return retire(args.outdir, args.suite, args.keep, args.dry_run)


if __name__ == "__main__":
    raise SystemExit(main())
