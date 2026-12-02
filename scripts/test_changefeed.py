#!/usr/bin/env python3
# hyper-test: db_isolated
"""Change records to a HyperManager hub, in order and durably
(``hyperdjango.changefeed``).

What this proves, against a live database and a loopback receiver standing
in for the hub (``hyperdjango.testkit.webhook_receiver``):

* the grammar is the hub's: every subject drawn from it is valid up to 200
  characters; a segment out of it, an empty segment or a leading or
  trailing ``/`` is not; a kind is ``[a-z][a-z_]{0,31}``; a prefix may end
  with one ``/``;
* ``publish`` before ``install_changefeed`` is refused by name; with no hub
  it answers False and writes nothing; a record a hub would refuse (subject,
  kind, dedupe key, metadata past 4096 bytes of JSON) is refused at publish,
  writing nothing;
* ``publish`` rides the caller's transaction: a rollback leaves no row, a
  commit one with the record;
* the outcome taxonomy: a 2xx (its body decodable or not) is delivered; a
  transport failure, 5xx, 408, 429 unavailable; any other 4xx refused;
* a record with no dedupe key gets a minted random one, kept on its row and
  posted as is;
* a drain posts the rows in row order — bearer token, the record and its
  dedupe key in each body — and deletes them;
* a hub that cannot take the head row (503) holds the feed: nothing behind
  it is posted, the row waits ``retry_delay(1)`` by the platform clock, a
  drain before then posts nothing, after it everything goes in order;
* ``hyper doctor`` passes a fresh backlog and warns, with the hub's error,
  on one whose head has waited past ``CHANGEFEED_BACKLOG_WARN_SECONDS``, and
  names dead-lettered records;
* a refused row (403) is dead-lettered and the drain goes on; ``ChangeFeedDeadLetters`` lists
  it, a retry puts it back and the next drain posts it;
* the retry delay doubles from ``CHANGEFEED_RETRY_DELAY_SECONDS`` to
  ``CHANGEFEED_RETRY_MAX_SECONDS``;
* one drain at a time: while another transaction holds the drain lock a
  drain is skipped; ``try_locked_key`` outside a transaction is refused;
* the queue's idle workers drain on their own: a published record reaches
  the receiver with no drain called.

Peak RSS: 225 MB measured (one small JSON body at a time).
"""

import asyncio
import sys
import threading
from datetime import timedelta
from pathlib import Path

from hypothesis import given, settings
from hypothesis import strategies as st

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import changefeed  # noqa: E402
from hyperdjango.audit import SYSTEM_ACTOR  # noqa: E402
from hyperdjango.changefeed import (  # noqa: E402
    CHANGEFEED_MODELS,
    MAX_SUBJECT_LEN,
    METADATA_MAX_BYTES,
    SUBJECT_PATTERN,
    ChangeFeedDeadLetters,
    ChangeFeedNotInstalled,
    ChangeRecord,
    ChangeState,
    InvalidChangeRecord,
    PostOutcome,
    drain,
    install_changefeed,
    post_outcome,
    publish,
    retry_delay,
    valid_kind,
    valid_prefix,
    valid_subject,
)
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, get_db, set_db  # noqa: E402
from hyperdjango.doctor._checks_changefeed import check_changefeed_records  # noqa: E402
from hyperdjango.doctor._registry import (  # noqa: E402
    CheckResult,
    CheckStatus,
    DoctorContext,
)
from hyperdjango.jobs import schema as jobs_schema  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.locks import LockOutsideTransactionError, try_locked_key  # noqa: E402
from hyperdjango.models import create_table_for_model  # noqa: E402
from hyperdjango.native import fast_json_loads  # noqa: E402
from hyperdjango.serviceclient import (  # noqa: E402
    AuthError,
    RequestError,
    ResponseError,
    RetryPolicy,
    ServerError,
    ServiceClient,
    ServiceUnavailable,
)
from hyperdjango.testkit import (  # noqa: E402
    await_until,
    check,
    finish,
    isolated_database_url,
    override_setting,
    run_main,
)
from hyperdjango.testkit.webhook_receiver import Receiver  # noqa: E402
from hyperdjango.threadstart import platform_thread  # noqa: E402
from hyperdjango.types import JSONObject  # noqa: E402

DB_URL = isolated_database_url()
RECEIVER_PORT = TEST_PORTS["changefeed_receiver"]
QUEUE = "test.changefeed"
TOKEN = "producer-token"
EVENTS = "/v1/events"
# timing-window: the longest the queue's idle workers may take to run a
# drain; the wait ends at the first request the receiver records.
SETTLE_SECONDS = 30.0


