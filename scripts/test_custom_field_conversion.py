"""A custom field's translation runs on every ORM path, and runs once.

``CustomField`` declares two halves of one thing: ``validate`` says what the
field accepts, and ``to_db_value``/``from_db_value`` say how an accepted value
is stored and how a stored value is read back. The first half reached the ORM.
The second half did not. ``convert_to_db``/``convert_from_db`` — the only
functions that called it — had no caller anywhere in the framework, the bundled
services or the scripts, and the model metaclass read ``custom_field`` solely to
pick the column's SQL type.

The cost of that silence is not uniform. For most fields the stored form and the
Python form happen to coincide, or the native driver happens to produce the same
bytes the field would have: a slug is a slug either way. For ``EncryptedField``
they do not coincide at all. Its whole purpose is that the column holds
ciphertext, and with ``to_db_value`` never called the column held the CLEAR
value — while ``to_representation`` went on masking it to ``"****"`` everywhere
it was displayed, so every surface that showed the field said it was protected
and the table said otherwise. Nothing raised, because a plaintext string is a
perfectly well-formed ``text`` value.

The fix makes the field itself the only translator on both directions of the
ORM path. ``_prepare_insert_values`` — shared by ``save()`` and
``bulk_create`` — and the UPDATE branch apply ``to_db_value``; ``from_record``
(both its fast and its slow path), ``from_partial_record``, ``refresh_from_db``
and the RETURNING write-back apply ``from_db_value``. Each is applied exactly
once per crossing, which matters here beyond tidiness: encryption is not
idempotent, so a second application would store a ciphertext of a ciphertext
that no read could undo.

The checks assert on what the COLUMN holds, read with raw SQL that goes nowhere
near the ORM, and on what a read back through the ORM gives — because a value
stored wrongly raises nothing at any layer. ``EncryptedField`` proves the
direction the platform cannot afford to get wrong; ``EmailField``, whose
``to_db_value`` lowercases the domain and whose ``validate`` does not, proves
the same mechanism for a field that merely shapes a value, so what is
demonstrated is the mechanism and not one field. The fast-path checks assert
that a model declaring no custom field still hydrates through the wholesale
``dict.update`` path, so correctness here was not bought by demoting every model.

With the translation reverted the ciphertext checks fail with the column holding
the clear value, the email column holds the unnormalized domain, and every
read-back check that depends on decryption fails.

# hyper-test: db_isolated
"""

import asyncio
import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from cryptography.fernet import Fernet, InvalidToken

from hyperdjango.database import get_db
from hyperdjango.fields import (
    DurationField,
    EmailField,
    EncryptedField,
    _derive_fernet_key,
    create_field,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, run_main

_TABLE = "probe_custom_field_conversion"
_PLAIN_TABLE = "probe_custom_field_conversion_plain"

# An explicit key, so the test does not depend on the ambient SECRET_KEY and the
# assertions can decrypt what the column holds without the ORM's help.
_KEY = "probe-conversion-key-not-a-real-secret"
_FERNET = Fernet(_derive_fernet_key(_KEY))

_SECRET = "sk-live-0123456789abcdef"
_ROTATED = "sk-live-fedcba9876543210"


class Vault(TimestampMixin, Model):
    """One column whose stored form differs from its Python form, and one that shapes.

    ``secret`` is the case where the two forms cannot coincide: the column is
    meant to hold ciphertext and an attribute read is meant to give the clear
    string. ``contact`` is the ordinary case: ``EmailField.to_db_value``
    lowercases the domain, ``EmailField.validate`` does not, so the column and
    the constructed attribute differ by exactly that one normalization.
    """

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=64)
    secret: str = create_field(EncryptedField(_secret_key=_KEY))
    contact: str = create_field(EmailField())
    retention: timedelta = create_field(DurationField(), default=None)


class PlainRow(TimestampMixin, Model):
    """A model declaring no custom field, as the control for the fast-path gate."""

    class Meta:
        table = _PLAIN_TABLE

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=64)


# ── the column holds the stored form ──────────────────────────────────────


def _decrypts_to(stored: object, expected: str) -> bool:
    """True when ``stored`` is a Fernet token of exactly ``expected``.

    Both halves matter. A stored value that decrypts proves ``to_db_value`` ran;
    that it decrypts in ONE step to the plaintext (rather than to another token)
    proves it ran exactly once.
    """
    if not isinstance(stored, str):
        return False
    try:
        return _FERNET.decrypt(stored.encode("ascii")).decode("utf-8") == expected
    except InvalidToken, ValueError:
        return False


