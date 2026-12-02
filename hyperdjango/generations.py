"""Named aggregate generations: one counter for a whole class of facts.

A process that caches rows another process can change needs to know when its
copy is stale. Raising a per-row epoch for a change that touches many cached
rows is a write per row; a named generation is one row that the writer raises
in the same transaction as the change and every reader compares.

The authorization layer keeps its policy and organization generations here
(``"rbac"``, ``"org:<id>"``, ``"org-changes"``), and the metering engine keeps
the generation of its meter and account states (``"metering"``). This module
is a leaf — it depends on the model layer only — so a subsystem that needs a
generation does not import the authorization package to get one.

:class:`GenerationWatch` is how a process keys a cache by one named
generation without a round trip per request: what it committed itself at
once, what other processes committed within a bounded recheck — per
database. :class:`KeyedGenerationWatch` is the same for a generation per key
(a write for one organization re-reads only that organization).
"""

import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from time import monotonic

from hyperdjango.database import Database
from hyperdjango.immortal import immortal, pin_class
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.native import _watermark_alloc, _watermark_raise, _watermark_read
from hyperdjango.threadstate import read_thread_slot, thread_slot, write_thread_slot


class AuthGeneration(TimestampMixin, Model):
    """A named aggregate generation: one counter for a whole class of facts.

    A session freezes the authorization set it was built under, and something
    has to tell it that set moved. For a change to ONE user that is the user's
    own epoch. For a change to the POLICY — a permission added to a group, a
    group re-parented, a field-access rule, an imported policy — the affected
    users are everyone who holds the group, or everyone, and raising each of
    their epochs is a write per member for a change that is one row. So a
    policy change raises this counter instead, once, and every session compares
    the value it was stamped with.

    The row is written by the SAME transaction as the policy write it
    announces (``INSERT … ON CONFLICT DO UPDATE``), so a write that rolls back
    announces nothing, and the row lock orders concurrent policy writers.
    LOGGED, like the RBAC tables it describes: it is part of the policy's
    state, and a counter that restarted after a crash could return to a number
    a surviving session was stamped with.

    ``name`` is the aggregate. ``"rbac"`` is the policy generation every
    session compares. ``"org:<id>"`` is one organization's generation, which
    only the sessions carrying that organization compare, and
    ``"org-changes"`` is the counter every organization bump raises first:
    its new value is recorded as that organization row's ``seq``, and because
    its row lock is held to COMMIT, organization rows commit in ``seq`` order —
    so a process reads exactly the rows past the last counter value it saw.
    ``"metering"`` is the metering engine's generation of its cached meter and
    account states.
    """

    class Meta:
        table = "hyper_auth_generations"
        indexes = [Index(fields=("seq",), name="idx_auth_generations_seq")]

    name: str = Field(primary_key=True)
    value: int = Field(default=0)
    seq: int = Field(default=0, db_default=0)


# One statement, so concurrent writers of one generation serialize on its row
# rather than both reading the same value; RETURNING hands back the number to
# publish.
_RAISE_GENERATION_SQL = (
    "INSERT INTO hyper_auth_generations (name, value, created_at, updated_at) "
    "VALUES ($1, 1, NOW(), NOW()) "
    "ON CONFLICT (name) DO UPDATE SET "
    "value = hyper_auth_generations.value + 1, updated_at = NOW() "
    "RETURNING value"
)


async def raise_named_generation(db: Database, name: str) -> int:
    """Raise the aggregate generation ``name`` by one on ``db``; its new value.

    The one writer of a plain named row in ``hyper_auth_generations``: the
    policy generation is one such row, and a subsystem that caches rows another
    process can change (the metering engine's meter and account states) keeps
    its own. Written on ``db``, so it commits or rolls back with the change it
    announces, and its row lock orders concurrent writers of the same name.
    Publishing the value in this process is the caller's, after COMMIT.
    """
    return await db.query_val(_RAISE_GENERATION_SQL, name)


async def read_named_generation(db: Database, name: str) -> int:
    """The committed value of the aggregate generation ``name`` (0 if never
    raised)."""
    value = await db.query_val(
        "SELECT value FROM hyper_auth_generations WHERE name = $1", name
    )
    return 0 if value is None else value


# ── Watching a named generation from a process ───────────────────────────────


