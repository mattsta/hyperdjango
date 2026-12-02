"""A WHERE clause compares the STORED form, so filter() has to translate too.

A column declared with ``create_field(...)`` holds the form its own field says
it holds. The write paths knew that: ``save()``, ``bulk_create`` and the
set-based ``update()`` all put a value through the field's outbound
translation before it reached the column. The read side did not. A value handed
to ``filter()``, ``exclude()``, ``get()`` or ``Q()`` was bound exactly as the
caller wrote it and compared against a column holding something else.

Nothing raised, because both sides were well-formed values of the column's
type. ``filter(contact="Ops@EXAMPLE.COM")`` looked for a row whose column held
the unnormalized address, and the column held ``Ops@example.com`` because
``EmailField.to_db_value`` lowercases the domain on the way in. A phone number
written the way a human writes it never matched the E.164 digits stored for it.
A ``timedelta`` was compared against an ``interval``. And on an
``EncryptedField`` the comparison could not match on any spelling at all: the
column holds a Fernet token, and ``filter(secret=plaintext)`` was a search for
a plaintext in a column that never contains one. Every one of these returned an
empty result set, which reads exactly like a table with no matching row.

The fix translates once, at the ``filter()``/``exclude()``/``Q()`` entry, beside
the ``pk`` resolution and the ``__in`` materialization that already live there —
so the condition is STORED translated and both halves of the compiled-SQL cache
bind the same form, and so the translation happens exactly once (a field's
outbound half need not be idempotent). Which lookups a value is translated for,
and which lookups a field's column can answer at all, are declared in
``fields.py``: a whole-value lookup is translated, a pattern over the stored
text is not, and a field whose stored form cannot answer a question refuses it
at the filter that wrote it instead of returning nothing.

The checks assert on the BOUND PARAMS ``to_sql()` reports and on the rows a
live query returns — never on the absence of an exception, because the defect
raised nothing. With the translation reverted the parameter checks fail with
the caller's untranslated value in the params list, the live lookups fail with
no row found, and the refusal checks fail with no error raised.

Peak RSS: 46 MB (one small table, a handful of rows).

# hyper-test: db_isolated
"""

import asyncio
import uuid
from datetime import timedelta
from decimal import Decimal

from hyperdjango.database import Database, set_db
from hyperdjango.expressions import F, Q
from hyperdjango.fields import (
    CustomField,
    DurationField,
    EmailField,
    EncryptedField,
    MoneyField,
    PhoneField,
    UnsupportedLookupError,
    UUIDField,
    create_field,
)
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, create_table_for_model
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = isolated_database_url()

_TABLE = "probe_filter_custom_values"

# An explicit key so the file does not depend on the ambient SECRET_KEY.
_KEY = "probe-filter-key-not-a-real-secret"

_TOKEN = uuid.UUID("2b1e7f16-1f39-4a7a-9a9a-5f2d6c4b8a10")
_OTHER_TOKEN = uuid.UUID("7c0d9e21-3a55-4d0c-8f47-1b6e2a9c3d55")


class Freeform(CustomField):
    """A field whose stored form IS its Python form, declaring no restriction.

    The control for the enforcement half: it inherits ``supported_lookups``
    from the base, which returns ``None``, so every registered lookup stays
    available to it exactly as it was before there was a policy at all.
    """

    def db_type(self) -> str:
        return "varchar(64)"


class Account(TimestampMixin, Model):
    """One column per way a stored form can differ from the value written.

    ``contact`` normalizes, ``dial`` rewrites, ``window`` and ``token`` change
    type, ``price`` keeps its value but not its Python class, and ``secret``
    keeps nothing recoverable at all.
    """

    class Meta:
        table = _TABLE

    id: int = Field(primary_key=True, auto=True)
    label: str = Field(max_length=64)
    contact: str = create_field(EmailField())
    dial: str = create_field(PhoneField())
    secret: str = create_field(EncryptedField(_secret_key=_KEY))
    price: Decimal = create_field(MoneyField(max_digits=12, decimal_places=2))
    floor: Decimal = create_field(MoneyField(max_digits=12, decimal_places=2))
    window: timedelta = create_field(DurationField())
    token: uuid.UUID = create_field(UUIDField())
    note: str = create_field(Freeform())


def _params(queryset) -> list[object]:
    """The bind values the compiled SELECT would send, in order."""
    return list(queryset.to_sql().params)


def _refused(fn) -> str:
    """The message of the refusal ``fn`` raises, or why the check should fail."""
    try:
        fn()
    except UnsupportedLookupError as exc:
        return str(exc)
    return ""


