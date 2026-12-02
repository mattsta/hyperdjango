"""The rule programs a decision runs, held per thread (plan D23, row F4).

:func:`chain` answers "which programs decide this stage, here, now": the
built-in rules (``builtin.rules``, shipped with the service), then the
CURRENT version of each scope that applies — the organization's, the
service's team's, the service's, and (page stage) the person's — read in one
query through the organization's scoped manager.

A version row never changes (the ledger is frozen), so its id names its text
forever: a program compiled from it is never stale, and a thread HOLDS the
programs it compiled by ``(database tag, version id, stage)`` in its own
native thread slot — no lock, no shared container, no closure another thread
calls (``evaluate`` builds programs per thread). A thread holds at most
:data:`HELD_PER_THREAD` programs (and as many organizations' current
versions); past it the one held longest gives way and the next decision
that needs it compiles again, never a wrong answer.

A stored version that no longer checks against this code's catalog (a field
it names was removed) cannot be compiled: it is SKIPPED — the wider scopes
decide — counted in ``hyperdjango_pager_rules_unusable_total`` and logged
once per thread, and :func:`chain` reports its id.
"""

from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

from hyperdjango.boundedmap import BoundedMap
from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.expressions import Q
from hyperdjango.generations import database_tag
from hyperdjango.immortal import pin_class
from hyperdjango.logging import logger
from hyperdjango.orgs import require_org_id
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.threadstate import read_thread_slot, thread_slot, write_thread_slot
from services.hyperpager.config_watch import CONFIG_WATCH
from services.hyperpager.models.rules import RuleScope, RuleVersion
from services.hyperpager.rules.catalog import SCOPE_RANK, Scope
from services.hyperpager.rules.check import Level
from services.hyperpager.rules.codec import digest
from services.hyperpager.rules.evaluate import StageProgram, compile_stage
from services.hyperpager.rules.model import Document, Stage
from services.hyperpager.rules.store import offline_check

BUILTIN_PATH = Path(__file__).with_name("builtin.rules")
BUILTIN_TEXT = BUILTIN_PATH.read_text(encoding="utf-8")

HELD_PER_THREAD = 512
"""Programs one thread holds; past it the one held longest gives way."""

_SLOT = thread_slot("hyperpager.rule_programs")

_unusable_total = _tel_metrics.Counter(
    "hyperdjango_pager_rules_unusable_total",
    "Stored rule versions skipped because they no longer check against the "
    "running code's catalog (the wider scopes decided instead).",
)

_SCOPE_OF: frozendict[RuleScope, Scope] = frozendict(
    {
        RuleScope.ORGANIZATION: Scope.ORGANIZATION,
        RuleScope.TEAM: Scope.TEAM,
        RuleScope.SERVICE: Scope.SERVICE,
        RuleScope.USER: Scope.USER,
    }
)


def _builtin_document() -> Document:
    result = offline_check(BUILTIN_TEXT, Scope.BUILTIN)
    if not result.ok or result.document is None:
        raise RuntimeError(
            f"builtin.rules does not check: {[str(f) for f in result.findings]}"
        )
    return result.document


BUILTIN = _builtin_document()
"""The built-in rules, checked at import: a service that ships rules it
cannot run does not start."""

BUILTIN_DIGEST = digest(BUILTIN)
"""What a decision's trace names the built-in rules by: an explanation of a
decision made under other built-in rules (an earlier release) says so."""


type HeldKey = tuple[str, int, Stage]


@dataclass(slots=True)
class _VersionRef:
    """A stored version by what names it — its text is read only when a
    thread compiles it."""

    id: int
    scope: RuleScope
    scope_id: int
    version: int
    valid_from: datetime


_REF_COLUMNS = ("id", "scope", "scope_id", "version", "valid_from")


@dataclass(frozen=True, slots=True)
class _Current:
    """An organization's open versions as one thread read them, at the
    organization's configuration generation ``generation``: by (scope, id), and the
    latest instant any of them began (an instant before it is the past, read
    from the ledger). Their names only: a generation moved by any write of the
    configuration costs every thread one narrow read, not every rule text."""

    generation: int
    newest: datetime | None
    rows: dict[tuple[RuleScope, int], _VersionRef]


@dataclass(slots=True)
class _Held:
    programs: BoundedMap[HeldKey, StageProgram | None]
    currents: BoundedMap[tuple[str, int], _Current]
    compiles: int = 0
    reads: int = 0


def _held() -> _Held:
    held = read_thread_slot(_SLOT)
    if held is None:
        held = _Held(BoundedMap(HELD_PER_THREAD), BoundedMap(HELD_PER_THREAD))
        write_thread_slot(_SLOT, held)
    return held


def compiles() -> int:
    """How many programs this thread has compiled (for tests)."""
    return _held().compiles


def reads() -> int:
    """How many times this thread has read an organization's versions (for
    tests)."""
    return _held().reads


def _hold(key: HeldKey, program: StageProgram | None) -> None:
    _held().programs[key] = program


def builtin_program(stage: Stage) -> StageProgram:
    key: HeldKey = ("builtin", 0, stage)
    held = _held()
    found = held.programs.get(key)
    if found is None:
        found = compile_stage(Scope.BUILTIN, 0, BUILTIN, stage)
        held.compiles += 1
        _hold(key, found)
    return found


