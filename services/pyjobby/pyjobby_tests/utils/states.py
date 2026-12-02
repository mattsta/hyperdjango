"""The job states the database itself admits.

``jorb.state`` is a TEXT column held to its values by a CHECK the platform
derives from :class:`hyperdjango.jobs.db.JobState` (``jorb_state_enum_<digest>``).
A test that wants the states "as the schema says them" reads that
constraint, so a Python list claiming to mirror the schema is checked
against the schema rather than against itself.
"""

from __future__ import annotations

import re

from hyperdjango.database import Database
from hyperdjango.immortal import immortal

#: The definition of THIS install's state CHECK: scoped to the connection's
#: schema, since every test file installs pyjobby into a schema of its own.
_STATE_CHECK_SQL = """
    SELECT pg_get_constraintdef(co.oid) AS definition
      FROM pg_constraint co
     WHERE co.conrelid = to_regclass(format('%I.jorb', current_schema()))
       AND co.contype = 'c'
       AND left(co.conname, 16) = 'jorb_state_enum_'
"""

#: One admitted value in the deparsed CHECK (``'queued'::text``).
_VALUE = immortal(re.compile(r"'([^']*)'::text"))


async def admitted_states(database: Database) -> list[str]:
    """Every value ``jorb.state``'s CHECK admits, sorted (the order the
    platform writes them in)."""
    rows = await database.query(_STATE_CHECK_SQL)
    assert len(rows) == 1, f"expected one state CHECK on jorb, found {rows}"
    return _VALUE.findall(rows[0]["definition"])
