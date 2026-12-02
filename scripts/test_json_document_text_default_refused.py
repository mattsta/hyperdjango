"""A str ``db_default`` on a JSON column whose type holds no str is refused.

What was wrong. A JSON column's DEFAULT is the JSON text of the declared Python
value, so ``Field(db_default="{}")`` on a ``dict`` field is the JSON STRING
``"{}"`` and the column is created ``DEFAULT '"{}"'::jsonb``. Four shipped
columns declared exactly that (a tenant's settings, the RBAC audit detail, an
organization's settings and public metadata) and each was found and corrected
by hand; nothing stopped a fifth. A row inserted without the column — the case
a database default exists for — held a str where the annotation promised a
mapping, and read back as one.

Why it mattered. The declaration spells its default in the wrong form for its
own type, and the mistake surfaces only as a wrong value in a row written from
SQL, long after the model was declared.

What this proves. Declaring a model whose ``dict``/``list`` (or ``Annotated``
dict) JSON column carries a str ``db_default`` raises ``TypeError`` at class
creation, naming the class, the field, and saying the default is the Python
value, not its text. The declarations that are right are untouched: the dict
``{}`` renders ``'{}'::jsonb``; a column whose annotation admits a str
(``JSONValue``) may still default to the JSON string; a str default on a text
column and a ``DatabaseDefault`` expression on a JSON one are accepted. And the
four shipped columns each render ``'{}'::jsonb``.

Run: uv run hyper-test json_document_text_default_refused
"""

# hyper-test: unit

from typing import Annotated

from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    DatabaseDefault,
    Field,
    Model,
    _column_default_sql,
    _declared_column,
    _field_to_sql_type,
)
from hyperdjango.orgs.models import Organization
from hyperdjango.tenancy import Tenant
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue

REFUSAL = (
    "db_default for a JSON document column is the Python value, e.g. {} — not its text"
)


def _default_sql(model_cls: type, field_name: str) -> str | None:
    return _column_default_sql(
        _declared_column(model_cls, field_name),
        _field_to_sql_type(model_cls, field_name),
    )


def _refused() -> None:
    print("\n=== a str default on a dict or list column ===")
    try:

        class JdtDictText(TimestampMixin, Model):
            class Meta:
                table = "jdt_dict_text"

            id: int = Field(primary_key=True, auto=True)
            settings: dict[str, int] = Field(default_factory=dict, db_default="{}")

        check("a dict column defaulting to the text '{}' is refused", False, "declared")
    except TypeError as exc:
        text = str(exc)
        check(
            "a dict column defaulting to the text '{}' is refused, by name",
            "JdtDictText.settings" in text and REFUSAL in text,
            text,
        )

    try:

        class JdtListText(TimestampMixin, Model):
            class Meta:
                table = "jdt_list_text"

            id: int = Field(primary_key=True, auto=True)
            tags: list[str] = Field(default_factory=list, db_default="[]")

        check("a list column defaulting to the text '[]' is refused", False, "declared")
    except TypeError as exc:
        text = str(exc)
        check(
            "a list column defaulting to the text '[]' is refused, by name",
            "JdtListText.tags" in text and REFUSAL in text,
            text,
        )

    try:

        class JdtAnnotatedText(TimestampMixin, Model):
            class Meta:
                table = "jdt_annotated_text"

            id: int = Field(primary_key=True, auto=True)
            meta: Annotated[dict[str, JSONValue], "doc"] = Field(
                default_factory=dict, db_default="{}"
            )

        check(
            "an Annotated dict column defaulting to text is refused", False, "declared"
        )
    except TypeError as exc:
        text = str(exc)
        check(
            "an Annotated dict column defaulting to text is refused, by name",
            "JdtAnnotatedText.meta" in text and REFUSAL in text,
            text,
        )


def _accepted() -> None:
    print("\n=== the declarations that are right ===")

    class JdtRight(TimestampMixin, Model):
        class Meta:
            table = "jdt_right"

        id: int = Field(primary_key=True, auto=True)
        settings: dict[str, int] = Field(default_factory=dict, db_default={})
        items: list[str] = Field(default_factory=list, db_default=[])
        loose: JSONValue = Field(default="{}", db_default="{}", db_type="JSONB")
        label: str = Field(default="", db_default="{}")
        stamped: dict[str, int] = Field(
            default_factory=dict, db_default=DatabaseDefault("'{}'::jsonb")
        )

    expected = {
        "settings": "'{}'::jsonb",
        "items": "'[]'::jsonb",
        "loose": "'\"{}\"'::jsonb",
        "label": "'{}'",
        "stamped": "'{}'::jsonb",
    }
    for name, want in expected.items():
        got = _default_sql(JdtRight, name)
        check(f"{name}: DEFAULT {want}", got == want, f"{got!r}")


def _shipped() -> None:
    print("\n=== the shipped JSON document columns ===")
    for model_cls, name in (
        (Tenant, "settings"),
        (Organization, "settings"),
        (Organization, "public_metadata"),
    ):
        got = _default_sql(model_cls, name)
        check(
            f"{model_cls.__name__}.{name} defaults to the empty object",
            got == "'{}'::jsonb",
            f"{got!r}",
        )


def main() -> bool:
    _refused()
    _accepted()
    _shipped()
    return finish()


if __name__ == "__main__":
    run_main(main)
