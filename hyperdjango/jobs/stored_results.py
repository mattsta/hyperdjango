"""Large results kept in a storage, not in ``jorb.result`` (Dagster's IO managers).

A job whose answer is too big for a JSONB column declares where it goes::

    WAREHOUSE_RESULTS = StoredResults(default_storage(), name="warehouse")

    @job(name="export_orders", result_store=WAREHOUSE_RESULTS)
    async def export_orders(day: str) -> list[dict[str, str]]: ...

or ``@dag(result_store=...)`` for every node of a DAG's runs, or
``@asset(result_store=...)`` for an asset's values. When such a job
finishes, the worker encodes its result as its JSON document
(:meth:`StoredResults.encode`: a value with no JSON form is refused by name,
as for an inline result), writes a ``jorb_stored_result`` row -- the store's
name, the object's path, its size and its SHA-256, real columns -- and the
object through the store's :mod:`hyperdjango.storage` backend, and stores
only the pointer ``{"$stored": <row id>}`` in ``jorb.result``.

Every reader resolves the pointer transparently (:func:`resolve_stored`): a
DAG node's bound upstream result and ``self.run.upstream``, a
``use_result_from`` reader's ``upstream_result``, ``wait_for_result`` and
``get_job_result``. The object read back must have the recorded size and
SHA-256, else :class:`StoredResultCorrupt` names the row, the store and the
path; an object that is gone is :class:`StoredResultMissing`. A mapped node's
result is its children's results in order, so a list whose elements are
pointers resolves element by element.

The shape ``{"$stored": <int>}`` is therefore reserved: an INLINE result that
is one, or a list holding one at its top level, is refused when the job
finishes (:func:`check_inline_result`), so a value is never mistaken for a
pointer.

Retention (:func:`sweep_stored_results`, a monitor sweep): a row's job is a
foreign key ``ON DELETE SET NULL``, so whatever deletes the job -- retention,
an operator -- leaves the row with no job, and the sweep deletes its object,
then the row. An asset's value is held by its materialization too
(``asset_event_id``, set in the statement recording it, also ``ON DELETE SET
NULL``): the event outlives its job, so the row and object stay until neither
holds them. A row written by an attempt that never recorded its pointer (the
attempt was superseded, or its process died between the object and the
finish) is deleted once its job is no longer running and the row is older than
:data:`SETTLE_GRACE_SECONDS`; a row its job points at is marked settled and
left until the job goes. Only the stores this process declares are swept: the
sweep runs where the job classes are imported (an application's embedded
housekeeping, a worker process's monitor).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import timedelta
from typing import Final
from uuid import uuid4

from hyperdjango.database import Database, Jsonb, jsonb_param
from hyperdjango.extensions import Registry
from hyperdjango.immortal import immortal
from hyperdjango.logging import logger
from hyperdjango.native import fast_json_loads, json_dumps_bind
from hyperdjango.native._crypto import sha256_hex
from hyperdjango.storage import Storage
from hyperdjango.types import JSONObject, JSONValue

from .dxe import StaleExecutionError
from .lifecycle import IN_FLIGHT_ROW_GUARD_SQL, IN_FLIGHT_STATES_SQL

#: The pointer's one key: ``{"$stored": <jorb_stored_result.id>}``.
STORED_KEY: Final = "$stored"

#: A store's name: letters, digits, ``_``, ``.``, ``-``; 1-64 characters.
_STORE_NAME = immortal(re.compile(r"[A-Za-z_][A-Za-z0-9_.\-]{0,63}\Z"))
#: A store's path prefix: segments of letters, digits, ``_``, ``.``, ``-``
#: joined by ``/`` (no leading or trailing ``/``, no ``..``).
_PREFIX = immortal(
    re.compile(r"[A-Za-z0-9_\-][A-Za-z0-9_.\-]*(/[A-Za-z0-9_\-][A-Za-z0-9_.\-]*)*\Z")
)

#: How long a stored result's row may wait, its job no longer running, for
#: the job's result to point at it before the sweep takes it for an attempt
#: that never finished (superseded, or its process died between writing the
#: object and recording the pointer). Generous: a zombie attempt still
#: writing its object must not find the row swept under it.
SETTLE_GRACE_SECONDS: Final[float] = 3600.0


class ResultRefused(ValueError):
    """A job's answer that cannot be stored as it is: no JSON form (NaN, a
    datetime, bytes, a set, a non-str key) or the reserved pointer shape
    (:func:`check_inline_result`). Raised where the answer is built
    (``MaterializeResult``, ``CheckResult``) or written; either way the
    worker dead-letters the job once, naming it, and never retries it -- a
    re-run would build the same answer and be refused again."""


class StoredResultRefused(LookupError):
    """A stored result could not be given back as it was stored."""


class StoredResultMissing(StoredResultRefused):
    """The pointer's row, its store or its object is gone."""