def _is_a_token(value: str) -> bool:
    try:
        _FERNET.decrypt(value.encode("ascii"))
    except InvalidToken, ValueError:
        return False
    return True


async def _run_db() -> None:
    db = get_db()
    await create_table_for_model(Vault, db=db, drop=True)
    await create_table_for_model(PlainRow, db=db, drop=True)

    # ── save() ───────────────────────────────────────────────────────────
    row = Vault(
        label="saved",
        secret=_SECRET,
        contact="Ops@EXAMPLE.COM",
        retention=timedelta(hours=36),
    )
    await row.save()

    stored = await db.query_one(
        f"SELECT secret, contact, retention FROM {_TABLE} WHERE id = $1", row.id
    )
    check("save.the row was written", stored is not None, "no row")
    if stored is None:
        return

    check(
        "save.the secret column does NOT hold the clear value",
        stored["secret"] != _SECRET,
        f"the column holds the plaintext: {stored['secret']!r}",
    )
    check(
        "save.the secret column holds a ciphertext of the clear value",
        _decrypts_to(stored["secret"], _SECRET),
        repr(stored["secret"]),
    )
    check(
        "save.the contact column holds the domain-lowered form",
        stored["contact"] == "Ops@example.com",
        repr(stored["contact"]),
    )
    check(
        "save.the retention column holds the interval it was given",
        stored["retention"] == timedelta(hours=36),
        repr(stored["retention"]),
    )

    # ── reading back through the ORM ─────────────────────────────────────
    read = await Vault.objects.filter(id=row.id).first()
    check("read.the row hydrates", read is not None, "no instance")
    if read is None:
        return
    check(
        "read.an attribute read gives the clear value, not the ciphertext",
        read.secret == _SECRET,
        repr(read.secret),
    )
    check(
        "read.the email comes back in its stored, normalized form",
        read.contact == "Ops@example.com",
        repr(read.contact),
    )
    check(
        "read.the duration comes back as a timedelta",
        read.retention == timedelta(hours=36),
        repr(read.retention),
    )

    # ── the UPDATE branch of save() ──────────────────────────────────────
    read.secret = _ROTATED
    read.contact = "New@EXAMPLE.ORG"
    await read.save()

    updated = await db.query_one(
        f"SELECT secret, contact FROM {_TABLE} WHERE id = $1", row.id
    )
    check(
        "update.the column does not hold the new clear value",
        updated["secret"] != _ROTATED,
        f"the column holds the plaintext: {updated['secret']!r}",
    )
    check(
        "update.the column holds a ciphertext of the new clear value",
        _decrypts_to(updated["secret"], _ROTATED),
        repr(updated["secret"]),
    )
    check(
        "update.the column changed",
        updated["secret"] != stored["secret"],
        "the UPDATE did not reach the column",
    )
    check(
        "update.the email column holds the domain-lowered form",
        updated["contact"] == "New@example.org",
        repr(updated["contact"]),
    )

    # ── the translation is applied once, not once per save ───────────────
    again = await Vault.objects.filter(id=row.id).first()
    check(
        "once.a saved-then-reloaded row still gives the clear value",
        again.secret == _ROTATED,
        repr(again.secret),
    )
    check(
        "once.the clear value is not itself a token (no double encryption)",
        not _is_a_token(again.secret),
        "the attribute holds a ciphertext, so to_db_value ran twice",
    )

    # ── bulk_create shares the write path ────────────────────────────────
    await Vault.objects.bulk_create(
        [
            Vault(label="bulk-a", secret=_SECRET, contact="A@EXAMPLE.COM"),
            Vault(label="bulk-b", secret=_ROTATED, contact="B@EXAMPLE.COM"),
        ]
    )
    bulk_rows = await db.query(
        f"SELECT label, secret, contact FROM {_TABLE} "
        f"WHERE label IN ('bulk-a', 'bulk-b') ORDER BY label"
    )
    check("bulk.both rows were written", len(bulk_rows) == 2, str(len(bulk_rows)))
    if len(bulk_rows) == 2:
        check(
            "bulk.the first column holds a ciphertext, not the clear value",
            bulk_rows[0]["secret"] != _SECRET
            and _decrypts_to(bulk_rows[0]["secret"], _SECRET),
            repr(bulk_rows[0]["secret"]),
        )
        check(
            "bulk.the second column holds a ciphertext, not the clear value",
            bulk_rows[1]["secret"] != _ROTATED
            and _decrypts_to(bulk_rows[1]["secret"], _ROTATED),
            repr(bulk_rows[1]["secret"]),
        )
        check(
            "bulk.the email columns hold the domain-lowered form",
            bulk_rows[0]["contact"] == "A@example.com"
            and bulk_rows[1]["contact"] == "B@example.com",
            f"{bulk_rows[0]['contact']!r}, {bulk_rows[1]['contact']!r}",
        )

    bulk_read = await Vault.objects.filter(label="bulk-a").first()
    check(
        "bulk.a bulk-created row reads back clear",
        bulk_read.secret == _SECRET,
        repr(bulk_read.secret),
    )

    # ── every hydration path, not just the ordinary one ──────────────────
    partial = await Vault.objects.filter(id=row.id).only("id", "secret").first()
    check(
        "only.a deferred hydration still gives the clear value",
        partial.secret == _ROTATED,
        repr(partial.secret),
    )

    listed = await Vault.objects.filter(label="bulk-b").all()
    check(
        "all.a list hydration gives the clear value",
        len(listed) == 1 and listed[0].secret == _ROTATED,
        repr([r.secret for r in listed]),
    )

    # A ciphertext written by raw SQL, so the inbound direction is proved on its
    # own: these rows are correct in the table whether or not the write path
    # translates, and only the hydration path can turn them back into plaintext.
    stale = await Vault.objects.filter(id=row.id).first()
    await db.execute(
        f"UPDATE {_TABLE} SET secret = $1 WHERE id = $2",
        _FERNET.encrypt(_SECRET.encode("utf-8")).decode("ascii"),
        row.id,
    )
    await stale.refresh_from_db()
    check(
        "inbound.refresh_from_db gives the clear value",
        stale.secret == _SECRET,
        repr(stale.secret),
    )
    fresh = await Vault.objects.filter(id=row.id).first()
    check(
        "inbound.an ordinary hydration decrypts what the column holds",
        fresh.secret == _SECRET,
        repr(fresh.secret),
    )
    fresh_partial = await Vault.objects.filter(id=row.id).only("id", "secret").first()
    check(
        "inbound.a deferred hydration decrypts what the column holds",
        fresh_partial.secret == _SECRET,
        repr(fresh_partial.secret),
    )
    fresh_listed = await Vault.objects.filter(id=row.id).all()
    check(
        "inbound.a list hydration decrypts what the column holds",
        len(fresh_listed) == 1 and fresh_listed[0].secret == _SECRET,
        repr([r.secret for r in fresh_listed]),
    )

    # ── delete() still finds its row ─────────────────────────────────────
    await stale.delete()
    left = await db.query_val(f"SELECT COUNT(*) FROM {_TABLE} WHERE id = $1", row.id)
    check("delete.the row was deleted", left == 0, str(left))

    await db.execute(f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    await db.execute(f"DROP TABLE IF EXISTS {_PLAIN_TABLE} CASCADE")


# ── the fast path was not bought back with a demotion ─────────────────────


def test_the_fast_path_survives() -> None:
    """A model with no custom field keeps the wholesale dict.update hydration.

    The translation could have been made correct by demoting every model
    carrying a custom field — or, more expensively, every model — off the
    ``from_record`` fast path. It was not: the loop runs inside that path and
    iterates an empty mapping for a model that declares nothing to translate.
    """
    check(
        "fast.a model with no custom field declares none",
        PlainRow._meta.custom_field_columns == {},
        repr(PlainRow._meta.custom_field_columns),
    )
    check(
        "fast.a model with no custom field keeps the fast path",
        PlainRow.__dhi_from_record_fast__ is True,
        repr(PlainRow.__dhi_from_record_fast__),
    )
    check(
        "fast.a model WITH a custom field also keeps the fast path",
        Vault.__dhi_from_record_fast__ is True,
        repr(Vault.__dhi_from_record_fast__),
    )
    check(
        "fast.and its translated columns are resolved once, at class creation",
        set(Vault._meta.custom_field_columns) == {"secret", "contact", "retention"},
        repr(sorted(Vault._meta.custom_field_columns)),
    )


def test_the_declaration_is_what_is_read() -> None:
    """The resolved translator is the field instance the column was declared with."""
    declared = Vault.__dict__["secret"]
    check(
        "declare.the resolved translator is the declared instance",
        Vault._meta.custom_field_columns["secret"] is declared.custom_field,
        "a second instance would carry a second key",
    )


def main() -> bool:
    print("\n── the fast path was not bought back with a demotion ──")
    test_the_fast_path_survives()
    test_the_declaration_is_what_is_read()
    print("\n── what the column holds, and what a read gives ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