@settings(max_examples=200, deadline=None)
@given(st.from_regex(SUBJECT_PATTERN, fullmatch=True))
def _grammar_subjects_are_valid(subject: str) -> None:
    assert valid_subject(subject) == (len(subject) <= MAX_SUBJECT_LEN), subject


def grammar() -> None:
    _grammar_subjects_are_valid()
    check("every subject the grammar draws is valid (to 200 characters)", True)
    check(
        "a segment out of the grammar, an empty segment, an edge '/', past 200: invalid",
        not valid_subject("Pager/1")
        and not valid_subject("pager//1")
        and not valid_subject("pager/")
        and not valid_subject("/pager")
        and not valid_subject("a/" * 100 + "b")
        and valid_subject("pager/1/incident/7"),
    )
    check(
        "a kind is [a-z][a-z_]{0,31}; a prefix may end with one '/'",
        valid_kind("acknowledged")
        and not valid_kind("Acknowledged")
        and not valid_kind("a" * 33)
        and not valid_kind("re-open")
        and valid_prefix("pager/1/")
        and not valid_prefix("pager/1//"),
    )
    with (
        override_setting("CHANGEFEED_RETRY_DELAY_SECONDS", 2.0),
        override_setting("CHANGEFEED_RETRY_MAX_SECONDS", 60.0),
    ):
        delays = [retry_delay(n).total_seconds() for n in (1, 2, 3, 5, 6, 1000)]
    check(
        "the retry delay doubles from its first value to its cap",
        delays == [2.0, 4.0, 8.0, 32.0, 60.0, 60.0],
        str(delays),
    )


def taxonomy() -> None:
    delivered, unavailable, refused = (
        PostOutcome.DELIVERED,
        PostOutcome.UNAVAILABLE,
        PostOutcome.REFUSED,
    )
    cases = [
        (None, delivered),
        (ResponseError("200: response body is not valid JSON", status=200), delivered),
        (ServiceUnavailable("down"), unavailable),
        (ServerError("boom", status=503), unavailable),
        (RequestError("throttled", status=429), unavailable),
        (RequestError("timeout", status=408), unavailable),
        (RequestError("bad", status=400), refused),
        (RequestError("gone", status=404), refused),
        (RequestError("conflict", status=409), refused),
        (RequestError("unprocessable", status=422), refused),
        (AuthError("forbidden", status=403), refused),
        (AuthError("unauthorized", status=401), refused),
    ]
    wrong = [
        (e, post_outcome(e), want) for e, want in cases if post_outcome(e) is not want
    ]
    check(
        "the outcome taxonomy: a 2xx (decodable or not) delivered; transport, 5xx, "
        "408, 429 unavailable; every other 4xx refused",
        wrong == [],
        repr(wrong),
    )


def _client(port: int) -> ServiceClient:
    return ServiceClient(
        f"http://127.0.0.1:{port}",
        token=TOKEN,
        timeout_seconds=2.0,
        retry=RetryPolicy(max_attempts=2, base_backoff=0.01, max_backoff=0.02),
    )


async def _rows() -> list[ChangeRecord]:
    return await ChangeRecord.objects.order_by("id").all()


def _keys(receiver: Receiver, since: int) -> list[str]:
    return [
        str(fast_json_loads(h.body)["dedupe_key"]) for h in receiver.at(EVENTS)[since:]
    ]


async def _publish(key: str) -> None:
    await publish(f"pager/1/incident/{len(key)}", "made", {"k": key}, dedupe_key=key)


async def installation(queue: JobQueue) -> None:
    refused: ChangeFeedNotInstalled | None = None
    try:
        await publish("pager/1/x/1", "made", {}, dedupe_key="k")
    except ChangeFeedNotInstalled as exc:
        refused = exc
    check("publish before install_changefeed is refused by name", refused is not None)
    install_changefeed(queue, client=None)
    answered = await publish("pager/1/x/1", "made", {}, dedupe_key="k")
    status = changefeed.status()
    check(
        "with no hub: publish answers False and writes nothing; status says disabled",
        answered is False
        and await _rows() == []
        and status.installed
        and not status.enabled,
    )


