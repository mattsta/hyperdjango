"""A Django JSONField or IP address field reads back what was written.

What was wrong: the native driver decodes every json/jsonb value it receives
and every inet value, so a Django model gets the decoded value, not the text
Django's stock PostgreSQL integration hands a field. Two fields were left
reading as though they got text:

- ``JSONField.from_db_value`` (replaced in ``hyperdjango/db/base.py``) parsed
  any str it was given as JSON. A JSON string whose text is itself JSON came
  back as something else — ``"123"`` as the int 123, ``"[1, 2]"`` as a list,
  ``"true"`` as True — and any other JSON string (``"hello"``) raised a
  ValueError on read, so the row could not be loaded at all.
- A ``GenericIPAddressField`` came back as an ``ipaddress.IPv4Address`` /
  ``IPv6Address`` object instead of the str the field holds and was written
  from, so ``obj.addr == "10.1.2.3"`` was False for the row just saved.

Why it mattered: round trip is lossless or refused by name. A value that
comes back as a different type, or a row that cannot be read, is data loss.

What this proves, through Django's own connection against a real database:
every JSON scalar and document — including strings whose text is JSON —
reads back equal to what was saved AND of the same type; a field with its own
decoder class gets the decoder's result; IPv4 and IPv6 addresses read back as
the same str, also through ``values_list``; NULL stays None for both fields.

Peak RSS from the run JSON: 82 MB; one pool, a handful of rows.

Run: uv run hyper-test django_field_readback_types
"""

# hyper-test: db_isolated

from __future__ import annotations

import json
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

from django.db import connection, models  # noqa: E402

# JSON values whose read-back type the old reader changed or refused.
JSON_VALUES: tuple[
    tuple[str, str | int | float | bool | list[int] | dict[str, str]], ...
] = (
    ("plain_string", "hello"),
    ("string_of_int", "123"),
    ("string_of_list", "[1, 2]"),
    ("string_of_true", "true"),
    ("string_of_null", "null"),
    ("string_with_quote", 'say "hi"'),
    ("int", 7),
    ("float", 2.5),
    ("bool", False),
    ("list", [1, 2]),
    ("dict", {"k": "v"}),
)


class _TaggingDecoder(json.JSONDecoder):
    """A field decoder whose result shows it ran: every object gains a tag."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(object_hook=self._tag)

    @staticmethod
    def _tag(obj: dict[str, str]) -> dict[str, str]:
        return {**obj, "decoded_by": "field"}


class ReadbackItem(models.Model):
    name = models.CharField(max_length=40, unique=True)
    data = models.JSONField(null=True)
    decoded = models.JSONField(null=True, decoder=_TaggingDecoder)
    addr = models.GenericIPAddressField(null=True)

    class Meta:
        app_label = "readback_probe"
        db_table = "readback_item"


def main() -> bool:
    try:
        with connection.schema_editor() as editor:
            editor.execute('DROP TABLE IF EXISTS "readback_item"')
            editor.create_model(ReadbackItem)

        for name, value in JSON_VALUES:
            ReadbackItem(name=name, data=value).save()
        ReadbackItem(name="decoded", decoded={"a": "b"}).save()
        ReadbackItem(name="v4", addr="10.1.2.3").save()
        ReadbackItem(name="v6", addr="2001:db8::1").save()
        ReadbackItem(name="nulls").save()

        got = {item.name: item for item in ReadbackItem.objects.all()}
        for name, value in JSON_VALUES:
            read = got[name].data
            check(
                f"JSON {name} reads back equal and of the same type",
                read == value and type(read) is type(value),
                f"{read!r} ({type(read).__name__})",
            )
        check(
            "a field's own decoder class decodes the document",
            got["decoded"].decoded == {"a": "b", "decoded_by": "field"},
            got["decoded"].decoded,
        )
        check(
            "JSON NULL column reads None", got["nulls"].data is None, got["nulls"].data
        )

        check(
            "an IPv4 address reads back as the str saved",
            got["v4"].addr == "10.1.2.3" and type(got["v4"].addr) is str,
            repr(got["v4"].addr),
        )
        check(
            "an IPv6 address reads back as the str saved",
            got["v6"].addr == "2001:db8::1" and type(got["v6"].addr) is str,
            repr(got["v6"].addr),
        )
        listed = sorted(
            ReadbackItem.objects.filter(name__in=["v4", "v6"]).values_list(
                "addr", flat=True
            )
        )
        check(
            "values_list gives the address text too",
            listed == ["10.1.2.3", "2001:db8::1"],
            listed,
        )
        check(
            "an address NULL reads None", got["nulls"].addr is None, got["nulls"].addr
        )
    finally:
        with connection.schema_editor() as editor:
            editor.execute('DROP TABLE IF EXISTS "readback_item"')
        connection.close()
    return finish()


if __name__ == "__main__":
    run_main(main)
