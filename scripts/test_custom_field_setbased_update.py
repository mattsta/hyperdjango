"""A custom field translates its column on the set-based writes too.

When the custom-field translation reached the ORM it reached the paths that
take a model INSTANCE: ``save()`` on both its branches, ``bulk_create()``, the
PK parameters, and every hydration entry point. The two writes that take no
instance were left behind. ``QuerySet.update(**values)`` bound the caller's
values straight into the SET clause, and ``bulk_update()`` read each field off
each instance and dropped it into a CASE arm untranslated.

For an ``EncryptedField`` that is the whole failure the field exists to
prevent. ``Vault.objects.filter(...).update(secret="sk-live-...")`` wrote the
CLEAR value into a column that ``save()`` writes as ciphertext and every read
path decrypts, so one table held two different encodings of one column. Nothing
raised on the write — a plaintext string is a perfectly well-formed ``text``
value — and nothing raised on the read either until something tried to decrypt
it, at a distance from the statement that stored it. The same statement on an
``EmailField`` column wrote the case the field exists to normalize away, so two
rows written from one address differed.

The fix translates the SET values once, in ``_build_update``, before either
branch reads them: the compiled-SQL cache HIT path binds ``values.values()``
directly and the MISS path walks the same mapping, so translating in one alone
would leave the other writing the untranslated form. ``bulk_update`` translates
each CASE arm and both sides of its PK comparison, for the same reason
``_pk_bind_values`` translates a PK. An ``F()`` value is passed through: it is
SQL, not a value.

The checks read the column with raw SQL that goes nowhere near the ORM, because
a value stored wrongly raises nothing at any layer. They assert the column does
not hold the clear value, that what it does hold decrypts in ONE step to the
clear value (so the translation ran, and ran once), and that a read back
through the ORM gives the clear value — for the cache-miss statement, for the
cache-hit repeat of it, for a mixed statement that also carries an ``F()``, and
for ``bulk_update``. Two checks pin what is deliberately NOT translated: an
``F()`` update leaves an encrypted column byte-identical, and ``values()``
returns the raw column.

With the translation reverted, every ciphertext and normalization check fails
with the column holding the clear value.

# hyper-test: db_isolated
"""

import asyncio
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from cryptography.fernet import Fernet, InvalidToken

from hyperdjango.database import get_db
from hyperdjango.expressions import F
from hyperdjango.fields import (
    EmailField,
    EncryptedField,
    _derive_fernet_key,
    create_field,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, run_main

_TABLE = "probe_setbased_update"

# An explicit key, so the checks can decrypt what the column holds without the
# ORM's help and without depending on the ambient SECRET_KEY.
_KEY = "probe-setbased-key-not-a-real-secret"
_FERNET = Fernet(_derive_fernet_key(_KEY))

_FIRST = "sk-live-1111111111111111"
_SECOND = "sk-live-2222222222222222"
_THIRD = "sk-live-3333333333333333"


class Vault(TimestampMixin, Model):
    """A translated column, a shaping column, and a plain counter.

    ``secret`` is the column whose stored form cannot coincide with its Python
    form. ``contact`` is the ordinary case, where the field merely normalizes.
    ``hits`` is there so an ``F()`` update has something to bump that is not
    translated, which is how the pass-through is checked against a statement
    that carries both kinds of value at once.
    """

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=64)
    secret: str = create_field(EncryptedField(_secret_key=_KEY))
    contact: str = create_field(EmailField())
    hits: int = Field(default=0)


def _decrypts_to(stored: object, expected: str) -> bool:
    """True when ``stored`` is a Fernet token of exactly ``expected``.

    Both halves matter. That the stored value decrypts proves ``to_db_value``
    ran; that it decrypts in ONE step to the plaintext rather than to another
    token proves it ran exactly once.
    """
    if not isinstance(stored, str):
        return False
    try:
        return _FERNET.decrypt(stored.encode("ascii")).decode("utf-8") == expected
    except InvalidToken, ValueError:
        return False


async def _column(db, row_id: int, name: str) -> object:
    row = await db.query_one(f"SELECT {name} FROM {_TABLE} WHERE id = $1", row_id)
    return None if row is None else row[name]


# What an attribute read gives when the column cannot be hydrated at all.
_UNREADABLE = "<the column could not be decrypted>"


async def _orm_secrets(**filters: object) -> list[object]:
    """The ``secret`` attribute of every matching row, or why it could not be read.

    A column left holding the clear value cannot be hydrated: ``from_db_value``
    hands a plaintext string to Fernet and it raises. That is a failure of the
    WRITE, seen one layer away, and it belongs in a failing check naming the
    column rather than in a traceback that stops the file before the remaining
    checks run.
    """
    try:
        rows = await Vault.objects.filter(**filters).order_by("id").all()
    except InvalidToken:
        return [_UNREADABLE]
    return [row.secret for row in rows]


