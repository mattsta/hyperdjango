"""``hyper jobs assets ...``: the asset catalog and its verbs from the command line.

    hyper jobs assets list [--group G] [--stale] [--unfresh] [--json]
    hyper jobs assets show KEY [--json]
    hyper jobs assets lineage KEY [--no-upstream] [--no-downstream] [--json]
    hyper jobs assets history KEY [--partition P] [--limit N] [--json]
    hyper jobs assets partitions KEY [--offset N] [--limit N] [--json]
    hyper jobs assets checks KEY [--check NAME] [--limit N] [--json]
    hyper jobs assets materialize KEY... [--partition P] [--json]
    hyper jobs assets backfill KEY... [--start ISO --end ISO | --partition P ...]
                                      [--max-active-runs N] [--missing-only | --stale-only]
    hyper jobs assets observe KEY [--partition P] [--data-version V] [--metadata JSON]
    hyper jobs assets add-partitions NAME KEY...
    hyper jobs assets freshness [--key KEY] [--limit N] [--json]

Each reads or acts through the admin API (``AdminAPI``, the verbs the front's
``/api/assets`` routes run), so a key, a partition or a selection is refused
here by the same rule, by name. ``--json`` prints each record's JSON form
(the catalog's ``to_json()``); ``history`` and ``show`` print, below the
events table, each event's value (an inline one cut at :data:`VALUE_CHARS`,
a stored one as its row and the route reading it back) and the upstream
versions it read, each with the materialization its value came from.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Annotated, Final

from hyperdjango.audit import CLI_ACTOR
from hyperdjango.commands import (
    Argument,
    JsonFlag,
    Option,
    command,
    command_group,
    echo,
    echo_json,
)
from hyperdjango.limits import PageLimit, PageOffset
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.termout import fail, print_success, print_table, print_warning
from hyperdjango.types import JSONValue

from .asset_catalog import AssetEventView, EventInputView
from .asset_partitions import PartitionKeyRefused
from .asset_runs import MaterializationRefused
from .asset_store import AssetGraphRefused, AssetNotDeclared
from .cli import _instant, get_api
from .commandline import GROUP, JobsOptions

command_group(
    f"{GROUP} assets",
    help="Assets: the catalog, lineage, materialize, backfill, checks, observe",
)

#: An asset's key, its identity on every surface.
AssetKey = Annotated[str, Argument("The asset's key (@asset)")]
#: One or more asset keys: a selection.
AssetKeys = Annotated[tuple[str, ...], Argument("One or more asset keys")]

#: The longest inline value a table view prints (``--json`` prints it whole).
VALUE_CHARS: Final = 160

#: What a verb refuses by name: printed as the command's failure.
_REFUSED = (
    AssetNotDeclared,
    AssetGraphRefused,
    MaterializationRefused,
    PartitionKeyRefused,
    ValueError,
    LookupError,
)


def _json(value: JSONValue) -> None:
    echo_json(value)


def _when(value: str | None) -> str:
    return "-" if value is None else value[:19]


def _value_line(event: AssetEventView) -> str | None:
    """The event's value as the catalog keeps it: an inline one as its JSON
    (cut at :data:`VALUE_CHARS`; ``--json`` has it whole), a stored one as
    its row (store, path, size, SHA-256) and where it reads back; None when
    it carries none."""
    if event.value_stored:
        return "; ".join(
            f"stored in {s['store']} at {s['path']} ({s['size_bytes']} bytes, "
            f"sha256 {str(s['sha256'])[:12]}), read it at {event.value_url}"
            for s in event.value_stored
        )
    if event.value is None:
        return None
    text = fast_json_dumps(event.value).decode()
    if len(text) > VALUE_CHARS:
        return text[: VALUE_CHARS - 1] + "…"
    return text


def _input_line(read: EventInputView) -> str:
    """One upstream version the event read, as the asset page shows it: the
    upstream and partition, its event then, and the materialization its
    value came from."""
    part = (
        "[all]"
        if read.all_partitions
        else ("" if read.upstream_partition is None else f"[{read.upstream_partition}]")
    )
    seen = "" if read.upstream_event_id is None else f" @ {read.upstream_event_id}"
    value = "" if read.value_event_id is None else f", value from {read.value_event_id}"
    return f"{read.upstream_key}{part}{seen}{value}"


def _print_values(events: Sequence[AssetEventView]) -> None:
    """Each event's value and the upstream versions it read (with each
    value's lineage), below the events table: what ``--json`` carries as
    ``value`` / ``value_stored`` / ``inputs``."""
    shown = [e for e in events if e.value is not None or e.inputs]
    if not shown:
        return
    echo("Values and inputs:")
    for event in shown:
        echo(f"  event {event.id}:")
        value = _value_line(event)
        if value is not None:
            echo(f"    value: {value}")
        for read in event.inputs:
            echo(f"    read: {_input_line(read)}")


@command(name=f"{GROUP} assets list")
async def assets_list(
    options: JobsOptions,
    group: Annotated[str | None, Option("Only this group's assets")] = None,
    stale: Annotated[bool, Option("Only the stale assets")] = False,
    unfresh: Annotated[
        bool, Option("Only the assets past their freshness policy's max lag")
    ] = False,
    output_json: JsonFlag = False,
) -> None:
    """List the declared assets: partitions, last materialization, freshness,
    staleness and check status"""
    database, api = await get_api(options)
    try:
        summaries = await api.list_assets(
            group=group, stale_only=stale, unfresh_only=unfresh
        )
    finally:
        await database.disconnect()
    if output_json:
        _json([s.to_json() for s in summaries])
        return
    if not summaries:
        print_warning("No assets declared" if not (stale or unfresh) else "None")
        return
    print_table(
        [
            "Key",
            "Kind",
            "Partitions",
            "Materialized",
            "Last",
            "Fresh",
            "Stale",
            "Checks",
        ],
        [
            [
                s.key,
                "external" if s.external else "asset",
                s.partitions or "-",
                f"{s.partitions_materialized}/{s.partitions_total}",
                _when(
                    None
                    if s.last_materialized_at is None
                    else s.last_materialized_at.isoformat()
                ),
                "-"
                if s.freshness is None
                else ("yes" if s.freshness.fresh else "LATE"),
                "STALE" if s.stale else "-",
                f"{s.checks_failed} failed" if s.checks_failed else "-",
            ]
            for s in summaries
        ],
    )


@command(name=f"{GROUP} assets show")
async def assets_show(
    options: JobsOptions, key: AssetKey, output_json: JsonFlag = False
) -> None:
    """Show one asset: lineage, checks, newest events, and why automation did
    or did not run it"""
    database, api = await get_api(options)
    problem: str | None = None
    try:
        detail = await api.asset_detail(key)
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json(detail.to_json())
        return
    s = detail.summary
    echo(f"Asset {s.key}{' (external)' if s.external else ''}")
    for label, value in (
        ("group", s.group),
        ("description", s.description),
        ("queue", s.queue),
        ("code version", s.code_version),
        ("partitions", s.partitions),
        ("automation", s.automation),
    ):
        if value is not None:
            echo(f"  {label}: {value}")
    echo(
        f"  materialized: {s.partitions_materialized}/{s.partitions_total} partition(s)"
    )
    if s.freshness is not None:
        echo(
            f"  freshness: max lag {s.freshness.max_lag_seconds}s, due "
            f"{s.freshness.due_at.isoformat()} ({'fresh' if s.freshness.fresh else 'LATE'})"
        )
    if s.stale:
        echo(f"  STALE: {'; '.join(s.stale_causes)}")
    echo(f"  upstream: {', '.join(detail.lineage.upstream) or '-'}")
    echo(f"  downstream: {', '.join(detail.lineage.downstream) or '-'}")
    if detail.checks:
        echo("Checks:")
        for check in detail.checks:
            verdict = (
                "never ran"
                if check.last_passed is None
                else ("passed" if check.last_passed else "FAILED")
            )
            echo(f"  {check.name}{' (blocking)' if check.blocking else ''}: {verdict}")
    if detail.events:
        echo("Newest events:")
        print_table(
            ["ID", "Kind", "Partition", "Data version", "Checks", "Run", "At"],
            [
                [
                    str(e.id),
                    e.kind,
                    e.partition or "-",
                    e.data_version or "-",
                    e.check_status,
                    "-" if e.dag_run_id is None else str(e.dag_run_id),
                    e.recorded_at.isoformat()[:19],
                ]
                for e in detail.events
            ],
        )
        _print_values(detail.events)
    if detail.decisions:
        echo("Automation (why it did / didn't run):")
        for d in detail.decisions:
            run = "" if d.dag_run_id is None else f" -> run {d.dag_run_id}"
            part = "" if d.partition is None else f" [{d.partition}]"
            echo(
                f"  {d.decided_at.isoformat()[:19]} {d.condition}{part}: "
                f"{'fired' if d.fired else 'held'} -- {d.reason}{run}"
            )


@command(name=f"{GROUP} assets lineage")
async def assets_lineage(
    options: JobsOptions,
    key: AssetKey,
    upstream: Annotated[bool, Option("Walk up the graph")] = True,
    downstream: Annotated[bool, Option("Walk down the graph")] = True,
    output_json: JsonFlag = False,
) -> None:
    """Show an asset's lineage: the assets it reads, and those that read it"""
    database, api = await get_api(options)
    problem: str | None = None
    try:
        found = await api.asset_lineage(key, upstream=upstream, downstream=downstream)
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json(found.to_json())
        return
    if upstream:
        echo(f"upstream of {key}: {', '.join(found.upstream) or '-'}")
    if downstream:
        echo(f"downstream of {key}: {', '.join(found.downstream) or '-'}")
    for edge in found.edges:
        offset = f" {edge.offset:+d}" if edge.offset else ""
        echo(f"  {edge.upstream} -> {edge.downstream} ({edge.mapping}{offset})")


