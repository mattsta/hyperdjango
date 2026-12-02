"""One writer per table: ``Meta.write_authority``.

Some tables have exactly one correct writer. A role membership is written by
the permission checker because the role-tree walk, the scope rules, the audit
line, the policy generation and the session invalidation all live there; an
organization membership by the organization service, which checks seats and
opens meter accounts; a ban by the timeline manager, which validates the
category and closes the previous interval. A second writer does not fail
loudly. It writes a row that is individually well-formed and collectively
wrong — a superuser grant nobody audited, a member over the seat cap, two
active bans — and every generic writer the framework ships is such a second
writer unless it is told otherwise: the admin's add/change/delete forms and
inlines, a REST ``ModelViewSet``, ``loaddata``, and the set-based ORM verbs.

A model says so once::

    class UserGroup(TimestampMixin, Model):
        class Meta:
            table = "hyper_user_groups"
            write_authority = "hyperdjango.auth.permissions.PermissionChecker"

The value names the service by its dotted path (a class or a module; a string
so a model never has to import the service that imports it), a tuple of them
when more than one service owns the table, or a :class:`WriteAuthority` for
the column-scoped form::

    write_authority = WriteAuthority(
        services=("hyperdjango.auth.permissions.PermissionChecker",),
        columns=frozenset({"is_staff", "is_superuser", "is_active"}),
        verbs=(("is_active", "PermissionChecker.set_active"),),
    )

in which only the named columns belong to the authority (they must be
``Field(editable=False)``, so no serializer, form or view assigns them either)
and the rest of the row stays ordinary. ``verbs`` names, column by column, the
call that writes it, so a refusal tells the caller what to call instead.

Every generic writer honours it, and all of that is decided when a class is
built or a model registered, never per request:

* ``QuerySet.update()``, ``delete()``, ``bulk_create()`` and ``bulk_update()``
  on the model's manager raise :class:`WriteAuthorityError` naming the model
  and its authority (for the column-scoped form, only when the write touches
  an owned column). The authority writes through :func:`authority_objects`,
  a queryset of a class built once per model that carries the permission.
* HyperAdmin registers a whole-table declarer read-only unless the
  registration routes its writes through the authority.
* A REST ``ModelViewSet`` over a whole-table declarer is refused at class
  creation for every unsafe method whose ``perform_*`` it did not override.
* ``loaddata`` refuses a fixture that writes a declaring table unless the
  operator passes the explicit bypass (a restore).

For the column-scoped form, instance ``save()`` of a STORED row refuses too
when it would write an owned column: one it changed since the row was read, or
one ``update_fields`` names (``Model._update`` decides, from the same changed
column set it writes). The owner's verb writes the column through its queryset
and then records the new value on any instance it holds with
``Model.record_authority_write``, so a later ``save()`` of that instance does
not read the owner's change as its own. An INSERT stays open: a new row has no
history for the owner to keep.

Otherwise instance ``save()`` / ``delete()`` stay open: they are how a service
writes one row, and the static gate ``tests/test_write_authority_gate.py`` is
where "only the authority calls them" is held.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from types import ModuleType
from typing import TYPE_CHECKING

from hyperdjango.where import BindValue

if TYPE_CHECKING:
    from hyperdjango.query import QuerySet


class WriteAuthorityError(RuntimeError):
    """A generic writer was asked to write a table that has one writer.

    The message names the model, the verb and the authority, so the fix — call
    the authority's verb — is in the error.
    """


@dataclass(frozen=True, slots=True)
class WriteAuthority:
    """The services that own a table's writes, and which columns they own.

    ``services`` are dotted paths (``module.QualName`` for a class, the module
    name for a module). ``columns`` empty means the whole table; otherwise only
    those columns belong to the authority. ``verbs`` pairs an owned column with
    the call that writes it (``("karma", "Member.adjust_karma")``), which every
    refusal of a write to that column names; a column left out is named by
    its authority's services instead.
    """

    services: tuple[str, ...]
    columns: frozenset[str] = frozenset()
    verbs: tuple[tuple[str, str], ...] = ()

    @property
    def whole_table(self) -> bool:
        return not self.columns

    @property
    def label(self) -> str:
        """The authority as a message names it: the short names, joined."""
        return " / ".join(path.rsplit(".", 1)[-1] for path in self.services)

    def admits(self, service: type | ModuleType) -> bool:
        return service_path(service) in self.services

    def writer_of(self, column: str) -> str:
        """How a refusal names the one writer of an owned ``column``."""
        for name, verb in self.verbs:
            if name == column:
                return f"{column} is written by {verb}"
        return f"{column} is written by {self.label}"


def service_path(service: type | ModuleType) -> str:
    """The dotted path a service is declared by."""
    if isinstance(service, ModuleType):
        return service.__name__
    return f"{service.__module__}.{service.__qualname__}"


def _declared_path(value: str | type | ModuleType, where: str) -> str:
    if isinstance(value, (type, ModuleType)):
        return service_path(value)
    if isinstance(value, str):
        parts = value.split(".")
        if len(parts) < 2 or not all(part.isidentifier() for part in parts):
            raise TypeError(
                f"{where} names a service by its dotted path "
                f"('package.module.Service'), got {value!r}"
            )
        return value
    raise TypeError(
        f"{where} names a service (a class, a module or its dotted path), got "
        f"{type(value).__name__}: {value!r}"
    )


def normalize_write_authority(
    value: WriteAuthority
    | str
    | type
    | ModuleType
    | tuple[str | type | ModuleType, ...]
    | None,
    where: str,
) -> WriteAuthority | None:
    """``Meta.write_authority`` as declared, in its one stored shape."""
    if value is None:
        return None
    verbs: tuple[tuple[str, str], ...] = ()
    if isinstance(value, WriteAuthority):
        services = tuple(_declared_path(item, where) for item in value.services)
        columns = frozenset(value.columns)
        verbs = tuple(sorted(value.verbs))
        named = [column for column, _verb in verbs]
        if len(set(named)) != len(named):
            raise TypeError(f"{where} names a column's verb twice: {named!r}")
        stray = sorted(set(named) - columns)
        if stray:
            raise TypeError(f"{where} names verbs for columns it does not own: {stray}")
    elif isinstance(value, tuple):
        services = tuple(_declared_path(item, where) for item in value)
        columns = frozenset()
    else:
        services = (_declared_path(value, where),)
        columns = frozenset()
    if not services:
        raise TypeError(f"{where} names no service")
    if len(set(services)) != len(services):
        raise TypeError(f"{where} names a service twice: {services!r}")
    return WriteAuthority(services=services, columns=columns, verbs=verbs)


def validate_owned_columns(
    authority: WriteAuthority, editable: dict[str, bool], where: str
) -> None:
    """Refuse a column-scoped authority over a column the table does not have,
    or over one a serializer, form or view could still assign.

    ``editable`` maps every column of the table to its ``Field(editable=)``.
    """
    unknown = sorted(authority.columns - editable.keys())
    if unknown:
        raise TypeError(f"{where} owns columns the table does not have: {unknown}")
    assignable = sorted(name for name in authority.columns if editable[name])
    if assignable:
        raise TypeError(
            f"{where} owns {assignable}, so they must be Field(editable=False): "
            f"an owned column no generic writer may assign"
        )


def refuse_generic_write(model: type, verb: str, columns: Iterable[str] | None) -> None:
    """Raise unless a set-based write of ``columns`` leaves the authority's alone.

    Called by the manager's set-based verbs when the model declares an
    authority and the queryset is not the authority's own. ``columns`` is what
    the statement writes; ``None`` for a delete, which removes whole rows.
    """
    authority: WriteAuthority = model._meta.write_authority
    if authority.columns:
        if columns is None:
            return
        touched = sorted(authority.columns.intersection(columns))
        if not touched:
            return
        raise WriteAuthorityError(
            f"{model.__name__}.objects.{verb}() would write {touched}, which "
            f"only {authority.label} writes (Meta.write_authority): "
            + "; ".join(authority.writer_of(name) for name in touched)
        )
    raise WriteAuthorityError(
        f"{model.__name__}.objects.{verb}() refused: {model._meta.table} is "
        f"written only by {authority.label} (Meta.write_authority); call its "
        f"verb, or, inside that service, write through "
        f"authority_objects({model.__name__}, <service>)"
    )


def refuse_owned_save(model: type, pk: BindValue, columns: Iterable[str]) -> None:
    """Raise when a ``save()`` of a stored row would write an owned column.

    ``columns`` is the SET clause the save would write (the columns changed
    since the row was read, or those ``update_fields`` names). The error names
    each touched column's verb, so the fix is in the message.
    """
    authority: WriteAuthority = model._meta.write_authority
    touched = sorted(authority.columns.intersection(columns))
    if not touched:
        return
    raise WriteAuthorityError(
        f"{model.__name__}.save() would write {', '.join(touched)} of stored "
        f"row {pk!r}, which only {authority.label} writes "
        f"(Meta.write_authority): "
        + "; ".join(authority.writer_of(name) for name in touched)
    )


def refuse_bulk_create(model: type, instances: Iterable[object]) -> None:
    """:func:`refuse_generic_write` for ``bulk_create``: the columns it writes
    are the owned ones any instance holds at other than the field default."""
    authority: WriteAuthority = model._meta.write_authority
    if not authority.columns:
        refuse_generic_write(model, "bulk_create", None)
    fields = model.model_fields
    touched = {
        name
        for inst in instances
        for name in authority.columns
        # dynamic-attr: the owned column names are data (the declaration), read off each instance
        if getattr(inst, name) != fields[name].default
    }
    refuse_generic_write(model, "bulk_create", touched)


def authority_objects(model: type, service: type | ModuleType) -> QuerySet:
    """The queryset ``service`` writes ``model`` through.

    Refused when ``model`` declares no authority (its manager already writes)
    or when ``service`` is not one it declares — the handle is a statement of
    who is writing, checked against the declaration.
    """
    meta = model._meta
    authority: WriteAuthority | None = meta.write_authority
    if authority is None:
        raise WriteAuthorityError(
            f"{model.__name__} declares no Meta.write_authority; write through "
            f"{model.__name__}.objects"
        )
    if not authority.admits(service):
        raise WriteAuthorityError(
            f"{service_path(service)} is not {model.__name__}'s write authority "
            f"(Meta.write_authority is {authority.label})"
        )
    return meta.authority_queryset_class(model)


def extend_write_authority(model: type, service: type | ModuleType) -> None:
    """Add ``service`` to the writers ``model``'s table already declares.

    For an opt-in package that writes a core table when it is installed — the
    organization layer writes role groups, grants, audit lines and status
    events — without the core model naming a package it must not depend on.
    Called once, at the package's import; the model must already declare an
    authority (an extension cannot turn an open table into a guarded one
    behind its owner's back). Adding a service already declared is a no-op.

    The authority is the TABLE's, so the extension reaches every class on the
    table: the model that owns it and each proxy and single-table child,
    whichever of them is named and whenever they were defined. Each carries
    its own copy of the declaration (taken when it was built), and a child
    left holding the old one would refuse the extending service's handle.
    """
    authority: WriteAuthority | None = model._meta.write_authority
    if authority is None:
        raise WriteAuthorityError(
            f"{model.__name__} declares no Meta.write_authority to extend"
        )
    path = service_path(service)
    if path in authority.services:
        return
    extended = WriteAuthority(
        services=(*authority.services, path),
        columns=authority.columns,
        verbs=authority.verbs,
    )
    for cls in table_classes(model):
        cls._meta.write_authority = extended


def table_classes(model: type) -> list[type]:
    """Every model class on ``model``'s table: the class that owns the table
    (the furthest concrete ancestor on it) and all of its proxy and
    single-table descendants, ``model`` included."""
    table = model._meta.table
    owner = model
    for base in model.__mro__[1:]:
        # A mixin or a plain class in the MRO carries no metadata of its own.
        meta = base.__dict__.get("_meta")
        if meta is not None and not meta.abstract and meta.table == table:
            owner = base
    found: list[type] = []
    pending = [owner]
    while pending:
        cls = pending.pop()
        if cls in found:
            continue
        found.append(cls)
        pending.extend(
            sub
            for sub in cls.__subclasses__()
            if sub.__dict__.get("_meta") is not None and sub._meta.table == table
        )
    return found


def model_writes(model: type) -> QuerySet:
    """The queryset a model's OWN declared verbs write through.

    An interval ledger's ``open``/``close``/``replace`` are methods of the
    model: when the model declares an authority they are the authority's
    instruments, called only by it, so they write through the authority's
    queryset. Everything else uses :func:`authority_objects`.
    """
    meta = model._meta
    if meta.write_authority is None:
        return model.objects
    return meta.authority_queryset_class(model)


def authority_queryset_class(queryset_class: type) -> type:
    """The class of the queryset an authority writes through: the model's own
    queryset class, with the permission its set-based verbs check."""
    return type(
        f"{queryset_class.__name__}AuthorityWrites",
        (queryset_class,),
        {"_authority_writes": True, "__module__": queryset_class.__module__},
    )
