"""The dead letters of the platform's queued subsystems, from the command line.

Each subsystem that gives up on work keeps what it gave up on, and each is
operated with the same two verbs as the job engine's (``hyper jobs
dead-letters``) -- ``list``, and ``retry`` by id, by filter or ``--all``,
with ``--dry-run`` to see what it would touch::

    hyper messaging dead-letters list [--channel sms]
    hyper messaging dead-letters retry 41 42 [--send-queue hyperpager.messages]
    hyper outcalls dead-letters list [--kind pager.webhook]
    hyper outcalls dead-letters retry --all --dry-run
    hyper changefeed dead-letters list [--kind state]   # oldest first
    hyper changefeed dead-letters retry --all
    hyper deadlines dead-letters list [--kind pager.escalate]
    hyper deadlines dead-letters retry 7
    hyper webhooks dead-letters list [--event-type invoice.paid]
    hyper webhooks dead-letters retry --all [--send-queue hooks]
    hyper webhooks redeliver 41               # ANY finished delivery, sent again

Every group is the same two commands over the platform's dead-letter
protocol (``hyperdjango.deadletters.DeadLetters``), built from one table
(:data:`GROUPS`): the subsystem's bound object lists (each in its own
order: the change feed oldest first, the rest newest first), describes each
row, and retries -- attributed to the command line (``audit.CLI_ACTOR``) --
answering a ``RetryOutcome``. The filter is the subsystem's one grouping
(the protocol's ``of``), spelled with the subsystem's own word. ``hyper
webhooks redeliver`` is a different verb: it sends a finished delivery again
whatever its outcome (a receiver that lost a delivered event), where
``dead-letters retry`` touches dead letters only.

A message, an outbound call or a webhook delivery is sent by the
application's workers: ``--send-queue`` names the job queue they run (the
application's ``JobQueue`` name), where the retried send is enqueued
(``hyper jobs dead-letters retry --queue`` is a FILTER -- the dead letters on
that queue -- so the destination has its own name). ``--database`` (else
``DATABASE_URL``) is the application's database.

An id the retry did not take -- not there, not a dead letter, outside the
filter, or one it cannot send again -- is named with why and the command
exits 1. A retry that names nothing must say ``--all``, so an empty command
line never retries everything by accident.
"""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Annotated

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
from hyperdjango.conf import resolve_database_url
from hyperdjango.database import Database, set_db
from hyperdjango.deadletters import DeadLetters, RetryOutcome
from hyperdjango.limits import PageLimit
from hyperdjango.termout import print_table
from hyperdjango.types import JSONValue
lazy from hyperdjango import changefeed, deadlines, messaging, outcalls, webhooks
lazy from hyperdjango.jobs.queue import JobQueue

#: The exit status of a command line that was wrong before anything ran.
USAGE_ERROR = 2

#: A subsystem's dead letters, bound to the application's database.
type LettersOn = Callable[[Database], DeadLetters]
#: Installs the subsystem's sender on the named job queue before a retry.
type SendsOn = Callable[[Database, str], None]


class DeadLetterCommandRefused(SystemExit):
    """A dead-letter command that could not do what it was asked: the reason
    is on stderr, the status is its exit code."""


@dataclass(frozen=True, slots=True)
class DeadLetterOptions:
    """The database the subsystem's rows live on."""

    database: Annotated[
        str | None,
        Option("PostgreSQL URL of the application's database (default: DATABASE_URL)"),
    ] = None


@dataclass(frozen=True, slots=True)
class DeadLetterGroup:
    """One subsystem's ``hyper <group> dead-letters`` commands: what its dead
    letters are called, its protocol object (``letters``), the word its
    filter is spelled with (the object's ``FILTER``), and -- when its dead
    letters are sent by the application's workers -- how a retry installs
    the sender on ``--send-queue``."""

    group: str
    letters: LettersOn
    filter: str
    filter_help: str
    listed: str
    retried: str
    sends: SendsOn | None = None


def _install_messaging(db: Database, send_queue: str) -> None:
    messaging.install_messaging(JobQueue(db, name=send_queue))


def _install_outcalls(db: Database, send_queue: str) -> None:
    outcalls.install_outcalls(JobQueue(db, name=send_queue))


def _install_webhooks(db: Database, send_queue: str) -> None:
    webhooks.install_webhooks(JobQueue(db, name=send_queue))


