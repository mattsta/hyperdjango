"""What `jorb_history.event` can actually contain — and whether the schema
says so truthfully.

`jorb_record_history()` writes exactly three kinds of thing: the literal
`'enqueued'` on INSERT, `NEW.state` on any UPDATE that changed the state,
and an EDIT event (`lifecycle.HISTORY_EDIT_EVENTS`: `priority_set`,
`app_version_set`) on any UPDATE that changed a claim gate. So the domain
of this column is not a vocabulary somebody chose, it is a *derived* fact:
`'enqueued'`, the two edits, plus whatever states `jorb.state`'s CHECK
admits.

The schema used to document it as
`enqueued|claimed|started|finished|retrying|dead_lettered|cancelled|timeout|requeued|recovered`,
of which FIVE values can never be written and TWO real ones were missing —
including `'running'`, which is the row `hyper jobs stats` counts to answer
"how many attempts did this job take". A comment that names events the
trigger cannot produce sends the next reader looking for `'timeout'` rows
that do not exist, and lets them write `event = 'started'` in a query that
will match nothing forever.

These tests therefore pin BOTH halves and pin them to each other: the
transitions and edits the trigger really records, and the domain the comment
claims, compared against the state CHECK itself. Adding a state without
touching the comment fails here rather than in a query six months later.
Edits are events of their own because they are not transitions: a re-
prioritise names who made it (the operator's actor, as every operating verb
does) and the value before and after, and a walk of the state machine skips
it.
"""

from __future__ import annotations

import re

import pytest
from hyperdjango.audit import CLI_ACTOR, Actor, ActorVia
from hyperdjango.database import Database
from hyperdjango.jobs.admin_api import AdminAPI
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.lifecycle import (
    APP_VERSION_SET_EVENT,
    HISTORY_EDIT_EVENTS,
    PRIORITY_SET_EVENT,
)

from pyjobby_tests.utils.states import admitted_states

pytestmark = pytest.mark.asyncio

#: The one event that is not a state or an edit. Everything else in the
#: column is a job state, read from the catalog rather than repeated here, or
#: one of the edits.
INSERT_EVENT = "enqueued"

#: An operator signed in as account 42.
ACCOUNT = Actor(id=42, via=ActorVia.SESSION)

#: Values the old comment advertised that the trigger cannot write. Kept as
#: an explicit list because each one is a query somebody could plausibly
#: write and get silent emptiness from.
PHANTOM_EVENTS = ("started", "retrying", "timeout", "requeued", "recovered")


async def documented_domain(pool: Database) -> list[str]:
    """The domain the column COMMENT advertises, parsed from its `Domain:`
    sentence — the machine-readable half of a comment written for humans."""
    comment: str = await pool.query_val(
        """
        SELECT col_description('jorb_history'::regclass, a.attnum)
          FROM pg_attribute a
         WHERE a.attrelid = 'jorb_history'::regclass AND a.attname = 'event'
        """
    )
    assert comment, "jorb_history.event has no COMMENT to check"
    match = re.search(r"Domain:\s*([^.]+)\.", comment)
    assert match, f"the comment must open with a `Domain: a, b, c.` list\n{comment}"
    return [value.strip() for value in match.group(1).split(",")]


async def events_for(pool: Database, job_id: int) -> list[str]:
    return [
        r["event"]
        for r in await pool.query(
            "SELECT event FROM jorb_history WHERE job_id = $1 ORDER BY id", job_id
        )
    ]