def _source_tag(db: Database) -> str:
    """What the platform knows ``db`` by (its cache source's tag): two
    handles to one database share it, two databases never do — the key every
    watch keeps its published values and thread fronts under, as a
    :class:`~hyperdjango.buildonce.BuildOnceCache` keeps its shelves."""
    source = db.cache_source
    if source is None:
        source = db.cache_source_now()
        if source is None:
            raise RuntimeError(
                "a generation watch needs an open pool: which database a "
                "generation belongs to cannot be named before connect()"
            )
    return source.tag


def database_tag(db: Database) -> str:
    """The tag a watch keeps ``db``'s values under — for a reader that keeps
    its own per-database view beside a watch (:meth:`KeyedGenerationWatch.changed_since`)."""
    return _source_tag(db)


@dataclass(slots=True, eq=False)
class _WatchFront:
    """One thread's last read of a watched generation in one database, and
    when it reads again."""

    generation: int
    recheck_monotonic: float


@dataclass(slots=True, eq=False)
class GenerationWatch:
    """One process's view of the named generation ``name``, per database,
    for a cache keyed by it.

    A cache of rows several processes write keys its values by the named
    generation the writers raise (a value built at generation ``n`` is
    correct for as long as ``n`` is current). Reading the generation per
    request would be a round trip per request; this watch answers
    :meth:`current` from two places instead:

    * **what this process committed** — :meth:`raise_in` raises the
      generation in the writer's transaction and adopts the new value in
      this process after COMMIT (a write that rolls back announces nothing),
      so a writer's own process reads its change at once;
    * **what the thread last read** — every ``recheck_seconds`` a thread
      re-reads the committed value (one query), its own read kept in a
      per-thread slot (:mod:`hyperdjango.threadstate`), so the bound on how
      long another process's change goes unseen here is ``recheck_seconds``.

    Both are kept PER DATABASE (the database's cache source, the identity a
    :class:`~hyperdjango.buildonce.BuildOnceCache` keys its shelves by): a
    process reading two databases never labels one database's value with the
    other's number.

    :meth:`fresh` reads the committed value now, for the caller that has
    just found its cache stale in a way it can prove (a code it was asked
    about is not in the table it holds).

    ``clock`` is the monotonic clock the recheck bound is measured on — a
    seam for tests; production code leaves it.

    Declared once per name at module level (it allocates the thread slot
    ``generation:<name>``; a second watch of one name is refused by the slot
    registry) and pinned: every request reads it.

    Usage:
        _WATCH = GenerationWatch("mkt-attribute-registry", recheck_seconds=5.0)
        generation = await _WATCH.current(db)       # the cache key
        await _WATCH.raise_in(db)                   # in a writer's transaction
    """

    name: str
    recheck_seconds: float
    clock: Callable[[], float] = monotonic
    _published: dict[str, int] = field(init=False, repr=False)
    _lock: threading.Lock = field(init=False, repr=False)
    _slot: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.recheck_seconds > 0:
            raise ValueError(
                f"GenerationWatch {self.name!r}: recheck_seconds must be above "
                f"zero, got {self.recheck_seconds!r}"
            )
        # By database tag; only ever added to, read by every request.
        self._published = immortal({})
        self._lock = threading.Lock()
        self._slot = thread_slot(f"generation:{self.name}")
        # Module-level and read by every request for the life of the process.
        immortal(self)

    def published(self, db: Database) -> int:
        """The newest value this process committed or was told of in
        ``db``."""
        return self._published.get(_source_tag(db), 0)

    def _adopt(self, tag: str, value: int) -> None:
        with self._lock:
            if value > self._published.get(tag, 0):
                self._published[immortal(tag)] = immortal(value)

    def adopt(self, db: Database, value: int) -> None:
        """Adopt ``value`` for ``db`` in this process — forward only."""
        self._adopt(_source_tag(db), value)

    async def raise_in(self, db: Database) -> int:
        """Raise the generation in ``db``'s open transaction; its new value,
        adopted in this process once the transaction commits."""
        tag = _source_tag(db)
        value = await raise_named_generation(db, self.name)
        await db.defer_effect(lambda: self._adopt(tag, value))
        return value

    def _fronts(self) -> dict[str, _WatchFront]:
        """This thread's fronts by database tag — written only by it."""
        fronts = read_thread_slot(self._slot)
        if fronts is None:
            fronts = {}
            write_thread_slot(self._slot, fronts)
        return fronts

    async def current(self, db: Database) -> int:
        """The newest value this thread may use in ``db``: what this process
        committed or what the thread read at most ``recheck_seconds`` ago."""
        tag = _source_tag(db)
        front = self._fronts().get(tag)
        if front is None or self.clock() >= front.recheck_monotonic:
            front = await self._read(db, tag)
        return max(front.generation, self._published.get(tag, 0))

    async def fresh(self, db: Database) -> int:
        """The committed value in ``db``, read now (and adopted as this
        thread's)."""
        tag = _source_tag(db)
        front = await self._read(db, tag)
        self._adopt(tag, front.generation)
        return front.generation

    def hold(self, db: Database, value: int, until: float) -> None:
        """Adopt ``value`` for ``db`` and hold it as this thread's read until
        the watch's clock reaches ``until`` — for a caller that knows the
        committed value without a query (a benchmark fixture over a database
        with no server). Request code never calls it."""
        tag = _source_tag(db)
        self._adopt(tag, value)
        self._fronts()[tag] = _WatchFront(value, until)

    async def _read(self, db: Database, tag: str) -> _WatchFront:
        value = await read_named_generation(db, self.name)
        # Adopted process-wide, forward only: :meth:`current` answers the
        # larger of this and the thread's own front, so once one thread has
        # read a value no sibling still inside its window answers an older
        # one. A value this process already holds takes no lock.
        if value > self._published.get(tag, 0):
            self._adopt(tag, value)
        front = _WatchFront(value + 0, self.clock() + self.recheck_seconds)
        self._fronts()[tag] = front
        return front