async def _run_db() -> None:
    db = get_db()
    await create_table_for_model(Vault, db=db, drop=True)

    seed = Vault(label="one", secret=_FIRST, contact="Ops@EXAMPLE.COM", hits=0)
    await seed.save()
    other = Vault(label="two", secret=_FIRST, contact="Ops@EXAMPLE.COM", hits=0)
    await other.save()

    # ── the set-based UPDATE, compiled fresh (cache MISS) ────────────────
    n = await Vault.objects.filter(id=seed.id).update(
        secret=_SECOND, contact="New@EXAMPLE.ORG"
    )
    check("update.one row was updated", n == 1, str(n))

    stored = await _column(db, seed.id, "secret")
    check(
        "update.the secret column does NOT hold the clear value",
        stored != _SECOND,
        f"the column holds the plaintext: {stored!r}",
    )
    check(
        "update.the secret column holds a ciphertext of the clear value",
        _decrypts_to(stored, _SECOND),
        repr(stored),
    )
    contact = await _column(db, seed.id, "contact")
    check(
        "update.the contact column holds the domain-lowered form",
        contact == "New@example.org",
        repr(contact),
    )

    check(
        "update.a read back through the ORM gives the clear value",
        await _orm_secrets(id=seed.id) == [_SECOND],
        repr(await _orm_secrets(id=seed.id)),
    )

    # ── the same statement again, this time served from the compiled cache ─
    # The second call has the identical SET column tuple and WHERE shape, so it
    # takes the cache HIT branch, which binds the values without recompiling.
    # That branch has to see translated values too or half the writes a program
    # makes are plaintext and half are not.
    await Vault.objects.filter(id=seed.id).update(
        secret=_THIRD, contact="Third@EXAMPLE.ORG"
    )
    cached = await _column(db, seed.id, "secret")
    check(
        "cachehit.the repeated statement does not store the clear value",
        cached != _THIRD,
        f"the column holds the plaintext: {cached!r}",
    )
    check(
        "cachehit.the repeated statement stores a ciphertext of the value",
        _decrypts_to(cached, _THIRD),
        repr(cached),
    )
    check(
        "cachehit.the repeated statement normalizes the email too",
        await _column(db, seed.id, "contact") == "Third@example.org",
        repr(await _column(db, seed.id, "contact")),
    )

    # ── an F() value is SQL, not a value ─────────────────────────────────
    before = await _column(db, seed.id, "secret")
    await Vault.objects.filter(id=seed.id).update(hits=F("hits") + 1)
    after = await _column(db, seed.id, "secret")
    check(
        "expr.an F() update leaves the encrypted column byte-identical",
        after == before,
        "a column the statement never named was rewritten",
    )
    check(
        "expr.the F() column was incremented",
        await _column(db, seed.id, "hits") == 1,
        repr(await _column(db, seed.id, "hits")),
    )

    # A statement carrying both kinds of value: the plain one is translated,
    # the expression is compiled into the SET clause untouched.
    await Vault.objects.filter(id=seed.id).update(secret=_FIRST, hits=F("hits") + 5)
    mixed = await _column(db, seed.id, "secret")
    check(
        "expr.a mixed statement stores a ciphertext for the plain value",
        mixed != _FIRST and _decrypts_to(mixed, _FIRST),
        repr(mixed),
    )
    check(
        "expr.a mixed statement still evaluates the expression",
        await _column(db, seed.id, "hits") == 6,
        repr(await _column(db, seed.id, "hits")),
    )

    # ── bulk_update reads instances but writes one set-based statement ────
    # The instances are built from what each row's other columns hold, so the
    # batch runs whether or not the statements above stored a decryptable
    # column — the point here is what bulk_update itself writes.
    rows = [
        Vault(
            id=r["id"],
            label="bulk",
            secret=_SECOND,
            contact="Bulk@EXAMPLE.NET",
            hits=0,
        )
        for r in await db.query(f"SELECT id FROM {_TABLE} ORDER BY id")
    ]
    await Vault.objects.bulk_update(rows, ["secret", "contact"])

    bulk = await db.query(f"SELECT id, secret, contact FROM {_TABLE} ORDER BY id")
    check("bulk.both rows are present", len(bulk) == 2, str(len(bulk)))
    if len(bulk) == 2:
        check(
            "bulk.neither column holds the clear value",
            all(r["secret"] != _SECOND for r in bulk),
            repr([r["secret"] for r in bulk]),
        )
        check(
            "bulk.both columns hold a ciphertext of the clear value",
            all(_decrypts_to(r["secret"], _SECOND) for r in bulk),
            repr([r["secret"] for r in bulk]),
        )
        check(
            "bulk.both email columns hold the domain-lowered form",
            all(r["contact"] == "Bulk@example.net" for r in bulk),
            repr([r["contact"] for r in bulk]),
        )
    check(
        "bulk.a bulk-updated row reads back clear",
        await _orm_secrets(id=seed.id) == [_SECOND],
        repr(await _orm_secrets(id=seed.id)),
    )

    # ── what is deliberately NOT translated ──────────────────────────────
    # values() returns rows, not objects. It is the path a caller takes to see
    # the stored form — for an export, an aggregate, a diff against the table —
    # so it hands back exactly what the column holds and nothing translates it.
    raw = await _column(db, seed.id, "secret")
    valued = await Vault.objects.filter(id=seed.id).values("secret").all()
    check(
        "values.values() returns the raw column, not the Python form",
        len(valued) == 1 and valued[0]["secret"] == raw,
        repr(valued),
    )
    flat = await Vault.objects.filter(id=seed.id).values_list("secret", flat=True).all()
    check(
        "values.values_list() returns the raw column too",
        len(flat) == 1 and flat[0] == raw,
        repr(flat),
    )

    await db.execute(f"DROP TABLE IF EXISTS {_TABLE} CASCADE")


def main() -> bool:
    print("\n── the set-based writes translate their columns ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