# ── what filter() binds ───────────────────────────────────────────────────


def test_a_whole_value_is_bound_in_its_stored_form() -> None:
    check(
        "bind.an e-mail is bound with the domain the column holds",
        _params(Account.objects.filter(contact="Ops@EXAMPLE.COM"))
        == ["Ops@example.com"],
        repr(_params(Account.objects.filter(contact="Ops@EXAMPLE.COM"))),
    )
    check(
        "bind.a phone number is bound as the E.164 digits the column holds",
        _params(Account.objects.filter(dial="+1 (415) 555-1234")) == ["+14155551234"],
        repr(_params(Account.objects.filter(dial="+1 (415) 555-1234"))),
    )
    check(
        "bind.a timedelta is bound as the interval literal the column holds",
        _params(Account.objects.filter(window=timedelta(hours=36)))
        == ["1 days 12:00:00"],
        repr(_params(Account.objects.filter(window=timedelta(hours=36)))),
    )
    check(
        "bind.a UUID is bound as the uuid text the column holds",
        _params(Account.objects.filter(token=_TOKEN)) == [str(_TOKEN)],
        repr(_params(Account.objects.filter(token=_TOKEN))),
    )
    check(
        "bind.an ordering comparison is translated as well as an equality",
        _params(Account.objects.filter(price__gt=20)) == [Decimal(20)],
        repr(_params(Account.objects.filter(price__gt=20))),
    )


def test_a_collection_lookup_translates_each_member() -> None:
    qs = Account.objects.filter(contact__in=["A@B.COM", "C@D.COM"])
    check(
        "bind.every member of an __in list is translated",
        _params(qs) == [["A@b.com", "C@d.com"]],
        repr(_params(qs)),
    )
    ranged = Account.objects.filter(price__range=(1, Decimal("2.50")))
    check(
        "bind.both ends of a __range are translated",
        _params(ranged) == [Decimal(1), Decimal("2.50")],
        repr(_params(ranged)),
    )
    with_null = Account.objects.filter(contact__in=["A@B.COM", None])
    check(
        "bind.a NULL member of an __in list stays NULL",
        _params(with_null) == [["A@b.com"]],
        repr(_params(with_null)),
    )


def test_a_pattern_is_not_a_field_value() -> None:
    """A fragment lookup compares against the stored TEXT and is left alone.

    Putting a fragment through the field's translation would ask ``validate``
    to accept half an address, which it correctly refuses; the fragment is
    already in the terms the column is searched in.
    """
    check(
        "bind.an icontains pattern is bound unchanged",
        _params(Account.objects.filter(contact__icontains="EXAMPLE")) == ["%EXAMPLE%"],
        repr(_params(Account.objects.filter(contact__icontains="EXAMPLE"))),
    )
    check(
        "bind.a startswith pattern is bound unchanged",
        _params(Account.objects.filter(note__startswith="ab")) == ["ab%"],
        repr(_params(Account.objects.filter(note__startswith="ab"))),
    )


def test_what_is_not_a_bound_value_is_untouched() -> None:
    null = Account.objects.filter(contact=None).to_sql()
    check(
        "bind.None still compiles to IS NULL with no params",
        not null.params and "IS NULL" in null.sql,
        f"{null.sql} {null.params!r}",
    )
    isnull = Account.objects.filter(secret__isnull=True).to_sql()
    check(
        "bind.isnull is answerable on any stored form",
        not isnull.params and "IS NULL" in isnull.sql,
        f"{isnull.sql} {isnull.params!r}",
    )
    inline = Account.objects.filter(price__gt=F("floor")).to_sql()
    check(
        "bind.an F() right-hand side stays SQL, not a translated value",
        not inline.params and "floor" in inline.sql,
        f"{inline.sql} {inline.params!r}",
    )


def test_every_entry_point_translates() -> None:
    q_tree = Account.objects.filter(
        Q(contact="Ops@EXAMPLE.COM") | Q(dial="+1 (415) 555-1234")
    )
    check(
        "entry.a Q tree translates both of its leaves",
        _params(q_tree) == ["Ops@example.com", "+14155551234"],
        repr(_params(q_tree)),
    )
    check(
        "entry.exclude() translates what filter() translates",
        _params(Account.objects.exclude(contact="Ops@EXAMPLE.COM"))
        == ["Ops@example.com"],
        repr(_params(Account.objects.exclude(contact="Ops@EXAMPLE.COM"))),
    )
    nested = Account.objects.filter(~Q(Q(contact="Ops@EXAMPLE.COM")))
    check(
        "entry.a nested negated Q translates its leaf",
        _params(nested) == ["Ops@example.com"],
        repr(_params(nested)),
    )
    updating = Account.objects.filter(contact="Ops@EXAMPLE.COM")
    sql, params = updating._build_update({"label": "x"})
    check(
        "entry.an UPDATE's WHERE carries the translated value too",
        params == ["x", "Ops@example.com"],
        f"{sql} {params!r}",
    )