async def refusals() -> None:
    cases = (
        ("Pager/1", "made", {}, "k"),
        ("pager/1", "Made", {}, "k"),
        ("pager/1", "made", {}, ""),
        ("pager/1", "made", {}, "k" * 201),
        ("pager/1", "made", {"blob": "x" * METADATA_MAX_BYTES}, "k"),
    )
    named = 0
    for subject, kind, metadata, key in cases:
        try:
            await publish(subject, kind, metadata, dedupe_key=key)
        except InvalidChangeRecord:
            named += 1
    check(
        "a record a hub would refuse is refused at publish, writing nothing",
        named == len(cases) and await _rows() == [],
        str(named),
    )


async def transactions(db: Database) -> None:
    rolled_back = False
    try:
        async with db.transaction():
            await publish("pager/1/incident/7", "made", {"seq": 1}, dedupe_key="a.1")
            raise RuntimeError("roll back")
    except RuntimeError:
        rolled_back = True
    after_rollback = await _rows()
    async with db.transaction():
        queued = await publish(
            "pager/1/incident/7", "made", {"seq": 1}, dedupe_key="a.1"
        )
    rows = await _rows()
    check(
        "publish rides the transaction: a rollback leaves no row, a commit one with the record",
        rolled_back
        and after_rollback == []
        and queued is True
        and len(rows) == 1
        and (rows[0].subject, rows[0].kind, rows[0].metadata, rows[0].dedupe_key)
        == ("pager/1/incident/7", "made", {"seq": 1}, "a.1")
        and rows[0].state is ChangeState.QUEUED,
        repr(rows),
    )


async def minted_keys(receiver: Receiver) -> None:
    before = len(receiver.at(EVENTS))
    await publish("secrets/prod/api/k", "exposed", {"version": 3})
    await publish("secrets/prod/api/k", "exposed", {"version": 3})
    keys = [r.dedupe_key for r in await _rows()]
    result = await drain()
    check(
        "no dedupe key: each record is keyed by a minted random key, stored and posted",
        len(keys) == 2
        and keys[0] != keys[1]
        and all(k.startswith("cf-") and len(k) == 35 for k in keys)
        and result.delivered == 2
        and _keys(receiver, before) == keys,
        repr((keys, _keys(receiver, before))),
    )


async def ordered_drain(receiver: Receiver) -> None:
    before = len(receiver.at(EVENTS))
    await _publish("b")
    await _publish("cc")
    result = await drain()
    hits = receiver.at(EVENTS)[before:]
    first: JSONObject = fast_json_loads(hits[0].body)
    check(
        "a drain posts the rows in row order, with the token and the record, then deletes them",
        result.delivered == 3
        and _keys(receiver, before) == ["a.1", "b", "cc"]
        and hits[0].headers["authorization"] == f"Bearer {TOKEN}"
        and first
        == {
            "subject": "pager/1/incident/7",
            "kind": "made",
            "metadata": {"seq": 1},
            "dedupe_key": "a.1",
        }
        and await _rows() == [],
        repr((result, _keys(receiver, before))),
    )


async def _doctor() -> dict[str, CheckResult]:
    ctx = DoctorContext(database_url=DB_URL)
    return {r.name: r for r in await asyncio.to_thread(check_changefeed_records, ctx)}


async def head_of_line(db: Database, receiver: Receiver) -> None:
    before = len(receiver.at(EVENTS))
    await _publish("d")
    await _publish("ee")
    receiver.script(EVENTS, 503)
    now = utc_now()
    first = await drain(at=now)
    head = (await _rows())[0]
    keeping_up = await _doctor()
    # The head has waited an hour (moved back, never slept for).
    await db.execute(
        "UPDATE hyper_changefeed_records SET created_at = created_at - interval '1 hour'"
    )
    stalled = await _doctor()
    again = await drain(at=now + retry_delay(1) - timedelta(milliseconds=1))
    posted_while_held = _keys(receiver, before)
    after = await drain(at=now + retry_delay(1))
    check(
        "a 503 holds the feed: nothing behind the head is posted until its retry, then all in order",
        first.held
        and first.delivered == 0
        and head.attempts == 1
        and head.next_attempt_at == now + retry_delay(1)
        and "503" in head.last_error
        and again.held
        and again.delivered == 0
        and posted_while_held == ["d"]
        and after.delivered == 2
        and _keys(receiver, before) == ["d", "d", "ee"],
        repr((first, again, after, _keys(receiver, before))),
    )
    check(
        "hyper doctor: a fresh backlog keeps up; one waiting an hour is a WARN with its error",
        keeping_up["backlog"].status is CheckStatus.PASS
        and stalled["backlog"].status is CheckStatus.WARN
        and stalled["backlog"].metric_value == "2"
        and "503" in stalled["backlog"].detail,
        repr((keeping_up["backlog"], stalled["backlog"])),
    )