def defaults_program(owner_id: int, text: str, stage: Stage) -> StageProgram:
    """The program a service's own settings are (``Scope.SETTINGS``; ``text``,
    generated from them): held by the text itself, so a changed setting is a
    new program and an unchanged one is compiled once per thread."""
    key: HeldKey = (f"defaults\0{text}", owner_id, stage)
    held = _held()
    found = held.programs.get(key)
    if found is None:
        result = offline_check(text, Scope.SETTINGS)
        if not result.ok or result.document is None:
            raise RuntimeError(
                f"generated defaults do not check: {[str(f) for f in result.findings]}"
            )
        found = compile_stage(Scope.SETTINGS, 0, result.document, stage)
        held.compiles += 1
        _hold(key, found)
    return found


async def _program(
    row: _VersionRef, stage: Stage, tag: str, text: str | None, db: Database
) -> StageProgram | None:
    key: HeldKey = (tag, row.id, stage)
    held = _held()
    if key in held.programs:
        return held.programs[key]
    scope = _SCOPE_OF[row.scope]
    if text is None:
        text = (
            await RuleVersion.objects.using(db)
            .filter(id=row.id)
            .values_list("text", flat=True)
            .first()
        )
        if text is None:
            return None  # deleted since (the organization's purge)
    result = offline_check(text, scope)
    program: StageProgram | None = None
    if result.ok and result.document is not None:
        program = compile_stage(
            scope, row.version, result.document, stage, row_id=row.id
        )
        held.compiles += 1
    else:
        _unusable_total.inc()
        logger.warning(
            "rule version {id} ({scope} {scope_id} v{version}) no longer checks "
            "and is skipped: {findings}",
            id=row.id,
            scope=row.scope.value,
            scope_id=row.scope_id,
            version=row.version,
            findings="; ".join(
                str(f) for f in result.findings if f.level is Level.ERROR
            ),
        )
    _hold(key, program)
    return program


async def _current(tag: str, db: Database) -> _Current:
    tenant_id = require_org_id()
    generation = await CONFIG_WATCH.current(db, tenant_id)
    held = _held()
    found = held.currents.get((tag, tenant_id))
    if found is not None and found.generation == generation:
        return found
    rows = await (
        RuleVersion.objects.using(db).filter(valid_until=None).only(*_REF_COLUMNS).all()
    )
    held.reads += 1
    refs = [
        _VersionRef(r.id, r.scope, r.scope_id, r.version, r.valid_from) for r in rows
    ]
    found = _Current(
        generation,
        max((r.valid_from for r in refs), default=None),
        {(r.scope, r.scope_id): r for r in refs},
    )
    held.currents[(tag, tenant_id)] = found
    return found


@dataclass(frozen=True, slots=True)
class Chain:
    """The programs a stage decides with, widest first, and the stored
    versions skipped as unusable."""

    stage: Stage
    programs: tuple[StageProgram, ...]
    skipped: tuple[int, ...]


async def chain(
    stage: Stage,
    *,
    team_id: int | None = None,
    service_id: int | None = None,
    user_id: int | None = None,
    at: datetime | None = None,
    db: Database,
) -> Chain:
    """The programs that decide ``stage`` for a service (on ``team_id``) and,
    at the page stage, a person — at ``at`` (now).

    From now on the versions in force are the organization's OPEN ones, which
    this thread holds per the organization's configuration generation
    (``config_watch.CONFIG_WATCH``): read again only when a publish moved it. An
    instant before the newest of them is the past, read from the ledger."""
    keys: list[tuple[RuleScope, int]] = [(RuleScope.ORGANIZATION, 0)]
    if team_id is not None:
        keys.append((RuleScope.TEAM, team_id))
    if service_id is not None:
        keys.append((RuleScope.SERVICE, service_id))
    if user_id is not None and stage is Stage.PAGE:
        keys.append((RuleScope.USER, user_id))
    tag = database_tag(db)
    when = at if at is not None else utc_now()
    current = await _current(tag, db)
    texts: dict[int, str] = {}
    if current.newest is None or when >= current.newest:
        rows = [row for key in keys if (row := current.rows.get(key)) is not None]
    else:
        scopes = Q(scope=keys[0][0], scope_id=keys[0][1])
        for scope, scope_id in keys[1:]:
            scopes |= Q(scope=scope, scope_id=scope_id)
        past = await RuleVersion.objects.using(db).filter(scopes).current(when).all()
        past.sort(key=lambda r: SCOPE_RANK[_SCOPE_OF[r.scope]])
        rows = [
            _VersionRef(r.id, r.scope, r.scope_id, r.version, r.valid_from)
            for r in past
        ]
        texts = {r.id: r.text for r in past}
    programs = [builtin_program(stage)]
    skipped: list[int] = []
    for row in rows:
        program = await _program(row, stage, tag, texts.get(row.id), db)
        if program is None:
            skipped.append(row.id)
        else:
            programs.append(program)
    return Chain(stage, tuple(programs), tuple(skipped))


for _cls in (Chain, _VersionRef, _Current):
    pin_class(_cls)
del _cls

__all__ = [
    "BUILTIN",
    "BUILTIN_DIGEST",
    "BUILTIN_PATH",
    "HELD_PER_THREAD",
    "Chain",
    "builtin_program",
    "chain",
    "compiles",
    "reads",
    "defaults_program",
]