#: Every subsystem the command line operates, one row each.
GROUPS: tuple[DeadLetterGroup, ...] = (
    DeadLetterGroup(
        group="messaging",
        letters=lambda db: messaging.MessageDeadLetters(db),
        filter="channel",
        filter_help="Only this channel's (sms, email, ...)",
        listed="The dead-lettered message deliveries, newest first",
        retried="Send dead-lettered deliveries again, each from a fresh attempt budget",
        sends=_install_messaging,
    ),
    DeadLetterGroup(
        group="outcalls",
        letters=lambda db: outcalls.OutcallDeadLetters(db),
        filter="kind",
        filter_help="Only calls of this kind",
        listed="The dead-lettered outbound calls, newest first",
        retried="Re-arm dead-lettered outbound calls with a fresh attempt budget "
        "(recorded as outcall.retried)",
        sends=_install_outcalls,
    ),
    DeadLetterGroup(
        group="changefeed",
        letters=lambda db: changefeed.ChangeFeedDeadLetters(db),
        filter="kind",
        filter_help="Only records of this kind",
        listed="The records the hub refused for good, oldest first (the order "
        "a retry puts them back in)",
        retried="Put dead-lettered records back in the feed (once what refused "
        "them is fixed)",
    ),
    DeadLetterGroup(
        group="deadlines",
        letters=lambda db: deadlines.DeadlineDeadLetters(db),
        filter="kind",
        filter_help="Only deadlines of this kind",
        listed="The deadlines whose handler failed every attempt, newest first",
        retried="Re-arm dead-lettered deadlines, due now with their kind's full "
        "attempt budget",
    ),
    DeadLetterGroup(
        group="webhooks",
        letters=lambda db: webhooks.WebhookDeadLetters(db),
        filter="event_type",
        filter_help="Only deliveries of this event type",
        listed="The dead-lettered webhook deliveries, every owner's, newest first",
        retried="Send dead-lettered deliveries again, each from its first attempt "
        "(while its endpoint is active)",
        sends=_install_webhooks,
    ),
)

Ids = Annotated[tuple[int, ...], Argument("Ids to retry (none: by the filter)")]
Every = Annotated[
    bool, Option("Every dead letter (when no id or filter is given)", name="all")
]
DryRun = Annotated[bool, Option("Say which it would act on, and change nothing")]
Limit = Annotated[PageLimit, Option("Max rows listed", short="l")]
SendQueue = Annotated[
    str,
    Option(
        "The job queue the application's workers run the sends on (its "
        "JobQueue name), where the retried send is enqueued"
    ),
]


def _fail(message: str, code: int = 1) -> DeadLetterCommandRefused:
    echo(f"Error: {message}", err=True)
    return DeadLetterCommandRefused(code)


def _selected(ids: tuple[int, ...], every: bool, of: str | None) -> None:
    """Refuse a retry that names nothing without ``--all``, and ``--all``
    beside anything else."""
    named = bool(ids) or of is not None
    if not named and not every:
        raise _fail(
            "Name the dead letters: ids, a filter, or --all for every one", USAGE_ERROR
        )
    if every and named:
        raise _fail("--all names every dead letter; give it alone", USAGE_ERROR)


async def _run[T](
    options: DeadLetterOptions, body: Callable[[Database], Awaitable[T]]
) -> T:
    url = options.database or resolve_database_url()
    if not url:
        raise _fail("No database URL: pass --database or set DATABASE_URL")
    database = Database(url, max_size=2)
    await database.connect()
    set_db(database)
    try:
        return await body(database)
    finally:
        await database.disconnect()


def _show(rows: list[dict[str, JSONValue]], as_json: bool, empty: str) -> None:
    if as_json:
        echo_json(rows)
        return
    if not rows:
        echo(empty)
        return
    # One subsystem's rows share their keys (its DeadLetters.describe); the
    # columns are the first row's, in its order.
    headers = list(rows[0])
    print_table(
        headers,
        [["" if row[k] is None else str(row[k]) for k in headers] for row in rows],
    )


