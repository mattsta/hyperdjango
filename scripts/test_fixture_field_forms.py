"""A fixture carries what the COLUMN holds, for every custom field there is.

What was wrong
--------------
``dumpdata`` read the INSTANCE attribute
(``instance._resolve_value(object.__getattribute__(instance, col))``) and
``loaddata`` wrote it back with a raw ``INSERT``. Neither end went through the
field. For a column declared with ``create_field(...)`` the instance attribute
and the column are deliberately DIFFERENT values — that is what the field is
for — so both ends spoke the wrong one:

  * ``EncryptedField`` put its PLAINTEXT in the fixture file, which is a file
    that gets committed, mailed and uploaded;
  * ``loaddata`` then wrote that plaintext into a column every read decrypts, so
    afterwards the table could not be read through the ORM at all: every
    ``SELECT`` raised ``InvalidToken`` during hydration, and nothing in the
    returned ``LoadResult`` said so;
  * the same shape, less loudly, for every other translated column —
    ``DurationField`` (interval), ``UUIDField`` (text), ``JSONField`` (JSON
    text), ``MoneyField``/``PercentField`` (numeric) — a dump/load round trip
    put a value in the column that a plain ``save()`` would never have put
    there.

Why it mattered
---------------
A fixture is a copy of rows. If dump and load do not speak the form the column
holds, the copy is not the rows: the secret leaves the process in the clear on
one end, and on the other the table is left in a state no read can recover.

The fix
-------
One authority for both ends. ``dumpdata`` serialises through ``apply_to_db`` —
the same translation ``Model._prepare_insert_values`` applies for ``save()`` and
``bulk_create`` — so the fixture holds what an INSERT would have stored.
``loaddata`` puts the value back through the field's own pair
(``apply_from_db`` then ``apply_to_db``), because JSON carries no Python types
and the raw INSERT that follows translates nothing.

What this proves
----------------
Every check is on a stored byte, a fixture byte, or a value an ORM read hands
back — never on the absence of an exception:

  * for each of the fourteen custom fields, the column's stored text after
    ``dumpdata`` → ``loaddata`` into an emptied table is IDENTICAL to the text
    the original ``save()`` stored;
  * the exception is ``EncryptedField``. A Fernet token embeds a timestamp and a
    random IV, so no implementation that goes through the field can reproduce a
    token byte for byte; the invariant is that the column holds a token (not the
    plaintext) and that it decrypts to the value that was dumped, and that is
    what is asserted;
  * the fixture file does NOT contain the plaintext, and the value it does carry
    for that column decrypts to the plaintext;
  * an ORM read of the loaded table returns, for all fourteen columns, exactly
    the Python values that were saved — so the table is readable, which under
    the old behaviour it was not;
  * the same holds for the natural-key path (``dumpdata_natural`` →
    ``loaddata``), whose key column is translated too, so the lookup compares
    against what the column holds.

Reverting only the fix — dumping the instance attribute and loading by
annotation type — fails the plaintext-leak check, the ORM-read checks, and the
stored-form checks for the translated columns.

Run:  uv run hyper-test fixture_field_forms

Measured peak RSS: 58 MB (the runner's "Heaviest" table).
"""

# hyper-test: db_isolated

import asyncio
import datetime as dt
import decimal
import ipaddress
import uuid

from hyperdjango.database import Database, set_db
from hyperdjango.fields import (
    ChoiceField,
    CIDRField,
    ColorField,
    DurationField,
    EmailField,
    EncryptedField,
    IPAddressField,
    JSONField,
    MoneyField,
    PercentField,
    PhoneField,
    SlugField,
    URLField,
    UUIDField,
    create_field,
)
from hyperdjango.fixtures import dumpdata, dumpdata_natural, loaddata
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.native import fast_json_loads
from hyperdjango.testkit import check, finish, isolated_database_url, run_main
from hyperdjango.testkit.tablereset import reset_tables

DB_URL = isolated_database_url()

D = decimal.Decimal

#: Held by the field instance rather than resolved from settings, so this file
#: proves the round trip without depending on how the run is configured.
SECRET = "wp13-fixture-field-forms-key"