# ── Watching one generation per key ──────────────────────────────────────────

# One statement: raise the watch's counter (its row lock orders every writer
# to COMMIT), then raise the key's own row and record the counter value on it
# as ``seq``. RETURNING hands back the key's new value.
_RAISE_KEYED_SQL = (
    "WITH tick AS ("
    "INSERT INTO hyper_auth_generations (name, value, seq, created_at, updated_at) "
    "VALUES ($1, 1, 0, NOW(), NOW()) "
    "ON CONFLICT (name) DO UPDATE SET "
    "value = hyper_auth_generations.value + 1, updated_at = NOW() "
    "RETURNING value) "
    "INSERT INTO hyper_auth_generations (name, value, seq, created_at, updated_at) "
    "SELECT $2, 1, tick.value, NOW(), NOW() FROM tick "
    "ON CONFLICT (name) DO UPDATE SET "
    "value = hyper_auth_generations.value + 1, seq = EXCLUDED.seq, "
    "updated_at = NOW() "
    "RETURNING value"
)

# One statement per recheck: the counter, every key row of this watch raised
# past the counter value last seen (``$3``; negative reads none), and the key
# rows named outright (``$4``). The key comes back as a number, so nothing
# parses a name.
_READ_KEYED_SQL = (
    "SELECT name, value, updated_at, "
    "CASE WHEN left(name, $5) = $2 AND seq > $3 THEN true ELSE false END AS past, "
    "CASE WHEN left(name, $5) = $2 THEN substr(name, $5 + 1)::bigint END AS key "
    "FROM hyper_auth_generations "
    "WHERE name = $1 OR ($3 >= 0 AND seq > $3 AND left(name, $5) = $2) "
    "OR name = ANY($4::text[])"
)


@dataclass(slots=True, eq=False)
class _KeyedBook:
    """One database's adopted key generations and the counter value read up
    to. ``values`` is pinned with every key and value put in it: every
    request reads it."""

    values: dict[int, int]
    mark: int
    """The native high-water cell holding the highest counter value any
    thread of this process has read in this database (``hyperdjango.native
    ._watermark_*``) — what a thread-owned board compares its own ``seen``
    against, so no thread answers from a view older than one another thread
    has already served."""
    seen: int = -1
    lock: threading.Lock = field(default_factory=threading.Lock)

    def adopt(self, found: Mapping[int, int], seen: int | None) -> None:
        """Take on committed key generations, and the counter value a read
        saw. Forward only."""
        with self.lock:
            values = self.values
            for key, value in found.items():
                current = values.get(key)
                if current is None or value > current:
                    values[immortal(key)] = immortal(value)
            if seen is not None and seen > self.seen:
                self.seen = immortal(seen)


