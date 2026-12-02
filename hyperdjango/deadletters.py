"""Dead letters: the platform's one vocabulary and one verb pair for work given
up on.

Every queued subsystem -- the job engine, the task queue, messaging, outbound
calls, webhooks, the change feed, the deadline ledger -- holds work that has
not been attempted yet and work it gave up on for good, and each names those
two states the same:

* :data:`QUEUED` -- waiting to be attempted (first, or again after an
  operator's retry);
* :data:`DEAD_LETTERED` -- given up on for good: refused, or its attempts are
  spent. It stays until retention takes it or an operator retries it.

A subsystem's state enum draws those two members from here
(``QUEUED = deadletters.QUEUED``), so a dashboard, a doctor check or an alert
reading any subsystem's rows asks for the same two words.

Each subsystem operates its dead letters through one protocol,
:class:`DeadLetters`: an object bound to the subsystem's store when it is made
(its database, or the task queue whose letters it holds) -- never handed one
per call -- answering

* ``list(of=, limit=)`` -- the dead letters, at most ``limit``, in the
  implementation's :attr:`~DeadLetters.ORDER` (newest first, except the
  change feed's, which lists oldest first because its records go back into
  the feed in row order);
* ``retry(ids, of=, actor=, dry_run=)`` -- put the dead letters among ``ids``
  (``None``: every one) of ``of`` back, each with a fresh attempt budget,
  attributed to ``actor``; a :class:`RetryOutcome` of the ids taken and the
  ids refused with why (``dry_run``: what it would take, nothing changed);
* ``describe(row)`` -- a listed dead letter as an operator reads it, ``id``
  first.

``of`` is the subsystem's one grouping, named by its
:attr:`~DeadLetters.FILTER`: a message's channel, an outbound call's or a
deadline's or a change record's kind, a webhook delivery's event type, a
job's queue, a task's function name. ``hyper <subsystem> dead-letters
list|retry`` (``hyperdjango.deadletter_commands``) drives every subsystem
through it, and ``tests/test_dead_letters_one_protocol.py`` holds it.

Every subsystem is counted in one metric family, labelled by
:class:`DeadLetterSubsystem` (a fixed enum, so the label is bounded):

* ``hyperdjango_dead_letters_total{subsystem}`` -- items that entered
  :data:`DEAD_LETTERED` (:func:`count_dead_lettered`, bumped where the
  subsystem gives an item up, once its write lands);
* ``hyperdjango_dead_letters_requeued_total{subsystem}`` -- dead letters an
  operator put back (:func:`count_requeued`, from every ``retry``; a
  subsystem's own automatic retries are its ``*_retried_total``, never this);
* ``hyperdjango_dead_letters{subsystem}`` -- the dead letters held now, for a
  subsystem that has the reading (:func:`set_dead_letter_backlog`: the task
  queue's in-memory store, the webhook table's count).

An alert on "anything dead-lettered" is one query, ``rate(hyperdjango_dead_
letters_total[5m]) > 0``; ``tests/test_dead_letter_metrics_one_family.py``
holds the family.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import ClassVar, Final, Protocol

from hyperdjango.enums import StrEnum
from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.telemetry import metrics as _tel_metrics
from hyperdjango.types import JSONValue

# Named only in annotations; the audit and database modules reach the models
# and the request, so neither is loaded with this leaf.
lazy from hyperdjango.audit import Actor
lazy from hyperdjango.database import Database, defer_effect

#: Waiting to be attempted: first, or again after an operator's retry.
QUEUED: Final = "queued"

#: Given up on for good: refused, or its attempts are spent.
DEAD_LETTERED: Final = "dead_lettered"

#: The most dead letters one list or one retry by filter touches.
MAX_BATCH: Final = 1000


class DeadLetterSubsystem(StrEnum):
    """Every queued subsystem that keeps dead letters: the ``subsystem``
    label of the dead-letter metric family, and each implementation's
    :attr:`DeadLetters.SUBSYSTEM`."""

    JOBS = "jobs"
    TASKS = "tasks"
    MESSAGING = "messaging"
    OUTCALLS = "outcalls"
    WEBHOOKS = "webhooks"
    CHANGEFEED = "changefeed"
    DEADLINES = "deadlines"


_dead_lettered_total = _tel_metrics.CounterVec(
    "hyperdjango_dead_letters_total",
    "Items that became dead letters (given up on for good: refused, or their "
    "attempts spent), by subsystem.",
    label_names=("subsystem",),
)
_requeued_total = _tel_metrics.CounterVec(
    "hyperdjango_dead_letters_requeued_total",
    "Dead letters an operator put back with a fresh attempt budget, by "
    "subsystem. A subsystem's automatic retries are its own *_retried_total.",
    label_names=("subsystem",),
)
_backlog = _tel_metrics.GaugeVec(
    "hyperdjango_dead_letters",
    "Dead letters held now, by subsystem -- for the subsystems that keep the "
    "reading (tasks: the in-memory store; webhooks: the delivery table).",
    label_names=("subsystem",),
)
_SUBSYSTEM_LABELS: Final[frozendict[DeadLetterSubsystem, tuple[str]]] = frozendict(
    {subsystem: (subsystem.value,) for subsystem in DeadLetterSubsystem}
)


def count_dead_lettered(subsystem: DeadLetterSubsystem, n: int = 1) -> None:
    """Count ``n`` items of ``subsystem`` entering :data:`DEAD_LETTERED`.
    Called where the subsystem's give-up write landed (deferred to its
    commit where the subsystem defers its other counts)."""
    _dead_lettered_total.inc_tuple(_SUBSYSTEM_LABELS[subsystem], n)


async def count_requeued(
    subsystem: DeadLetterSubsystem, n: int, db: Database | None
) -> None:
    """Count ``n`` dead letters of ``subsystem`` an operator put back, once
    the write that put them back commits (a retry rolled back counts
    nothing). ``db`` is the store the retry wrote to; None for an in-memory
    store (the task queue), which counts at once."""
    if n <= 0:
        return
    labels = _SUBSYSTEM_LABELS[subsystem]

    def count() -> None:
        _requeued_total.inc_tuple(labels, n)

    await defer_effect(count, db)


def set_dead_letter_backlog(subsystem: DeadLetterSubsystem, n: int) -> None:
    """The dead letters ``subsystem`` holds now."""
    _backlog.set_tuple(_SUBSYSTEM_LABELS[subsystem], n)


class ListOrder(StrEnum):
    """The order an implementation lists its dead letters in."""

    NEWEST_FIRST = "newest_first"
    OLDEST_FIRST = "oldest_first"


class Refusal(StrEnum):
    """Why a retry did not take an id it was asked for."""

    NOT_FOUND = "not_found"
    """No such id (or another tenant's or owner's: the same answer)."""
    NOT_DEAD_LETTERED = "not_dead_lettered"
    """It is there, and it is not a dead letter."""
    NOT_SENDABLE = "not_sendable"
    """A dead letter that cannot be sent again as it is: its body is gone, its
    endpoint is off, or its queue turned the replay away."""
    OUTSIDE_FILTER = "outside_filter"
    """A dead letter, but not of the ``of`` the retry was given."""


@dataclass(frozen=True, slots=True)
class Refused[K: (int, str)]:
    """One id a retry did not take, and why."""

    id: K
    reason: Refusal
    detail: str

    def to_json(self) -> dict[str, JSONValue]:
        return {"id": self.id, "reason": self.reason.value, "detail": self.detail}


class DeadLetterNotFound(LookupError):
    """A retry asked for one dead letter that is not there."""


class DeadLetterRefused(Exception):
    """A retry asked for one dead letter it could not take: not a dead letter,
    or one that cannot be sent again."""


register_exception_status(DeadLetterNotFound, 404, safe_detail=True)
register_exception_status(DeadLetterRefused, 409, safe_detail=True)


@dataclass(frozen=True, slots=True)
class RetryOutcome[K: (int, str)]:
    """What a retry did: the ids it put back (ascending) and the ids it was
    asked for and did not, each with why -- or, ``dry_run``, what it would
    have done."""

    taken: tuple[K, ...]
    refused: tuple[Refused[K], ...] = ()
    dry_run: bool = False

    def to_json(self) -> dict[str, JSONValue]:
        return {
            "dry_run": self.dry_run,
            "taken": list(self.taken),
            "refused": [refused.to_json() for refused in self.refused],
        }

    def require(self, item: K) -> None:
        """Raise the named refusal for ``item`` when it was not taken:
        :class:`DeadLetterNotFound` (404) or :class:`DeadLetterRefused` (409)
        -- for a surface that retries one dead letter and answers by status."""
        if item in self.taken:
            return
        for refused in self.refused:
            if refused.id == item:
                if refused.reason is Refusal.NOT_FOUND:
                    raise DeadLetterNotFound(refused.detail)
                raise DeadLetterRefused(refused.detail)
        raise DeadLetterNotFound(f"no dead letter {item}")


async def states_of(
    db: Database, table: str, ids: Sequence[int] | None
) -> dict[int, str]:
    """The state of each of ``ids`` that exists in ``table`` (a model's own
    table name, never input), read once after a retry -- what
    :func:`outcome_of` judges the ids it did not take by."""
    if not ids:
        return {}
    rows = await db.query(
        f"SELECT id, state FROM {table} WHERE id = ANY($1::bigint[])",  # noqa: S608 — a model's table
        list(ids),
    )
    return {int(r["id"]): str(r["state"]) for r in rows}


def outcome_of[K: (int, str)](
    asked: Sequence[K] | None,
    taken: Sequence[K],
    states: dict[K, str],
    *,
    noun: str,
    dry_run: bool = False,
    unsendable: dict[K, str] | None = None,
    instead: Callable[[K, str], str | None] | None = None,
) -> RetryOutcome[K]:
    """The :class:`RetryOutcome` of a retry that took ``taken`` out of
    ``asked`` (None: it named no ids, so only ``unsendable`` is refused):
    each other id refused as not there (absent from ``states``, the asked
    ids' states read after the retry), not a dead letter (present in another
    state), a dead letter outside the retry's filter, or -- in
    ``unsendable``, with why -- a dead letter that cannot be sent again.
    ``instead(id, state)`` names, for an id refused in another state, the
    verb that does what the operator wanted (a finished job is run again by
    ``rerun``, not retried); None when there is none."""
    took = frozenset(taken)
    cannot = {} if unsendable is None else unsendable
    wanted = sorted(set(asked)) if asked is not None else sorted(cannot)
    refused: list[Refused[K]] = []
    for item in wanted:
        if item in took:
            continue
        if item in cannot:
            refused.append(
                Refused(
                    item,
                    Refusal.NOT_SENDABLE,
                    f"{noun} {item} cannot be sent again: {cannot[item]}",
                )
            )
        elif item not in states:
            refused.append(Refused(item, Refusal.NOT_FOUND, f"no {noun} {item}"))
        elif states[item] == DEAD_LETTERED:
            refused.append(
                Refused(
                    item,
                    Refusal.OUTSIDE_FILTER,
                    f"{noun} {item} is a dead letter outside the filter given",
                )
            )
        else:
            hint = None if instead is None else instead(item, states[item])
            refused.append(
                Refused(
                    item,
                    Refusal.NOT_DEAD_LETTERED,
                    f"{noun} {item} is {states[item]}, not a dead letter"
                    + ("" if hint is None else f"; {hint}"),
                )
            )
    return RetryOutcome(
        taken=tuple(sorted(took)), refused=tuple(refused), dry_run=dry_run
    )


class DeadLetters[R, K: (int, str)](Protocol):
    """A subsystem's dead letters, bound to its store when made."""

    #: What ``of`` filters by, in this subsystem's own word (the CLI's option).
    FILTER: ClassVar[str]
    #: The order :meth:`list` answers in.
    ORDER: ClassVar[ListOrder]
    #: What one dead letter is called (``delivery``, ``call``, ``job``...).
    NOUN: ClassVar[str]
    #: The subsystem, as the dead-letter metric family labels it.
    SUBSYSTEM: ClassVar[DeadLetterSubsystem]

    async def list(self, *, of: str | None = None, limit: int = 100) -> Sequence[R]:
        """The dead letters (of ``of``), at most ``limit``, in :attr:`ORDER`."""
        ...

    async def retry(
        self,
        ids: Sequence[K] | None,
        *,
        of: str | None = None,
        actor: Actor,
        dry_run: bool = False,
    ) -> RetryOutcome[K]:
        """Put the dead letters among ``ids`` (None: every one) of ``of``
        back with a fresh attempt budget, attributed to ``actor``."""
        ...

    def describe(self, row: R) -> dict[str, JSONValue]:
        """``row`` as an operator reads it, ``id`` first."""
        ...


for _cls in (Refused, RetryOutcome, DeadLetters):
    pin_class(_cls)
del _cls

__all__ = [
    "DEAD_LETTERED",
    "MAX_BATCH",
    "QUEUED",
    "DeadLetterNotFound",
    "DeadLetterRefused",
    "DeadLetterSubsystem",
    "DeadLetters",
    "ListOrder",
    "Refusal",
    "Refused",
    "RetryOutcome",
    "count_dead_lettered",
    "count_requeued",
    "outcome_of",
    "set_dead_letter_backlog",
    "states_of",
]