class StoredResultCorrupt(StoredResultRefused):
    """The object read back is not the one recorded: its size or its
    SHA-256 differs from the row's."""


@dataclass(frozen=True, slots=True, eq=False)
class StoredResults:
    """Where a job's (or a DAG's nodes') results are kept: ``storage`` (any
    :class:`hyperdjango.storage.Storage`), under ``prefix``, known to every
    process by ``name`` -- the name each row records, so the reader and the
    sweep find the storage again. Declaring it on a job or a DAG registers it
    (:func:`register_result_store`); one name is one store."""

    storage: Storage
    name: str = "results"
    prefix: str = "jobs/results"

    def __post_init__(self) -> None:
        if not isinstance(self.storage, Storage):
            raise TypeError(
                f"StoredResults takes a hyperdjango.storage.Storage, got "
                f"{type(self.storage).__name__}"
            )
        if not _STORE_NAME.match(self.name):
            raise ValueError(
                f"StoredResults(name={self.name[:80]!r}): a store's name is 1-64 "
                "letters, digits, '_', '.' or '-', starting with a letter or '_'"
            )
        if not _PREFIX.match(self.prefix) or ".." in self.prefix.split("/"):
            raise ValueError(
                f"StoredResults(prefix={self.prefix[:80]!r}): a prefix is path "
                "segments of letters, digits, '_', '.' or '-' joined by '/', with "
                "no leading or trailing '/' and no '..'"
            )

    def encode(self, value: JSONValue) -> bytes:
        """``value`` as the document the object holds: its JSON text, the
        same document an inline result binds. A value with no JSON form (NaN,
        bytes, a datetime, a set, a non-str key) is a ``ValueError`` naming
        it."""
        return json_dumps_bind(value)

    def decode(self, data: bytes) -> JSONValue:
        """The value :meth:`encode` wrote as ``data``."""
        return fast_json_loads(data)

    def path_for(self, job_id: int) -> str:
        """A fresh object path for a result of job ``job_id``."""
        return f"{self.prefix}/{job_id}/{uuid4().hex}.json"


#: Store name -> its StoredResults, every one declared in this process.
result_stores: Registry[str, StoredResults] = Registry(
    subject="result store", call="register_result_store"
)


def register_result_store(store: StoredResults) -> StoredResults:
    """Make ``store`` the one this process reads and sweeps rows naming
    ``store.name`` by. The same object again is a no-op; another object under
    the name is refused (one name, one storage) -- unless it is the same
    declaration made again (a module re-imported: the same kind of storage
    under the same prefix), which replaces it."""
    if not isinstance(store, StoredResults):
        raise TypeError(f"result_store= takes a StoredResults, got {store!r}")
    held = result_stores.get(store.name)
    if held is not None and held is not store:
        if type(held.storage) is not type(store.storage) or held.prefix != store.prefix:
            raise ValueError(
                f"result store {store.name!r} is already declared "
                f"({type(held.storage).__name__} under {held.prefix!r}); another "
                f"({type(store.storage).__name__} under {store.prefix!r}) cannot "
                "take the name: a row naming it must mean one storage"
            )
        return result_stores.register(store.name, store, replace=True)
    return result_stores.register(store.name, store)


def stored_pointer(value: JSONValue) -> int | None:
    """The row id ``value`` points at when it is a pointer
    (``{"$stored": <int>}``), else None."""
    if isinstance(value, dict) and len(value) == 1:
        target = value.get(STORED_KEY)
        if isinstance(target, int) and not isinstance(target, bool):
            return target
    return None