async def parking(receiver: Receiver) -> None:
    before = len(receiver.at(EVENTS))
    await _publish("f")
    await _publish("gg")
    receiver.script(EVENTS, 403)
    result = await drain()
    letters = ChangeFeedDeadLetters(get_db())
    held_back = await letters.list()
    report = await _doctor()
    requeued = await letters.retry(None, actor=SYSTEM_ACTOR)
    final = await drain()
    check(
        "a 403 dead-letters the row and the drain goes on; a retry puts it back in the feed",
        result.dead_lettered == 1
        and result.delivered == 1
        and [r.dedupe_key for r in held_back] == ["f"]
        and "403" in held_back[0].last_error
        and len(requeued.taken) == 1
        and final.delivered == 1
        and _keys(receiver, before) == ["f", "gg", "f"]
        and await _rows() == []
        and report["dead_letters"].status is CheckStatus.WARN
        and report["dead_letters"].metric_value == "1",
        repr((result, final, _keys(receiver, before), report["dead_letters"])),
    )


async def one_drainer(receiver: Receiver) -> None:
    other = Database(DB_URL)
    await other.connect()
    refused: LockOutsideTransactionError | None = None
    try:
        await try_locked_key(other, "changefeed.drain")
    except LockOutsideTransactionError as exc:
        refused = exc
    await other.disconnect()
    await _publish("h")
    taken = threading.Event()
    release = threading.Event()
    got: list[bool] = []

    def hold() -> None:
        # Another process's drain: its own thread, so its own session (on one
        # thread every handle's transaction is the thread's one session, and
        # an advisory lock is the session's).
        async def run() -> None:
            holder = Database(DB_URL)
            await holder.connect()
            try:
                async with holder.transaction():
                    got.append(await try_locked_key(holder, "changefeed.drain"))
                    taken.set()
                    await asyncio.to_thread(release.wait, SETTLE_SECONDS)
            finally:
                await holder.disconnect()

        asyncio.run(run())

    thread = platform_thread(hold, name="changefeed-holder")
    thread.start()
    try:
        await asyncio.to_thread(taken.wait, SETTLE_SECONDS)
        result = await drain()
    finally:
        release.set()
        await asyncio.to_thread(thread.join, SETTLE_SECONDS)
    final = await drain()
    check(
        "one drain at a time: skipped while another session holds the lock; "
        "try_locked_key outside a transaction is refused",
        refused is not None
        and got == [True]
        and result.skipped
        and result.delivered == 0
        and final.delivered == 1,
        repr((got, result, final)),
    )


async def workers(db: Database, receiver: Receiver) -> None:
    with override_setting("CHANGEFEED_DRAIN_INTERVAL_SECONDS", 0.1):
        queue = JobQueue(
            db, name=f"{QUEUE}.workers", workers=1, poll_interval_seconds=0.05
        )
        install_changefeed(queue, client=_client(RECEIVER_PORT))
    queue.start()
    try:
        before = len(receiver.at(EVENTS))
        await _publish("iii")

        async def drained() -> bool:
            # The receiver records the post before the drain's transaction
            # commits the row's delete: wait for both.
            return _keys(receiver, before) == ["iii"] and await _rows() == []

        await await_until(drained, SETTLE_SECONDS, desc="the idle workers drain")
        check("the queue's idle workers drain on their own", await drained())
    finally:
        queue.stop()


async def run() -> None:
    db = Database(DB_URL)
    set_db(db)
    await db.connect()
    receiver = Receiver(RECEIVER_PORT)
    receiver.start()
    try:
        for model in CHANGEFEED_MODELS:
            await create_table_for_model(model, db=db, drop=True)
        # the job engine's schema: the workers check drains on its idle workers
        await jobs_schema.install(db)
        queue = JobQueue(db, name=QUEUE, workers=1, poll_interval_seconds=0.05)
        await installation(queue)
        install_changefeed(queue, client=_client(RECEIVER_PORT))
        await refusals()
        await transactions(db)
        await ordered_drain(receiver)
        await minted_keys(receiver)
        await head_of_line(db, receiver)
        await parking(receiver)
        await one_drainer(receiver)
        await workers(db, receiver)
    finally:
        receiver.stop()
        await db.disconnect()


def main() -> bool:
    grammar()
    taxonomy()
    asyncio.run(run())
    return finish()


if __name__ == "__main__":
    run_main(main)
