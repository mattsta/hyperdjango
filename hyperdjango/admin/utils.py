"""Utility helpers for HyperAdmin — FK detection, inline fields, HTML escaping, value coercion."""

import typing
from datetime import date, datetime, time
from decimal import Decimal
from enum import Enum
from urllib.parse import urlparse

from hyperdjango.admin.fields import (
    AdminField,
    JSONDocumentColumn,
    JSONDocumentKind,
    _introspect_model,
    json_document_column,
)
from hyperdjango.conf import parse_bool
from hyperdjango.mixins import SoftDeleteMixin, VersionedMixin
from hyperdjango.native import fast_json_dumps, fast_json_loads
from hyperdjango.tenancy import TenantMixin, get_tenant
from hyperdjango.validation.core.coercion import Incoming, parse_datetime
from hyperdjango.validation.core.model import serialize_for_json, validate_write
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors

# Schemes an admin page may link to. The empty scheme (a relative URL) is
# allowed by the caller checking for it explicitly.
_SAFE_LINK_SCHEMES = frozenset({"http", "https"})
# Browsers strip C0 controls (and tab/newline in particular) before parsing a
# URL, so "java\nscript:alert(1)" parses as the javascript scheme. Reject them
# outright rather than trying to reproduce each browser's stripping rules.
_C0_CONTROLS = frozenset(chr(c) for c in range(0x20)) | {"\x7f"}


def _safe_link_url(value: object) -> str | None:
    """Return ``value`` only if it is safe to put in an admin ``href``.

    An admin link target is built from stored row data, so it is attacker
    controlled whenever the stored row is. Allow http, https and relative URLs;
    reject every other scheme (``javascript:``, ``data:``, ``vbscript:`` and
    anything else) and any C0 control character, which browsers strip before
    parsing and which can therefore smuggle a scheme past a naive prefix check.
    Returns ``None`` when the value must not be rendered as a link.

    Deliberately independent of any field-level scheme configuration: admin link
    rendering is its own trust boundary.
    """
    if not isinstance(value, str) or not value:
        return None
    if any(ch in value for ch in _C0_CONTROLS):
        return None
    scheme = urlparse(value).scheme
    if scheme and scheme.lower() not in _SAFE_LINK_SCHEMES:
        return None
    return value


def _form_first(form: dict[str, list[str]], name: str) -> str | None:
    """The first value submitted for ``name``, or None when it is absent.

    Parsed form data is always ``dict[str, list[str]]`` — one list per field
    name, because an HTML form may repeat a name — so reading a single scalar
    means taking element 0. Doing that inline is a trap: handed a bare ``str``
    by a caller that built the dict by hand, ``values[0]`` silently yields its
    first CHARACTER instead of failing, which for a CSRF token compares a
    one-character string against the real one. The shape is therefore checked
    here, once, rather than assumed at each call site.
    """
    values = form.get(name)
    if values is None:
        return None
    if not isinstance(values, list):
        raise TypeError(
            f"form field {name!r} must be a list of values, got {type(values).__name__}"
        )
    return values[0] if values else None


def _form_scalars(form: dict[str, list[str] | str]) -> dict[str, str]:
    """A whole form body as one value per field name.

    Parsed form data is ``dict[str, list[str]]`` because an HTML form may repeat
    a name. Every admin form field is single-valued, so the save path collapses
    each list to its LAST element — later inputs win, the way a browser resolves
    a repeated name. A form body handed to the RENDERING path uncollapsed puts
    that list where a value belongs: a text input shows ``['draft']``, and a
    foreign-key column raises ``TypeError`` out of ``int(value)`` and takes the
    whole page with it.

    This applies the save path's rule to the whole mapping at once, so the value
    redisplayed after a validation error is the value that was submitted.
    """
    return {
        name: (value[-1] if value else "") if isinstance(value, list) else value
        for name, value in form.items()
    }


