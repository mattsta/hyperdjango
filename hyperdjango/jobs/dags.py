"""DAGs: graphs of jobs, declared in code or built per run, and their runs.

A DAG is DECLARED with ``@dag``: a function whose body builds the graph from
job nodes, run once, when the module is imported, and validated there --
acyclic, every node named once, every argument a JSON value::

    from hyperdjango.jobs import dag, job

    @job(name="etl_extract")
    async def extract(source: str) -> int: ...

    @job(name="etl_load")
    async def load() -> None: ...

    @dag(name="etl.nightly", max_active_runs=1, max_active_jobs=8)
    def nightly() -> None:
        extract.node(source="warehouse") >> load.node()

    queue.dag(nightly)                       # synced to jorb_dag_definition at start
    queue.schedule(nightly, cron="0 2 * * *")   # one run per tick
    run = await queue.trigger(nightly, params={"full": True})   # run.dag_id

``some_job.node(**kwargs)`` makes a node of a ``@job`` (its arguments checked
against the task's signature); ``a >> b`` and ``a >> [b, c]`` (``[a, b] >> c``)
make edges. The declaration is registered by name in :data:`dag_registry` (a
name another function declares is :class:`DuplicateDagName`) and written to
``jorb_dag_definition`` by the queue it is declared on, so a run is built from
that row alone: a scheduler process, the CLI and the admin API start runs
without the application's code.

A DAG RUN is one ``jorb_dag`` row. A declared DAG's run carries its identity
-- the logical instant it is for, unique per DAG -- its data interval, its
params, what triggered it and the version (``spec_hash``) of the graph it was
built from; every job of it reads those as ``self.run``
(:class:`RunContext`). A ``DAGBuilder`` still builds a graph imperatively
and executes it as an ANONYMOUS run (no definition, no logical instant).

Every run's jobs are written in one transaction with the run, 'waiting', and
leave 'waiting' only through the run's gate (``jorb_release_dag``): the
node's trigger rule (:class:`~hyperdjango.jobs.db.TriggerRule`) met over its
upstream edges in ``jorb_dependency``, the run admitted under its DAG's
``max_active_runs``, a ``max_active_jobs`` slot free. A fan-in job waits for
exactly its own upstreams. The gate also moves the nodes no worker runs --
skipped, parked ``upstream_failed``, a mapped node expanded and collected, a
child-run node following its child -- acting on each node's verdict in the
view ``jorb_dag_node_verdict``, and keeps the run's outcome, one column
(``jorb_dag.state``).

Data and control flow inside a run:

* a node passed as an argument binds its result (``{"$node": name}`` in the
  kwargs), resolved and typed when the node's job is claimed
  (:func:`bind_results`, ``RunContext.upstream``);
* ``asset_value("key")`` passed as an argument binds that asset's latest
  value (``{"$asset": key}``) -- for the run's logical partition where the
  asset is time-partitioned -- resolved at claim by the resolution an
  asset's ``ins=`` uses (``asset_runs.bind_asset_values``);
* ``trigger_rule=``, a task returning :class:`Branch`, ``short_circuit=True``;
* ``some_job.expand(arg=upstream)`` maps over an upstream's list (at most
  ``JOB_ENGINE_MAX_MAP_LENGTH`` children); another upstream bound to another
  argument reaches every child whole (``map_over=`` names the mapped one);
* ``other_dag.node(params=...)`` starts a child run and completes with it;
* ``@dag(params=Model)`` types a run's params, validated wherever a run is
  created (:func:`check_run_params`).

Waiting without a worker -- ``Sensor`` (:mod:`hyperdjango.jobs.sensors`) and the
DXE parked waits -- and the run policies -- ``@dag(on_finished=, on_failed=)``
enqueued in the transaction that stores the outcome, ``sla_seconds`` and
``run_timeout_seconds`` as deadlines written with the run
(:mod:`hyperdjango.jobs.run_policies`) -- are in services/pyjobby/docs/DAGS.md.
"""

from __future__ import annotations

import re
import uuid
from annotationlib import Format, get_annotations
from collections.abc import Callable, Mapping, Sequence
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Any, Final, ForwardRef, overload

from hyperdjango import graphorder
from hyperdjango.canonical import content_digest
from hyperdjango.conf import get_setting
from hyperdjango.database import Database, jsonb_param
from hyperdjango.extensions import Registry
from hyperdjango.graphorder import GraphCycle
from hyperdjango.immortal import immortal
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_dumps
from hyperdjango.tenancy import TenantRef
from hyperdjango.tenantref import InheritTenant
from hyperdjango.types import JSONValue
from hyperdjango.validation.core import BaseModel, from_json_schema
from hyperdjango.validation.core.validator import ValidationErrors

from .db import DagRunState, DagRunTrigger, SlaAnchor, TriggerRule, UpdateMode
from .enqueue_rules import DAG_NODE_REFUSED_OPTIONS, check_asset_key
from .metrics import DAG_RUNS_CREATED
from .retry_strategies import RETRY_OPTIONS, check_retry_policy
from .stored_results import StoredResults, register_result_store, resolve_stored

# The registry imports this module (its @job classes make nodes), so the one
# thing this module asks of it -- naming a run callback's job -- is deferred
# to the first @dag that declares one.
lazy from .registry import callback_job_name

# An anonymous run's node (DAGBuilder.add) is checked against the task its
# job name is registered with in this process, read at the first add.
lazy from .registry import registry as job_registry

# A run's SLAs and run timeout are deadlines (hyperdjango.deadlines), written
# with the run; a process that only declares DAGs never loads the ledger.
lazy from .run_policies import NodeSla, schedule_run_deadlines

if TYPE_CHECKING:
    from .client import JobClient
    from .pj import Job

#: A DAG's name: 1-255 letters, digits, ``_``, ``.``, ``:`` or ``-``, starting
#: with a letter or ``_`` (``etl.nightly``). Its own namespace: a DAG name is
#: never a job name, so a ``.`` is not a module path here.
DAG_NAME: Final = immortal(re.compile(r"[A-Za-z_][A-Za-z0-9_.:\-]{0,254}\Z"))

#: A node's name inside its DAG: the same shape.
NODE_NAME: Final = DAG_NAME

#: The enqueue options a DECLARED node -- and its DAG's ``node_defaults`` --
#: may carry: each one a JSON value the definition row stores and a run's job
#: is written with. The retry options are the enqueue's own set
#: (``retry_strategies.RETRY_OPTIONS``), so a node can say whatever an enqueue
#: can about retries. Everything else a job row has is the run's (dag_id, its
#: gate) or the job class's.
NODE_OPTIONS: Final = frozenset(
    {
        "queue",
        "priority",
        "capability",
        "timeout_seconds",
        "lane",
        *RETRY_OPTIONS,
    }
)


#: The key of a RESULT BINDING in a node's kwargs: ``{"$node": "<name>"}``
#: stands for that upstream node's result. Passing a node as an argument
#: (``load.node(rows=extract_node)``) makes the edge and writes the binding;
#: the worker replaces it with the upstream's stored result when the node's
#: job is claimed. A caller's own dict carrying the key is refused, so a
#: binding is never mistaken for data or data for a binding.
RESULT_BINDING_KEY: Final = "$node"

#: The key of an ASSET VALUE BINDING in a node's kwargs: ``{"$asset":
#: "<key>"}`` stands for that asset's latest materialization's value -- for
#: the run's logical partition where the asset is partitioned -- resolved when
#: the node's job is claimed by the resolution an asset's ``ins=`` uses
#: (``asset_runs.latest_value``: its blocking checks passed, read back from
#: its store, typed by the parameter's annotation). Written by passing
#: ``asset_value(...)`` as an argument; a caller's dict carrying the key is
#: refused like the result binding's.
ASSET_BINDING_KEY: Final = "$asset"


@dataclass(frozen=True, slots=True)
class AssetValueRef:
    """A node argument bound to asset ``key``'s latest value
    (``hyperdjango.jobs.asset_value(...)``): not an upstream node -- the
    asset's materializations are outside the run -- so it makes no edge."""

    key: str

    def __post_init__(self) -> None:
        check_asset_key(self.key)


#: The job a node built from a declared DAG runs (``other_dag.node(...)``):
#: it starts that DAG's child run and parks on it, holding no worker, until
#: the child run's outcome becomes the node's (``pj.ChildDagRun``).
CHILD_RUN_JOB: Final = "jobs:child_dag_run"

#: The verdicts (``jorb_dag_node_verdict``) a run's gate acts on without a
#: worker slot: a waiting node in one of them, in an admitted run, is work
#: the gate has not done yet. The predicate jorb_release_dag spells in
#: PL/pgSQL, for the monitor's level sweep and the doctor (``v`` the view).
SETTLEABLE_VERDICT_SQL: Final = (
    "(v.verdict IN ('expand', 'collect', 'skip', 'skip_downstream', "
    "'child_finished', 'child_failed', 'child_cancelled') "
    "OR (v.verdict = 'blocked' AND NOT v.upstream_failed) "
    "OR (v.verdict IN ('pending', 'parked') AND v.upstream_failed))"
)

#: Every rule ``trigger_rule=`` takes, by its value.
TRIGGER_RULES: Final = frozenset(rule.value for rule in TriggerRule)


class DuplicateDagName(ValueError):
    """Two functions declared the same ``@dag(name=...)``."""


class DagParamsInvalid(ValueError):
    """A run's params do not satisfy its DAG's declared params type: refused
    before the run is written, naming the DAG and every field at fault."""

    def __init__(self, name: str, problems: Sequence[str]):
        super().__init__(f"DAG {name!r} params refused: " + "; ".join(problems))
        self.name = name
        self.problems = tuple(problems)


class DagParamsDrift(DagParamsInvalid):
    """A worker declares DAG ``name`` with a params type other than the one a
    run was created under: its jobs would read the run's params as a type
    they were never validated against (a field defaulted that the run never
    had, one renamed). Refused at claim, naming both, never re-read."""


class BindingRefused(ValueError):
    """A node's bound upstream result does not satisfy the annotation of the
    task parameter it is bound to (the platform's validation engine said
    which part), or names no upstream of the node. The node's job is
    dead-lettered naming both, never run with a value of the wrong type."""


@dataclass(slots=True, init=False)
class Branch:
    """A DAG node's answer that chooses which of its DIRECT downstream nodes
    run: every other direct downstream node counts this node as skipped, and
    its own trigger rule decides what that means for it (an all_finished node
    is skipped; a none_failed_min_one_finished join after the branch still
    runs). Return it from the node's task::

        @job(name="choose")
        async def choose(day: str) -> Branch:
            return Branch("full_load" if day == "sun" else "delta_load")

    The node's stored result is the list of the chosen names. A name that is
    not a direct downstream node of the node dead-letters it, naming both."""

    nodes: tuple[str, ...]

    def __init__(self, *nodes: str | Sequence[str]) -> None:
        names: list[str] = []
        for item in nodes:
            if isinstance(item, str):
                names.append(item)
            elif isinstance(item, Sequence) and all(isinstance(n, str) for n in item):
                names.extend(item)
            else:
                raise TypeError(
                    f"Branch takes node names (str, or lists of them), got {item!r}"
                )
        self.nodes = tuple(dict.fromkeys(names))


@dataclass(frozen=True, slots=True)
class OnUpdate:
    """A DAG's data-aware trigger (``@dag(on_update=OnUpdate("a", "b"))``):
    a run once ANY (default) or ALL of these assets have a new
    materialization or observation since its last automation run."""

    assets: tuple[str, ...]
    mode: UpdateMode = UpdateMode.ANY

    def __init__(self, *assets: str, mode: UpdateMode | str = UpdateMode.ANY) -> None:
        if not assets:
            raise ValueError("OnUpdate names at least one asset")
        keys = tuple(dict.fromkeys(check_asset_key(key) for key in assets))
        # dynamic-attr: a frozen dataclass's own __init__ storing the values it
        # normalised (the declared fields, each written once)
        object.__setattr__(self, "assets", keys)
        # dynamic-attr: as above
        object.__setattr__(self, "mode", UpdateMode(mode))


