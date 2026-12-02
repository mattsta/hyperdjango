"""Gate: an organization's purge reaches every HyperPager table (row C28).

``TenantMixin.tenant_id`` carries no foreign key to the organization, so a
table the purge neither deletes nor reaches by a CASCADE foreign key keeps a
purged organization's rows forever — page rules and quiet hours did, until
the milestone audit found them. ``services/hyperpager/purge.py`` declares the
tables it deletes directly (``PURGED_TABLES``); every other ``hp_`` table in
the model registry must reach one of them through ``on_delete="CASCADE"``
foreign keys. A new table that reaches none fails here until the purge takes
it.
"""

from __future__ import annotations

import services.hyperpager.models  # noqa: F401 — registers every hp_ table
from hyperdjango.query import _model_registry
from services.hyperpager.purge import PURGED_TABLES


def _tables() -> dict[str, type]:
    return {t: cls for t, cls in _model_registry.items() if t.startswith("hp_")}


def _reaches_a_purged_table(
    table: str, tables: dict[str, type], seen: frozenset[str]
) -> bool:
    if table in PURGED_TABLES:
        return True
    for fk in tables[table]._meta.get_fk_fields().values():
        parent = fk.foreign_key
        if (
            fk.on_delete == "CASCADE"
            and parent in tables
            and parent not in seen
            and _reaches_a_purged_table(parent, tables, seen | {table})
        ):
            return True
    return False


def test_every_hyperpager_table_is_purged() -> None:
    tables = _tables()
    assert len(tables) > 20, f"the hp_ models did not register: {sorted(tables)}"
    missing = sorted(
        t for t in tables if not _reaches_a_purged_table(t, tables, frozenset())
    )
    assert not missing, (
        "tables an organization's purge would leave behind (no CASCADE path to "
        f"purge.PURGED_TABLES): {missing}"
    )


def test_purged_tables_are_hyperpager_tables() -> None:
    tables = _tables()
    assert set(tables) >= PURGED_TABLES, sorted(PURGED_TABLES - set(tables))