def _validated_row(model_class: type, values: dict[str, object]) -> dict[str, object]:
    """An admin write payload, held to the model's ``Field(...)`` declarations.

    The admin writes with raw statements, so the model's own write path never
    sees these values; this puts them through the same per-field validators
    ``save()`` runs (:func:`validate_write`) before they are bound. A refused
    value raises ``ValidationErrors`` naming the field — a 400 with the
    ``errors`` map — and nothing is written. An enum field's validator hands
    back the member; the column holds its value, which is what is bound.
    """
    checked = validate_write(model_class, values)
    # bounded: every admin writer builds `values` from the fields the model
    # declares, so this is the width of the table, not of the posted body
    return {
        name: value.value if isinstance(value, Enum) else value
        for name, value in checked.items()
    }


def _force_tenant_column(model_class: type, values: dict[str, object]) -> None:
    """Force ``tenant_id`` in a raw-SQL write payload onto the active tenant.

    The admin's save-as-new path builds its INSERT column list straight from the
    submitted form values, which skips the model-save path that normally stamps
    ownership. A submitted ``tenant_id`` would otherwise write the row into a
    DIFFERENT tenant. No-op for non-tenant models and outside a tenant context
    (CLI / migrations set ownership explicitly).
    """
    if not issubclass(model_class, TenantMixin):
        return
    tenant = get_tenant()
    if tenant is None:
        return
    values["tenant_id"] = tenant.tenant_id


def _live_row_conditions(model_class: type) -> list[str]:
    """The conditions that select the rows the admin shows and edits.

    A soft-deleted row is deleted and a superseded version is history: the
    model's own queryset never returns either, and the admin writes through
    the model, whose delete of a soft-delete model marks the row and whose
    change of a versioned one keeps the version it replaced. So the admin
    reads the same rows the model does — its changelist does not list a row
    it just deleted, and its forms never open a history row (a save of one
    would match no current version).
    """
    conditions: list[str] = []
    if issubclass(model_class, SoftDeleteMixin):
        conditions.append("is_deleted = FALSE")
    if issubclass(model_class, VersionedMixin):
        conditions.append("is_current = TRUE")
    return conditions


def _detect_fk_field(inline_model, parent_model):
    """Auto-detect the FK field on inline_model that points to parent_model.

    Looks for a field with foreign_key matching parent_model's table name.
    """
    parent_table = parent_model._meta.table
    for field_name, field_meta in inline_model._meta.fields.items():
        if field_meta.foreign_key == parent_table:
            return field_name
    # Fallback: look for a field named {parent_model_name}_id
    parent_name = parent_model.__name__.lower()
    candidate = f"{parent_name}_id"
    if candidate in inline_model._meta.fields:
        return candidate
    return None


def _get_inline_fields(inline_config):
    """Get the AdminField list for an inline model."""
    all_fields = _introspect_model(inline_config.model_class)
    if inline_config.fields:
        return [f for f in all_fields if f.name in inline_config.fields]
    # Default: all non-auto, non-FK-to-parent fields
    return [f for f in all_fields if not f.is_auto and f.name != inline_config.fk_field]