class DagNotDeclared(LookupError):
    """A run was asked of a DAG no ``jorb_dag_definition`` row names: it is
    declared in code but no queue declaring it has started yet, or it is not
    declared at all."""

    def __init__(self, name: str):
        super().__init__(
            f"no DAG named {name!r} is declared (jorb_dag_definition): declare it "
            "with @dag and queue.dag(...), whose queue writes it when it starts"
        )
        self.name = name


def check_dag_name(name: str) -> str:
    """``name`` when it is a DAG name (:data:`DAG_NAME`), else ValueError."""
    if not isinstance(name, str) or DAG_NAME.match(name) is None:
        raise ValueError(
            f"a DAG name is 1-255 letters, digits, '_', '.', ':' or '-', starting "
            f"with a letter or '_', got {name!r}"
        )
    return name


def check_run_limit(what: str, value: int | None) -> int | None:
    """A run limit: None (unlimited) or an int above 0, refused by name."""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ValueError(f"{what} is a whole number above 0, or None, got {value!r}")
    return value


def check_json(what: str, value: JSONValue) -> None:
    """Refuse ``value`` unless it has a JSON form that reads back as itself
    (the platform's jsonb rule), naming ``what``."""
    try:
        jsonb_param(value)
    except ValueError as exc:
        raise ValueError(f"{what}: {exc}") from exc


def check_params(params: Mapping[str, JSONValue] | None) -> dict[str, JSONValue]:
    """A run's params: a JSON object (str keys, JSON values), as a dict."""
    if params is None:
        return {}
    if not isinstance(params, Mapping) or not all(isinstance(k, str) for k in params):
        raise ValueError(
            f"a DAG run's params are a JSON object (str keys), got {params!r}"
        )
    document = dict(params)
    check_json("a DAG run's params", document)
    return document


def check_aware(what: str, instant: datetime) -> datetime:
    """``instant`` when it is aware, else ValueError naming ``what``."""
    if instant.tzinfo is None or instant.utcoffset() is None:
        raise ValueError(f"{what} is an aware datetime (an instant), got {instant!r}")
    return instant


def _refuse_options(job_name: str, options: Mapping[str, Any]) -> None:
    """Refuse the enqueue options a DAG node may not carry
    (``DAG_NODE_REFUSED_OPTIONS`` says why each)."""
    for option, why in DAG_NODE_REFUSED_OPTIONS.items():
        if options.get(option) is not None:
            raise ValueError(f"{job_name}: {why}")


def check_trigger_rule(rule: TriggerRule | str | None) -> TriggerRule:
    """``rule`` as a :class:`TriggerRule` (None: ALL_FINISHED), refused by
    name when it is not one."""
    if rule is None:
        return TriggerRule.ALL_FINISHED
    if isinstance(rule, TriggerRule):
        return rule
    if isinstance(rule, str) and rule in TRIGGER_RULES:
        return TriggerRule(rule)
    raise ValueError(
        f"trigger_rule {rule!r} is not a trigger rule (one of {sorted(TRIGGER_RULES)})"
    )


def binding_of(value: JSONValue) -> str | None:
    """The upstream node a kwarg value is bound to (``{"$node": name}``),
    else None."""
    if isinstance(value, dict) and len(value) == 1:
        bound = value.get(RESULT_BINDING_KEY)
        if isinstance(bound, str):
            return bound
    return None


def asset_binding_of(value: JSONValue) -> str | None:
    """The asset a kwarg value is bound to the latest value of (``{"$asset":
    key}``), else None."""
    if isinstance(value, dict) and len(value) == 1:
        bound = value.get(ASSET_BINDING_KEY)
        if isinstance(bound, str):
            return bound
    return None


def refuse_binding_key(what: str, value: object) -> None:
    """Refuse a caller's value that carries a binding key in
    any dict, at any depth: only a node (or ``asset_value(...)``) passed as an
    argument writes one."""
    if isinstance(value, Mapping):
        if RESULT_BINDING_KEY in value:
            raise ValueError(
                f"{what}: a dict key {RESULT_BINDING_KEY!r} is reserved for a node's "
                "result binding -- pass the node itself (load.node(rows=extract)) "
                "to bind its result"
            )
        if ASSET_BINDING_KEY in value:
            raise ValueError(
                f"{what}: a dict key {ASSET_BINDING_KEY!r} is reserved for an asset "
                "value binding -- pass asset_value('key') to bind an asset's value"
            )
        for key, item in value.items():
            refuse_binding_key(f"{what}[{key!r}]", item)
    elif isinstance(value, (list, tuple)):
        for index, item in enumerate(value):
            refuse_binding_key(f"{what}[{index}]", item)


def bind_node_arguments(
    node_label: str, task_kwargs: Mapping[str, NodeArgument]
) -> tuple[dict[str, JSONValue], list[DAGNode]]:
    """``task_kwargs`` with every DAG node passed as an argument replaced by
    its result binding, and the nodes so bound (each one becomes an upstream
    edge), and every ``asset_value(...)`` by its asset value binding (no
    edge). A bound node must be named; a caller's dict carrying a binding key
    is refused."""
    kwargs: dict[str, JSONValue] = {}
    upstreams: list[DAGNode] = []
    for key, value in task_kwargs.items():
        if isinstance(value, AssetValueRef):
            kwargs[key] = {ASSET_BINDING_KEY: value.key}
        elif isinstance(value, DAGNode):
            if value.name is None:
                raise ValueError(
                    f"{node_label}({key}=...): a node bound by its result must be "
                    "named (DAGBuilder.add(..., name=)); its binding names it"
                )
            kwargs[key] = {RESULT_BINDING_KEY: value.name}
            upstreams.append(value)
        else:
            refuse_binding_key(f"{node_label}({key}=...)", value)
            kwargs[key] = value
    return kwargs, upstreams


# =============================================================================
# Nodes and the builder
# =============================================================================


def _nodes(target: DAGNode | Sequence[DAGNode]) -> Sequence[DAGNode]:
    """``target`` as a sequence of nodes: one node, or a list of them."""
    if isinstance(target, DAGNode):
        return (target,)
    if isinstance(target, Sequence) and all(isinstance(n, DAGNode) for n in target):
        return target
    raise TypeError(f">> and << connect DAG nodes or lists of them, got {target!r}")


@dataclass
class DAGNode:
    """A node in a DAG: one job of each run.

    ``a >> b`` makes ``b`` depend on ``a`` and answers ``b``; ``a >> [b, c]``
    answers the list, ``[a, b] >> c`` answers ``c``; ``<<`` is the same edge
    written from the other end."""

    job_name: str
    kwargs: dict[str, Any] = field(default_factory=dict)
    depends_on: list[DAGNode] = field(default_factory=list)
    job_id: int | None = None
    #: Identity for hashing/equality, so it must be unique per node even when
    #: a node is constructed directly instead of through DAGBuilder.add().
    node_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    #: The node's name in its DAG: a declared DAG's nodes each have one, and
    #: it is what the run's spec, its edges and ``jorb.dag_node`` know the job
    #: by; a DAGBuilder's node may have one.
    name: str | None = None
    #: When the node may run, over its upstreams' outcomes (``jorb.trigger_rule``).
    trigger_rule: TriggerRule = TriggerRule.ALL_FINISHED
    #: The node's task returns a bool, and False skips everything downstream.
    short_circuit: bool = False
    #: A mapped node (``some_job.expand(arg=upstream)``): the argument expanded.
    map_over: str | None = None
    #: Seconds after the DAG's sla_anchor by which the node's job is expected
    #: to have finished (``some_job.node(sla_seconds=...)``); None: no SLA.
    sla_seconds: int | None = None
    _job_options: dict[str, Any] = field(default_factory=dict)

    def __hash__(self) -> int:
        return hash(self.node_id)

    def __eq__(self, other: object) -> bool:
        if not isinstance(other, DAGNode):
            return False
        return self.node_id == other.node_id

    def _add_upstream(self, upstream: DAGNode) -> None:
        if upstream is self:
            raise ValueError(f"{self.job_name} cannot depend on itself")
        if upstream not in self.depends_on:
            self.depends_on.append(upstream)

    @overload
    def __rshift__(self, other: DAGNode) -> DAGNode: ...

    @overload
    def __rshift__(self, other: Sequence[DAGNode]) -> Sequence[DAGNode]: ...

    def __rshift__(
        self, other: DAGNode | Sequence[DAGNode]
    ) -> DAGNode | Sequence[DAGNode]:
        for downstream in _nodes(other):
            downstream._add_upstream(self)
        return other

    def __rrshift__(self, other: Sequence[DAGNode]) -> DAGNode:
        for upstream in _nodes(other):
            self._add_upstream(upstream)
        return self

    @overload
    def __lshift__(self, other: DAGNode) -> DAGNode: ...

    @overload
    def __lshift__(self, other: Sequence[DAGNode]) -> Sequence[DAGNode]: ...

    def __lshift__(
        self, other: DAGNode | Sequence[DAGNode]
    ) -> DAGNode | Sequence[DAGNode]:
        for upstream in _nodes(other):
            self._add_upstream(upstream)
        return other

    def __rlshift__(self, other: Sequence[DAGNode]) -> DAGNode:
        for downstream in _nodes(other):
            downstream._add_upstream(self)
        return self


#: What a node's argument may be: a JSON value, an upstream node (its result
#: bound), or an asset's value (``asset_value(...)``).
type NodeArgument = JSONValue | DAGNode | AssetValueRef