def _report(outcome: RetryOutcome[int], *, as_json: bool, noun: str) -> None:
    if as_json:
        echo_json(outcome.to_json())
    else:
        verb = "Would retry" if outcome.dry_run else "Retried"
        echo(
            f"{verb} {len(outcome.taken)} {noun}"
            + (f": {', '.join(str(i) for i in outcome.taken)}" if outcome.taken else "")
        )
        for refused in outcome.refused:
            echo(f"{refused.detail} (not retried)", err=True)
    if outcome.refused:
        raise DeadLetterCommandRefused(1)


def _register(spec: DeadLetterGroup) -> None:
    """``hyper <group> dead-letters list|retry`` for ``spec``'s subsystem."""
    # The group's help is its PLATFORM_COMMAND_GROUPS entry's.
    command_group(spec.group, options=DeadLetterOptions)
    command_group(
        f"{spec.group} dead-letters",
        help=f"What {spec.group} gave up on",
    )
    Filter = Annotated[
        str | None, Option(spec.filter_help, name=spec.filter.replace("_", "-"))
    ]

    @command(name=f"{spec.group} dead-letters list", help=spec.listed)
    async def list_command(
        options: DeadLetterOptions,
        of: Filter = None,
        limit: Limit = 100,
        as_json: JsonFlag = False,
    ) -> None:
        async def body(db: Database) -> list[dict[str, JSONValue]]:
            letters = spec.letters(db)
            return [
                letters.describe(row) for row in await letters.list(of=of, limit=limit)
            ]

        _show(await _run(options, body), as_json, f"No dead-lettered {spec.group}")

    async def retry(
        options: DeadLetterOptions,
        ids: tuple[int, ...],
        of: str | None,
        every: bool,
        dry_run: bool,
        send_queue: str | None,
        as_json: bool,
    ) -> None:
        _selected(ids, every, of)

        async def body(db: Database) -> RetryOutcome[int]:
            if spec.sends is not None and send_queue is not None and not dry_run:
                spec.sends(db, send_queue)
            letters = spec.letters(db)
            return await letters.retry(
                ids or None, of=of, actor=CLI_ACTOR, dry_run=dry_run
            )

        _report(await _run(options, body), as_json=as_json, noun="dead letter(s)")

    if spec.sends is not None:

        @command(name=f"{spec.group} dead-letters retry", help=spec.retried)
        async def retry_sending(
            options: DeadLetterOptions,
            ids: Ids = (),
            of: Filter = None,
            every: Every = False,
            dry_run: DryRun = False,
            send_queue: SendQueue = "default",
            as_json: JsonFlag = False,
        ) -> None:
            await retry(options, ids, of, every, dry_run, send_queue, as_json)

    else:

        @command(name=f"{spec.group} dead-letters retry", help=spec.retried)
        async def retry_in_place(
            options: DeadLetterOptions,
            ids: Ids = (),
            of: Filter = None,
            every: Every = False,
            dry_run: DryRun = False,
            as_json: JsonFlag = False,
        ) -> None:
            await retry(options, ids, of, every, dry_run, None, as_json)


for _spec in GROUPS:
    _register(_spec)
del _spec


@command(name="webhooks redeliver")
async def webhooks_redeliver(
    options: DeadLetterOptions,
    ids: Annotated[
        tuple[int, ...], Argument("Delivery ids to send again (at least one)")
    ] = (),
    send_queue: SendQueue = "default",
    as_json: JsonFlag = False,
) -> None:
    """Send finished deliveries again from their first attempt -- delivered, dead-lettered, gone or cancelled (a receiver that lost an event)"""
    if not ids:
        raise _fail("Name the deliveries to send again", USAGE_ERROR)

    async def body(db: Database) -> list[int]:
        webhooks.install_webhooks(JobQueue(db, name=send_queue))
        return [d for d in sorted(set(ids)) if await webhooks.redeliver(d)]

    sent = await _run(options, body)
    missed = sorted(set(ids) - set(sent))
    if as_json:
        echo_json({"dry_run": False, "retried": sent, "not_retried": missed})
    else:
        echo(
            f"Redelivered {len(sent)} delivery"
            + (f": {', '.join(str(i) for i in sent)}" if sent else "")
        )
        for item in missed:
            echo(
                f"delivery {item} not redelivered (unknown, not finished, or its "
                "endpoint is off)",
                err=True,
            )
    if missed:
        raise DeadLetterCommandRefused(1)


__all__ = [
    "GROUPS",
    "DeadLetterCommandRefused",
    "DeadLetterGroup",
    "DeadLetterOptions",
]