#: The plaintext that must never appear in a fixture file.
PLAINTEXT = "top-secret-value"

_ENCRYPTED = EncryptedField(_secret_key=SECRET)


class FieldFormRow(TimestampMixin, Model):
    """One column per custom field the platform ships."""

    class Meta:
        table = "fixture_field_forms"

    id: int = Field(primary_key=True, auto=True)
    cash: decimal.Decimal = create_field(MoneyField(currency="USD"))
    colour: str = create_field(ColorField())
    email: str = create_field(EmailField())
    homepage: str = create_field(URLField())
    slug: str = create_field(SlugField())
    phone: str = create_field(PhoneField())
    ip: str = create_field(IPAddressField())
    network: str = create_field(CIDRField())
    uid: uuid.UUID = create_field(UUIDField())
    doc: dict[str, int] = create_field(JSONField())
    plan: str = create_field(ChoiceField(choices=frozenset({"free", "pro", "team"})))
    secret: str = create_field(_ENCRYPTED)
    span: dt.timedelta = create_field(DurationField())
    ratio: decimal.Decimal = create_field(PercentField())


#: attribute name -> the Python value written, which an ORM read must return.
WRITTEN: dict[str, object] = {
    "cash": D("19.99"),
    "colour": "#FF5733",
    "email": "Alice@EXAMPLE.COM",
    "homepage": "https://example.com/a?b=c",
    "slug": "hello-world",
    "phone": "+14155552671",
    "ip": "192.168.1.10",
    "network": "10.0.0.0/8",
    "uid": uuid.UUID("11111111-2222-3333-4444-555555555555"),
    "doc": {"a": 1, "b": 2},
    "plan": "pro",
    "secret": PLAINTEXT,
    "span": dt.timedelta(days=2, minutes=90, microseconds=5),
    "ratio": D("42.50"),
}

#: What an ORM read gives back — the field's own Python form, which for a few
#: fields is a normalised or typed version of what was written.
EXPECTED_READ: dict[str, object] = {
    **WRITTEN,
    # validate() lowercases a hex colour and the domain half of an address.
    "colour": "#ff5733",
    "email": "Alice@example.com",
    # from_db_value types these back out of their stored text.
    "ip": "192.168.1.10",
    "network": "10.0.0.0/8",
    "ratio": D("42.50"),
}

COLUMNS: tuple[str, ...] = tuple(WRITTEN)


async def _stored_text(db: Database) -> dict[str, str]:
    """Every custom column as PostgreSQL's own text rendering of it."""
    cols = ", ".join(f"{c}::text AS {c}" for c in COLUMNS)
    rows = await db.query(f"SELECT {cols} FROM fixture_field_forms ORDER BY id")
    return dict(rows[0])


def _decrypt(token: str) -> str | None:
    """The plaintext behind a stored EncryptedField value, or None.

    Returns None rather than raising so that a column holding something that is
    not a token — which is precisely the broken state — is reported as a failed
    check naming the column, instead of ending the file with a traceback that
    hides every check after it.
    """
    # blind-except: any decryption failure is the outcome under test, reported as None
    try:
        return _ENCRYPTED.from_db_value(token)
    except Exception:
        return None


async def check_round_trip(db: Database) -> None:
    before = await _stored_text(db)
    fixture = await dumpdata([FieldFormRow])

    check(
        "the fixture does not carry the encrypted column's plaintext",
        PLAINTEXT not in fixture,
        "the plaintext is in the fixture file",
    )
    dumped = fast_json_loads(fixture)[0]["fields"]
    check(
        "the fixture's value for the encrypted column decrypts to the plaintext",
        _decrypt(dumped["secret"]) == PLAINTEXT,
        f"decrypted to {_decrypt(dumped['secret'])!r}",
    )
    check(
        "the fixture carries a token rather than the instance attribute",
        dumped["secret"] != PLAINTEXT and len(dumped["secret"]) > len(PLAINTEXT),
        f"fixture value {dumped['secret']!r}",
    )

    await reset_tables(db, [FieldFormRow])
    result = await loaddata(fixture)
    check(
        "loaddata created the row",
        result.created == 1 and not result.errors,
        f"{result}",
    )

    after = await _stored_text(db)
    for col in COLUMNS:
        if col == "secret":
            continue
        check(
            f"{col}: the column holds the same text after dump and load",
            after[col] == before[col],
            f"{before[col]!r} -> {after[col]!r}",
        )
    check(
        "secret: the reloaded column holds a token, not the plaintext",
        after["secret"] != PLAINTEXT,
        f"the column holds {after['secret']!r}",
    )
    check(
        "secret: the reloaded token decrypts to the value that was dumped",
        _decrypt(after["secret"]) == PLAINTEXT,
        f"decrypted to {_decrypt(after['secret'])!r}",
    )


