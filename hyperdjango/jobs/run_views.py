"""What the front's DAG pages draw: a run's graph and its gantt, as data.

The pages are server-rendered (``templates/fragments/dag_run.html``): the
graph is an SVG whose boxes and lines are laid out here, the gantt a bar per
job placed by its start and finish against the run's span. Both are computed
from the rows :meth:`~hyperdjango.jobs.admin_api.AdminAPI.dag_run_view` reads,
and nothing here touches a database.

The graph is the run's NODES (a mapped node is one box, its children counted
on it), laid out in levels -- a node one level after the furthest of its
upstreams -- at most :data:`MAX_GRAPH_NODES` of them; a bigger run is listed
and charted (paged) but not drawn. The gantt is one row per job of the page
the table shows, each with the asset values its job was handed
(``asset_value(...)``) and the materialization each came from.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final

from hyperdjango.timedeltas import naturaldelta

from .asset_catalog import event_value_url
from .dags import DagRun

#: The most nodes a run's graph draws; a run with more is listed, not drawn.
MAX_GRAPH_NODES: Final = 200

#: A node box, and the spacing between levels and between boxes in a level.
BOX_WIDTH: Final = 170
BOX_HEIGHT: Final = 38
LEVEL_SPACING: Final = 220
ROW_SPACING: Final = 56
MARGIN: Final = 16
#: The longest node name a box shows whole.
BOX_LABEL_CHARS: Final = 22


@dataclass(frozen=True, slots=True)
class GraphNode:
    """One box: the node, its job, its state, where it is drawn, and -- for
    a mapped node -- its children finished of expanded."""

    name: str
    job_id: int
    state: str
    upstream_failed: bool
    x: int
    y: int
    label: str
    children: str | None


@dataclass(frozen=True, slots=True)
class GraphEdge:
    """One line, from an upstream box's right edge to a downstream box's
    left edge."""

    x1: int
    y1: int
    x2: int
    y2: int


@dataclass(frozen=True, slots=True)
class RunGraph:
    """A run's graph as the SVG draws it: its size, boxes and lines; or,
    for a run with more than :data:`MAX_GRAPH_NODES` nodes, nothing drawn
    and how many there are (``omitted``)."""

    width: int
    height: int
    nodes: tuple[GraphNode, ...]
    edges: tuple[GraphEdge, ...]
    omitted: int
    #: Each box's size, as the boxes were laid out.
    box_width: int = BOX_WIDTH
    box_height: int = BOX_HEIGHT


def _label(name: str) -> str:
    if len(name) <= BOX_LABEL_CHARS:
        return name
    return name[: BOX_LABEL_CHARS - 1] + "…"


def layout_graph(
    nodes: Sequence[Mapping[str, Any]],
    edges: Sequence[tuple[int, int]],
    children: Mapping[str, tuple[int, int]],
    total_nodes: int,
) -> RunGraph:
    """The graph of ``nodes`` (rows with id, dag_node, state,
    upstream_failed) over ``edges`` ((job_id, depends_on) between them),
    with each mapped node's ``children`` (finished, expanded) counted on its
    box. ``total_nodes`` above :data:`MAX_GRAPH_NODES` draws nothing."""
    if total_nodes > MAX_GRAPH_NODES:
        return RunGraph(0, 0, (), (), total_nodes)
    ids = [int(node["id"]) for node in nodes]
    known = set(ids)
    upstreams: dict[int, list[int]] = {job_id: [] for job_id in ids}
    for job_id, depends_on in edges:
        if job_id in known and depends_on in known:
            upstreams[job_id].append(depends_on)
    # A node's level is one past its furthest upstream's (Kahn's order over
    # the run's edges, which are acyclic: the spec was checked).
    level: dict[int, int] = {}
    remaining = set(ids)
    while remaining:
        ready = sorted(
            job_id
            for job_id in remaining
            if all(up in level for up in upstreams[job_id])
        )
        if not ready:  # an edge outside the run's own: draw what is left last
            ready = sorted(remaining)
        for job_id in ready:
            level[job_id] = 1 + max(
                (level[up] for up in upstreams[job_id] if up in level), default=-1
            )
            remaining.discard(job_id)
    rows: dict[int, int] = {}
    position: dict[int, tuple[int, int]] = {}
    for job_id in ids:
        column = level[job_id]
        row = rows.get(column, 0)
        rows[column] = row + 1
        position[job_id] = (
            MARGIN + column * LEVEL_SPACING,
            MARGIN + row * ROW_SPACING,
        )
    boxes = tuple(
        GraphNode(
            name=node["dag_node"] or str(node["id"]),
            job_id=int(node["id"]),
            state=node["state"],
            upstream_failed=bool(node["upstream_failed"]),
            x=position[int(node["id"])][0],
            y=position[int(node["id"])][1],
            label=_label(node["dag_node"] or f"job {node['id']}"),
            children=(
                None
                if node["dag_node"] not in children
                else f"{children[node['dag_node']][0]}/{children[node['dag_node']][1]}"
            ),
        )
        for node in nodes
    )
    lines = tuple(
        GraphEdge(
            x1=position[up][0] + BOX_WIDTH,
            y1=position[up][1] + BOX_HEIGHT // 2,
            x2=position[job_id][0],
            y2=position[job_id][1] + BOX_HEIGHT // 2,
        )
        for job_id in ids
        for up in upstreams[job_id]
    )
    width = MARGIN * 2 + (max(level.values(), default=0) + 1) * LEVEL_SPACING
    height = MARGIN * 2 + max(rows.values(), default=1) * ROW_SPACING
    return RunGraph(width, height, boxes, lines, 0)


@dataclass(frozen=True, slots=True)
class NodeAssetValueView:
    """One asset value a job was handed (``asset_value(...)``,
    ``jorb_node_asset_value``): the parameter, the asset and partition read,
    and the materialization the value came from (``value_url`` reads it
    back)."""

    param: str
    asset_key: str
    asset_partition: str | None
    event_id: int

    @classmethod
    def of(cls, item: Mapping[str, Any]) -> NodeAssetValueView:
        """One element of a job row's ``asset_values``
        (``admin_api.NODE_ASSET_VALUES_COLUMN``)."""
        return cls(
            param=item["param"],
            asset_key=item["asset_key"],
            asset_partition=item["asset_partition"],
            event_id=int(item["event_id"]),
        )

    @property
    def value_url(self) -> str:
        """Where that materialization's value reads back whole."""
        return event_value_url(self.asset_key, self.event_id)


