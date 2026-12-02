"""The tables the shared caches live in.

``DatabaseCache`` keeps its entries in ``hyper_cache`` (:class:`DatabaseCacheEntry`).

The query-result cache keys a cached result by a version counter per table it
read, and a write bumps the counter. With a shared backend (``DatabaseCache``,
or a ``TwoTierCache`` over one) the counters are shared too, and they are only
correct while they only ever rise — see ``DatabaseCache.counter_incr``. They
therefore live in a logged table of their own that nothing clears and nothing
expires, described here so ``hyper setup`` creates it like every other table.

``hyperdjango.mixins`` imports this module, so the table is part of every
application's schema.
"""

from datetime import datetime

from hyperdjango.cache import DATABASE_CACHE_TABLE, QUERY_CACHE_VERSIONS_TABLE
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Index, Model
from hyperdjango.retention import Retention
from hyperdjango.types import JSONValue


class QueryCacheVersion(TimestampMixin, Model):
    """One shared version counter: the generation, or one table's version in
    one database.

    A table's version belongs to the table in ONE database: a write to
    ``orders`` in the analytics database must not move — or be missed by — the
    keys of results read from ``orders`` in the primary. ``slot`` is the
    counter's key and names the database (the query cache's version domain,
    length-prefixed) as well as the table; ``database`` records that domain
    on its own ("" for the generation, which is one for every database) so a
    reader of this table can tell which database a counter versions. ``slot``
    is unbounded text because a domain carries the schemas a search path
    resolves to, which have no fixed length.
    """

    class Meta:
        table = QUERY_CACHE_VERSIONS_TABLE

    slot: str = Field(primary_key=True)
    database: str = Field(default="")
    version: int = Field(default=0)


class DatabaseCacheEntry(TimestampMixin, Model):
    """One ``DatabaseCache`` entry: a JSON value or an integer counter, and
    when it expires.

    UNLOGGED: the contents are a cache, and a crash that empties it costs
    recomputation, never correctness, so no write pays WAL. The two value
    columns are ``DatabaseCache``'s design — a JSONB document for ``set``,
    a BIGINT for ``incr`` so counters are SQL arithmetic. The index is the
    expiry sweep ``cleanup`` runs.
    """

    class Meta:
        table = DATABASE_CACHE_TABLE
        unlogged = True
        indexes = [Index(fields=("expires_at",), name="idx_cache_expires")]
        # The cache reaps its expired rows from its own write path; the
        # platform sweeper covers a cache that stopped writing.
        retention = Retention.at_expiry("expires_at")

    key: str = Field(primary_key=True)
    value: JSONValue = Field(default=None, db_type="JSONB")
    counter: int | None = Field(default=None, db_type="BIGINT")
    expires_at: datetime = Field()