class DAGBuilder:
    """A graph of jobs built in Python and executed as one ANONYMOUS run
    (``jorb_dag`` with no definition): cycle detection, topological levels,
    every job and edge written in one transaction, each job released when its
    own upstreams finish. ``@dag`` declares a named graph with the same
    builder (see the module docstring)."""

    def __init__(self, name: str | None = None, **common_options: Any):
        """``name`` labels the run (``hyper jobs dags runs``);
        ``common_options`` are enqueue options applied to every node (queue,
        priority, ...), a node's own overriding them."""
        self.name = name
        self.common_options = common_options
        self.nodes: list[DAGNode] = []
        #: Set by execute(): the jorb_dag row this run created -- the handle
        #: JobClient.wait_for_dag()/get_dag_run() take.
        self.dag_id: int | None = None

    def add(
        self,
        job_name: str,
        kwargs: Mapping[str, NodeArgument] | None = None,
        depends_on: list[DAGNode] | None = None,
        *,
        name: str | None = None,
        trigger_rule: TriggerRule | str | None = None,
        short_circuit: bool = False,
        **options: Any,
    ) -> DAGNode:
        """Add a job to the graph and answer its node.

        ``depends_on`` lists upstream nodes (``>>`` makes the same edges); a
        named node passed as an argument in ``kwargs`` is an upstream too, its
        result bound to that argument when the job runs; ``asset_value(key)``
        binds the asset's latest value. ``name`` is the node's name;
        ``trigger_rule`` when it may run (default all_finished);
        ``short_circuit`` makes its task's bool answer decide whether anything
        downstream runs. ``options`` are enqueue options for this node, over
        the builder's common ones. An option that would give the node a second
        gate or a dedupe promise (idempotency_key, pending_key, debounce_key,
        waitfor_job, waitfor_group, run_group, use_result_from) is refused by
        name.

        A trigger rule that can run the node before every upstream finished,
        with an upstream's result bound to a parameter whose annotation does
        not accept None, is refused by name (:func:`refuse_unfinished_bindings`)
        -- the check a declared node gets from its ``@job``, made here against
        the task of ``job_name`` as this process registered it. A job this
        process does not register is checked by nothing here: its worker
        refuses a None that does not fit when the node is claimed."""
        label = name or job_name
        if _DECLARING.get() is not self:
            # A declaration's node (some_job.node()) was checked against its
            # @job's task already; an anonymous run's is checked here.
            registered = job_registry.get(job_name)
            if registered is not None:
                refuse_unfinished_bindings(
                    f"DAGBuilder.add({job_name!r})",
                    registered.typed_task(),
                    check_trigger_rule(trigger_rule),
                    kwargs or {},
                    None,
                )
        bound, upstreams = bind_node_arguments(label, kwargs or {})
        node = DAGNode(
            job_name=job_name,
            kwargs=bound,
            name=name,
            trigger_rule=check_trigger_rule(trigger_rule),
            short_circuit=short_circuit,
        )
        for dep in [*(depends_on or []), *upstreams]:
            node._add_upstream(dep)
        node._job_options = {**self.common_options, **options}
        _refuse_options(job_name, node._job_options)
        self.nodes.append(node)
        return node

    def validate(self) -> None:
        """Refuse a graph that cannot run: a node carrying a refused option
        (re-checked here for a node built directly), a dependency outside the
        graph, a result binding that names no upstream of its node or an
        upstream that does not keep its result (``save_result=False``), or a
        cycle. Every acyclic graph is accepted -- a fan-in node waits on its
        own upstream edges, so no shape of shared dependencies is refused."""
        for node in self.nodes:
            _refuse_options(node.job_name, node._job_options)

        members = set(self.nodes)
        for node in self.nodes:
            for dep in node.depends_on:
                if dep not in members:
                    raise ValueError(
                        f"Node {node.name or node.job_name} depends on "
                        f"{dep.name or dep.job_name}, which is not in this DAG"
                    )
            upstream = {dep.name: dep for dep in node.depends_on if dep.name}
            for key, value in node.kwargs.items():
                bound = binding_of(value)
                if bound is None:
                    continue
                source = upstream.get(bound)
                if source is None:
                    raise ValueError(
                        f"Node {node.name or node.job_name} binds {key} to node "
                        f"{bound!r}, which is not one of its upstreams"
                    )
                if source._job_options.get("save_result") is False:
                    raise ValueError(
                        f"Node {node.name or node.job_name} binds {key} to node "
                        f"{bound!r}, which is added with save_result=False: a bound "
                        "result must be kept"
                    )

        # A topological sort that cannot place every node has found a cycle.
        self.topological_sort()

    def topological_sort(self) -> list[list[DAGNode]]:
        """Nodes grouped by level: a level's nodes depend only on earlier
        levels, so they can run in parallel; within a level, in the order
        they were added (``graphorder.levels``). ValueError naming the cycle
        when there is one."""
        try:
            return graphorder.levels({node: node.depends_on for node in self.nodes})
        except GraphCycle as found:
            names = {node: node.name or node.job_name for node in self.nodes}
            raise ValueError(
                "DAG contains a cycle - dependencies must be acyclic: "
                + " -> ".join(names[node] for node in found.cycle)
            ) from found

    async def execute(self, client: JobClient) -> dict[DAGNode, int]:
        """Write the graph as one anonymous run and answer node -> job id.

        ONE transaction (``client.db.transaction()``, a savepoint of one the
        caller already holds on that Database): the run row, every job
        ('waiting'), every edge, and the run's gate opened
        (``jorb_release_dag``) -- so no job is visible to a worker until the
        whole graph exists, and a failure part-way leaves nothing."""
        self.validate()
        database = client.db
        async with database.transaction():
            dag_id: int = await database.query_val(
                INSERT_ANONYMOUS_RUN_SQL,
                self.name,
                {"total_nodes": len(self.nodes)},
                (DagRunState.RUNNING if self.nodes else DagRunState.FINISHED).value,
            )
            job_ids = await write_run_jobs(
                client,
                database,
                dag_id,
                [
                    RunJob(
                        node.job_name,
                        node.kwargs,
                        node._job_options,
                        node.name,
                        node.trigger_rule,
                        node.short_circuit,
                        node.map_over,
                    )
                    for node in self.nodes
                ],
            )
            node_to_job = dict(zip(self.nodes, job_ids, strict=True))
            for node, job_id in node_to_job.items():
                node.job_id = job_id
            await write_run_edges(
                database,
                [
                    (node_to_job[node], node_to_job[dep])
                    for node in self.nodes
                    for dep in node.depends_on
                ],
            )
            await database.query_val(RELEASE_DAG_SQL, dag_id)

        logger.info(
            f"DAG '{self.name}' ({dag_id}): {len(self.nodes)} jobs written "
            f"(job IDs: {sorted(node_to_job.values())})"
        )
        self.dag_id = dag_id
        return node_to_job

    def visualize(self) -> str:
        """The graph as text: its levels, each node with its upstreams."""
        lines = [f"DAG: {self.name or 'unnamed'}", "=" * 50, ""]
        try:
            for level_num, level in enumerate(self.topological_sort()):
                lines.append(f"Level {level_num}:")
                for node in level:
                    deps = ", ".join(d.name or d.job_name for d in node.depends_on)
                    lines.append(
                        f"  - {node.name or node.job_name} (depends on: {deps or 'none'})"
                    )
                lines.append("")
        except ValueError as e:
            lines.extend((f"ERROR: {e}", "", "Nodes:"))
            for node in self.nodes:
                deps = ", ".join(d.name or d.job_name for d in node.depends_on)
                lines.append(
                    f"  - {node.name or node.job_name} (depends on: {deps or 'none'})"
                )
        return "\n".join(lines)


async def execute_dag(client: JobClient, dag: DAGBuilder) -> dict[DAGNode, int]:
    """Execute a DAG. Shortcut for dag.execute(client)."""
    return await dag.execute(client)


# =============================================================================
# The declared graph: its spec, its version
# =============================================================================


@dataclass(frozen=True, slots=True)
class NodeSpec:
    """One node of a declared DAG as its definition row stores it: its
    name, job, arguments (result bindings included), enqueue options, and
    its control flow -- trigger rule, short-circuit, the argument a mapped
    node expands over -- and its SLA (seconds after the DAG's sla_anchor
    by which its job is expected to have finished; None: none)."""

    name: str
    job_name: str
    kwargs: frozendict[str, JSONValue]
    options: frozendict[str, JSONValue]
    trigger_rule: TriggerRule = TriggerRule.ALL_FINISHED
    short_circuit: bool = False
    map_over: str | None = None
    sla_seconds: int | None = None

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "name": self.name,
            "job_name": self.job_name,
            "kwargs": dict(self.kwargs),
            "options": dict(self.options),
            "trigger_rule": self.trigger_rule.value,
            "short_circuit": self.short_circuit,
            "map_over": self.map_over,
            "sla_seconds": self.sla_seconds,
        }

    @classmethod
    def from_json(cls, document: Mapping[str, JSONValue]) -> NodeSpec:
        name = document["name"]
        job_name = document["job_name"]
        kwargs = document["kwargs"]
        options = document["options"]
        rule = document["trigger_rule"]
        short_circuit = document["short_circuit"]
        map_over = document["map_over"]
        sla_seconds = document["sla_seconds"]
        if not (
            isinstance(name, str)
            and isinstance(job_name, str)
            and isinstance(kwargs, dict)
            and isinstance(options, dict)
            and isinstance(rule, str)
            and isinstance(short_circuit, bool)
            and (map_over is None or isinstance(map_over, str))
            and (
                sla_seconds is None
                or (isinstance(sla_seconds, int) and not isinstance(sla_seconds, bool))
            )
        ):
            raise ValueError(f"not a DAG node spec: {document!r}")
        return cls(
            name,
            job_name,
            frozendict(kwargs),
            frozendict(options),
            check_trigger_rule(rule),
            short_circuit,
            map_over,
            sla_seconds,
        )


@dataclass(frozen=True, slots=True)
class DagSpec:
    """A declared DAG's graph: its nodes (declaration order) and its edges
    ``(upstream, downstream)`` by node name, sorted. What a run is built
    from, and -- hashed -- the DAG's version."""

    nodes: tuple[NodeSpec, ...]
    edges: tuple[tuple[str, str], ...]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "nodes": [node.to_json() for node in self.nodes],
            "edges": [[upstream, downstream] for upstream, downstream in self.edges],
        }

    @classmethod
    def from_json(cls, document: Mapping[str, JSONValue]) -> DagSpec:
        nodes = document["nodes"]
        edges = document["edges"]
        if not isinstance(nodes, list) or not isinstance(edges, list):
            raise ValueError(f"not a DAG spec: {document!r}")
        node_specs: list[NodeSpec] = []
        for node in nodes:
            if not isinstance(node, dict):
                raise ValueError(f"not a DAG node spec: {node!r}")
            node_specs.append(NodeSpec.from_json(node))
        pairs: list[tuple[str, str]] = []
        for edge in edges:
            if (
                not isinstance(edge, list)
                or len(edge) != 2
                or not all(isinstance(end, str) for end in edge)
            ):
                raise ValueError(f"not a DAG edge: {edge!r}")
            pairs.append((str(edge[0]), str(edge[1])))
        spec = cls(tuple(node_specs), tuple(pairs))
        spec.check()
        return spec

    def check(self) -> None:
        """Refuse a spec whose data flow cannot run: a result binding that
        names no upstream of its node, a mapped node whose mapped argument is
        not a binding, a node named twice, an edge naming no node. Run at
        declaration and again on the definition row a run is built from."""
        names = [node.name for node in self.nodes]
        if len(set(names)) != len(names):
            raise ValueError(f"DAG spec names a node twice: {names}")
        known = set(names)
        upstreams: dict[str, set[str]] = {name: set() for name in names}
        for upstream, downstream in self.edges:
            if upstream not in known or downstream not in known:
                raise ValueError(
                    f"DAG spec edge {upstream!r} -> {downstream!r} names no node"
                )
            upstreams[downstream].add(upstream)
        for node in self.nodes:
            for key, value in node.kwargs.items():
                bound = binding_of(value)
                if bound is not None and bound not in upstreams[node.name]:
                    raise ValueError(
                        f"node {node.name} binds {key} to node {bound!r}, which is "
                        "not one of its upstreams"
                    )
            if node.map_over is not None and (
                binding_of(node.kwargs.get(node.map_over)) is None
            ):
                raise ValueError(
                    f"mapped node {node.name} expands {node.map_over!r}, which is not "
                    "an upstream node's result"
                )

    def digest(self) -> str:
        """The content digest of the spec's JSON
        (:func:`hyperdjango.canonical.content_digest`): equal for equal
        graphs -- a materialization run's version (a declared DAG's is
        :func:`dag_version`)."""
        return content_digest(self.to_json())


def dag_version(spec: DagSpec, params_schema: Mapping[str, JSONValue] | None) -> str:
    """A declared DAG's version (``spec_hash``): the content digest of its
    graph AND its params type's schema -- so a changed params class is a new
    version, like a changed graph."""
    document: dict[str, JSONValue] = {
        "spec": spec.to_json(),
        "params_schema": None if params_schema is None else dict(params_schema),
    }
    return content_digest(document)


