"""Gate: every HyperPager table is in the admin, and none of them writable
there (plan row D9).

Each ``hp_`` table has one writer — the schedule writer, the incident
machine, the escalation engine, the platform's key verbs — so the admin's
generic forms must not write any of them. ``services/hyperpager/
admin_models.py`` registers each read-only; a new table that is not in its
``REGISTERED`` list fails here until it is, so an operator can read every
row the service keeps.
"""

from __future__ import annotations

import services.hyperpager.models  # noqa: F401 — registers every hp_ table
from hyperdjango.query import _model_registry
from services.hyperpager.admin_models import REGISTERED


def test_every_hyperpager_table_is_registered() -> None:
    tables = {t for t in _model_registry if t.startswith("hp_")}
    registered = {entry.model._meta.table for entry in REGISTERED}
    assert len(tables) > 20, sorted(tables)
    assert tables - registered == set(), (
        "hp_ tables the admin does not show (add them to "
        f"admin_models.REGISTERED): {sorted(tables - registered)}"
    )
    assert registered - tables == set(), sorted(registered - tables)


#: Columns a credential's word names that hold no secret.
_NOT_CREDENTIALS = frozenset(
    {
        "key_prefix",  # the shown, non-secret head of a key
        "previous_key_expires_at",  # when a rotated key stops working
        "integration_key_id",  # a row reference
        "dedup_key",  # the source's own correlation key
        "grouping_key",  # a SHA-256 of grouping fields
    }
)


def test_named_columns_exist() -> None:
    missing = [
        f"{entry.model.__name__}.{column}"
        for entry in REGISTERED
        for column in (*entry.columns, *entry.search, *entry.hidden)
        if column not in entry.model._meta.fields
    ]
    assert missing == [], missing


def test_credentials_are_never_shown() -> None:
    """Every column whose name has a credential's word in it — a whole word
    of the name, so ``grouping_tokens`` is not a token — is hidden."""
    words = {"hash", "secret", "token", "password", "key"}
    exposed = [
        f"{entry.model.__name__}.{column}"
        for entry in REGISTERED
        for column in entry.model._meta.fields
        if words & set(column.split("_"))
        and column not in entry.hidden
        and column not in _NOT_CREDENTIALS
    ]
    assert exposed == [], exposed
