"""The Django backend runs on its own classes, with no other driver imported.

What was wrong: ``hyperdjango.db`` subclassed Django's stock PostgreSQL backend
(``django.db.backends.postgresql``), whose modules import psycopg at load time,
and its error hierarchy subclassed psycopg's classes whenever psycopg happened
to be installed. The platform's driver is the native one, so the Django
integration depended on a second PostgreSQL driver it never sent a byte
through: its DB-API module (``connection.Database``) WAS psycopg, its
``BinaryField`` values were psycopg ``Binary`` wrappers, its ``JSONField``
values were psycopg ``Jsonb`` wrappers recognised by duck typing
(``.obj``/``.dumps``) in the literal writer, and an environment without psycopg
could not load the backend at all.

Why it mattered: a framework that cannot load without a driver it does not use
has that driver's version, import cost and failure modes on its own path, and
behaviour described "as psycopg does" drifts whenever psycopg does.

What this proves, through Django's own connection against a real database:

- the backend and every component class load and run, and ``psycopg`` is not
  in ``sys.modules`` afterwards (it is not installed in the dev environment,
  so an import anywhere on the path would already have failed);
- ``connection.Database`` is ``hyperdjango.db.dbapi``;
- JSONField values round-trip as their own types — a list stays a list (not a
  PostgreSQL array), a document stays a document, a dict with a custom encoder
  is written by that encoder — and JSON containment and exact lookups find
  their rows;
- BinaryField bytes round-trip (``Database.Binary``), and an exact lookup on a
  GenericIPAddressField finds its row (the address is bound as ``::inet``);
- a multi-row ``bulk_create`` (the UNNEST path) stores every row;
- ``.iterator()`` streams through a server-side cursor and yields every row;
- a unique violation is raised as ``django.db.IntegrityError`` whose cause is
  the driver's own ``IntegrityError`` carrying SQLSTATE 23505.

Peak RSS from the run JSON: 83 MB; one pool, a handful of rows.

Run: uv run hyper-test django_backend_no_psycopg
"""

# hyper-test: db_isolated

from __future__ import annotations

import datetime
import decimal
import json
import sys
from urllib.parse import unquote, urlsplit

import django
from django.conf import settings

from hyperdjango.conf import fill_url_auth, split_search_path
from hyperdjango.testkit import check, finish, isolated_database_url, run_main

DB_URL = fill_url_auth(isolated_database_url())
_PARTS = urlsplit(DB_URL)

settings.configure(
    USE_TZ=True,
    INSTALLED_APPS=[],
    DATABASES={
        "default": {
            "ENGINE": "hyperdjango.db",
            "NAME": unquote(_PARTS.path.lstrip("/")),
            "USER": unquote(_PARTS.username or ""),
            "PASSWORD": unquote(_PARTS.password or ""),
            "HOST": _PARTS.hostname or "localhost",
            "PORT": str(_PARTS.port or 5432),
            "OPTIONS": {
                "search_path": split_search_path(DB_URL).search_path.split(",")[0]
            },
        }
    },
)
django.setup()

from django.db import IntegrityError as DjangoIntegrityError  # noqa: E402
from django.db import connection, models  # noqa: E402

from hyperdjango.db import dbapi  # noqa: E402
from hyperdjango.db import pgzig_connection as pg  # noqa: E402


class _DecimalAsText(json.JSONEncoder):
    """A field encoder: Decimal is written as its text, which the default
    JSON writer refuses."""

    def default(self, o: object) -> object:
        if isinstance(o, decimal.Decimal):
            return str(o)
        return super().default(o)


class NopsyItem(models.Model):
    name = models.CharField(max_length=40, unique=True)
    data = models.JSONField(null=True)
    priced = models.JSONField(null=True, encoder=_DecimalAsText)
    blob = models.BinaryField(null=True)
    addr = models.GenericIPAddressField(null=True)
    stamped = models.DateTimeField(null=True)

    class Meta:
        app_label = "nopsy_probe"
        db_table = "nopsy_item"


