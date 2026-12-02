"""Transaction-scoped locks on a name, for decisions no row can carry yet.

``SELECT … FOR UPDATE`` serialises writers on a row that exists. The decisions
that go wrong under concurrency are very often about a row that does NOT exist
yet — the first status of an entity, the first subscription period of an
organization, the grant that is only inserted if it is missing: two
transactions both look, both find nothing, both insert. There is no row to
lock. :func:`locked_key` locks the NAME of the thing instead::

    async with db.transaction():
        now = await locked_key(db, "timeline", "user", 42, "moderation")
        current = ...          # read
        ...                    # decide and write, stamping ``now``

Every transaction that takes the same key waits for the one holding it to
COMMIT or ROLL BACK; the lock is PostgreSQL's ``pg_advisory_xact_lock`` and is
released by the transaction's end, never by hand, so an exception cannot leak
it. It is re-entrant within one transaction: a helper that takes the key again
inside the same transaction does not deadlock on itself.

The key is derived injectively: the namespace and each id are length-prefixed
and type-tagged (the int ``42`` and the string ``"42"`` are different keys,
as are ``("a:b",)`` and ``("a", "b")``) and the resulting text is hashed by
the server with ``hashtextextended(text, 0)``. The text is unique per key; the
64-bit hash is not guaranteed to be, and two keys that collide merely
serialise with each other — a false wait, never a missed one. Hashing on the
server means every process, and any other client that follows the same
encoding, agrees on the lock.

**A key is scoped to the session's schema.** PostgreSQL scopes an advisory
lock to the DATABASE, while the rows a key stands for live in the tables of
the session's current schema — the schema ``hyper setup`` created them in, and
the platform's unit of isolation (a ``search_path`` per pool: a schema per
deployment, per test file). Hashed from the key text alone, the same key in
two schemas was one lock: every schema's writer of "attribute registry" or
"book of instrument 1" (the same seeded ids everywhere) queued behind every
other schema's. Measured: sixteen concurrent marketplace setups in one database
spent a fifth of their working connection's time in ``Lock:advisory``, their
longest steps were those waits, and in a loaded full suite four setups of four
different files queued on one key and all four ran out of their budget. So
the hashed text is ``quote_ident(<the schema>) || '.' || text``
(:func:`advisory_key_sql`, the one spelling of it, used by every advisory lock
the platform takes on a name): unambiguous (an identifier rendered by
``quote_ident`` cannot contain an unquoted ``.``), the same in every session of
one schema, different across schemas.

"The schema" is the first schema of the effective search path that is not
``pg_catalog`` or a temporary one -- in an ordinary session exactly
``current_schema()``. Not ``current_schema()`` itself, because a platform
function (``schema_objects.SqlFunction``) pins ``search_path = pg_catalog,
<its schema>, pg_temp``: inside it ``current_schema()`` is ``pg_catalog``, and a
lock taken there was one key for every schema in the database.

Outside a transaction the lock would be released the moment the statement
ended and protect nothing, so it is refused.

**Shared holders.** ``locked_key(db, ..., shared=True)`` takes the key in
SHARE mode (``pg_advisory_xact_lock_shared``): any number of transactions hold
it together, and a transaction taking it exclusively (the default) waits until
every shared holder has ended. That is the shape of "many writers append under
the current state of a thing; one decision changes that state": each writer
takes the key shared before it reads the state and writes under it, the
decision takes it exclusively, and no writer's work straddles the decision::

    async with db.transaction():          # a writer
        await locked_key(db, "period", currency, shared=True)
        period = ...                       # read which period is open, write in it

    async with db.transaction():          # the decision (a period close)
        await locked_key(db, "period", currency)
        ...                                # every writer that read the old state has committed
"""

from datetime import date, datetime

from hyperdjango.keybuilder import injective_join

__all__ = [
    "LockOutsideTransactionError",
    "advisory_key_sql",
    "advisory_key_text",
    "locked_key",
    "try_locked_key",
]


def advisory_key_sql(text_sql: str) -> str:
    """The SQL expression of the 64-bit advisory lock id for a key text.

    ``text_sql`` is SQL yielding the key's text — a bind marker (``"$1"``) or
    a rendered literal. The id is scoped to the session's current schema (see
    the module docstring); a session whose ``search_path`` names no existing
    schema scopes to the empty name, which ``quote_ident`` renders as ``""``.
    """
    return (
        f"hashtextextended(quote_ident(coalesce({_KEY_SCHEMA_SQL}, '')) "
        f"|| '.' || {text_sql}, 0)"
    )


#: The schema a key is scoped to (module docstring): the first of the
#: effective search path that is neither pg_catalog nor a temporary schema,
#: in path order.
_KEY_SCHEMA_SQL = (
    "(SELECT hyper_s FROM unnest(current_schemas(false)) WITH ORDINALITY "
    "AS hyper_p(hyper_s, hyper_n) WHERE hyper_s <> 'pg_catalog' "
    "AND hyper_s NOT LIKE 'pg\\_temp\\_%' ORDER BY hyper_n LIMIT 1)"
)