class TestWhatTheTriggerWrites:
    """The empirical domain: drive the column, do not reason about it."""

    async def test_insert_writes_enqueued_and_a_state_change_writes_the_state(
        self, db_pool, unique_queue
    ):
        """One job pushed through every job state there is.

        The exact sequence, not a subset: the INSERT contributes 'enqueued'
        and each transition contributes the name of the state it entered, so
        the whole set of values this column can ever hold is produced here.
        """
        states = await admitted_states(db_pool)
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('domain.Job', '{}', $1, 'queued') RETURNING id""",
            unique_queue,
        )

        # 'queued' is the insert state, so transitioning INTO it needs a
        # different state first; walk the rest and come back to it last.
        walk = [s for s in states if s != "queued"] + ["queued"]
        for state in walk:
            await db_pool.execute(
                "UPDATE jorb SET state = $2 WHERE id = $1", job_id, state
            )

        assert await events_for(db_pool, job_id) == [INSERT_EVENT, *walk]

    async def test_a_repeated_state_records_nothing(self, db_pool, unique_queue):
        """The trigger fires on `UPDATE OF state` but only records a CHANGE,
        which is why the domain has no duplicates to explain."""
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('domain.Job', '{}', $1, 'queued') RETURNING id""",
            unique_queue,
        )
        for _ in range(3):
            await db_pool.execute(
                "UPDATE jorb SET state = 'running' WHERE id = $1", job_id
            )

        assert await events_for(db_pool, job_id) == [INSERT_EVENT, "running"]

    async def test_no_phantom_event_is_reachable(self, db_pool, unique_queue):
        """The five values the old comment invented cannot be produced.

        Proved against the whole table rather than one job: nothing anywhere
        in the schema writes jorb_history except this trigger.
        """
        states = await admitted_states(db_pool)
        job_id = await db_pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('domain.Job', '{}', $1, 'queued') RETURNING id""",
            unique_queue,
        )
        for state in [s for s in states if s != "queued"]:
            await db_pool.execute(
                "UPDATE jorb SET state = $2 WHERE id = $1", job_id, state
            )

        found = [
            r["event"]
            for r in await db_pool.query(
                "SELECT DISTINCT event FROM jorb_history WHERE event = ANY($1::text[])",
                list(PHANTOM_EVENTS),
            )
        ]
        assert found == []


class TestTheCommentMatchesTheTrigger:
    """The defect was documentation, so the fix needs a documentation gate."""

    async def test_the_comment_lists_exactly_enqueued_the_edits_and_every_state(
        self, db_pool
    ):
        """Derived from the state CHECK itself (and the edits' one
        declaration), so adding a state or an edit and forgetting the comment
        fails here — the way the last five phantom values got in."""
        expected = [INSERT_EVENT, *HISTORY_EDIT_EVENTS, *await admitted_states(db_pool)]

        assert sorted(await documented_domain(db_pool)) == sorted(expected)

    async def test_the_comment_names_running(self, db_pool):
        """`running` is the row that counts an ATTEMPT (`hyper jobs stats`
        derives per-class retry counts from `event = 'running'`), and it was
        the value the old comment left out while listing five that do not
        exist."""
        assert "running" in await documented_domain(db_pool)


class TestEditsAreEventsOfTheirOwn:
    """An edit of a claim gate is not a transition, so it is not a state: it
    is its own event (``lifecycle.HISTORY_EDIT_EVENTS``), naming who made it
    the way every operator act does, with the value before and after. An
    operator's enqueue and fork name the operator on the new job's enqueued
    row; an application's names no one."""

    async def _queued(self, pool: Database, queue: str) -> int:
        return await pool.query_val(
            """INSERT INTO jorb (job_name, kwargs, queue, state)
               VALUES ('domain.Job', '{}', $1, 'queued') RETURNING id""",
            queue,
        )

    async def _edits(self, pool: Database, job_id: int) -> list[dict]:
        return await pool.query(
            "SELECT event, actor_id, actor_via, detail FROM jorb_history "
            "WHERE job_id = $1 AND event = ANY($2::text[]) ORDER BY id",
            job_id,
            list(HISTORY_EDIT_EVENTS),
        )

    async def test_an_operators_edits_name_the_operator(self, db_pool, unique_queue):
        job_id = await self._queued(db_pool, unique_queue)
        api = AdminAPI(db_pool)

        await api.set_priority(job_id, 7, actor=ACCOUNT, reason="urgent")
        await api.update_job_app_version(job_id, "v2", actor=CLI_ACTOR)

        edits = await self._edits(db_pool, job_id)
        assert [e["event"] for e in edits] == [
            PRIORITY_SET_EVENT,
            APP_VERSION_SET_EVENT,
        ]
        assert (edits[0]["actor_id"], edits[0]["actor_via"]) == (42, "session")
        assert edits[0]["detail"] == {
            "from": 100,
            "to": 7,
            "state": "queued",
            "reason": "urgent",
        }
        assert (edits[1]["actor_id"], edits[1]["actor_via"]) == (None, "cli")
        assert edits[1]["detail"] == {"from": None, "to": "v2", "state": "queued"}

    async def test_an_applications_edit_names_no_one(self, db_pool, unique_queue):
        job_id = await self._queued(db_pool, unique_queue)

        await JobClient(db_pool).set_priority(job_id, 9)

        (edit,) = await self._edits(db_pool, job_id)
        assert (edit["event"], edit["actor_via"]) == (PRIORITY_SET_EVENT, None)

    async def test_an_unchanged_gate_records_nothing(self, db_pool, unique_queue):
        job_id = await self._queued(db_pool, unique_queue)

        await AdminAPI(db_pool).set_priority(job_id, 100, actor=CLI_ACTOR)

        assert await self._edits(db_pool, job_id) == []

    async def test_an_operators_enqueue_and_fork_name_the_operator(
        self, db_pool, unique_queue
    ):
        api = AdminAPI(db_pool)
        job_id = await api.enqueue_job(
            "domain.Job", queue=unique_queue, actor=ACCOUNT, reason="by hand"
        )
        fork = await api.fork_job(job_id, actor=CLI_ACTOR)
        plain = await JobClient(db_pool).enqueue("domain.Job", queue=unique_queue)

        rows = {
            row["job_id"]: row
            for row in await db_pool.query(
                "SELECT job_id, actor_id, actor_via, detail FROM jorb_history "
                "WHERE job_id = ANY($1::bigint[]) AND event = 'enqueued'",
                [job_id, fork.job_id, plain],
            )
        }
        assert (rows[job_id]["actor_id"], rows[job_id]["actor_via"]) == (
            42,
            "session",
        )
        assert rows[job_id]["detail"]["reason"] == "by hand"
        assert rows[fork.job_id]["actor_via"] == "cli"
        assert rows[fork.job_id]["detail"]["forked_from"] == job_id
        assert (rows[plain]["actor_id"], rows[plain]["actor_via"]) == (None, None)
        assert "reason" not in rows[plain]["detail"]