def main() -> bool:
    check(
        "connection.Database is the backend's own DB-API module",
        connection.Database is dbapi,
    )
    try:
        with connection.schema_editor() as editor:
            editor.execute('DROP TABLE IF EXISTS "nopsy_item"')
            editor.create_model(NopsyItem)
        queryset = NopsyItem.objects.all()

        stamp = datetime.datetime(2026, 9, 24, 12, 30, tzinfo=datetime.UTC)
        rows = [
            NopsyItem(
                name="list",
                data=[1, 2, 3],
                blob=b"\x00\xffbin",
                addr="10.1.2.3",
                stamped=stamp,
            ),
            NopsyItem(name="text", data={"t": "it's text"}, addr="::1"),
            NopsyItem(
                name="doc",
                data={"k": [1, {"n": None}], "s": "it's"},
                priced={"amount": decimal.Decimal("12.50")},
            ),
        ]
        for row in rows:
            row.save()

        got = {item.name: item for item in queryset.all()}
        check(
            "three rows read back", sorted(got) == ["doc", "list", "text"], sorted(got)
        )
        check(
            "a JSON list stays a list", got["list"].data == [1, 2, 3], got["list"].data
        )
        check(
            "a JSON object with a quote in a string round-trips",
            got["text"].data == {"t": "it's text"},
            got["text"].data,
        )
        check(
            "a JSON document round-trips",
            got["doc"].data == {"k": [1, {"n": None}], "s": "it's"},
            got["doc"].data,
        )
        check(
            "the field's own encoder wrote its document",
            got["doc"].priced == {"amount": "12.50"},
            got["doc"].priced,
        )
        check(
            "BinaryField bytes round-trip",
            bytes(got["list"].blob) == b"\x00\xffbin",
            got["list"].blob,
        )
        check(
            "a datetime round-trips", got["list"].stamped == stamp, got["list"].stamped
        )

        found = list(
            queryset.filter(data__contains={"k": [1]}).values_list("name", flat=True)
        )
        check("a JSON containment lookup finds the row", found == ["doc"], found)
        found = list(queryset.filter(data=[1, 2, 3]).values_list("name", flat=True))
        check("a JSON exact lookup on a list finds the row", found == ["list"], found)
        found = list(queryset.filter(addr="10.1.2.3").values_list("name", flat=True))
        check("an exact lookup on an address finds the row", found == ["list"], found)

        NopsyItem.objects.bulk_create(
            [NopsyItem(name=f"bulk{i}", data={"i": i}) for i in range(5)]
        )
        bulk = sorted(
            queryset.filter(name__startswith="bulk").values_list("data", flat=True),
            key=lambda d: d["i"],
        )
        check(
            "a multi-row bulk_create stores every row",
            bulk == [{"i": i} for i in range(5)],
            bulk,
        )

        with connection.cursor() as cursor:
            chunked = connection.chunked_cursor()
            check(
                "chunked_cursor is a server-side cursor",
                isinstance(chunked.cursor, pg.PgZigServerCursor),
                type(chunked.cursor).__name__,
            )
            chunked.close()
            cursor.execute("SELECT 1")
        streamed = sorted(
            item.name for item in queryset.order_by("name").iterator(chunk_size=2)
        )
        check("iterator() yields every row", len(streamed) == 8, streamed)

        cause: BaseException | None = None
        try:
            NopsyItem(name="list").save()
        except DjangoIntegrityError as exc:
            cause = exc.__cause__
        check(
            "a unique violation's cause is the driver's IntegrityError",
            isinstance(cause, pg.IntegrityError),
            type(cause).__name__,
        )
        check(
            "and it carries SQLSTATE 23505",
            isinstance(cause, pg.Error) and cause.sqlstate == "23505",
            cause.sqlstate if isinstance(cause, pg.Error) else cause,
        )
    finally:
        with connection.schema_editor() as editor:
            editor.execute('DROP TABLE IF EXISTS "nopsy_item"')
        connection.close()

    check(
        "no psycopg module was imported by the backend",
        not any(name.split(".")[0].startswith("psycopg") for name in sys.modules),
        sorted(n for n in sys.modules if n.startswith("psycopg")),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