@dataclass(frozen=True, slots=True)
class DeclaredDag:
    """A DAG as ``@dag`` declared it: what ``queue.dag(...)`` writes to
    ``jorb_dag_definition``, and what ``queue.schedule`` / ``trigger`` /
    ``backfill`` take."""

    name: str
    spec: DagSpec
    spec_hash: str
    max_active_runs: int | None
    max_active_jobs: int | None
    description: str | None
    #: ``module.qualname`` of the declaring function: who holds the name.
    origin: str
    #: The declared params type (``@dag(params=...)``), and its JSON Schema
    #: -- what the definition row stores and every run's params are
    #: validated against. None: params are any JSON object.
    params_model: type[BaseModel] | None = field(default=None, hash=False)
    params_schema: dict[str, JSONValue] | None = field(
        default=None, hash=False, compare=False
    )
    #: The run policies (``@dag(...)``): a run's SLA in seconds after
    #: ``sla_anchor``, its run timeout in seconds after its start, and the
    #: jobs (registered names) enqueued once when a run finishes, fails, or
    #: misses an SLA. None: none.
    sla_seconds: int | None = None
    sla_anchor: SlaAnchor = SlaAnchor.LOGICAL_AT
    run_timeout_seconds: int | None = None
    on_finished: str | None = None
    on_failed: str | None = None
    on_sla_miss: str | None = None
    #: Data-aware scheduling (``@dag(on_update=...)``): the assets whose new
    #: events start a run (trigger ``automation``), and when. None: none.
    on_update: OnUpdate | None = None
    #: Where its runs' node results are kept (``@dag(result_store=...)``,
    #: :mod:`hyperdjango.jobs.stored_results`): the definition records its
    #: name, copied onto each run. A job class's own store wins. None: inline.
    result_store: StoredResults | None = field(default=None, compare=False)

    def check_params(
        self, params: Mapping[str, JSONValue] | None
    ) -> dict[str, JSONValue]:
        """``params`` as this DAG's runs would be created with them -- a JSON
        object, valid against the declared params type -- or
        :class:`DagParamsInvalid` naming every field at fault."""
        return check_run_params(self.name, self.params_schema, params)

    def node(
        self,
        *,
        node_name: str | None = None,
        params: Mapping[str, JSONValue] | None = None,
        trigger_rule: TriggerRule | str | None = None,
        queue: str | None = None,
        priority: int | None = None,
        lane: str | None = None,
        sla_seconds: int | None = None,
        **refused: JSONValue,
    ) -> DAGNode:
        """A node, in the DAG whose ``@dag`` body is running, that starts a
        CHILD RUN of this DAG with ``params`` (validated now, against this
        DAG's params type) for its own run's logical instant and interval,
        and completes with it: finished when the child run finishes,
        dead-lettered when it fails, cancelled when it is cancelled. The node
        parks on the child run in 'waiting' and holds no worker; the run rows
        link both ways (``jorb_dag.parent_dag_id`` / ``parent_job_id``).

        A child-run node takes NO retry option: its outcome is its child
        run's, set by the run's gate, never by a worker's failure path, so a
        retry option is refused by name and the declaring DAG's
        ``node_defaults`` retry keys are left off it. The child DAG's own
        nodes carry the retries (and its ``node_defaults``)."""
        retry = sorted(set(refused).intersection(RETRY_OPTIONS))
        if retry:
            raise ValueError(
                f"{self.name}.node(): {retry} are retry options, and a child-run "
                "node is never retried by a worker -- its outcome is its child "
                "run's, set by the run's gate; give the retries to the child "
                "DAG's own nodes (or its node_defaults)"
            )
        if refused:
            raise TypeError(
                f"{self.name}.node(): {sorted(refused)} are not options of a child-run "
                "node (node_name, params, trigger_rule, queue, priority, lane, "
                "sla_seconds)"
            )
        options = {
            key: value
            for key, value in (("queue", queue), ("priority", priority), ("lane", lane))
            if value is not None
        }
        node = declare_node(
            CHILD_RUN_JOB,
            self.name,
            node_name=node_name,
            options=options,
            task_kwargs={"dag": self.name, "params": self.check_params(params)},
            target=None,
            trigger_rule=trigger_rule,
            sla_seconds=sla_seconds,
        )
        # The builder laid the DAG's node_defaults under the node's own
        # options; their retry keys never apply to a child-run node.
        node._job_options = {
            key: value
            for key, value in node._job_options.items()
            if key not in RETRY_OPTIONS
        }
        return node


def _dag_origin(declared: DeclaredDag) -> str:
    return declared.origin


class DagRegistry:
    """Every DAG this process declared, by name, on the platform's
    :class:`~hyperdjango.extensions.Registry` (locked, copy-on-write). A name
    another function declares is refused (:class:`DuplicateDagName`); the
    same function declaring it again (a reload re-running its module)
    replaces it."""

    def __init__(self) -> None:
        self._dags: Registry[str, DeclaredDag] = Registry(
            subject="DAG",
            call="@dag",
            origin=_dag_origin,
            refusal=DuplicateDagName,
        )

    def register(self, declared: DeclaredDag) -> None:
        self._dags.register(declared.name, declared)

    def get(self, name: str) -> DeclaredDag | None:
        return self._dags.get(name)

    def all_dags(self) -> dict[str, DeclaredDag]:
        """A copy of the registry (name -> declaration), for tooling."""
        return dict(self._dags.snapshot())

    def forget_module(self, module_name: str) -> None:
        """Drop every DAG declared from ``module_name`` (a harness that
        generated a module and removed it again)."""
        self._dags.forget_origin(module_name)


#: The process-wide registry ``@dag`` populates.
dag_registry = DagRegistry()

#: The builder of the DAG whose ``@dag`` body is running, if one is: where
#: ``some_job.node(...)`` adds its node.
_DECLARING: ContextVar[DAGBuilder | None] = ContextVar(
    "hyperdjango_jobs_declaring_dag", default=None
)


def check_node_options(
    where: str, options: Mapping[str, JSONValue]
) -> dict[str, JSONValue]:
    """``options`` as a declared node -- or a DAG's ``node_defaults`` -- may
    carry them, else ValueError naming ``where`` (``some_job.node()``,
    ``@dag('name') node_defaults``) and the option: only
    :data:`NODE_OPTIONS`, each a JSON value (the definition row stores them),
    its retry options a policy
    (:func:`~hyperdjango.jobs.retry_strategies.check_retry_policy`), so a
    typo is refused at declaration rather than at every run."""
    unknown = sorted(set(options) - NODE_OPTIONS)
    if unknown:
        raise ValueError(
            f"{where}: {unknown} are not DAG node options "
            f"(allowed: {sorted(NODE_OPTIONS)})"
        )
    for key, value in options.items():
        check_json(f"{where} {key}", value)
    try:
        check_retry_policy(
            options.get("retry_delay_seconds"),
            options.get("max_retry_delay_seconds"),
            options.get("retry_backoff"),
            retry_strategy=options.get("retry_strategy"),
            max_attempts=options.get("max_attempts"),
        )
    except (TypeError, ValueError) as refused:
        raise ValueError(f"{where}: {refused}") from refused
    return dict(options)


#: The one trigger rule under which a node runs only once EVERY upstream
#: finished -- so only under it is every bound upstream sure to have a
#: result. Every other rule can run the node with an upstream failed,
#: cancelled, skipped or not finished (``jorb_dag_node_verdict``), whose
#: binding then receives None.
_EVERY_UPSTREAM_FINISHED: Final = TriggerRule.ALL_FINISHED


def accepts_none(target: Callable[..., object], param: str) -> bool:
    """Whether ``target``'s parameter ``param`` takes None as a bound
    upstream result: unannotated, or an annotation the platform's validation
    engine accepts None for (``X | None``, ``Any``) -- judged through the
    same model a bound result is validated by at claim
    (:func:`bind_results`)."""
    model = _binding_model(target, param)
    if model is None:
        return True
    try:
        model.model_validate({"value": None})
    except ValidationErrors:
        return False
    return True


def refuse_unfinished_bindings(
    where: str,
    target: Callable[..., object],
    rule: TriggerRule,
    task_kwargs: Mapping[str, NodeArgument],
    map_over: str | None,
) -> None:
    """Refuse a node whose ``rule`` can run it before every upstream finished
    (every rule but all_finished) and that binds an upstream's result to a
    parameter whose annotation does not accept None -- the binding a node so
    released receives for an upstream that produced no result. The mapped
    argument of a mapped node is not one: its run's gate refuses to expand an
    upstream that did not finish."""
    if rule is _EVERY_UPSTREAM_FINISHED:
        return
    refused = sorted(
        key
        for key, value in task_kwargs.items()
        if isinstance(value, DAGNode)
        and key != map_over
        and not accepts_none(target, key)
    )
    if refused:
        raise ValueError(
            f"{where} with trigger_rule={rule.value!r}: the rule can run the "
            f"node before every upstream finished, and then a bound upstream that "
            f"produced no result is None -- {refused} "
            f"{'is' if len(refused) == 1 else 'are'} bound to an upstream's result "
            "and annotated not to accept None: annotate X | None, or keep the "
            "default rule all_finished"
        )


def declare_node(
    job_name: str,
    default_name: str,
    *,
    node_name: str | None,
    options: Mapping[str, JSONValue],
    task_kwargs: Mapping[str, NodeArgument],
    target: Callable[..., object] | None,
    trigger_rule: TriggerRule | str | None = None,
    short_circuit: bool = False,
    map_over: str | None = None,
    sla_seconds: int | None = None,
) -> DAGNode:
    """A node of ``job_name`` in the DAG being declared (the ``.node()`` /
    ``.expand()`` every ``@job`` carries). A node passed as an argument is
    an upstream whose result the argument is bound to; every other argument,
    and every option, must be a JSON value -- the definition row stores them
    -- and only :data:`NODE_OPTIONS` are options at all. ``map_over`` names
    the argument a mapped node expands over: a bound upstream's list.
    ``target`` is the job's task (``Job.typed_task()``; None for a child-run
    node, which binds nothing): a binding under a trigger rule that can run
    the node before every upstream finished must accept None
    (:func:`refuse_unfinished_bindings`)."""
    builder = _DECLARING.get()
    if builder is None:
        raise RuntimeError(
            f"{job_name}.node() makes a node of the DAG being declared: call it "
            "inside an @dag function's body (DAGBuilder.add builds an anonymous run)"
        )
    name = node_name if node_name is not None else default_name
    if NODE_NAME.match(name) is None:
        raise ValueError(
            f"node_name {name!r}: a node name is 1-255 letters, digits, '_', '.', "
            "':' or '-', starting with a letter or '_'"
        )
    check_node_options(f"{job_name}.node()", options)
    for key, value in task_kwargs.items():
        if not isinstance(value, (DAGNode, AssetValueRef)):
            check_json(f"{job_name}.node({key}=...)", value)
    if map_over is not None and not isinstance(task_kwargs.get(map_over), DAGNode):
        raise ValueError(
            f"{job_name}.expand({map_over}=...): the mapped argument is an upstream "
            "node, whose list result each child takes one element of"
        )
    if short_circuit and map_over is not None:
        raise ValueError(
            f"{job_name}.expand(): a mapped node cannot short-circuit (each child "
            "would decide for the same downstream)"
        )
    if target is not None:
        refuse_unfinished_bindings(
            f"{job_name}.node()",
            target,
            check_trigger_rule(trigger_rule),
            task_kwargs,
            map_over,
        )
    node = builder.add(
        job_name,
        task_kwargs,
        name=name,
        trigger_rule=trigger_rule,
        short_circuit=short_circuit,
        **dict(options),
    )
    node.map_over = map_over
    node.sla_seconds = check_run_limit(f"{job_name}.node(sla_seconds=...)", sla_seconds)
    return node


