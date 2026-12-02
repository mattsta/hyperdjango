# hyper-test: db_isolated
"""The work a span enqueues runs in its trace (HyperPager row C21).

What was wrong: a durable task (a page's message, an outbound call, a
webhook delivery) and a deadline (an escalation step) are written in one flow
and run later in another, and nothing carried the trace across: the span of
the request that caused them ended at the enqueue, and the work they did was
a trace of its own, or none.

What the fix is: ``hyperdjango.telemetry.carry`` — ``carried()`` is the active
span as a ``traceparent`` ("" without one), stored with the task's payload
(the job row's ``trace`` column) and the deadline's row (``trace``); the worker and the sweeper
continue it (``continue_in``) in the context the work runs in, inside a span
named for the task or the deadline's kind.

What this proves, driving the queue and the sweeper by hand:

* a job enqueued inside a span carries its traceparent, and runs as a child
  of it (the same trace id, the enqueuing span its parent); one enqueued
  outside any span carries nothing and runs in no trace of the first;
* a deadline scheduled inside a span carries it, and its fire runs as a
  child of it;
* (row C44/G3) every outbound request carries the trace that caused it:
  ``with_traceparent`` adds the active span's ``traceparent`` (a caller's
  own is kept, "" adds none, none outside a span); the platform's request
  layer and the service client send it to a loopback receiver; a change
  record keeps its publisher's span and the hub's post sends THAT, not the
  drain's own span.
"""

import asyncio
import ipaddress
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS  # noqa: E402

from hyperdjango import outbound  # noqa: E402
from hyperdjango.audit import EntityRef  # noqa: E402
from hyperdjango.changefeed import (  # noqa: E402
    ChangeRecord,
    drain,
    install_changefeed,
    publish,
)
from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.database import Database, set_db  # noqa: E402
from hyperdjango.deadlines import (  # noqa: E402
    Deadline,
    DeadlineKind,
    Due,
    register_deadline_kind,
    run_due,
    schedule,
)
from hyperdjango.jobs import Job, schema  # noqa: E402
from hyperdjango.jobs.queue import JobQueue  # noqa: E402
from hyperdjango.models import create_table_for_model  # noqa: E402
from hyperdjango.serviceclient import ServiceClient  # noqa: E402
from hyperdjango.telemetry import (  # noqa: E402
    AlwaysSample,
    SpanContext,
    Tracer,
    disable,
    enable,
)
from hyperdjango.telemetry.carry import with_traceparent  # noqa: E402
from hyperdjango.telemetry.context import current  # noqa: E402
from hyperdjango.telemetry.w3c import parse_traceparent  # noqa: E402
from hyperdjango.testkit import (  # noqa: E402
    check,
    finish,
    isolated_database_url,
    run_main,
)
from hyperdjango.testkit.webhook_receiver import Receiver  # noqa: E402
from hyperdjango.webhooks import TargetPolicy  # noqa: E402

DB_URL = isolated_database_url()
PORT = TEST_PORTS["trace_carry_receiver"]
LOOP = asyncio.new_event_loop()
TRACER = Tracer("test-carry", sampler=AlwaysSample())
SEEN: dict[str, SpanContext | None] = {}


def run[T](coro) -> T:
    return LOOP.run_until_complete(coro)


def record(label: str) -> None:
    SEEN[label] = current()


async def on_deadline(due: Due, db: Database) -> None:
    SEEN["deadline"] = current()


register_deadline_kind(DeadlineKind("test.carry", on_deadline))


def _child_of(ctx: SpanContext | None, parent: SpanContext) -> bool:
    return (
        ctx is not None
        and ctx.trace_id_high == parent.trace_id_high
        and ctx.trace_id_low == parent.trace_id_low
        and ctx.span_id != parent.span_id
        and ctx.parent_id == parent.span_id
    )


class Record(Job):
    def task(self, label: str) -> str:
        record(label)
        return label


def tasks(db: Database) -> None:
    queue = JobQueue(
        db,
        name="carry",
        workers=1,
        poll_interval_seconds=0.1,
        scheduler_interval_seconds=None,
    )
    run(schema.install(db))
    with TRACER.start_span("enqueuing"):
        parent = current()
        assert parent is not None
        traced = run(queue.enqueue(Record, tenant=None, label="traced"))
    plain = run(queue.enqueue(Record, tenant=None, label="plain"))
    rows = {
        int(r["id"]): r["trace"]
        for r in run(db.query("SELECT id, trace FROM jorb WHERE queue = 'carry'"))
    }
    queue.start()
    try:
        for job_id in (traced, plain):
            run(queue.client.wait_for_result(job_id, timeout=30))
    finally:
        queue.stop(15)
    untraced = SEEN.get("plain")
    check(
        "a job enqueued in a span carries it and runs as its child; one "
        "enqueued outside carries nothing and is no part of that trace",
        isinstance(rows[traced], str)
        and rows[plain] is None
        and _child_of(SEEN.get("traced"), parent)
        and (
            untraced is None
            or (untraced.trace_id_high, untraced.trace_id_low)
            != (parent.trace_id_high, parent.trace_id_low)
        ),
        repr((rows, SEEN, parent)),
    )