@dataclass(frozen=True, slots=True)
class GanttRow:
    """One job of the page: its node (``name[i]`` for a mapped child), state,
    attempts, start and finish, how long, its bar's place in the run's span
    (percent of the span's width), and the asset values it was handed."""

    job_id: int
    label: str
    node: str | None
    state: str
    upstream_failed: bool
    attempts: int
    started_at: str | None
    finished_at: str | None
    duration: str
    left_pct: float
    width_pct: float
    error: str | None
    is_child: bool
    asset_values: tuple[NodeAssetValueView, ...]


#: The longest error a gantt row shows; the job's page has it whole.
ERROR_CHARS: Final = 160


def gantt_rows(
    jobs: Sequence[Mapping[str, Any]],
    span_start: datetime | None,
    span_end: datetime | None,
) -> tuple[GanttRow, ...]:
    """A gantt row per job (rows with id, dag_node, map_index, state,
    upstream_failed, attempts, started_at, finished_at, error_message,
    asset_values),
    placed in ``[span_start, span_end]`` (the run's first start to its last
    finish, or now). A job that has not started has no bar."""
    span = (
        (span_end - span_start).total_seconds()
        if span_start is not None and span_end is not None
        else 0.0
    )
    rows: list[GanttRow] = []
    for job in jobs:
        started: datetime | None = job["started_at"]
        finished: datetime | None = job["finished_at"]
        left = width = 0.0
        duration = "-"
        if started is not None and span_start is not None and span_end is not None:
            end = finished if finished is not None and finished >= started else span_end
            seconds = max((end - started).total_seconds(), 0.0)
            duration = naturaldelta(seconds)
            if span > 0:
                left = 100.0 * (started - span_start).total_seconds() / span
                width = max(100.0 * seconds / span, 0.5)
            else:
                width = 100.0
        node = job["dag_node"]
        index = job["map_index"]
        label = (node or f"job {job['id']}") + ("" if index is None else f"[{index}]")
        error: str | None = job["error_message"]
        if error is not None and len(error) > ERROR_CHARS:
            error = error[: ERROR_CHARS - 1] + "…"
        rows.append(
            GanttRow(
                job_id=int(job["id"]),
                label=label,
                node=node,
                state=job["state"],
                upstream_failed=bool(job["upstream_failed"]),
                attempts=int(job["attempts"]),
                started_at=None if started is None else started.isoformat()[:19],
                finished_at=None if finished is None else finished.isoformat()[:19],
                duration=duration,
                left_pct=round(min(max(left, 0.0), 100.0), 2),
                width_pct=round(min(width, 100.0 - min(max(left, 0.0), 100.0)), 2),
                error=error,
                is_child=index is not None,
                asset_values=tuple(
                    NodeAssetValueView.of(item) for item in job["asset_values"]
                ),
            )
        )
    return tuple(rows)


@dataclass(frozen=True, slots=True)
class RunView:
    """One run's page: the run (:class:`~hyperdjango.jobs.dags.DagRun`, the
    one shape of a run), its graph, one page of its jobs as gantt rows
    (``offset``, ``limit``, of ``total_jobs``), and the child runs its nodes
    started."""

    run: DagRun
    graph: RunGraph
    rows: tuple[GanttRow, ...]
    total_jobs: int
    offset: int
    limit: int
    child_runs: tuple[DagRun, ...]

    @property
    def next_offset(self) -> int | None:
        """The next page's offset, or None on the last page."""
        following = self.offset + self.limit
        return following if following < self.total_jobs else None

    @property
    def previous_offset(self) -> int | None:
        """The previous page's offset, or None on the first page."""
        return None if self.offset == 0 else max(self.offset - self.limit, 0)


__all__ = [
    "MAX_GRAPH_NODES",
    "NodeAssetValueView",
    "RunView",
    "GanttRow",
    "GraphEdge",
    "GraphNode",
    "RunGraph",
    "gantt_rows",
    "layout_graph",
]