def declare_mapped_node(
    job_name: str,
    default_name: str,
    *,
    node_name: str | None,
    options: Mapping[str, JSONValue],
    task_kwargs: Mapping[str, NodeArgument],
    target: Callable[..., object],
    trigger_rule: TriggerRule | str | None = None,
    sla_seconds: int | None = None,
    map_over: str | None = None,
) -> DAGNode:
    """A MAPPED node of ``job_name`` (``some_job.expand(...)``): ``map_over``
    names the argument bound to an upstream node whose list result the run's
    gate expands into one child job per element (at most
    JOB_ENGINE_MAX_MAP_LENGTH) -- None when exactly one argument is an upstream
    node, which is then the mapped one. Every other argument is the same for
    every child, an upstream node among them included: each child receives
    that upstream's whole result (Airflow's ``.partial(x=upstream)``). Its
    downstream receives the children's results, in the list's order."""
    bound = [key for key, value in task_kwargs.items() if isinstance(value, DAGNode)]
    if map_over is None:
        if len(bound) != 1:
            raise ValueError(
                f"{job_name}.expand(): "
                + (
                    "the mapped argument is an upstream node, and none is given"
                    if not bound
                    else f"arguments {bound} are upstream nodes: name the one each "
                    "child takes an element of with map_over= (the others are "
                    "passed whole to every child)"
                )
            )
        map_over = bound[0]
    elif map_over not in bound:
        raise ValueError(
            f"{job_name}.expand(map_over={map_over!r}): the mapped argument is an "
            f"upstream node, whose list result each child takes one element of; "
            f"the upstream node arguments are {bound or 'none'}"
        )
    if check_trigger_rule(trigger_rule) is TriggerRule.ALWAYS:
        raise ValueError(
            f"{job_name}.expand(trigger_rule='always'): a mapped node expands its "
            f"upstream's list, so it waits for that upstream; 'always' waits for none"
        )
    return declare_node(
        job_name,
        default_name,
        node_name=node_name,
        options=options,
        task_kwargs=task_kwargs,
        target=target,
        trigger_rule=trigger_rule,
        map_over=map_over,
        sla_seconds=sla_seconds,
    )


def _spec_of(name: str, builder: DAGBuilder) -> DagSpec:
    """The validated spec of the graph ``builder`` holds for DAG ``name``:
    at least one node, acyclic, every node named once, every result binding
    naming an upstream of its node."""
    if not builder.nodes:
        raise ValueError(f"DAG {name!r} declares no nodes")
    builder.validate()
    seen: set[str] = set()
    for node in builder.nodes:
        if node.name is None:
            raise ValueError(
                f"DAG {name!r}: node {node.job_name} has no name (build declared "
                "nodes with some_job.node())"
            )
        if node.name in seen:
            raise ValueError(
                f"DAG {name!r}: two nodes are named {node.name!r}; pass "
                "node_name= to tell them apart"
            )
        seen.add(node.name)
    nodes = tuple(
        NodeSpec(
            name=str(node.name),
            job_name=node.job_name,
            kwargs=frozendict(node.kwargs),
            options=frozendict(node._job_options),
            trigger_rule=node.trigger_rule,
            short_circuit=node.short_circuit,
            map_over=node.map_over,
            sla_seconds=node.sla_seconds,
        )
        for node in builder.nodes
    )
    edges = tuple(
        sorted(
            (str(dep.name), str(node.name))
            for node in builder.nodes
            for dep in node.depends_on
        )
    )
    spec = DagSpec(nodes, edges)
    spec.check()
    return spec


def check_params_model(model: object) -> type[BaseModel]:
    """``model`` when it is a platform validation model class, else
    TypeError naming it: a DAG's params type is one."""
    if not isinstance(model, type) or not issubclass(model, BaseModel):
        raise TypeError(
            f"@dag(params=...) is a hyperdjango.validation BaseModel subclass, got "
            f"{model!r}"
        )
    return model


#: Each params schema's validating model, built once per distinct schema
#: (keyed by its JSON text): a run's params are validated against the schema
#: its definition row stores, so the process creating the run -- a
#: scheduler, the CLI -- need not import the application.
_PARAMS_MODELS: dict[str, type[BaseModel]] = {}


def _params_model_of(schema: Mapping[str, JSONValue]) -> type[BaseModel]:
    key = fast_json_dumps(dict(schema))
    model = _PARAMS_MODELS.get(key)
    if model is None:
        model = from_json_schema(dict(schema), name="DagParams")
        _PARAMS_MODELS[key] = model
    return model


def check_run_params(
    dag_name: str,
    schema: Mapping[str, JSONValue] | None,
    params: Mapping[str, JSONValue] | None,
) -> dict[str, JSONValue]:
    """A run's params: a JSON object, and -- when its DAG declares a params
    type (``schema``, its JSON Schema) -- valid against it through the
    platform's validation engine, with no key the type does not declare.
    The params are kept AS GIVEN (validation decides, it does not rewrite):
    a job reads them validated into the declared type as ``run.params``
    (:func:`typed_run_params`). :class:`DagParamsInvalid` names every field
    at fault."""
    document = check_params(params)
    if schema is None:
        return document
    problems: list[str] = []
    declared = schema.get("properties")
    if isinstance(declared, dict) and schema.get("additionalProperties") is not True:
        problems.extend(
            f"{key}: not a declared param (declared: {sorted(declared)})"
            for key in sorted(set(document) - set(declared))
        )
    try:
        _params_model_of(schema).model_validate(document)
    except ValidationErrors as refused:
        problems.extend(str(error) for error in refused.errors)
    if problems:
        raise DagParamsInvalid(dag_name, problems)
    return document


@overload
def dag(fn: Callable[[], object]) -> DeclaredDag: ...


@overload
def dag(
    fn: None = None,
    *,
    name: str | None = None,
    max_active_runs: int | None = None,
    max_active_jobs: int | None = None,
    description: str | None = None,
    params: type[BaseModel] | None = None,
    sla_seconds: int | None = None,
    sla_anchor: SlaAnchor | str = SlaAnchor.LOGICAL_AT,
    run_timeout_seconds: int | None = None,
    on_finished: type[Job] | None = None,
    on_failed: type[Job] | None = None,
    on_sla_miss: type[Job] | None = None,
    on_update: OnUpdate | None = None,
    result_store: StoredResults | None = None,
    node_defaults: Mapping[str, JSONValue] | None = None,
) -> Callable[[Callable[[], object]], DeclaredDag]: ...


def dag(
    fn: Callable[[], object] | None = None,
    *,
    name: str | None = None,
    max_active_runs: int | None = None,
    max_active_jobs: int | None = None,
    description: str | None = None,
    params: type[BaseModel] | None = None,
    sla_seconds: int | None = None,
    sla_anchor: SlaAnchor | str = SlaAnchor.LOGICAL_AT,
    run_timeout_seconds: int | None = None,
    on_finished: type[Job] | None = None,
    on_failed: type[Job] | None = None,
    on_sla_miss: type[Job] | None = None,
    on_update: OnUpdate | None = None,
    result_store: StoredResults | None = None,
    node_defaults: Mapping[str, JSONValue] | None = None,
) -> DeclaredDag | Callable[[Callable[[], object]], DeclaredDag]:
    """Declare a DAG: run ``fn``'s body once, now, collecting the nodes its
    ``some_job.node(...)`` calls make and the edges its ``>>`` make; validate
    the graph; register it as ``name`` (default: the function's name).

    ``max_active_runs`` caps how many of its runs run at once (a run over it
    is created 'queued' and admitted as one ends); ``max_active_jobs`` caps
    how many jobs of one run are queued, claimed or running at once. Both
    None: unlimited. ``params`` is the type of a run's params (a platform
    validation ``BaseModel``): every trigger, schedule, backfill and child
    run is refused by name when its params do not validate against it.

    The run policies (each copied onto a run as it is created; see
    :mod:`hyperdjango.jobs.run_policies`): ``sla_seconds`` is when a run is
    expected to have finished, counted from ``sla_anchor`` (the run's logical
    instant, or its start) -- a run (or a node with ``sla_seconds`` of its
    own) not finished by then is an SLA miss, recorded once and handed to
    ``on_sla_miss``; ``run_timeout_seconds`` fails a run still running that
    long after its start, cancelling its live jobs. ``on_finished`` and
    ``on_failed`` are jobs enqueued once when a run finishes or fails, in the
    transaction that stores the outcome. A callback is an ``@job`` whose task
    takes ``dag_run_id``, ``dag`` and ``outcome`` (``on_sla_miss``:
    ``dag_run_id``, ``dag``, ``node`` -- None for the run's own SLA -- and
    ``sla_miss_id``); refused by name now when it does not.

    ``on_update=OnUpdate("orders_daily", mode="all")`` schedules the DAG on
    DATA (Airflow's datasets): automation starts a run (trigger
    ``automation``, its params empty -- refused now when the params type
    requires any) once any / all of those assets have a new materialization
    or observation since its last such run (``hyperdjango.jobs.automation``).

    ``result_store=StoredResults(storage)`` keeps every node's result in that
    storage rather than in ``jorb.result`` (:mod:`hyperdjango.jobs.stored_results`):
    a downstream node, ``wait_for_result`` and ``self.run.upstream`` read it
    back transparently. A job class declaring its own store keeps its own.

    ``node_defaults={"max_attempts": 4, "retry_delay_seconds": 300}`` are
    node options (:data:`NODE_OPTIONS`; Airflow's ``default_args``) every
    node of the DAG takes unless it names its own: each node's options are
    ``{**node_defaults, **its own}``, stored so in the definition, so a
    changed default is a new ``spec_hash``. Checked now like a node's own
    options (an unknown key, a value with no JSON form or a retry option
    that is no policy is refused by name). A retry option neither a node nor
    the defaults name is the job class's declared setting, else the
    worker's (:func:`~hyperdjango.jobs.retry_strategies.resolve_retry_columns`).
    A child-run node (``other_dag.node()``) takes none of the retry keys:
    its outcome is its child run's, never a worker's retry.

    Answers the :class:`DeclaredDag` (which replaces the function at its
    name)."""

    def declare(body: Callable[[], object]) -> DeclaredDag:
        dag_name = check_dag_name(name if name is not None else body.__name__)
        defaults = check_node_options(
            f"@dag({dag_name!r}) node_defaults", node_defaults or {}
        )
        if result_store is not None:
            register_result_store(result_store)
        runs = check_run_limit("max_active_runs", max_active_runs)
        jobs = check_run_limit("max_active_jobs", max_active_jobs)
        sla = check_run_limit("sla_seconds", sla_seconds)
        run_timeout = check_run_limit("run_timeout_seconds", run_timeout_seconds)
        anchor = SlaAnchor(sla_anchor)
        model = None if params is None else check_params_model(params)
        if on_update is not None and not isinstance(on_update, OnUpdate):
            raise TypeError(f"@dag(on_update=...) is an OnUpdate, got {on_update!r}")
        outcome_kwargs: dict[str, Any] = {
            "dag_run_id": 0,
            "dag": dag_name,
            "outcome": DagRunState.FINISHED.value,
        }
        miss_kwargs: dict[str, Any] = {
            "dag_run_id": 0,
            "dag": dag_name,
            "node": None,
            "sla_miss_id": 0,
        }
        finished_job = (
            None
            if on_finished is None
            else callback_job_name("on_finished", on_finished, outcome_kwargs)
        )
        failed_job = (
            None
            if on_failed is None
            else callback_job_name("on_failed", on_failed, outcome_kwargs)
        )
        miss_job = (
            None
            if on_sla_miss is None
            else callback_job_name("on_sla_miss", on_sla_miss, miss_kwargs)
        )
        # The defaults are the builder's common options: DAGBuilder.add lays
        # each node's own over them, so they reach the spec (and its hash) as
        # each node's options.
        builder = DAGBuilder(dag_name, **defaults)
        token = _DECLARING.set(builder)
        try:
            body()
        finally:
            _DECLARING.reset(token)
        spec = _spec_of(dag_name, builder)
        schema = None if model is None else model.model_json_schema()
        declared = DeclaredDag(
            name=dag_name,
            spec=spec,
            spec_hash=dag_version(spec, schema),
            max_active_runs=runs,
            max_active_jobs=jobs,
            description=description,
            origin=f"{body.__module__}.{body.__qualname__}",
            params_model=model,
            params_schema=schema,
            sla_seconds=sla,
            sla_anchor=anchor,
            run_timeout_seconds=run_timeout,
            on_finished=finished_job,
            on_failed=failed_job,
            on_sla_miss=miss_job,
            on_update=on_update,
            result_store=result_store,
        )
        if on_update is not None:
            # An automation run's params are empty: a params type requiring
            # any is refused here, by name, not at every update.
            declared.check_params({})
        dag_registry.register(declared)
        return declared

    if fn is None:
        return declare
    return declare(fn)