def _pointers_in(value: JSONValue) -> list[int]:
    """The row ids ``value`` points at: itself, or the elements of a list (a
    mapped node's children's results)."""
    pointer = stored_pointer(value)
    if pointer is not None:
        return [pointer]
    if isinstance(value, list):
        return [p for p in (stored_pointer(v) for v in value) if p is not None]
    return []


def check_inline_result(value: JSONValue) -> None:
    """Refuse an inline result a reader would take for a pointer: a
    ``{"$stored": <int>}`` object, at its top or as an element of a
    top-level list (:class:`ResultRefused`, naming the shape)."""
    if _pointers_in(value):
        raise ResultRefused(
            f'an object {{"{STORED_KEY}": <int>}} is the stored-result pointer '
            "(hyperdjango.jobs.stored_results), reserved at a result's top and "
            "in a top-level list: return it under another key, or declare a "
            "result_store"
        )


#: A stored result's row, written while its attempt still holds the job (the
#: epoch fence): an attempt that was superseded writes none. ($1 job, $2
#: epoch, $3 store, $4 path, $5 size, $6 sha256)
INSERT_STORED_SQL: Final = f"""
    INSERT INTO jorb_stored_result (job_id, store, path, size_bytes, sha256)
    SELECT j.id, $3, $4, $5, $6
      FROM jorb j
     WHERE j.id = $1 AND j.run_epoch = $2 AND {IN_FLIGHT_ROW_GUARD_SQL}
    RETURNING id
"""

#: The storage renamed the object (a name it already held): the row follows.
REPATH_STORED_SQL: Final = (
    "UPDATE jorb_stored_result SET path = $2, updated_at = now() WHERE id = $1"
)

#: The rows of the pointers a value holds.
READ_STORED_SQL: Final = """
    SELECT id, store, path, size_bytes, sha256
      FROM jorb_stored_result
     WHERE id = ANY($1::bigint[])
"""


def stored_param(row_id: int) -> Jsonb:
    """The pointer to stored result ``row_id``, bound as a jsonb value
    (``jorb.result``, an asset event's value)."""
    return jsonb_param({STORED_KEY: row_id})


async def store_result(
    db: Database, store: StoredResults, job_id: int, epoch: int, value: JSONValue
) -> int:
    """Keep ``value`` -- the result of job ``job_id``'s attempt at ``epoch``
    -- in ``store``, and answer its row's id (:func:`stored_param` is the
    pointer to bind as ``jorb.result``).

    The row first (fenced on the attempt: a superseded attempt writes nothing
    and raises :class:`~hyperdjango.jobs.dxe.StaleExecutionError`), then the
    object: an object never exists without a row the sweep can find it by."""
    data = store.encode(value)
    path = store.path_for(job_id)
    row_id = await db.query_val(
        INSERT_STORED_SQL, job_id, epoch, store.name, path, len(data), sha256_hex(data)
    )
    if row_id is None:
        raise StaleExecutionError(
            f"job {job_id} epoch {epoch} superseded before its result was stored"
        )
    saved = await store.storage.save(path, data)
    if saved != path:
        await db.execute(REPATH_STORED_SQL, row_id, saved)
    return int(row_id)


#: What a view shows of the stored results a value points at. ($1 the ids)
DESCRIBE_STORED_SQL: Final = """
    SELECT id, store, path, size_bytes, sha256, settled
      FROM jorb_stored_result
     WHERE id = ANY($1::bigint[])
     ORDER BY id
"""


async def describe_stored(db: Database, value: JSONValue) -> list[JSONObject]:
    """The stored results ``value`` points at (itself, or a list's elements)
    as a view shows them -- id, store, path, size in bytes, SHA-256, whether
    the sweep has settled it -- without reading an object; empty for an
    inline result, with no statement."""
    ids = _pointers_in(value)
    if not ids:
        return []
    return [
        {
            "id": int(row["id"]),
            "store": str(row["store"]),
            "path": str(row["path"]),
            "size_bytes": int(row["size_bytes"]),
            "sha256": str(row["sha256"]),
            "settled": bool(row["settled"]),
        }
        for row in await db.query(DESCRIBE_STORED_SQL, ids)
    ]