async def check_orm_reads_the_loaded_row(db: Database) -> None:
    # A column holding something a field cannot translate makes hydration raise,
    # so "is the table readable" is itself one of the outcomes under test.
    rows: list[FieldFormRow] | None = None
    failure = ""
    try:
        rows = await FieldFormRow.objects.all()
    # blind-except: an unreadable table is the outcome under test, reported as a failed check
    except Exception as exc:
        failure = f"{type(exc).__name__}: {exc}"
    check(
        "the loaded table is readable through the ORM",
        rows is not None and len(rows) == 1,
        failure or f"got {rows if rows is None else len(rows)} rows",
    )
    if not rows:
        return
    inst = rows[0]
    for col, want in EXPECTED_READ.items():
        # dynamic-attr: the column name is this table's parameter, not a literal
        got = getattr(inst, col)
        check(
            f"{col}: the ORM reads back the value that was written",
            got == want,
            f"got {got!r}, wanted {want!r}",
        )


async def check_natural_key_path(db: Database) -> None:
    """The natural-key dump/load, whose key column is itself translated."""
    fixture = await dumpdata_natural(FieldFormRow, ["email"])
    check(
        "the natural-key fixture does not carry the plaintext either",
        PLAINTEXT not in fixture,
        "the plaintext is in the natural-key fixture",
    )
    record = fast_json_loads(fixture)[0]
    check(
        "the natural key is dumped in the column's form",
        record["natural_key"] == ["Alice@example.com"],
        f"got {record['natural_key']!r}",
    )

    before = await _stored_text(db)
    result = await loaddata(fixture)
    check(
        "loaddata matched the existing row by its natural key",
        result.updated == 1 and result.created == 0 and not result.errors,
        f"{result}",
    )
    after = await _stored_text(db)
    for col in COLUMNS:
        if col == "secret":
            continue
        check(
            f"{col}: a natural-key load leaves the column's text unchanged",
            after[col] == before[col],
            f"{before[col]!r} -> {after[col]!r}",
        )
    check(
        "secret: a natural-key load stores a token for the same plaintext",
        _decrypt(after["secret"]) == PLAINTEXT,
        f"decrypted to {_decrypt(after['secret'])!r}",
    )
    count = await FieldFormRow.objects.count()
    check(
        "a natural-key load did not duplicate the row",
        count == 1,
        f"got {count} rows",
    )


async def main() -> bool:
    db = Database(DB_URL, max_size=4)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(FieldFormRow, db=db, drop=True)
        await FieldFormRow(**WRITTEN).save()
        # ipaddress objects are accepted by the two address fields as well as
        # their string spellings; saving the string form above and asserting on
        # it keeps the comparison in one representation.
        check(
            "the seeded row stores a parseable network",
            ipaddress.ip_network((await _stored_text(db))["network"])
            == ipaddress.ip_network("10.0.0.0/8"),
            f"stored {(await _stored_text(db))['network']!r}",
        )

        await check_round_trip(db)
        await check_orm_reads_the_loaded_row(db)
        await check_natural_key_path(db)

        await db.execute("DROP TABLE IF EXISTS fixture_field_forms CASCADE")
    finally:
        await db.disconnect()
    return finish()


if __name__ == "__main__":
    run_main(lambda: asyncio.run(main()))