# =============================================================================
# The run context a job reads
# =============================================================================


class NoRunContext(LookupError):
    """A job asked for its run (``Job.require_run()``, :func:`require_run`)
    and is in none: it is neither a DAG run's node nor a schedule's firing,
    or the code asking runs outside a job."""


@dataclass(frozen=True, slots=True)
class RunContext:
    """What a job knows about the run it is part of: ``Job.run`` (and
    :func:`current_run` for a function job; ``Job.require_run()`` and
    :func:`require_run` answer it or refuse by name when there is none).

    For a DAG run's job: the run's id, its DAG's name, this job's node name
    (and, for a mapped node's child, its index), the run's logical instant,
    its data interval, its params, what triggered it, and the results of its
    direct upstream nodes that finished, by node name (an anonymous
    DAGBuilder run has no logical instant, interval or trigger). For a job a
    schedule fired: the tick as the logical instant, the interval from the
    previous tick to it, no params, trigger ``schedule``. Read once, when the
    job is claimed."""

    dag_run_id: int | None
    dag_name: str | None
    node: str | None
    logical_at: datetime | None
    interval_start: datetime | None
    interval_end: datetime | None
    #: The run's params: when its DAG declares a params type
    #: (``@dag(params=Model)``), validated into it -- the declared class
    #: itself when this process declares the DAG, else a model built from
    #: the definition's stored JSON Schema, with the same fields; otherwise
    #: the params as given, a read-only mapping. ``params_as(Model)`` answers
    #: them typed as ``Model``.
    params: BaseModel | frozendict[str, JSONValue]
    #: The params exactly as the run stores them (``jorb_dag.params``),
    #: whether or not its DAG declares a type.
    raw_params: frozendict[str, JSONValue]
    trigger: DagRunTrigger | None
    #: A mapped node's child: its element's index in the mapped list.
    map_index: int | None = None
    #: The stored results of this node's DIRECT upstream nodes that
    #: finished, by node name (a mapped upstream's is its children's results,
    #: in order). An upstream that was skipped, failed or has not finished is
    #: absent -- only a trigger rule other than all_finished lets a node run
    #: before every upstream finished. A mapped node's CHILD reads its mapped
    #: node's upstreams: the list it maps over, whole, under that node's name,
    #: and every other upstream the mapped node binds or follows; its own
    #: element is its mapped argument (and ``map_index`` its position).
    upstream: frozendict[str, JSONValue] = field(default_factory=frozendict)
    #: The name of the StoredResults the run keeps its node results in
    #: (``@dag(result_store=...)``); None: inline.
    result_store: str | None = None

    def params_as[M: BaseModel](self, model: type[M]) -> M:
        """The run's params as ``model``: :attr:`params` itself when it is
        one already (the DAG declares ``model`` in this process), else
        :attr:`raw_params` validated into it through the platform's
        validation engine -- :class:`DagParamsInvalid` naming every field at
        fault when they do not fit."""
        if isinstance(self.params, model):
            return self.params
        try:
            return model.model_validate(dict(self.raw_params))
        except ValidationErrors as refused:
            raise DagParamsInvalid(
                self.dag_name or "(no DAG)",
                [f"as {model.__qualname__}: {error}" for error in refused.errors],
            ) from refused


#: The run context of the job running in this flow (a function job's task
#: reads it through current_run(); a Job subclass also has self.run).
_CURRENT_RUN: ContextVar[RunContext | None] = ContextVar(
    "hyperdjango_jobs_run", default=None
)


def current_run() -> RunContext | None:
    """The run context of the job running in this flow -- what a function
    job (no ``self``) reads instead of ``self.run``; None outside a job, and
    for a job that is neither a DAG run's nor a schedule's. A job that is
    always one reads :func:`require_run` instead."""
    return _CURRENT_RUN.get()


def require_run() -> RunContext:
    """The run context of the job running in this flow (:func:`current_run`),
    or :class:`NoRunContext` when there is none: the typed accessor a
    function job that is always a DAG node or a schedule's firing reads, with
    no None to check."""
    context = _CURRENT_RUN.get()
    if context is None:
        raise NoRunContext(
            "require_run(): no run context in this flow -- it is read inside a "
            "job of a DAG run or of a schedule's firing, and this is neither"
        )
    return context


def bind_run_context(context: RunContext | None) -> None:
    """Make ``context`` the flow's run context (the worker, inside the job's
    own context, before the task runs)."""
    _CURRENT_RUN.set(context)


#: The run row a DAG run's job reads its context from, by primary key, with
#: its definition's params schema and the results of the job's finished,
#: named upstream nodes ($2) by their edges -- one round trip, bounded by the
#: node's own upstream edges. A mapped node's child ($3, its map_index, not
#: NULL) has no upstream edge of its own: it reads its mapped node's (the
#: one row whose edge points at the child), so its bindings resolve against
#: the upstreams the mapped node declared.
RUN_CONTEXT_SQL: Final = """
    SELECT r.id, r.name, r.logical_at, r.interval_start, r.interval_end,
           r.params, r.trigger, r.result_store, r.params_schema,
           (SELECT jsonb_object_agg(u.dag_node, u.result)
              FROM jorb_dependency d
              JOIN jorb u ON u.id = d.depends_on
             WHERE d.job_id = CASE
                       WHEN $3::integer IS NULL THEN $2
                       ELSE (SELECT m.job_id
                               FROM jorb_dependency m
                              WHERE m.depends_on = $2)
                   END
               AND u.state = 'finished'
               AND u.dag_node IS NOT NULL
               AND u.map_index IS NULL) AS upstream
      FROM jorb_dag r
     WHERE r.id = $1
"""


def typed_run_params(
    dag_name: str,
    schema: Mapping[str, JSONValue] | None,
    params: frozendict[str, JSONValue],
) -> BaseModel | frozendict[str, JSONValue]:
    """A run's params as its job reads them (``RunContext.params``):
    ``schema`` is the params type the run was created under
    (``jorb_dag.params_schema``). With none, the mapping itself; otherwise
    validated into the declared class when this process declares DAG
    ``dag_name``, else into the model built from ``schema``.

    A process that declares the DAG with a params type OTHER than the run's
    -- a newer worker on an older run, or the other way round -- refuses it
    (:class:`DagParamsDrift`, naming both): its class is a definition
    version the run was not created under, and reading the params through
    it could default or rename fields silently. Params that do not fit the
    run's own type are :class:`DagParamsInvalid`, naming every field."""
    declared = dag_registry.get(dag_name)
    if declared is not None and _schema_digest(
        declared.params_schema
    ) != _schema_digest(schema):
        raise DagParamsDrift(
            dag_name,
            [
                "this process declares it with params "
                + (
                    "of no declared type"
                    if declared.params_model is None
                    else f"type {declared.params_model.__qualname__}"
                )
                + ", and the run was created under "
                + ("no params type" if schema is None else "another params type")
                + f" (definition version {declared.spec_hash[:12]} here): run it on "
                "workers declaring the version it was created under, or cancel it "
                "and trigger it again",
            ],
        )
    if schema is None:
        return params
    model = (
        declared.params_model
        if declared is not None and declared.params_model is not None
        else _params_model_of(schema)
    )
    try:
        return model.model_validate(dict(params))
    except ValidationErrors as refused:
        raise DagParamsInvalid(
            dag_name, [str(error) for error in refused.errors]
        ) from refused


def _schema_digest(schema: Mapping[str, JSONValue] | None) -> str | None:
    """A params schema's content digest (None: no declared type): how a
    declared schema and the one a run stores are compared, whatever key order
    the store gave back."""
    return None if schema is None else content_digest(dict(schema))


async def load_run_context(db: Database, job: Mapping[str, Any]) -> RunContext | None:
    """The run context of the claimed row ``job``: its DAG run's (one
    primary-key read, with its finished upstreams' results -- a stored one
    read back from its store, :func:`~hyperdjango.jobs.stored_results.resolve_stored`
    -- and its params typed, :func:`typed_run_params`), its schedule tick's,
    or None."""
    dag_id = job["dag_id"]
    if dag_id is not None:
        row = await db.query_one(RUN_CONTEXT_SQL, dag_id, job["id"], job["map_index"])
        if row is None:
            return None
        trigger = row["trigger"]
        upstream: dict[str, JSONValue] = dict(row["upstream"] or {})
        for node_name, result in upstream.items():
            upstream[node_name] = await resolve_stored(db, result)
        raw_params: frozendict[str, JSONValue] = frozendict(row["params"] or {})
        return RunContext(
            dag_run_id=int(row["id"]),
            dag_name=row["name"],
            node=job["dag_node"],
            logical_at=row["logical_at"],
            interval_start=row["interval_start"],
            interval_end=row["interval_end"],
            params=typed_run_params(row["name"], row["params_schema"], raw_params),
            raw_params=raw_params,
            trigger=None if trigger is None else DagRunTrigger(trigger),
            map_index=job["map_index"],
            upstream=frozendict(upstream),
            result_store=row["result_store"],
        )
    if job["schedule_id"] is not None:
        return RunContext(
            dag_run_id=None,
            dag_name=None,
            node=None,
            logical_at=job["scheduled_at"],
            interval_start=job["interval_start"],
            interval_end=job["scheduled_at"],
            params=frozendict(),
            raw_params=frozendict(),
            trigger=DagRunTrigger.SCHEDULE,
        )
    return None


class _Binding(BaseModel):
    """A bound upstream result, typed: each task parameter a result is bound
    to gets a subclass whose ``value`` is that parameter's annotation."""

    value: object


#: (task callable, parameter) -> its binding model, built once.
_BINDING_MODELS: dict[tuple[Callable[..., object], str], type[_Binding]] = {}


def _binding_model(target: Callable[..., object], param: str) -> type[_Binding] | None:
    """The model a result bound to ``target``'s ``param`` is validated
    through: ``param``'s annotation as the value's type; None when the
    parameter is not annotated."""
    model = _BINDING_MODELS.get((target, param))
    if model is None:
        annotation = get_annotations(target, format=Format.FORWARDREF).get(param)
        if annotation is None:
            return None
        if isinstance(annotation, str):
            # A module with `from __future__ import annotations` stores the
            # annotation's text: it is resolved in the task's own module.
            annotation = ForwardRef(annotation, module=target.__module__)
        if isinstance(annotation, ForwardRef):
            try:
                annotation = annotation.evaluate()
            except NameError as unresolved:
                raise BindingRefused(
                    f"{param} is bound to an upstream result, and its annotation "
                    f"{annotation.__forward_arg__!r} does not resolve in "
                    f"{target.__module__} ({unresolved}): a bound parameter's "
                    "type is checked, so it must name a type at run time"
                ) from unresolved
        model = type(
            f"{target.__qualname__}.{param}",
            (_Binding,),
            {"__annotations__": {"value": annotation}, "__module__": __name__},
        )
        _BINDING_MODELS[(target, param)] = model
    return model