def _json_document_value(raw_str: str, column: JSONDocumentColumn) -> Incoming:
    """The value a JSON document column's form text stands for.

    The text is the column's stored JSON form — what the form rendered from
    the row (:func:`_json_document_text`) or what the person typed — so it is
    read the way the ORM reads the column back from the database: parsed, and
    put through the column's stored-form reader (``stored_container``), which
    turns an array into the tuple or set the field declares and a stored
    enum value into its member. The model's validators then hold the result
    to the field's declaration as they do for every write.

    Text that is not JSON, or JSON whose top-level value is not the one the
    column holds (an object for a mapping, an array for a sequence), is a
    ``ValueError`` the form shows beside the field.
    """
    try:
        parsed = fast_json_loads(raw_str)
    # Malformed JSON is a ValueError from both the native parser and the
    # stdlib, re-raised here with the field's own wording so a typo in a
    # textarea is a message beside the field rather than a 500.
    except (ValueError, TypeError) as exc:
        raise ValueError(f"not valid JSON ({exc})") from exc
    if parsed is None:
        if column.nullable:
            return None
        raise ValueError(f"must be a JSON {column.kind.value}, got null")
    if column.kind is JSONDocumentKind.OBJECT and not isinstance(parsed, dict):
        raise ValueError(f"must be a JSON object, got {type(parsed).__name__}")
    if column.kind is JSONDocumentKind.ARRAY and not isinstance(parsed, list):
        raise ValueError(f"must be a JSON array, got {type(parsed).__name__}")
    if column.stored is None:
        return parsed
    try:
        return column.stored.read(parsed)
    except ValidationErrors as exc:
        raise ValueError(
            "; ".join(f"{e.field}: {e.message}" for e in exc.errors)
        ) from None
    except ValidationError as exc:
        raise ValueError(f"{exc.field}: {exc.message}") from None


def _json_document_text(value: object, column: JSONDocumentColumn) -> str:
    """The text a JSON document column's textarea shows for a stored value.

    The column's stored JSON form — ``serialize_for_json`` under the key type
    the ORM's writer spells, the same writer the row went through — so the
    form posts back exactly the document the row holds: a mapping's JSON
    rather than its Python repr, a set or tuple as the array it is stored as,
    an enum member as its value, and a string as a quoted JSON string (which
    a stored string otherwise shares its spelling with the text a person
    typed). NULL is the empty textarea, which saves as NULL again.
    """
    if value is None:
        return ""
    key_type = column.stored.key_type if column.stored is not None else None
    return fast_json_dumps(serialize_for_json(value, key_type)).decode()


def _stored_form_value(af: AdminField, value: object) -> object:
    """The value a form widget shows for ``af`` from a row as stored.

    A JSON document column shows its stored JSON text
    (:func:`_json_document_text`); every other column shows the value as
    read. A row read from the database is the only source this applies to:
    a value a person posted is already the text, and is shown as posted.
    """
    column = json_document_column(af.python_type)
    if column is None:
        return value
    return _json_document_text(value, column)


def _stored_form_values(
    fields: list[AdminField], row: dict[str, object]
) -> dict[str, object]:
    """A stored row as the values its form's widgets show
    (:func:`_stored_form_value` for each field the row carries)."""
    shown = dict(row)
    for af in fields:
        if af.name in shown:
            shown[af.name] = _stored_form_value(af, shown[af.name])
    return shown


def _coerce_value(raw_str, python_type):
    """Coerce a form string value to the target Python type.

    Raises ``ValueError`` when the submitted text is not a value of that type;
    the caller turns that into a form error naming the field.
    """
    # A column whose value is a JSON document — a mapping, a list, a tuple or
    # set, a union such as ``JSONValue`` — is carried by the form as its JSON
    # text. Only a mapping used to be parsed; every other shape fell through
    # to str(), so a list column took a string where the model declares a
    # list and the model refused the save ("Expected list, got str") — a
    # model with a list JSON column could not be saved from the admin at all.
    column = json_document_column(python_type)
    if column is not None:
        return _json_document_value(raw_str, column)

    # Unwrap Optional
    if typing.get_origin(python_type) is typing.Union:
        args = [a for a in python_type.__args__ if a is not type(None)]
        if args:
            python_type = args[0]

    if python_type is bool:
        return parse_bool(raw_str)
    if python_type is int:
        return int(raw_str)
    if python_type is float:
        return float(raw_str)
    if python_type is Decimal:
        return Decimal(raw_str)
    if python_type is datetime:
        return parse_datetime(raw_str)
    if python_type is date:
        return date.fromisoformat(raw_str)
    if python_type is time:
        return time.fromisoformat(raw_str)
    if isinstance(python_type, type) and issubclass(python_type, Enum):
        return python_type(raw_str)
    return str(raw_str)
