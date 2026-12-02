"""Named counters: the next number in a scope, atomically, across processes.

A human-facing number — a ticket's ``ACME-0042``, an invoice's ``2026-0017`` —
is numbered per owner (per organization, per tenant, per year), so a database
identity column cannot give it: that is one global series, and per-owner
numbers read off it jump (``ACME-0001``, ``ACME-0007``). The shape an
application reaches for instead, ``MAX(number) + 1``, is not atomic: two
concurrent creates read the same maximum and both take it, and the unique index
that should have been the backstop turns the race into an error for one of
them.

:func:`next_value` is the platform's answer. One row per ``(scope, key)`` in
``hyper_sequences`` holds the last value handed out, and one statement both
creates the row (value 1) and advances it::

    INSERT … VALUES (scope, key, 1) ON CONFLICT (scope, sequence_key)
    DO UPDATE SET last_value = hyper_sequences.last_value + 1 RETURNING last_value

Why that is a proof and not a hope: PostgreSQL resolves concurrent
``INSERT … ON CONFLICT DO UPDATE`` statements on one key one at a time. The
first inserts the row; every other statement waits on that row's lock, then
applies its ``DO UPDATE`` to the latest committed version of the row (READ
COMMITTED's re-check), so each returns the value one higher than the value
returned before it. No two callers get the same value, and none of them sees a
unique violation to retry. (Under REPEATABLE READ or SERIALIZABLE a concurrent
update is a serialization failure instead, which the caller's retry policy
already has to handle for any write.)

Inside the caller's transaction the increment is part of it: the row lock is
held until COMMIT, so a transaction that rolls back returns its number and the
series has no gap. Outside one, the statement commits on its own; a later
failure of the caller's own insert then leaves an unused number — a gap, never
a duplicate.

A PostgreSQL ``SEQUENCE`` per scope was the other shape. It is non-
transactional (``nextval`` is never rolled back, so every failed create is a
gap), and a sequence per organization is DDL issued at runtime, on the request
that first needs one — where the platform issues DDL only from
``hyper setup``. The table is created by ``hyper setup`` like every other.

``key`` names the owner inside the scope. An ``int`` and the ``str`` of the
same digits are different keys, as with :func:`hyperdjango.locks.locked_key`.
With no key, the owner is the active tenant (organization or plain tenant —
the kind is part of the key, because they are different id spaces); there
being none is refused by name rather than numbering into a shared series.
"""

from hyperdjango.database import get_db
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model
from hyperdjango.tenantref import get_tenant

__all__ = [
    "NoTenantForSequenceError",
    "SequenceCounter",
    "next_value",
    "sequence_key_text",
]


class NoTenantForSequenceError(RuntimeError):
    """``next_value`` was asked for the active tenant's number with no tenant active."""


class SequenceCounter(TimestampMixin, Model):
    """The last value handed out in one ``(scope, key)`` series.

    Written only by :func:`next_value`: a generic writer that set
    ``last_value`` back (a fixture load, an admin form) would hand out numbers
    that were already taken.
    """

    class Meta:
        table = "hyper_sequences"
        write_authority = "hyperdjango.sequences"

    scope: str = Field(primary_key=True, min_length=1, max_length=200)
    sequence_key: str = Field(primary_key=True, min_length=1, max_length=400)
    last_value: int = Field(default=0)


_TABLE = "hyper_sequences"

_NEXT_SQL = f"""
INSERT INTO {_TABLE} (scope, sequence_key, last_value, created_at, updated_at)
VALUES ($1, $2, 1, NOW(), NOW())
ON CONFLICT (scope, sequence_key) DO UPDATE SET
    last_value = {_TABLE}.last_value + 1,
    updated_at = NOW()
RETURNING last_value
"""


def sequence_key_text(key: int | str | None) -> str:
    """The stored form of ``key``: type-tagged, so distinct keys never meet.

    ``i42`` for the int, ``s42`` for the string, ``t<kind>:<id>`` for the
    active tenant when ``key`` is None. A bool is refused (it would silently
    equal ``0``/``1``), as is any other type.
    """
    if key is None:
        tenant = get_tenant()
        if tenant is None:
            raise NoTenantForSequenceError(
                "next_value(scope) numbers per active tenant, and no tenant is "
                "active: pass key= explicitly or run inside a tenant context"
            )
        return f"t{tenant.kind.value}:{tenant.tenant_id}"
    if isinstance(key, bool):
        raise TypeError(f"next_value: a bool is not a sequence key: {key!r}")
    if isinstance(key, int):
        return f"i{key}"
    if isinstance(key, str):
        if not key:
            raise ValueError("next_value: a str key must be non-empty")
        return f"s{key}"
    raise TypeError(
        f"next_value: a key is int or str, got {type(key).__name__}: {key!r}"
    )


async def next_value(scope: str, key: int | str | None = None, *, db=None) -> int:
    """The next number in ``scope`` for ``key``: 1 the first time, then +1.

    Atomic across every connection and process sharing the database; see the
    module docstring for why concurrent callers never receive the same value.
    Joins ``db``'s open transaction when there is one. ``key=None`` numbers
    per active tenant.
    """
    if not isinstance(scope, str) or not scope:
        raise ValueError(f"next_value: scope must be a non-empty str, got {scope!r}")
    key_text = sequence_key_text(key)
    target = db if db is not None else get_db()
    return await target.query_val(_NEXT_SQL, scope, key_text)