def bind_results(
    target: Callable[..., object],
    kwargs: Mapping[str, JSONValue],
    context: RunContext | None,
) -> dict[str, object]:
    """``kwargs`` with each result binding (``{"$node": name}``) replaced by
    that upstream's result from ``context`` -- None for an upstream that did
    not finish -- validated, where ``target`` (the task) annotates the
    parameter, through the platform's validation engine: a dict bound to a
    ``BaseModel`` parameter arrives as the model, a value of the wrong type
    is :class:`BindingRefused` naming the node, the parameter and why."""
    bound: dict[str, object] = dict(kwargs)
    for key, value in kwargs.items():
        node = binding_of(value)
        if node is None:
            continue
        if context is None or context.dag_run_id is None:
            raise BindingRefused(
                f"{key} is bound to node {node!r}'s result, and only a DAG run's "
                "node has upstream results"
            )
        bound[key] = typed_binding(
            target, key, context.upstream.get(node), f"node {node!r}'s result"
        )
    return bound


def typed_binding(
    target: Callable[..., object], param: str, value: JSONValue, source: str
) -> object:
    """``value`` -- bound to ``target``'s parameter ``param`` from ``source``
    (a node's result, an upstream asset's value) -- validated through the
    platform's validation engine against the parameter's annotation (as it
    is when unannotated): a dict bound to a ``BaseModel`` parameter arrives
    as the model; a value of the wrong type is :class:`BindingRefused`
    naming the parameter, the source and why."""
    model = _binding_model(target, param)
    if model is None:
        return value
    try:
        return model.model_validate({"value": value}).value
    except ValidationErrors as refused:
        raise BindingRefused(
            f"{param} is bound to {source}, which does not satisfy its annotation: "
            f"{'; '.join(str(e) for e in refused.errors)}"
        ) from refused


# =============================================================================
# Writing a run
# =============================================================================

#: An anonymous run, running -- or, with no jobs at all, finished already:
#: nothing in it will ever move, so its outcome is decided as it is written.
INSERT_ANONYMOUS_RUN_SQL: Final = """
    INSERT INTO jorb_dag (name, metadata, state, started_at, finished_at)
    VALUES ($1, $2, $3, now(), CASE WHEN $3 = 'finished' THEN now() END)
    RETURNING id
"""

#: The definition a declared run is built from, locked: creators of one
#: DAG's runs serialise here, so the unique (definition_id, logical_at) probe
#: below always sees a committed rival, and run admission
#: (jorb_admit_dag_runs) takes the same lock.
LOCK_DEFINITION_SQL: Final = """
    SELECT * FROM jorb_dag_definition WHERE name = $1 FOR NO KEY UPDATE
"""

#: A declared DAG's run, 'queued' until admission says otherwise -- or no
#: row at all when one already exists for the logical instant.
INSERT_DECLARED_RUN_SQL: Final = """
    INSERT INTO jorb_dag (
        name, definition_id, state, logical_at, interval_start, interval_end,
        params, trigger, schedule_id, backfill_id, spec, spec_hash,
        max_active_jobs, max_map_length, parent_dag_id, parent_job_id,
        sla_seconds, sla_anchor, on_sla_miss, run_timeout_seconds, on_finished,
        on_failed, result_store, params_schema
    ) VALUES ($1, $2, 'queued', $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13,
              $14, $15, $16, $17, $18, $19, $20, $21, $22, $23)
    ON CONFLICT (definition_id, logical_at) WHERE definition_id IS NOT NULL
    DO NOTHING
    RETURNING id
"""

EXISTING_RUN_SQL: Final = """
    SELECT id FROM jorb_dag WHERE definition_id = $1 AND logical_at = $2
"""

INSERT_EDGES_SQL: Final = """
    INSERT INTO jorb_dependency (job_id, depends_on)
    SELECT * FROM UNNEST($1::bigint[], $2::bigint[])
"""

RELEASE_DAG_SQL: Final = "SELECT jorb_release_dag($1)"
ADMIT_DAG_RUNS_SQL: Final = "SELECT jorb_admit_dag_runs($1)"


@dataclass(frozen=True, slots=True)
class RunJob:
    """One job a run writes: its job, arguments, enqueue options, node name
    (None for an anonymous run's unnamed node) and control flow."""

    job_name: str
    kwargs: Mapping[str, Any]
    options: Mapping[str, Any]
    node: str | None
    trigger_rule: TriggerRule = TriggerRule.ALL_FINISHED
    short_circuit: bool = False
    map_over: str | None = None

    @property
    def map_source(self) -> str | None:
        """A mapped node's upstream: the node its mapped argument binds."""
        if self.map_over is None:
            return None
        return binding_of(self.kwargs[self.map_over])

    @property
    def plain(self) -> bool:
        """True for a node with no control flow of its own: an all_finished
        node that neither short-circuits nor maps, whose columns the enqueue
        already wrote."""
        return (
            self.trigger_rule is TriggerRule.ALL_FINISHED
            and not self.short_circuit
            and self.map_over is None
        )


#: The control flow of a run's nodes, set on the rows the enqueue just wrote
#: -- only for the nodes that declare any, so the enqueue statement every job
#: shares never carries these columns. ($1 ids, $2 rules, $3 short-circuits,
#: $4 mapped arguments, $5 the upstreams they map over)
SET_NODE_FLOW_SQL: Final = """
    UPDATE jorb j
       SET trigger_rule = NULLIF(flow.rule, 'all_finished'),
           short_circuit = flow.short_circuit,
           map_over = flow.map_over,
           map_source = flow.map_source,
           updated_at = now()
      FROM UNNEST($1::bigint[], $2::text[], $3::boolean[], $4::text[], $5::text[])
           AS flow(id, rule, short_circuit, map_over, map_source)
     WHERE j.id = flow.id
"""


async def write_run_jobs(
    client: JobClient, writer: Database, dag_id: int, jobs: Sequence[RunJob]
) -> list[int]:
    """Write ``jobs`` as run ``dag_id``'s, 'waiting', in ONE statement
    through the client's row builder (every enqueue check, the client's
    priority ceiling and app version), then the control flow of the nodes
    that declare any; their ids, in order."""
    if not jobs:
        return []
    batch: list[tuple[str, dict[str, Any], dict[str, Any]]] = []
    for run_job in jobs:
        _refuse_options(run_job.job_name, run_job.options)
        batch.append(
            (
                run_job.job_name,
                dict(run_job.kwargs),
                {**run_job.options, "dag_id": dag_id, "dag_node": run_job.node},
            )
        )
    rows = client._build_batch_rows(batch, None)
    job_ids = await client._insert_batch_rows(writer, rows)
    flowing = [
        (job_id, run_job)
        for job_id, run_job in zip(job_ids, jobs, strict=True)
        if not run_job.plain
    ]
    if flowing:
        await writer.execute(
            SET_NODE_FLOW_SQL,
            [job_id for job_id, _ in flowing],
            [run_job.trigger_rule.value for _, run_job in flowing],
            [run_job.short_circuit for _, run_job in flowing],
            [run_job.map_over for _, run_job in flowing],
            [run_job.map_source for _, run_job in flowing],
        )
    return job_ids


async def write_run_edges(writer: Database, edges: Sequence[tuple[int, int]]) -> None:
    """Write ``(job_id, depends_on)`` edges in one statement."""
    if edges:
        await writer.execute(
            INSERT_EDGES_SQL, [job for job, _ in edges], [dep for _, dep in edges]
        )


@dataclass(frozen=True, slots=True)
class DagRunCreated:
    """What a trigger came to: the run for its logical instant, and whether
    this call created it (False: one already existed, and was answered).
    The answer of every verb that starts a run -- the client's, the admin
    API's, the web's and the CLI's ``trigger`` alike."""

    dag_id: int
    created: bool

    def to_json(self) -> dict[str, JSONValue]:
        return {"dag_id": self.dag_id, "created": self.created}


async def create_dag_run(
    client: JobClient,
    dag_name: str,
    *,
    logical_at: datetime,
    interval_start: datetime,
    interval_end: datetime,
    params: Mapping[str, JSONValue] | None,
    trigger: DagRunTrigger,
    schedule_id: int | None = None,
    backfill_id: int | None = None,
    tenant: TenantRef | None | InheritTenant = InheritTenant.INHERIT,
    run_at: datetime | None = None,
    parent_dag_id: int | None = None,
    parent_job_id: int | None = None,
) -> DagRunCreated:
    """Start a run of the declared DAG ``dag_name`` for ``logical_at`` -- or
    answer the one that exists for it (one run per logical instant).

    ONE transaction on the client's Database (a savepoint of one the caller
    holds -- the outbox path): the definition row locked, ``params``
    validated against its declared params type (:class:`DagParamsInvalid`
    names every field at fault), the run inserted 'queued' with the
    definition's spec, version and max_active_jobs and this process's
    ``JOB_ENGINE_MAX_MAP_LENGTH``, its jobs written 'waiting' (every node without a
    queue of its own on the definition's queue, each in ``tenant``), its
    edges, and admission (``jorb_admit_dag_runs``: running at once when the
    DAG has room). Built from the definition row alone, so any process can
    trigger it. ``parent_dag_id`` / ``parent_job_id`` make it a CHILD run of
    that run's node (trigger ``parent``). :class:`DagNotDeclared` when no
    definition names it."""
    check_aware("logical_at", logical_at)
    check_aware("interval_start", interval_start)
    check_aware("interval_end", interval_end)
    if interval_end < interval_start:
        raise ValueError(
            f"a data interval ends at or after its start, got {interval_start} .. "
            f"{interval_end}"
        )
    database = client.db
    async with database.transaction():
        definition = await database.query_one(LOCK_DEFINITION_SQL, dag_name)
        if definition is None:
            raise DagNotDeclared(dag_name)
        document = check_run_params(dag_name, definition["params_schema"], params)
        definition_id = int(definition["id"])
        dag_id = await database.query_val(
            INSERT_DECLARED_RUN_SQL,
            dag_name,
            definition_id,
            logical_at,
            interval_start,
            interval_end,
            document,
            trigger.value,
            schedule_id,
            backfill_id,
            definition["spec"],
            definition["spec_hash"],
            definition["max_active_jobs"],
            int(get_setting("JOB_ENGINE_MAX_MAP_LENGTH")),
            parent_dag_id,
            parent_job_id,
            definition["sla_seconds"],
            definition["sla_anchor"],
            definition["on_sla_miss"],
            definition["run_timeout_seconds"],
            definition["on_finished"],
            definition["on_failed"],
            definition["result_store"],
            definition["params_schema"],
        )
        if dag_id is None:
            existing: int = await database.query_val(
                EXISTING_RUN_SQL, definition_id, logical_at
            )
            return DagRunCreated(int(existing), False)
        spec = DagSpec.from_json(definition["spec"])
        extra: dict[str, Any] = {}
        if tenant is not InheritTenant.INHERIT:
            extra["tenant"] = tenant
        if run_at is not None:
            extra["run_at"] = run_at
        job_ids = await write_run_jobs(
            client,
            database,
            int(dag_id),
            [
                RunJob(
                    node.job_name,
                    node.kwargs,
                    {"queue": definition["queue"], **node.options, **extra},
                    node.name,
                    node.trigger_rule,
                    node.short_circuit,
                    node.map_over,
                )
                for node in spec.nodes
            ],
        )
        by_name = dict(zip((node.name for node in spec.nodes), job_ids, strict=True))
        await write_run_edges(
            database,
            [
                (by_name[downstream], by_name[upstream])
                for upstream, downstream in spec.edges
            ],
        )
        await database.query_val(ADMIT_DAG_RUNS_SQL, definition_id)
        await schedule_run_deadlines(
            database,
            dag_id=int(dag_id),
            trigger=trigger,
            logical_at=logical_at,
            sla_seconds=definition["sla_seconds"],
            sla_anchor=SlaAnchor(definition["sla_anchor"]),
            run_timeout_seconds=definition["run_timeout_seconds"],
            node_slas=[
                NodeSla(by_name[node.name], node.sla_seconds)
                for node in spec.nodes
                if node.sla_seconds is not None
            ],
        )
    DAG_RUNS_CREATED.inc_tuple((trigger.value,))
    logger.info(
        f"DAG {dag_name!r}: run {dag_id} for {logical_at.isoformat()} "
        f"({trigger.value}, {len(job_ids)} jobs)"
    )
    return DagRunCreated(int(dag_id), True)