def test_the_compiled_cache_serves_the_translated_form() -> None:
    """The second query of a shape is served from the cache — still translated.

    The cache is keyed by shape and re-collects bind values from the stored
    condition, so translating at the entry point is what makes the hit path
    correct without knowing anything about custom fields.
    """
    first = Account.objects.filter(contact="One@EXAMPLE.COM").to_sql()
    second = Account.objects.filter(contact="Two@EXAMPLE.COM").to_sql()
    check(
        "cache.the shape is unchanged by the translation",
        first.sql == second.sql,
        f"{first.sql!r} vs {second.sql!r}",
    )
    check(
        "cache.a second query of the same shape binds its own translated value",
        list(second.params) == ["Two@example.com"],
        repr(list(second.params)),
    )


# ── what a stored form refuses to be asked ────────────────────────────────


def test_a_ciphertext_column_refuses_every_value_question() -> None:
    message = _refused(lambda: Account.objects.filter(secret="sk-live-0123"))
    check(
        "refuse.an equality on a ciphertext column is refused",
        "secret" in message and "isnull" in message,
        repr(message),
    )
    check(
        "refuse.and the refusal says why the column cannot answer it",
        "Fernet" in message,
        repr(message),
    )
    check(
        "refuse.a pattern over a ciphertext column is refused",
        bool(_refused(lambda: Account.objects.filter(secret__icontains="sk-"))),
        "no refusal",
    )
    check(
        "refuse.a ciphertext column inside a Q is refused",
        bool(_refused(lambda: Account.objects.filter(Q(secret="sk-live-0123")))),
        "no refusal",
    )
    check(
        "refuse.excluding on a ciphertext column is refused",
        bool(_refused(lambda: Account.objects.exclude(secret="sk-live-0123"))),
        "no refusal",
    )


def test_a_scalar_column_refuses_a_text_pattern() -> None:
    check(
        "refuse.a LIKE pattern on a numeric column is refused",
        bool(_refused(lambda: Account.objects.filter(price__icontains="19"))),
        "no refusal",
    )
    check(
        "refuse.a LIKE pattern on an interval column is refused",
        bool(_refused(lambda: Account.objects.filter(window__startswith="1 day"))),
        "no refusal",
    )
    check(
        "refuse.a transform of a scalar stored form is refused",
        bool(_refused(lambda: Account.objects.filter(price__lower="19.99"))),
        "no refusal",
    )
    check(
        "refuse.but ordering and membership are offered",
        _params(Account.objects.filter(price__lte=5, token__in=[_TOKEN]))
        == [Decimal(5), [str(_TOKEN)]],
        repr(_params(Account.objects.filter(price__lte=5, token__in=[_TOKEN]))),
    )


def test_an_unrestricted_field_keeps_every_lookup() -> None:
    check(
        "refuse.a field declaring no restriction still takes a pattern",
        _params(Account.objects.filter(note__icontains="ab")) == ["%ab%"],
        repr(_params(Account.objects.filter(note__icontains="ab"))),
    )
    check(
        "refuse.and still takes a transform",
        _params(Account.objects.filter(note__lower="ab")) == ["ab"],
        repr(_params(Account.objects.filter(note__lower="ab"))),
    )
    check(
        "refuse.a plain column is unaffected by any of this",
        _params(Account.objects.filter(label__icontains="one")) == ["%one%"],
        repr(_params(Account.objects.filter(label__icontains="one"))),
    )


# ── what a live query returns ─────────────────────────────────────────────


async def _labels(queryset) -> list[str]:
    """The labels a query returns, or a marker naming why it could not run.

    A value bound in the wrong form is not always merely unmatched — a
    ``timedelta`` compared against an ``interval`` can be refused at the wire.
    Both outcomes belong in a failing check that names the query, not in a
    traceback that stops the file before the remaining checks run.
    """
    try:
        rows = await queryset.order_by("id").all()
    except Exception as exc:  # blind-except: the query's failure IS the finding
        return [f"<query failed: {type(exc).__name__}>"]
    return [row.label for row in rows]