async def resolve_stored(db: Database, value: JSONValue) -> JSONValue:
    """``value`` with every pointer it holds (itself, or a list's elements)
    replaced by the result it points at, read from its store and checked
    against the row's size and SHA-256. A value without one is answered as
    it is, with no statement."""
    ids = _pointers_in(value)
    if not ids:
        return value
    rows = {int(r["id"]): r for r in await db.query(READ_STORED_SQL, ids)}
    resolved: dict[int, JSONValue] = {}
    for row_id in dict.fromkeys(ids):
        row = rows.get(row_id)
        if row is None:
            raise StoredResultMissing(
                f"stored result {row_id} is gone (its job was deleted, and the "
                "sweep took its object)"
            )
        resolved[row_id] = await _read(row_id, row["store"], row["path"], row)
    pointer = stored_pointer(value)
    if pointer is not None:
        return resolved[pointer]
    assert isinstance(value, list)
    out: list[JSONValue] = []
    for element in value:
        element_pointer = stored_pointer(element)
        out.append(element if element_pointer is None else resolved[element_pointer])
    return out


async def _read(
    row_id: int, store_name: str, path: str, row: dict[str, JSONValue]
) -> JSONValue:
    store = result_stores.get(store_name)
    if store is None:
        raise StoredResultMissing(
            f"stored result {row_id} is in store {store_name!r}, which this "
            "process does not declare (StoredResults(..., name="
            f"{store_name!r}) on a job or a DAG imported here)"
        )
    try:
        data = await store.storage.open(path)
    except FileNotFoundError as gone:
        raise StoredResultMissing(
            f"stored result {row_id}: store {store_name!r} has no object {path!r}"
        ) from gone
    want_size = row["size_bytes"]
    want_sha = row["sha256"]
    got_sha = sha256_hex(data)
    if len(data) != want_size or got_sha != want_sha:
        raise StoredResultCorrupt(
            f"stored result {row_id} (store {store_name!r}, object {path!r}) is "
            f"{len(data)} bytes with SHA-256 {got_sha}; its row recorded "
            f"{want_size} bytes with SHA-256 {want_sha}"
        )
    return store.decode(data)


#: Rows whose job is gone and that no asset event holds, in the stores this
#: process declares. ($1 stores, $2 batch) Rides jorb_stored_result_orphan_idx.
SWEEP_ORPHANED_STORED_SQL: Final = """
    SELECT id, store, path
      FROM jorb_stored_result
     WHERE job_id IS NULL AND asset_event_id IS NULL AND store = ANY($1::text[])
     ORDER BY id
     LIMIT $2
       FOR UPDATE SKIP LOCKED
"""

#: Unsettled rows past the grace, with whether their job points at them and
#: whether it is still running. ($1 stores, $2 batch, $3 grace) Rides
#: jorb_stored_result_unsettled_idx.
SWEEP_UNSETTLED_STORED_SQL: Final = f"""
    SELECT s.id, s.store, s.path,
           j.result = jsonb_build_object('{STORED_KEY}', s.id) AS referenced,
           j.state IN ({IN_FLIGHT_STATES_SQL}) AS in_flight
      FROM jorb_stored_result s
      JOIN jorb j ON j.id = s.job_id
     WHERE NOT s.settled
       AND s.created_at < now() - $3::interval
       AND s.store = ANY($1::text[])
     ORDER BY s.created_at
     LIMIT $2
       FOR UPDATE OF s SKIP LOCKED
"""

SETTLE_STORED_SQL: Final = """
    UPDATE jorb_stored_result SET settled = TRUE, updated_at = now()
     WHERE id = ANY($1::bigint[])
"""

DELETE_STORED_SQL: Final = "DELETE FROM jorb_stored_result WHERE id = ANY($1::bigint[])"

#: Rows whose job is gone and that no asset event holds, of stores this
#: process does not declare, by store ($1 the stores it declares): what this
#: sweep cannot delete and some other process's monitor must. Rides
#: jorb_stored_result_orphan_idx.
UNDECLARED_ORPHANS_SQL: Final = """
    SELECT store, count(*) AS n
      FROM jorb_stored_result
     WHERE job_id IS NULL AND asset_event_id IS NULL AND store <> ALL($1::text[])
     GROUP BY store
     ORDER BY store
"""