def deadlines(db: Database) -> None:
    due = utc_now() + timedelta(minutes=5)
    with TRACER.start_span("scheduling"):
        parent = current()
        assert parent is not None
        run(schedule("test.carry", EntityRef("thing", 1), due, db=db))
    carried = run(
        db.query_val("SELECT trace FROM hyper_deadlines WHERE kind = 'test.carry'")
    )
    run(run_due(at=due + timedelta(seconds=1), db=db))
    check(
        "a deadline scheduled in a span carries it, and its fire runs as its child",
        isinstance(carried, str)
        and carried.startswith("00-")
        and _child_of(SEEN.get("deadline"), parent),
        repr((carried, SEEN.get("deadline"), parent)),
    )


def _sent_in(header: str | None, parent: SpanContext) -> bool:
    """``header`` is a traceparent of ``parent``'s trace naming ``parent``
    as the sender's span (the receiver's spans become its children)."""
    if header is None:
        return False
    sent = parse_traceparent(header)
    return (
        sent is not None
        and (sent.trace_id_high, sent.trace_id_low)
        == (parent.trace_id_high, parent.trace_id_low)
        and sent.span_id == parent.span_id
    )


def headers_helper() -> None:
    """Row C44/G3: the one helper every outbound writer calls."""
    with TRACER.start_span("helper"):
        parent = current()
        assert parent is not None
        added = with_traceparent([("X-A", "1")])
        kept = with_traceparent([("TraceParent", "00-own")])
        none = with_traceparent([("X-A", "1")], "")
    outside = with_traceparent([("X-A", "1")])
    check(
        "with_traceparent adds the active span's traceparent; keeps a caller's "
        "own (any case); '' adds none; outside a span adds none",
        _sent_in(dict(added).get("traceparent"), parent)
        and kept == [("TraceParent", "00-own")]
        and none == [("X-A", "1")]
        and outside == [("X-A", "1")],
        repr((added, kept, none, outside)),
    )


def outbound_http(receiver: Receiver) -> None:
    """Every outbound request carries the trace that caused it: the platform's
    request layer (outcalls, SNS), a webhook delivery's POST, a service
    client's call."""
    policy = TargetPolicy(
        allow_http=True, allowed_networks=(ipaddress.ip_network("127.0.0.1/32"),)
    )
    with TRACER.start_span("calling"):
        parent = current()
        assert parent is not None
        run(
            outbound.request(
                "POST",
                receiver.url("/outbound"),
                policy=policy,
                max_bytes=1024,
                timeout_seconds=5.0,
                body=b"{}",
            )
        )
        ServiceClient(receiver.url("")).request(
            "POST", "/client", json_body={}, idempotent=True
        )
    run(
        outbound.request(
            "POST",
            receiver.url("/untraced"),
            policy=policy,
            max_bytes=1024,
            timeout_seconds=5.0,
        )
    )
    check(
        "a request sent inside a span carries its traceparent (the platform's "
        "request layer, the service client); one sent outside carries none",
        _sent_in(receiver.at("/outbound")[0].headers.get("traceparent"), parent)
        and _sent_in(receiver.at("/client")[0].headers.get("traceparent"), parent)
        and "traceparent" not in receiver.at("/untraced")[0].headers,
        repr([r.headers for r in receiver.received]),
    )


def change_feed(db: Database, receiver: Receiver) -> None:
    """A change record carries the span that published it, and its post to
    the hub sends that — not the drain's own context, however late."""
    queue = JobQueue(db, name="carry.feed", workers=1)
    install_changefeed(queue, client=ServiceClient(receiver.url("")))
    with TRACER.start_span("publishing"):
        parent = current()
        assert parent is not None
        run(publish("pager/1/incident/7", "triggered", {}, db=db))
    row = run(ChangeRecord.objects.using(db).order_by("-id").first())
    assert row is not None
    with TRACER.start_span("draining"):
        run(drain())
    hub = receiver.at("/v1/events")
    check(
        "a change record carries its publisher's span; the hub's post sends "
        "it, not the drain's",
        _sent_in(row.trace, parent)
        and bool(hub)
        and _sent_in(hub[0].headers.get("traceparent"), parent),
        repr((row.trace, [h.headers for h in hub])),
    )


def main() -> bool:
    enable()
    db = Database(DB_URL, max_size=8)
    run(db.connect())
    set_db(db)
    receiver = Receiver(PORT)
    receiver.start()
    try:
        run(create_table_for_model(Deadline, db=db, drop=True))
        run(create_table_for_model(ChangeRecord, db=db, drop=True))
        tasks(db)
        deadlines(db)
        headers_helper()
        outbound_http(receiver)
        change_feed(db, receiver)
    finally:
        receiver.stop()
        run(db.disconnect())
        disable()
    return finish()


if __name__ == "__main__":
    run_main(main)
