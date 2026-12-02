"""jobs — the platform's job engine: durable jobs in PostgreSQL.

Public API::

    from hyperdjango.jobs import Job, JobClient, JobState

    # define work
    class SendEmail(Job):
        async def task(self, to: str):
            ...

    # enqueue work (on the platform's database, DATABASE_URL)
    async with await JobClient.create() as client:
        await client.enqueue("myapp.jobs.SendEmail", to="user@example.com")

Every export is a lazy import (PEP 810) except the two leaf rule modules
the in-process task queue shares: ``hyperdjango.tasks`` takes its enqueue
rules from ``hyperdjango.jobs.enqueue_rules`` and its retry delay from
``hyperdjango.jobs.retry_strategies`` (one meaning per option name across
the two queues), and the client imports ``hyperdjango.tasks`` back. An
eager export of anything else would close that cycle and hand every
application that imports the task queue the engine's client, registry and
models. ``Job``, ``Worker`` and ``StateMachineJob`` live in the WORKER
runtime, which drags in the command declarations and the thread machinery;
an application that only enqueues does not pay for it. The heavier
subsystems (AdminAPI, Scheduler, LiveFeed, schema) live in their own
submodules and are imported explicitly.
"""

from importlib import metadata

# The engine is part of the platform, so it has no version of its own: the
# platform's distribution version is the one ``hyper jobs version`` prints and
# the one a worker registers itself with (jorb_worker.version).
__version__ = metadata.version("hyperdjango")

# Eager: leaves with no imports from the package (and none of the task
# queue), loaded by hyperdjango.tasks either way.
from .enqueue_rules import SpeculativeEnqueueExhausted
from .retry_strategies import RetryStrategy

# Everything else loads on first use: the client imports hyperdjango.tasks,
# which imports the two leaves above through this package.
lazy from .asset_partitions import (
    DailyPartitions,
    DynamicPartitions,
    HourlyPartitions,
    MappingKind,
    MonthlyPartitions,
    MultiPartitions,
    PartitionMapping,
    StaticPartitions,
    WeeklyPartitions,
    time_window_mapping,
)

# Declaring an asset declares its materializer, a Job: the worker runtime.
lazy from .assets import (
    AssetContext,
    AssetDep,
    Automation,
    CheckContext,
    CheckResult,
    Freshness,
    MaterializeResult,
    NoAssetContext,
    asset,
    asset_check,
    asset_registry,
    asset_value,
    current_asset,
    external_asset,
    require_asset,
    require_check,
)
lazy from .client import (
    CrossDatabaseEnqueue,
    JobCancelledError,
    JobClient,
    JobError,
    JobFailedError,
    JobHandle,
    JobSkippedError,
    MachineHandle,
    OwnerAdmissionIsolation,
    OwnerAdmissionTimeout,
    OwnerLimitExceeded,
    PendingKeyHeld,
    SyncJobClient,
    SyncMachine,
    UnhandledEventError,
)
lazy from .dags import (
    BindingRefused,
    Branch,
    DAGBuilder,
    DagNotDeclared,
    DagParamsDrift,
    DagParamsInvalid,
    DagRun,
    DeclaredDag,
    DuplicateDagName,
    NoRunContext,
    OnUpdate,
    RunContext,
    current_run,
    dag,
    dag_registry,
    require_run,
)
lazy from .db import (
    AssetCheckStatus,
    CheckSeverity,
    DagRunState,
    ForkRefused,
    JobState,
    SensorTimeout,
    SlaAnchor,
    TriggerRule,
    WaitKind,
)
lazy from .dxe import (
    DXEError,
    JobTimeout,
    NondeterminismError,
    SensorTimedOut,
    StaleExecutionError,
    StepFailure,
    StepTimeoutError,
    StreamClosedError,
    WaitTargetMissing,
    WaitTimedOut,
)

# MachineDefinitionError comes from .fsm, not .statemachine: the declaration
# format has no imports of its own, so exporting the error a bad machine
# declaration raises does not drag in the worker runtime.
lazy from .fsm import MachineDefinitionError

# The worker-runtime classes load on first use (PEP 810): a client, a CLI
# verb or the front that never touches a Job does not import the worker.
lazy from .pj import Job, Worker
lazy from .registry import JobRegistry, job, registry
lazy from .sensors import Sensor, SensorResult
lazy from .statemachine import StateMachineJob
lazy from .views import JobView

__all__ = [
    "AssetCheckStatus",
    "AssetContext",
    "AssetDep",
    "Automation",
    "BindingRefused",
    "Branch",
    "CheckContext",
    "CheckResult",
    "CheckSeverity",
    "CrossDatabaseEnqueue",
    "DailyPartitions",
    "DynamicPartitions",
    "DAGBuilder",
    "DXEError",
    "DagNotDeclared",
    "DagParamsDrift",
    "DagParamsInvalid",
    "DagRun",
    "DagRunState",
    "DeclaredDag",
    "DuplicateDagName",
    "PendingKeyHeld",
    "ForkRefused",
    "Freshness",
    "HourlyPartitions",
    "Job",
    "JobCancelledError",
    "JobClient",
    "JobError",
    "JobFailedError",
    "JobHandle",
    "JobView",
    "JobRegistry",
    "JobSkippedError",
    "JobState",
    "Worker",
    "JobTimeout",
    "MachineDefinitionError",
    "MachineHandle",
    "MappingKind",
    "MaterializeResult",
    "NoAssetContext",
    "NoRunContext",
    "MonthlyPartitions",
    "MultiPartitions",
    "NondeterminismError",
    "OnUpdate",
    "OwnerAdmissionIsolation",
    "OwnerAdmissionTimeout",
    "OwnerLimitExceeded",
    "PartitionMapping",
    "RetryStrategy",
    "RunContext",
    "Sensor",
    "SensorResult",
    "SensorTimedOut",
    "SensorTimeout",
    "SlaAnchor",
    "SpeculativeEnqueueExhausted",
    "StaleExecutionError",
    "StaticPartitions",
    "StateMachineJob",
    "StepFailure",
    "StepTimeoutError",
    "StreamClosedError",
    "SyncJobClient",
    "SyncMachine",
    "TriggerRule",
    "UnhandledEventError",
    "WaitKind",
    "WaitTargetMissing",
    "WaitTimedOut",
    "WeeklyPartitions",
    "__version__",
    "asset",
    "asset_check",
    "asset_registry",
    "asset_value",
    "current_asset",
    "current_run",
    "dag",
    "dag_registry",
    "external_asset",
    "job",
    "registry",
    "require_asset",
    "require_check",
    "require_run",
    "time_window_mapping",
]