@dataclass(slots=True)
class _Unswept:
    """The stores the last sweep reported it could not delete from, so the
    warning is said when that set changes, not every cycle."""

    reported: frozenset[str] = frozenset()


_UNSWEPT = _Unswept()


async def report_undeclared_orphans(db: Database) -> dict[str, int]:
    """Rows whose job is gone, in stores this process does not declare (so
    its sweep leaves them), by store -- warned, naming each store and the
    remedy, when the set of such stores changes."""
    rows = await db.query(UNDECLARED_ORPHANS_SQL, list(result_stores.names()))
    waiting = {str(row["store"]): int(row["n"]) for row in rows}
    stores = frozenset(waiting)
    if stores and stores != _UNSWEPT.reported:
        logger.warning(
            "stored results whose job is gone wait in store(s) this process does "
            "not declare, so its sweep cannot delete them: {}. Run the monitor "
            "with the application that declares them (hyper jobs monitor --app "
            "module:variable) or import the modules declaring "
            "StoredResults(..., name=...) in it",
            ", ".join(f"{store} ({count})" for store, count in sorted(waiting.items())),
        )
    _UNSWEPT.reported = stores
    return waiting


async def _delete_objects(rows: list[dict[str, JSONValue]]) -> list[int]:
    """Delete each row's object from its store; the ids whose object is gone
    (deleted now, or already absent). A store that fails keeps its row for
    the next sweep."""
    deleted: list[int] = []
    for row in rows:
        store = result_stores.get(str(row["store"]))
        if store is None:
            continue
        try:
            await store.storage.delete(str(row["path"]))
        except Exception:  # blind-except: one object's storage failure keeps its row for the next sweep and stops no other; logged with its traceback
            logger.exception(
                "deleting stored result {} ({}) from store {} failed",
                row["id"],
                row["path"],
                row["store"],
            )
            continue
        deleted.append(int(row["id"]))
    return deleted


async def sweep_stored_results(
    db: Database,
    batch_size: int = 1000,
    grace_seconds: float = SETTLE_GRACE_SECONDS,
) -> int:
    """One batch of stored-result retention: delete the objects -- then the
    rows -- of results whose job is gone, and of results their job never
    pointed at once it stopped running (past ``grace_seconds``); mark the
    ones their job points at settled. Only stores this process declares.
    Returns how many rows it deleted or settled (``drain_backlog`` drains
    until a batch comes back short)."""
    await report_undeclared_orphans(db)
    stores = result_stores.names()
    if not stores:
        return 0
    async with db.transaction():
        orphaned = await db.query(SWEEP_ORPHANED_STORED_SQL, stores, batch_size)
        deleted = await _delete_objects(orphaned)
        if deleted:
            await db.execute(DELETE_STORED_SQL, deleted)
    async with db.transaction():
        unsettled = await db.query(
            SWEEP_UNSETTLED_STORED_SQL,
            stores,
            batch_size,
            timedelta(seconds=grace_seconds),
        )
        settled = [int(r["id"]) for r in unsettled if r["referenced"]]
        if settled:
            await db.execute(SETTLE_STORED_SQL, settled)
        abandoned = [r for r in unsettled if not r["referenced"] and not r["in_flight"]]
        dropped = await _delete_objects(abandoned)
        if dropped:
            await db.execute(DELETE_STORED_SQL, dropped)
    # What this batch acted on: a row it had to leave (its job still running,
    # its store failing) is not counted, so a drain stops instead of seeing
    # the same row again until its budget runs out.
    return max(len(deleted), len(settled) + len(dropped))


__all__ = [
    "SETTLE_GRACE_SECONDS",
    "describe_stored",
    "report_undeclared_orphans",
    "STORED_KEY",
    "ResultRefused",
    "StoredResultCorrupt",
    "StoredResultMissing",
    "StoredResultRefused",
    "StoredResults",
    "check_inline_result",
    "register_result_store",
    "resolve_stored",
    "result_stores",
    "store_result",
    "stored_param",
    "stored_pointer",
    "sweep_stored_results",
]