async def _run_db() -> None:
    db = Database(DB_URL)
    await db.connect()
    set_db(db)
    try:
        await create_table_for_model(Account, db=db, drop=True)

        await Account(
            label="one",
            contact="Ops@EXAMPLE.COM",
            dial="+1 (415) 555-1234",
            secret="sk-live-0123456789",
            price=Decimal("19.99"),
            floor=Decimal("5.00"),
            window=timedelta(hours=36),
            token=_TOKEN,
            note="alpha",
        ).save()
        await Account(
            label="two",
            contact="Dev@EXAMPLE.COM",
            dial="+1 (415) 555-9999",
            secret="sk-live-9876543210",
            price=Decimal("4.50"),
            floor=Decimal("1.00"),
            window=timedelta(minutes=90),
            token=_OTHER_TOKEN,
            note="beta",
        ).save()

        check(
            "live.an e-mail written unnormalized finds its row",
            await _labels(Account.objects.filter(contact="Ops@EXAMPLE.COM")) == ["one"],
            repr(await _labels(Account.objects.filter(contact="Ops@EXAMPLE.COM"))),
        )
        check(
            "live.a phone number written for humans finds its row",
            await _labels(Account.objects.filter(dial="+1 (415) 555-1234")) == ["one"],
            repr(await _labels(Account.objects.filter(dial="+1 (415) 555-1234"))),
        )
        check(
            "live.a timedelta finds the interval stored for it",
            await _labels(Account.objects.filter(window=timedelta(hours=36)))
            == ["one"],
            repr(await _labels(Account.objects.filter(window=timedelta(hours=36)))),
        )
        check(
            "live.a UUID object finds the uuid column",
            await _labels(Account.objects.filter(token=_TOKEN)) == ["one"],
            repr(await _labels(Account.objects.filter(token=_TOKEN))),
        )
        check(
            "live.an __in list of unnormalized addresses finds both rows",
            await _labels(
                Account.objects.filter(
                    contact__in=["Ops@EXAMPLE.COM", "Dev@EXAMPLE.com"]
                )
            )
            == ["one", "two"],
            repr(
                await _labels(
                    Account.objects.filter(
                        contact__in=["Ops@EXAMPLE.COM", "Dev@EXAMPLE.com"]
                    )
                )
            ),
        )
        check(
            "live.an ordering comparison on a money column reads the row",
            await _labels(Account.objects.filter(price__gt=10)) == ["one"],
            repr(await _labels(Account.objects.filter(price__gt=10))),
        )
        check(
            "live.exclude() drops exactly the row filter() finds",
            await _labels(Account.objects.exclude(contact="Ops@EXAMPLE.COM"))
            == ["two"],
            repr(await _labels(Account.objects.exclude(contact="Ops@EXAMPLE.COM"))),
        )

        try:
            found = await Account.objects.get(contact="Ops@EXAMPLE.COM")
            got = (found.label, found.contact)
        except Account.DoesNotExist:
            got = ("<no such row>", "")
        check(
            "live.get() resolves the same condition filter() does",
            got == ("one", "Ops@example.com"),
            repr(got),
        )

        counted = await Account.objects.filter(window=timedelta(hours=36)).count()
        check(
            "live.a counted query binds the translated value too",
            counted == 1,
            repr(counted),
        )

        updated = await Account.objects.filter(dial="+1 (415) 555-1234").update(
            label="renamed"
        )
        check(
            "live.an UPDATE's WHERE matches the row the filter names",
            updated == 1,
            repr(updated),
        )

        await db.execute(f"DROP TABLE IF EXISTS {_TABLE} CASCADE")
    finally:
        await db.disconnect()


def main() -> bool:
    print("\n── what filter() binds ──")
    test_a_whole_value_is_bound_in_its_stored_form()
    test_a_collection_lookup_translates_each_member()
    test_a_pattern_is_not_a_field_value()
    test_what_is_not_a_bound_value_is_untouched()
    test_every_entry_point_translates()
    test_the_compiled_cache_serves_the_translated_form()
    print("\n── what a stored form refuses to be asked ──")
    test_a_ciphertext_column_refuses_every_value_question()
    test_a_scalar_column_refuses_a_text_pattern()
    test_an_unrestricted_field_keeps_every_lookup()
    print("\n── what a live query returns ──")
    asyncio.run(_run_db())
    return finish()


if __name__ == "__main__":
    run_main(main)