@command(name=f"{GROUP} assets history")
async def assets_history(
    options: JobsOptions,
    key: AssetKey,
    partition: Annotated[str | None, Option("Only this partition's events")] = None,
    limit: Annotated[PageLimit, Option("Max events", short="l")] = 50,
    cursor: Annotated[
        str | None, Option("Continue from the next_cursor a page printed")
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """List an asset's materializations and observations, newest first"""
    database, api = await get_api(options)
    try:
        page = await api.asset_events(
            key, partition=partition, cursor=cursor, limit=limit
        )
    finally:
        await database.disconnect()
    if output_json:
        _json(page.to_json())
        return
    events = page.results
    if not events:
        print_warning(f"No events of asset {key}")
        return
    print_table(
        ["ID", "Kind", "Partition", "Data version", "Code", "Checks", "Job", "At"],
        [
            [
                str(e.id),
                e.kind,
                e.partition or "-",
                e.data_version or "-",
                e.code_version or "-",
                e.check_status,
                "-" if e.job_id is None else str(e.job_id),
                e.recorded_at.isoformat()[:19],
            ]
            for e in events
        ],
    )
    _print_values(events)
    if page.next_cursor is not None:
        echo(f"-- next page: --cursor {page.next_cursor}")


@command(name=f"{GROUP} assets partitions")
async def assets_partitions(
    options: JobsOptions,
    key: AssetKey,
    offset: Annotated[PageOffset, Option("Partitions to skip, newest first")] = 0,
    limit: Annotated[PageLimit, Option("Max partitions", short="l")] = 100,
    output_json: JsonFlag = False,
) -> None:
    """List one page of an asset's partitions (newest first) with each one's
    status: missing, materialized, stale, check_failed, check_pending,
    materializing"""
    database, api = await get_api(options)
    problem: str | None = None
    try:
        page = await api.asset_partitions(key, offset=offset, limit=limit)
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json(page.to_json())
        return
    echo(
        f"{key}: {page.total} partition(s); this page: "
        + ", ".join(f"{n} {status}" for status, n in sorted(page.counts.items()))
    )
    print_table(
        ["Partition", "Status", "Last materialized", "Data version", "Count"],
        [
            [
                p.key or "(unpartitioned)",
                p.status,
                "-"
                if p.last_materialized_at is None
                else p.last_materialized_at.isoformat()[:19],
                p.data_version or "-",
                str(p.materializations),
            ]
            for p in page.partitions
        ],
    )


@command(name=f"{GROUP} assets checks")
async def assets_checks(
    options: JobsOptions,
    key: AssetKey,
    check: Annotated[str | None, Option("Only this check's answers")] = None,
    limit: Annotated[PageLimit, Option("Max answers", short="l")] = 50,
    output_json: JsonFlag = False,
) -> None:
    """List an asset's check answers, newest first"""
    database, api = await get_api(options)
    try:
        results = await api.asset_check_results(key, check=check, limit=limit)
    finally:
        await database.disconnect()
    if output_json:
        _json([r.to_json() for r in results])
        return
    if not results:
        print_warning(f"No check answers for asset {key}")
        return
    print_table(
        ["Check", "Event", "Partition", "Passed", "Blocking", "Severity", "At"],
        [
            [
                r.check_name,
                str(r.event_id),
                r.partition or "-",
                "yes" if r.passed else "NO",
                "yes" if r.blocking else "-",
                r.severity,
                r.recorded_at.isoformat()[:19],
            ]
            for r in results
        ],
    )


@command(name=f"{GROUP} assets materialize")
async def assets_materialize(
    options: JobsOptions,
    keys: AssetKeys,
    partition: Annotated[
        str | None, Option("The asset partition (required for a partitioned selection)")
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Materialize a selection of assets (and their checks) in one run

    Examples:
        hyper jobs assets materialize orders_daily --partition 2026-11-01
        hyper jobs assets materialize raw_orders orders_daily --partition 2026-11-01
    """
    database, api = await get_api(options)
    problem: str | None = None
    try:
        outcome = await api.materialize_assets(keys, partition=partition)
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json(outcome)
        return
    print_success(f"✓ materialization run {outcome['dag_id']} started")


@command(name=f"{GROUP} assets backfill")
async def assets_backfill(
    options: JobsOptions,
    keys: AssetKeys,
    start: Annotated[
        str | None,
        Option("The first window's start to include, ISO 8601 with an offset"),
    ] = None,
    end: Annotated[
        str | None,
        Option("The last window's start to include, ISO 8601 with an offset"),
    ] = None,
    partition: Annotated[
        tuple[str, ...], Option("A partition to materialize (repeat for several)")
    ] = (),
    max_active_runs: Annotated[
        int, Option("How many of the backfill's runs may be live at once", ge=1)
    ] = 1,
    missing_only: Annotated[bool, Option("Only partitions never materialized")] = False,
    stale_only: Annotated[bool, Option("Only partitions missing or stale")] = False,
    output_json: JsonFlag = False,
) -> None:
    """Backfill a selection of assets over its partitions

    One run per partition -- a range of time windows, the ones named, or every
    one -- at most --max-active-runs live; the scheduler creates the rest as
    earlier ones end, and resumes after a restart.

    Examples:
        hyper jobs assets backfill orders_daily --start 2026-01-01T00:00:00+00:00 --end 2026-11-01T00:00:00+00:00 --missing-only --max-active-runs 8
    """
    first = None if start is None else _instant("--start", start)
    last = None if end is None else _instant("--end", end)
    database, api = await get_api(options)
    problem: str | None = None
    try:
        row = await api.backfill_assets(
            keys,
            max_active_runs=max_active_runs,
            start=first,
            end=last,
            partitions=list(partition) or None,
            missing_only=missing_only,
            stale_only=stale_only,
            created_by=CLI_ACTOR,
        )
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json(
            {
                "id": int(row["id"]),
                "assets": list(row["asset_keys"]),
                "state": row["state"],
                "total": int(row["total"]),
                "walked": int(row["walked"]),
                "runs_created": int(row["runs_created"]),
            }
        )
        return
    print_success(
        f"✓ Backfill {row['id']} of {', '.join(keys)}: {row['total']} partition(s), "
        f"{max_active_runs} live at most ({row['runs_created']} started)"
    )


@command(name=f"{GROUP} assets observe")
async def assets_observe(
    options: JobsOptions,
    key: AssetKey,
    partition: Annotated[str | None, Option("The asset partition observed")] = None,
    data_version: Annotated[str | None, Option("The version of the data seen")] = None,
    metadata: Annotated[
        str | None, Option("What was seen: a JSON object shown with the event")
    ] = None,
    output_json: JsonFlag = False,
) -> None:
    """Record an observation of an asset produced elsewhere"""
    document: dict[str, JSONValue] | None = None
    if metadata is not None:
        try:
            parsed = fast_json_loads(metadata)
        except ValueError as e:
            fail(f"--metadata is not JSON: {e}", code=2)
        if not isinstance(parsed, dict):
            fail("--metadata is a JSON object ({...})", code=2)
        document = parsed
    database, api = await get_api(options)
    problem: str | None = None
    try:
        event_id = await api.observe_asset(
            key, partition=partition, data_version=data_version, metadata=document
        )
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json({"event_id": event_id, "key": key, "partition": partition})
    else:
        print_success(f"✓ observation {event_id} of asset {key} recorded")


@command(name=f"{GROUP} assets add-partitions")
async def assets_add_partitions(
    options: JobsOptions,
    name: Annotated[str, Argument("The dynamic partitions set's name")],
    keys: Annotated[tuple[str, ...], Argument("One or more partition keys")],
    output_json: JsonFlag = False,
) -> None:
    """Add keys to a dynamic partitions set (DynamicPartitions(name))"""
    database, api = await get_api(options)
    problem: str | None = None
    try:
        added = await api.add_dynamic_partitions(name, keys)
    except _REFUSED as refused:
        problem = str(refused)
    finally:
        await database.disconnect()
    if problem is not None:
        fail(problem)
    if output_json:
        _json({"name": name, "added": list(added)})
        return
    print_success(
        f"✓ {len(added)} partition(s) added to {name}: {', '.join(added) or '-'}"
    )


@command(name=f"{GROUP} assets freshness")
async def assets_freshness(
    options: JobsOptions,
    key: Annotated[str | None, Option("Only this asset's misses")] = None,
    limit: Annotated[PageLimit, Option("Max misses", short="l")] = 50,
    output_json: JsonFlag = False,
) -> None:
    """List freshness misses, newest first: each asset not materialized within
    its policy's max lag"""
    database, api = await get_api(options)
    try:
        misses = await api.freshness_misses(key, limit=limit)
    finally:
        await database.disconnect()
    if output_json:
        _json([m.to_json() for m in misses])
        return
    if not misses:
        print_warning("No freshness misses recorded")
        return
    print_table(
        ["ID", "Asset", "Due", "Last materialized", "Recorded"],
        [
            [
                str(m.id),
                m.asset_key,
                m.due_at.isoformat()[:19],
                "never"
                if m.last_materialized_at is None
                else m.last_materialized_at.isoformat()[:19],
                m.recorded_at.isoformat()[:19],
            ]
            for m in misses
        ],
    )


__all__ = [
    "assets_add_partitions",
    "assets_backfill",
    "assets_checks",
    "assets_freshness",
    "assets_history",
    "assets_lineage",
    "assets_list",
    "assets_materialize",
    "assets_observe",
    "assets_partitions",
    "assets_show",
]
