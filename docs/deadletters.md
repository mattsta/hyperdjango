# Dead Letters

Every queued subsystem of the platform keeps the work it gave up on — the job
engine, the in-process task queue, messaging, outbound calls, webhooks, the
change feed and the deadline ledger — and each is operated the same way
(`hyperdjango.deadletters`).

## One vocabulary

Two states are spelled the same in every subsystem's state enum (each draws
the member from `hyperdjango.deadletters`):

| State | Meaning |
| --- | --- |
| `queued` (`QUEUED`) | waiting to be attempted: first, or again after an operator's retry |
| `dead_lettered` (`DEAD_LETTERED`) | given up on for good: refused, or its attempts are spent; it stays until retention takes it or an operator retries it |

Messaging's `failed` is not a give-up state: it is a provider's receipt saying
an accepted message never arrived.

## One protocol

`DeadLetters` is an object bound to the subsystem's store when it is made —
its database, or the task queue whose letters it holds — never handed one per
call:

| Subsystem | Object | `of` filters by | Order |
| --- | --- | --- | --- |
| Job engine | `AdminAPI(db).dead_letters` (`JobDeadLetters`; also `job_name=`) | queue | newest first |
| Task queue | a `TaskQueue`'s `dead_letters` (`TaskDeadLetters`) | task function name | newest first |
| Messaging | `MessageDeadLetters(db)` | channel | newest first |
| Outbound calls | `OutcallDeadLetters(db)` | kind | newest first |
| Webhooks | `WebhookDeadLetters(db, owner=None)` | event type | newest first |
| Change feed | `ChangeFeedDeadLetters(db)` | kind | **oldest first** — a retry puts them back in row order |
| Deadlines | `DeadlineDeadLetters(db)` | kind | newest first |

```python
from hyperdjango.audit import actor_of
from hyperdjango.messaging import MessageDeadLetters

letters = MessageDeadLetters(db)
for row in await letters.list(of="sms", limit=50):
    print(letters.describe(row))  # the row as an operator reads it, id first

outcome = await letters.retry([41, 42], actor=actor_of(request))
outcome.to_json()  # {"dry_run": false, "taken": [41], "refused": [{"id": 42, ...}]}
outcome.require(41)  # raise the named refusal for one id (404 / 409)
```

- `list(of=, limit=)` — the dead letters, in the object's `ORDER`.
- `retry(ids | None, of=, actor=, dry_run=False)` — put the dead letters among
  `ids` (`None`: every one, at most `MAX_BATCH`) back with a fresh attempt
  budget, attributed to `actor` (an `audit.Actor`, on every retry). The
  answer is a `RetryOutcome`: `taken` (ascending) and `refused`, each a
  `Refused(id, reason, detail)` whose reason is `not_found` (or another
  tenant's / owner's), `not_dead_lettered`, `outside_filter` or
  `not_sendable` (its body is gone, its endpoint is off, its queue turned
  the replay away). `dry_run` answers what it would take and changes
  nothing.
- `describe(row)` — one listed dead letter as a JSON object.

`RetryOutcome.require(id)` raises `DeadLetterNotFound` (404) or
`DeadLetterRefused` (409), registered once with `register_exception_status`,
for a surface that retries one dead letter and answers by status (HyperPager's
`POST /api/calls/{id}/retry`, the task queue service's
`POST /api/queue/dead-letters/{id}/retry`).

The task queue keeps `TaskDeadLetters.replay(task_id)` beside the protocol: it
answers the replay's own `TaskHandle`, which an in-process caller waits on
and an answer of ids cannot carry.

## From the command line

`hyper <subsystem> dead-letters list|retry` (`hyperdjango.deadletter_commands`)
is built from one table over the protocol — every group the same two
commands: `list [--<filter>] [-l N] [--json]` and
`retry [IDS…] [--<filter>] [--all] [--dry-run] [--json]` (plus `--send-queue`
where the application's workers send the retried work). A retry that names
nothing must say `--all`; an id not taken is named with why and the command
exits 1. The job engine's are `hyper jobs dead-letters list|retry|purge`, the
same protocol through `AdminAPI.dead_letters`. The task queue's letters live
in one process's memory, so no command line reaches them.

`tests/test_dead_letters_one_protocol.py` holds all of it: the states, every
implementation's signature, the command table, and no subsystem keeping a
private list or retry verb.

## Metrics

Every subsystem counts its dead letters in one family, labelled by
`DeadLetterSubsystem` (`jobs`, `tasks`, `messaging`, `outcalls`, `webhooks`,
`changefeed`, `deadlines` -- a fixed enum, so the label is bounded):

| Series | Type | What |
| ------ | ---- | ---- |
| `hyperdjango_dead_letters_total{subsystem}` | counter | items that became dead letters, counted where the give-up write landed (`count_dead_lettered`) |
| `hyperdjango_dead_letters_requeued_total{subsystem}` | counter | dead letters an operator put back, counted once the retry's write commits (`count_requeued`, from every `retry`) |
| `hyperdjango_dead_letters{subsystem}` | gauge | dead letters held now, where the subsystem keeps the reading: tasks (its in-memory store, each drain tick) and webhooks (the table's count when this process dead-letters or redelivers one) |

"Anything dead-lettered" is one alert:

```promql
sum by (subsystem) (rate(hyperdjango_dead_letters_total[5m])) > 0
```

A subsystem's own `*_retried_total` (`hyperdjango_tasks_retried_total`) is its
automatic retries; an operator's re-arm is only ever `_requeued_total`.
`tests/test_dead_letter_metrics_one_family.py` holds the family: no other series
counts dead letters, and every `DeadLetters` implementation names its
`SUBSYSTEM`.