@dataclass(frozen=True, slots=True)
class KeyedChanges:
    """What one read of a keyed watch's rows found: the watch's counter as
    committed (``seen`` — pass it back as ``since`` next time) and the
    generation of every key raised past the ``since`` asked about, plus every
    key named outright (0: never raised)."""

    seen: int
    values: dict[int, int]
    oldest: datetime | None = None
    """When the earliest of the keys raised past ``since`` was last raised
    (its row's write time; None: none raised) — how long a reader of the
    changes lags the writers is measured from it."""


@dataclass(slots=True, eq=False)
class KeyedGenerationWatch:
    """One process's view of a generation PER KEY (an organization, a
    tenant), per database, for a cache keyed by ``(key, generation)``.

    A :class:`GenerationWatch` is one number: every write moves it, so every
    process drops everything it built from it, for every key. When writes
    concern one key at a time — one organization's policies — that is a
    rebuild of every key's value per write, in every process. This watch
    keeps one row per key, ``<name>:<key>``, and one counter,
    ``<name>-changes``:

    * :meth:`raise_in` raises the counter and the key's row in one statement
      of the writer's transaction, recording the counter's value on the row
      as ``seq``. The counter's row lock is held to COMMIT, so key rows
      commit in ``seq`` order. The key's new value is adopted in this process
      after COMMIT (a rollback announces nothing).
    * :meth:`current` answers from the process's table for the database.
      Every ``recheck_seconds`` a thread reads, in ONE statement, the counter
      and exactly the key rows raised past the counter value last seen — so
      a write by one key costs every other process one row, not a rebuild of
      every key. A key this process has never read is read outright in the
      same statement.

    The same shape as the authorization layer's per-organization generations
    (``org:<id>`` and ``org-changes``). Keys are non-negative integers.
    Declared once per name at module level (thread slot
    ``generation:<name>``) and pinned.

    Usage:
        _WATCH = KeyedGenerationWatch("mkt-routing", recheck_seconds=5.0)
        generation = await _WATCH.current(db, org_id)   # (org_id, generation)
        await _WATCH.raise_in(db, org_id)               # in a writer's transaction
    """

    name: str
    recheck_seconds: float
    clock: Callable[[], float] = monotonic
    _prefix: str = field(init=False, repr=False)
    _counter: str = field(init=False, repr=False)
    _books: dict[str, _KeyedBook] = field(init=False, repr=False)
    _lock: threading.Lock = field(init=False, repr=False)
    _slot: int = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not self.recheck_seconds > 0:
            raise ValueError(
                f"KeyedGenerationWatch {self.name!r}: recheck_seconds must be "
                f"above zero, got {self.recheck_seconds!r}"
            )
        if ":" in self.name:
            raise ValueError(
                f"KeyedGenerationWatch {self.name!r}: the name may not hold "
                "':' — it separates the name from each key"
            )
        self._prefix = immortal(f"{self.name}:")
        self._counter = immortal(f"{self.name}-changes")
        self._books = immortal({})
        self._lock = threading.Lock()
        self._slot = thread_slot(f"generation:{self.name}")
        immortal(self)

    def row_name(self, key: int) -> str:
        """The generation row of ``key``."""
        if key < 0:
            raise ValueError(f"a generation key is non-negative, got {key}")
        return f"{self._prefix}{key}"

    def _book(self, tag: str) -> _KeyedBook:
        found = self._books.get(tag)
        if found is not None:
            return found
        with self._lock:
            found = self._books.get(tag)
            if found is None:
                found = immortal(_KeyedBook(immortal({}), immortal(_watermark_alloc())))
                self._books[immortal(tag)] = found
            return found

    def published(self, db: Database, key: int) -> int | None:
        """The value this process holds for ``key`` in ``db`` (``None``:
        never read)."""
        return self._book(_source_tag(db)).values.get(key)

    async def raise_in(self, db: Database, key: int, *, adopt: bool = True) -> int:
        """Raise ``key``'s generation in ``db``'s open transaction; its new
        value, adopted in this process once the transaction commits.

        ``adopt=False`` only raises it: for a watch whose readers keep their
        own views through :meth:`changed_since` and never read the process
        table (a key raised many times a second would pin an integer per
        raise there)."""
        name = self.row_name(key)
        value = await db.query_val(_RAISE_KEYED_SQL, self._counter, name)
        if adopt:
            book = self._book(_source_tag(db))
            adopted = {key: value}
            await db.defer_effect(lambda: book.adopt(adopted, None))
        return value

    def _fronts(self) -> dict[str, float]:
        """This thread's next recheck instant by database tag — written only
        by it."""
        fronts = read_thread_slot(self._slot)
        if fronts is None:
            fronts = {}
            write_thread_slot(self._slot, fronts)
        return fronts

    async def current(self, db: Database, key: int) -> int:
        """``key``'s newest generation this thread may use in ``db``: what
        this process committed, or read at most ``recheck_seconds`` ago."""
        tag = _source_tag(db)
        book = self._book(tag)
        fronts = self._fronts()
        recheck_monotonic = fronts.get(tag)
        value = book.values.get(key)
        if (
            value is None
            or recheck_monotonic is None
            or self.clock() >= recheck_monotonic
        ):
            await self._read(db, book, (key,) if value is None else ())
            fronts[tag] = self.clock() + self.recheck_seconds
            value = book.values[key]
        return value

    def hold(self, db: Database, key: int, value: int, until: float) -> None:
        """Adopt ``value`` for ``key`` in ``db`` and hold this thread's read
        until the watch's clock reaches ``until`` — for a caller that knows
        the committed value without a query (a benchmark fixture over a
        database with no server). Request code never calls it."""
        tag = _source_tag(db)
        self._book(tag).adopt({key: value}, None)
        self._fronts()[tag] = until

    async def fresh(self, db: Database, key: int) -> int:
        """``key``'s committed generation in ``db``, read now."""
        book = self._book(_source_tag(db))
        await self._read(db, book, (key,))
        return book.values[key]

    async def changed_since(
        self, db: Database, since: int, keys: Sequence[int] = ()
    ) -> KeyedChanges:
        """The key generations raised past the counter value ``since``
        (negative: none) and those of ``keys`` outright — one statement, a
        pure read: nothing is adopted into the process's table.

        For a reader that keeps its OWN view per thread (a thread-owned board
        of values rebuilt per key generation): a key whose generation moves
        many times a second (a price re-posted) would otherwise pin one
        integer per raise into the process table for the life of the process.
        The caller keeps ``seen`` and passes it back; the counter's row lock
        orders key rows by ``seq``, so nothing raised is ever skipped."""
        rows = await db.query(
            _READ_KEYED_SQL,
            self._counter,
            self._prefix,
            since,
            [self.row_name(k) for k in keys],
            len(self._prefix),
        )
        found: dict[int, int] = dict.fromkeys(keys, 0)
        seen = since
        oldest: datetime | None = None
        for row in rows:
            if row["name"] == self._counter:
                seen = row["value"]
            elif row["key"] is not None:
                found[row["key"]] = row["value"]
                if row["past"] and (oldest is None or row["updated_at"] < oldest):
                    oldest = row["updated_at"]
        seen = max(seen, 0)
        _watermark_raise(self._book(_source_tag(db)).mark, seen)
        return KeyedChanges(seen, found, oldest)

    def observed_in(self, tag: str) -> int:
        """The highest counter value any thread of this process has read in
        the database ``tag`` names (:func:`database_tag`).

        A reader keeping its own board per thread rechecks when its ``seen``
        is below this, not only when its interval runs out: each thread's
        interval runs on its own clock, so without it a thread still inside
        its window answers from a view older than one a sibling has already
        served — a client's second read going backwards. One native load;
        nothing shared on the Python side."""
        return _watermark_read(self._book(tag).mark)

    async def _read(
        self, db: Database, book: _KeyedBook, keys: tuple[int, ...]
    ) -> None:
        since = book.seen
        wanted = keys
        if since < 0:
            # The first read takes the counter as its starting point, so it
            # also re-reads every key already held (another thread's write
            # adopted before any read).
            with book.lock:
                held = tuple(book.values)
            wanted = tuple(dict.fromkeys((*held, *keys)))
        rows = await db.query(
            _READ_KEYED_SQL,
            self._counter,
            self._prefix,
            since,
            [self.row_name(k) for k in wanted],
            len(self._prefix),
        )
        found: dict[int, int] = dict.fromkeys(wanted, 0)
        seen = 0
        for row in rows:
            if row["name"] == self._counter:
                seen = row["value"]
            elif row["key"] is not None:
                found[row["key"]] = row["value"]
        book.adopt(found, seen)
        _watermark_raise(book.mark, seen)


pin_class(_WatchFront)
pin_class(GenerationWatch)
pin_class(_KeyedBook)
pin_class(KeyedGenerationWatch)
pin_class(KeyedChanges)