class LockOutsideTransactionError(RuntimeError):
    """``locked_key`` was called with no transaction open on the database."""


def advisory_key_text(namespace: str, *ids: int | str | date) -> str:
    """The exact text a :func:`locked_key` key is hashed from.

    ``lock`` + namespace + each id tagged ``i`` (int), ``s`` (str) or ``d``
    (a calendar date, as ISO ``YYYY-MM-DD``), joined with length prefixes, so
    distinct keys are distinct text. A bool is refused (it is an int to
    Python and would silently equal ``0``/``1``), and so is a ``datetime`` (a
    ``date`` to Python, but an instant: its text would depend on the zone it
    was read in), as is any other type: a key is a name, and a name made of
    ``repr()`` text is not one anybody else can reproduce.
    """
    if not isinstance(namespace, str) or not namespace:
        raise ValueError(
            f"locked_key: namespace must be a non-empty str, got {namespace!r}"
        )
    parts = ["lock", namespace]
    for value in ids:
        if isinstance(value, bool):
            raise TypeError(f"locked_key: a bool is not a key component: {value!r}")
        if isinstance(value, datetime):
            raise TypeError(
                f"locked_key: a datetime is an instant, not a key component: "
                f"{value!r} (key on its calendar date, or on an id)"
            )
        if isinstance(value, int):
            parts.append(f"i{value}")
        elif isinstance(value, str):
            parts.append(f"s{value}")
        elif isinstance(value, date):
            parts.append(f"d{value.isoformat()}")
        else:
            raise TypeError(
                f"locked_key: key components are int, str or date, got "
                f"{type(value).__name__}: {value!r}"
            )
    return injective_join(parts)


# The lock, then the server's clock: the FROM subquery has to produce its row
# (acquiring the lock, waiting if it must) before the outer projection reads
# clock_timestamp(), so the instant returned is one at which this transaction
# already held the key.
_LOCK_SQL = (
    "SELECT clock_timestamp() AS hyper_locked_at "
    f"FROM (SELECT pg_advisory_xact_lock({advisory_key_sql('$1')})) hyper_lock"
)
_SHARED_LOCK_SQL = (
    "SELECT clock_timestamp() AS hyper_locked_at "
    f"FROM (SELECT pg_advisory_xact_lock_shared({advisory_key_sql('$1')})) hyper_lock"
)


async def locked_key(
    db, namespace: str, *ids: int | str | date, shared: bool = False
) -> datetime:
    """Hold the lock on ``(namespace, *ids)`` until ``db``'s transaction ends.

    Blocks while another transaction holds the same key exclusively — or,
    when this one takes it exclusively (the default), holds it at all.
    ``shared=True`` takes it in SHARE mode: shared holders never wait for
    each other, only for an exclusive holder (module docstring).

    Returns the database server's clock at the moment the lock was granted: the one clock every
    process writing under this key agrees on, so a writer that stamps "now"
    with it can never stamp an instant before the previous holder's (two
    application hosts' clocks can disagree; the writes they serialise through
    here are then ordered by one clock, not two).

    Raises :class:`LockOutsideTransactionError` when ``db`` has no transaction
    open — the only lock that means anything is one that lasts until COMMIT.
    """
    text = advisory_key_text(namespace, *ids)
    if not db.in_transaction():
        raise LockOutsideTransactionError(
            f"locked_key({namespace!r}, ...) outside a transaction: the lock "
            f"would end with the statement and protect nothing; take it inside "
            f"`async with db.transaction():`"
        )
    return await db.query_val(_SHARED_LOCK_SQL if shared else _LOCK_SQL, text)


_TRY_LOCK_SQL = f"SELECT pg_try_advisory_xact_lock({advisory_key_sql('$1')})"


async def try_locked_key(db, namespace: str, *ids: int | str | date) -> bool:
    """Take the lock on ``(namespace, *ids)`` until ``db``'s transaction ends
    if no other transaction holds it — never waiting.

    True when this transaction holds it now (it may already have), False when
    another one does: a job that runs in several processes but must run in
    one at a time (a drain) skips its turn instead of queueing behind the
    holder. Same keys as :func:`locked_key`.

    Raises :class:`LockOutsideTransactionError` when ``db`` has no
    transaction open.
    """
    text = advisory_key_text(namespace, *ids)
    if not db.in_transaction():
        raise LockOutsideTransactionError(
            f"try_locked_key({namespace!r}, ...) outside a transaction: the lock "
            f"would end with the statement and protect nothing; take it inside "
            f"`async with db.transaction():`"
        )
    return bool(await db.query_val(_TRY_LOCK_SQL, text))