# =============================================================================
# Reading runs
# =============================================================================

#: One run with its job counts (the jorb_dag_status view).
DAG_RUN_SQL: Final = "SELECT * FROM jorb_dag_status WHERE dag_id = $1"

#: Runs, newest first: one DAG's ($1 name, NULL: every DAG), in one state ($2,
#: NULL: any), at most $3.
DAG_RUNS_SQL: Final = """
    SELECT * FROM jorb_dag_status
     WHERE ($1::text IS NULL OR name = $1)
       AND ($2::text IS NULL OR state = $2)
     ORDER BY created_at DESC, dag_id DESC
     LIMIT $3
"""

#: The runs a run's nodes started ($1 the parent run), with their counts.
DAG_CHILD_RUNS_SQL: Final = """
    SELECT * FROM jorb_dag_status WHERE parent_dag_id = $1 ORDER BY dag_id
"""

#: One page of a run's jobs, each with the ids of the jobs it waits on and
#: its asset value bindings. ($1 run, $2 limit, $3 offset)
DAG_RUN_JOBS_SQL: Final = """
    SELECT j.id, j.dag_node, j.map_index, j.job_name, j.state, j.trigger_rule,
           j.upstream_failed, j.branch, j.skips_downstream,
           j.created_at, j.started_at, j.finished_at, j.error_message,
           ARRAY(SELECT d.depends_on FROM jorb_dependency d
                  WHERE d.job_id = j.id ORDER BY d.depends_on) AS depends_on,
           COALESCE((SELECT jsonb_agg(jsonb_build_object(
                                'param', v.param, 'asset_key', v.asset_key,
                                'asset_partition', v.asset_partition,
                                'event_id', v.event_id) ORDER BY v.param)
                       FROM jorb_node_asset_value v
                      WHERE v.job_id = j.id), '[]'::jsonb) AS asset_values
      FROM jorb j
     WHERE j.dag_id = $1
     ORDER BY j.id
     LIMIT $2 OFFSET $3
"""

#: The jobs one read of a run carries unless asked for another page.
DEFAULT_RUN_JOBS_PAGE: Final = 100


def _iso(value: datetime | None) -> str | None:
    return None if value is None else value.isoformat()


@dataclass(frozen=True, slots=True)
class DagRun:
    """One DAG run as every surface answers it: the row's facts and its
    jobs' counts (``jorb_dag_status``). ``state`` is the run's stored outcome.

    THE run shape: the client, the admin API, the web's JSON and the CLI's
    ``--json`` all answer a run as this, and :meth:`to_json` is its wire form
    (the id is ``dag_id`` there, as in the column and every route). A run's
    detail (:class:`DagRunDetail`) is this plus its graph and a page of its
    jobs."""

    dag_id: int
    name: str | None
    state: DagRunState
    definition_id: int | None
    logical_at: datetime | None
    interval_start: datetime | None
    interval_end: datetime | None
    trigger: DagRunTrigger | None
    spec_hash: str | None
    params: frozendict[str, JSONValue]
    created_at: datetime
    finished_at: datetime | None
    total_jobs: int
    finished_jobs: int
    dead_lettered_jobs: int
    cancelled_jobs: int
    skipped_jobs: int
    pending_jobs: int
    #: A child run's parent run and the node of it that started this run.
    parent_dag_id: int | None
    parent_job_id: int | None

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> DagRun:
        trigger = row["trigger"]
        return cls(
            dag_id=int(row["dag_id"]),
            name=row["name"],
            state=DagRunState(row["state"]),
            definition_id=row["definition_id"],
            logical_at=row["logical_at"],
            interval_start=row["interval_start"],
            interval_end=row["interval_end"],
            trigger=None if trigger is None else DagRunTrigger(trigger),
            spec_hash=row["spec_hash"],
            params=frozendict(row["params"] or {}),
            created_at=row["created_at"],
            finished_at=row["finished_at"],
            total_jobs=int(row["total_jobs"]),
            finished_jobs=int(row["finished_jobs"]),
            dead_lettered_jobs=int(row["dead_lettered_jobs"]),
            cancelled_jobs=int(row["cancelled_jobs"]),
            skipped_jobs=int(row["skipped_jobs"]),
            pending_jobs=int(row["pending_jobs"]),
            parent_dag_id=row["parent_dag_id"],
            parent_job_id=row["parent_job_id"],
        )

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "dag_id": self.dag_id,
            "name": self.name,
            "state": self.state.value,
            "definition_id": self.definition_id,
            "logical_at": _iso(self.logical_at),
            "interval_start": _iso(self.interval_start),
            "interval_end": _iso(self.interval_end),
            "trigger": None if self.trigger is None else self.trigger.value,
            "spec_hash": self.spec_hash,
            "params": dict(self.params),
            "created_at": self.created_at.isoformat(),
            "finished_at": _iso(self.finished_at),
            "total_jobs": self.total_jobs,
            "finished_jobs": self.finished_jobs,
            "dead_lettered_jobs": self.dead_lettered_jobs,
            "cancelled_jobs": self.cancelled_jobs,
            "skipped_jobs": self.skipped_jobs,
            "pending_jobs": self.pending_jobs,
            "parent_dag_id": self.parent_dag_id,
            "parent_job_id": self.parent_job_id,
        }


@dataclass(frozen=True, slots=True)
class DagRunJob:
    """One job of a run, as its detail lists it: its node (and map index), its
    state and control flow, the ids of the jobs it waits on, and its asset
    value bindings (each parameter's asset, partition and the materialization
    its value came from)."""

    job_id: int
    dag_node: str | None
    map_index: int | None
    job_name: str
    state: str
    trigger_rule: str | None
    upstream_failed: bool
    branch: JSONValue
    skips_downstream: bool
    created_at: datetime
    started_at: datetime | None
    finished_at: datetime | None
    error_message: str | None
    depends_on: tuple[int, ...]
    asset_values: tuple[frozendict[str, JSONValue], ...]

    @classmethod
    def of(cls, row: Mapping[str, Any]) -> DagRunJob:
        return cls(
            job_id=int(row["id"]),
            dag_node=row["dag_node"],
            map_index=row["map_index"],
            job_name=row["job_name"],
            state=row["state"],
            trigger_rule=row["trigger_rule"],
            upstream_failed=bool(row["upstream_failed"]),
            branch=row["branch"],
            skips_downstream=bool(row["skips_downstream"]),
            created_at=row["created_at"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error_message=row["error_message"],
            depends_on=tuple(int(d) for d in row["depends_on"] or ()),
            asset_values=tuple(frozendict(v) for v in row["asset_values"] or ()),
        )

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "job_id": self.job_id,
            "dag_node": self.dag_node,
            "map_index": self.map_index,
            "job_name": self.job_name,
            "state": self.state,
            "trigger_rule": self.trigger_rule,
            "upstream_failed": self.upstream_failed,
            "branch": self.branch,
            "skips_downstream": self.skips_downstream,
            "created_at": self.created_at.isoformat(),
            "started_at": _iso(self.started_at),
            "finished_at": _iso(self.finished_at),
            "error_message": self.error_message,
            "depends_on": list(self.depends_on),
            "asset_values": [dict(v) for v in self.asset_values],
        }


@dataclass(frozen=True, slots=True)
class DagRunDetail:
    """One run in full: the run (:class:`DagRun`), the graph it was built
    from (``spec``: the version that ran, after any code change), one PAGE of
    its jobs (``jobs_offset``/``jobs_limit`` of ``run.total_jobs`` -- a mapped
    node can give a run thousands, so no read answers them all at once), and
    the runs its nodes started."""

    run: DagRun
    spec: JSONValue
    jobs: tuple[DagRunJob, ...]
    jobs_offset: int
    jobs_limit: int
    child_runs: tuple[DagRun, ...]

    def to_json(self) -> dict[str, JSONValue]:
        return {
            **self.run.to_json(),
            "spec": self.spec,
            "jobs": [j.to_json() for j in self.jobs],
            "jobs_offset": self.jobs_offset,
            "jobs_limit": self.jobs_limit,
            "child_runs": [c.to_json() for c in self.child_runs],
        }


async def dag_run(db: Database, dag_id: int) -> DagRun | None:
    """Run ``dag_id`` (:class:`DagRun`, without its jobs), or None: the one
    read of a run's row, which :func:`get_dag_run` and the run's page build on."""
    row = await db.query_one(DAG_RUN_SQL, dag_id)
    return None if row is None else DagRun.of(row)


async def get_dag_run(
    db: Database,
    dag_id: int,
    *,
    jobs_offset: int = 0,
    jobs_limit: int = DEFAULT_RUN_JOBS_PAGE,
) -> DagRunDetail | None:
    """Run ``dag_id`` in full (:class:`DagRunDetail`, its jobs paged by
    ``jobs_offset``/``jobs_limit``), or None: THE reader of a run, which the
    client, the admin API, the web and the CLI all call."""
    run = await dag_run(db, dag_id)
    if run is None:
        return None
    spec = await db.query_val("SELECT spec FROM jorb_dag WHERE id = $1", dag_id)
    jobs = await db.query(DAG_RUN_JOBS_SQL, dag_id, jobs_limit, jobs_offset)
    children = await db.query(DAG_CHILD_RUNS_SQL, dag_id)
    return DagRunDetail(
        run=run,
        spec=spec,
        jobs=tuple(DagRunJob.of(j) for j in jobs),
        jobs_offset=jobs_offset,
        jobs_limit=jobs_limit,
        child_runs=tuple(DagRun.of(c) for c in children),
    )


async def list_dag_runs(
    db: Database,
    name: str | None = None,
    state: DagRunState | None = None,
    limit: int = 50,
) -> list[DagRun]:
    """Runs, newest first: one DAG's when ``name`` is given (an anonymous
    DAGBuilder run's label included), in one state when ``state`` is."""
    rows = await db.query(
        DAG_RUNS_SQL, name, None if state is None else DagRunState(state).value, limit
    )
    return [DagRun.of(r) for r in rows]


__all__ = [
    "ASSET_BINDING_KEY",
    "CHILD_RUN_JOB",
    "DAG_NAME",
    "NODE_OPTIONS",
    "RESULT_BINDING_KEY",
    "SETTLEABLE_VERDICT_SQL",
    "AssetValueRef",
    "BindingRefused",
    "Branch",
    "DAGBuilder",
    "DAGNode",
    "DagNotDeclared",
    "DagParamsDrift",
    "DagParamsInvalid",
    "DagRegistry",
    "DagRun",
    "DagRunDetail",
    "DagRunJob",
    "DagRunCreated",
    "DagSpec",
    "DeclaredDag",
    "DuplicateDagName",
    "NoRunContext",
    "NodeArgument",
    "NodeSpec",
    "OnUpdate",
    "RunContext",
    "RunJob",
    "accepts_none",
    "asset_binding_of",
    "bind_results",
    "check_dag_name",
    "check_run_params",
    "check_trigger_rule",
    "create_dag_run",
    "current_run",
    "dag",
    "dag_registry",
    "dag_version",
    "declare_mapped_node",
    "execute_dag",
    "dag_run",
    "get_dag_run",
    "list_dag_runs",
    "load_run_context",
    "refuse_unfinished_bindings",
    "require_run",
    "typed_binding",
    "typed_run_params",
]
