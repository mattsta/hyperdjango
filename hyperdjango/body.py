"""Request bodies declared by type.

A handler declares the body it accepts by naming a validation-engine model as
the type of one of its parameters::

    class NoteIn(BaseModel):
        title: str = Field(min_length=1)
        body: str = ""


    @app.post("/notes")
    async def create_note(request, note: NoteIn):
        ...

That one annotation is the whole declaration, and every part of the platform
that cares about a body reads it:

* **dispatch** reads the body, validates it into a ``NoteIn`` and passes it as
  ``note`` — on the native server and under ASGI alike, the same way a
  registered service is injected by its type. A body that does not validate
  never reaches the handler: the validation engine's refusal is the unified
  ``400 {"detail", "status", "errors"}`` with the failing fields named.
* **content type** decides how the body is read: a form post
  (``application/x-www-form-urlencoded`` or ``multipart/form-data``) is read as
  its fields, each one's text coerced to the field's type (a mapping
  field's text read as its JSON object; ``model_validate_strings``);
  anything else is read as JSON
  (``model_validate``). Uploaded files stay in ``await request.files()``.
* **OpenAPI** documents the model as the operation's ``requestBody`` — the
  model's own JSON Schema, registered under ``#/components/schemas`` beside the
  serializers' — for each of the three media types it accepts.
* **native pre-validation** (``PRE_VALIDATION``) attaches the checks the Zig
  validator can make without ever disagreeing with Python (see
  ``hyperdjango.native_schema``), so a JSON body that is certainly wrong is
  refused on the worker thread before it competes for the interpreter.

A handler that must answer a refusal itself — an HTML form re-rendered with its
error — reads the body with :func:`read_body` instead and catches
``ValidationErrors``; the parsing is the same.

Unknown keys follow the model's own ``extra`` policy (``ignore`` unless the
model says otherwise), exactly as ``model_validate`` applies it anywhere else.
A form key a scalar field declares must be sent once: two values for one scalar
are refused by name rather than one of them silently kept.

The query string is declared the same way, by a model that subclasses
:class:`QueryParams`::

    class TicketQuery(QueryParams):
        state_id: int | None = Field(
            default=None, ge=1, le=row_id_ceiling(TicketState)
        )
        tag: list[str] = Field(default_factory=list)


    @app.get("/tickets")
    async def tickets(request, q: TicketQuery): ...

It is read from the parsed query string — never from the body, so it may type
a GET — with the form's rule (a scalar sent twice is refused by name, a list
field takes every value, each text coerced by ``model_validate_strings``; an
empty value for a number is absent, so its default applies) — and, unlike a
body, a parameter it does not declare is refused by name: ``QueryParams``
forbids extras for every subclass, because a misspelled filter dropped in
silence answers like a filter that matched everything. A refusal is the
same unified 400 a refused body is; OpenAPI documents each field as a
``parameters`` entry ``in: query``; :func:`read_query` is the same reader for
a handler that answers its own refusal. A handler declares at most one query
model and at most one body model. The query string's size is already bounded
where it is parsed (``DATA_UPLOAD_MAX_NUMBER_FIELDS``, the server's request-line
limit); a field that names a row bounds itself with
``le=row_id_ceiling(Model)`` (``hyperdjango.models``) — the range the table's
key column holds, 2**31 - 1 for the default SERIAL — so an oversized number is
a 400, not a database "out of range" error.
"""

from __future__ import annotations

import annotationlib
import inspect
import types
import typing
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Annotated, Final, TypeForm

from hyperdjango.request import Request
from hyperdjango.router import Route
from hyperdjango.standalone_middleware import CSRF_FORM_FIELD
from hyperdjango.validation.core import BaseModel, ValidationError, ValidationErrors
from hyperdjango.validation.core.fields import FieldInfo

# The metaclass of a plain validation-engine model. An ORM model is a
# validation-engine model too, but under its own metaclass (a subclass of this
# one): a parameter typed as a table row is not a request body.
_BODY_MODEL_META = type(BaseModel)

# The containers a form carries as a repeated key: a field of one of these
# takes every value sent under its name.
_REPEATED_ORIGINS: frozenset[type] = frozenset({list, tuple, set, frozenset})

# Methods whose requests carry no body a handler may declare.
_BODYLESS_METHODS: frozenset[str] = frozenset({"GET", "HEAD"})

# Parameter names a handler's annotations carry that are never a body.
_NOT_A_BODY: frozenset[str] = frozenset({"request", "return"})

#: The most unknown query parameters one refusal names: the names are echoed
#: out of the request, so a client sending a thousand junk parameters is not
#: handed a thousand-line error body it wrote itself.
MAX_REPORTED_UNKNOWN_PARAMS: Final = 5

#: The longest parameter name (or other caller text) quoted back in a
#: refusal: the message is the caller's own text, so a big value must not buy
#: a big reply.
MAX_ECHOED_PARAM_LENGTH: Final = 64

_FORM_MEDIA_TYPES: tuple[str, str] = (
    "application/x-www-form-urlencoded",
    "multipart/form-data",
)


def is_form_content_type(content_type: str) -> bool:
    """Whether a body of this Content-Type is read as form fields, not JSON.

    The test ``Request.form()`` makes to decide it has form fields to parse, so
    a body is read as a form exactly when there is a form to read. The native
    server's pre-validation skips the same bodies (``isFormContentType`` in
    ``zig/src/server.zig``): it checks JSON, and these are not JSON.
    """
    return _FORM_MEDIA_TYPES[0] in content_type or _FORM_MEDIA_TYPES[1] in content_type


class QueryParams(BaseModel):
    """The base of a model that declares a request's QUERY STRING.

    A handler parameter typed as a subclass is read from the parsed query
    string and validated before the handler runs — never from the body — so
    it may type a GET. See the module docstring.

    A parameter the model does not declare is refused — a 400 naming it —
    for every subclass, here, once: a dropped FILTER is not a no-op.
    ``/api/dead-letters?queue=emails`` answered every queue's dead letters
    and ``?statuss=open`` listed every incident, each reading exactly like a
    filter that matched everything. Every parameter a route reads —
    ``format``, ``cursor``, ``limit`` included — is a declared field of its
    model; nothing is passed through by name. A subclass does not set
    ``model_config`` (``tests/test_query_params_refuse_unknown.py``).
    """

    model_config = {"extra": "forbid"}


def is_body_model(annotation: TypeForm[object]) -> bool:
    """Whether ``annotation`` declares a request body: a validation-engine
    model that is not a :class:`QueryParams`."""
    return (
        isinstance(annotation, type)
        and type(annotation) is _BODY_MODEL_META
        and annotation is not BaseModel
        and not issubclass(annotation, QueryParams)
    )


def is_query_model(annotation: TypeForm[object]) -> bool:
    """Whether ``annotation`` declares a request's query: a :class:`QueryParams`
    subclass."""
    return (
        isinstance(annotation, type)
        and type(annotation) is _BODY_MODEL_META
        and issubclass(annotation, QueryParams)
        and annotation is not QueryParams
    )


@dataclass(frozen=True, slots=True)
class FormShape:
    """How a model reads a form: which keys it declares, which take many values."""

    declared: frozenset[str]
    repeated: frozenset[str]


@dataclass(frozen=True, slots=True)
class BodyParameter:
    """A handler parameter that receives the validated request body."""

    name: str
    model: type[BaseModel]
    form: FormShape


@dataclass(frozen=True, slots=True)
class QueryParameter:
    """A handler parameter that receives the validated query string."""

    name: str
    model: type[QueryParams]
    form: FormShape


def _strip_optional(annotation: TypeForm[object]) -> TypeForm[object]:
    """``X`` for ``X``, ``X | None``, ``Optional[X]`` and ``Annotated[X, ...]``."""
    origin = typing.get_origin(annotation)
    if origin is Annotated:
        return _strip_optional(typing.get_args(annotation)[0])
    if origin in (typing.Union, types.UnionType):
        members = [a for a in typing.get_args(annotation) if a is not type(None)]
        if len(members) == 1:
            return _strip_optional(members[0])
    return annotation


def form_shape(model: type[BaseModel]) -> FormShape:
    """The keys ``model`` declares in a form, and those that repeat."""
    declared: set[str] = set()
    repeated: set[str] = set()
    for name, data in model.__dhi_fields__.items():
        keys = {name}
        for constraint in data["constraints"]:
            if isinstance(constraint, FieldInfo):
                if constraint.alias is not None:
                    keys.add(constraint.alias)
                if constraint.validation_alias is not None:
                    keys.add(constraint.validation_alias)
        declared |= keys
        if typing.get_origin(_strip_optional(data["annotation"])) in _REPEATED_ORIGINS:
            repeated |= keys
    return FormShape(declared=frozenset(declared), repeated=frozenset(repeated))


def _handler_hints(handler: object) -> dict[str, object]:
    """A route handler's parameter annotations, evaluated.

    A name that does not resolve — an annotation naming what does not exist —
    is left as its forward reference rather than failing the whole route: it
    cannot be a body model, and the handler's other parameters still are
    whatever they name.
    """
    function = inspect.unwrap(handler)
    if not (inspect.isfunction(function) or inspect.ismethod(function)):
        return {}
    try:
        return typing.get_type_hints(function)
    except NameError:
        return annotationlib.get_annotations(
            function, format=annotationlib.Format.FORWARDREF
        )


def resolve_body_parameter(
    handler: object, method: str, path_params: Sequence[str], where: str
) -> BodyParameter | None:
    """The parameter of ``handler`` that declares a request body, if any.

    Raises:
        TypeError: the handler declares two bodies, names a path parameter as
            one, or declares one on a method whose requests carry no body.
            Each is a declaration that cannot mean anything, refused where it
            is read rather than left to fail on a request.
    """
    found: list[tuple[str, type[BaseModel]]] = [
        (name, annotation)
        for name, annotation in _handler_hints(handler).items()
        if name not in _NOT_A_BODY and is_body_model(annotation)
    ]
    if not found:
        return None
    if len(found) > 1:
        names = ", ".join(name for name, _ in found)
        raise TypeError(
            f"{where}: the handler declares more than one request body ({names}); "
            "a request has one body — declare one model that holds every field"
        )
    name, model = found[0]
    if name in path_params:
        raise TypeError(
            f"{where}: {name!r} is a path parameter and cannot also be the request body"
        )
    if method in _BODYLESS_METHODS:
        raise TypeError(
            f"{where}: a {method} request carries no body, so {name}: "
            f"{model.__name__} cannot be read — to read the query string, "
            "declare the model as a subclass of hyperdjango.body.QueryParams"
        )
    return BodyParameter(name=name, model=model, form=form_shape(model))


def resolve_query_parameter(
    handler: object, path_params: Sequence[str], where: str
) -> QueryParameter | None:
    """The parameter of ``handler`` that declares the request's query, if any.

    Raises:
        TypeError: the handler declares two query models, or names a path
            parameter as one — declarations that cannot mean anything, refused
            where they are read rather than left to fail on a request.
    """
    found: list[tuple[str, type[QueryParams]]] = [
        (name, annotation)
        for name, annotation in _handler_hints(handler).items()
        if name not in _NOT_A_BODY and is_query_model(annotation)
    ]
    if not found:
        return None
    if len(found) > 1:
        names = ", ".join(name for name, _ in found)
        raise TypeError(
            f"{where}: the handler declares more than one query model ({names}); "
            "a request has one query string — declare one model that holds "
            "every parameter"
        )
    name, model = found[0]
    if name in path_params:
        raise TypeError(
            f"{where}: {name!r} is a path parameter and cannot also be the query"
        )
    return QueryParameter(name=name, model=model, form=form_shape(model))


def check_path_parameter_types(route: Route) -> None:
    """Refuse a route whose handler types a path parameter the pattern
    captures as text: ``{peer_id}`` delivers a ``str``, so a handler taking
    ``peer_id: int`` would compare or look up text — every request a 400 or
    a 500 instead of the route it meant. The pattern states the type
    (``{peer_id:int}``); refused where it is read, at boot, naming the fix.

    Raises:
        TypeError: a path parameter captured untyped whose handler annotation
            is a type other than ``str``.
    """
    hints = _handler_hints(route.handler)
    for name, converter in zip(route.param_names, route.param_converters, strict=True):
        annotation = _strip_optional(hints.get(name, str))
        if is_body_model(annotation) or is_query_model(annotation):
            # A path parameter declared as the body or the query:
            # resolve_body_parameter / resolve_query_parameter refuse that by
            # name.
            continue
        if converter is str and isinstance(annotation, type) and annotation is not str:
            raise TypeError(
                f"{route.method} {route.pattern}: the handler takes {name}: "
                f"{annotation.__name__} but the pattern captures it as text — "
                f"declare {{{name}:{annotation.__name__}}}"
            )


def body_parameter(route: Route) -> BodyParameter | None:
    """The request body ``route``'s handler declares, resolved once per route.

    Resolved on first use rather than when the route is built, because a
    handler's annotations are evaluated lazily and may name a model defined
    after the route. The application resolves every route it has when it
    starts serving (``HyperApp._prepare_for_service``), so a declaration that
    cannot mean anything stops the boot; a route added later is resolved by
    its first request.
    """
    if not route.body_resolved:
        route.body = resolve_body_parameter(
            route.handler,
            route.method,
            route.param_names,
            f"{route.method} {route.pattern}",
        )
        route.body_resolved = True
    return route.body


def query_parameter(route: Route) -> QueryParameter | None:
    """The query model ``route``'s handler declares, resolved once per route —
    on first use, for the reason :func:`body_parameter` gives."""
    if not route.query_resolved:
        route.query = resolve_query_parameter(
            route.handler, route.param_names, f"{route.method} {route.pattern}"
        )
        route.query_resolved = True
    return route.query


@dataclass(frozen=True, slots=True)
class FormFields:
    """A parsed form sorted for a reader: the values it takes, and the keys it
    refuses because a scalar was sent more than once."""

    fields: dict[str, str | list[str]]
    refused: tuple[ValidationError, ...]


def split_form_fields(form: dict[str, list[str]], shape: FormShape) -> FormFields:
    """A parsed form sorted by ``shape`` — the one rule every form reader uses.

    A repeated field takes every value sent; a scalar field must be sent once,
    and one sent more than once is refused by name rather than one of its
    values silently kept; a key the shape does not declare is handed on for
    the reader to decide. The CSRF token is transport, not content, and is
    dropped unless the shape declares a field of that name.
    """
    fields: dict[str, str | list[str]] = {}
    refused: list[ValidationError] = []
    for key, values in form.items():
        if key in shape.repeated:
            fields[key] = values
        elif key in shape.declared:
            if len(values) == 1:
                fields[key] = values[0]
            else:
                refused.append(
                    ValidationError(key, f"Expected one value, got {len(values)}")
                )
        elif key == CSRF_FORM_FIELD:
            continue
        else:
            fields[key] = values[0] if len(values) == 1 else values
    return FormFields(fields=fields, refused=tuple(refused))


def _form_fields(
    form: dict[str, list[str]], shape: FormShape
) -> dict[str, str | list[str]]:
    """A parsed form as the mapping ``model_validate_strings`` reads; a key the
    model does not declare is left to the model's ``extra`` policy."""
    split = split_form_fields(form, shape)
    if split.refused:
        # bounded: DATA_UPLOAD_MAX_NUMBER_FIELDS, enforced by request.form() —
        # at most one refusal per form key
        raise ValidationErrors(list(split.refused))
    return split.fields


async def _read(request: Request, model: type[BaseModel], shape: FormShape):
    if is_form_content_type(request.content_type):
        form = await request.form()
        return model.model_validate_strings(_form_fields(form, shape))
    return model.model_validate(await request.json())


async def read_body[M: "BaseModel"](request: Request, model: type[M]) -> M:
    """The request body, read by its content type and validated into ``model``.

    For a handler that answers a refusal itself — an HTML form re-rendered
    with the error beside the field. Otherwise declare the body as a typed
    parameter, which reads it the same way before the handler runs.

    Raises:
        ValidationErrors / ValidationError: the body does not satisfy
            ``model``; uncaught, the unified 400 naming each failing field.
        HTTPException: 400 for a JSON body that does not parse, or a form
            over the field limits.
    """
    return await _read(request, model, form_shape(model))


async def read_body_parameter(request: Request, param: BodyParameter) -> BaseModel:
    """The value dispatch passes as ``param`` — :func:`read_body` with the
    form shape worked out once, when the route was resolved."""
    return await _read(request, param.model, param.form)


def refuse_unknown_query(query: dict[str, list[str]], shape: FormShape) -> None:
    """Refuse every query parameter ``shape`` does not declare: a 400
    naming (at most :data:`MAX_REPORTED_UNKNOWN_PARAMS` of) them, each
    message listing the parameters the route does read.

    The refusal :class:`QueryParams`' ``extra = "forbid"`` makes, said the way
    that helps the caller: the engine would name every unknown key, and the
    names are the caller's own text, so the reply is bounded here instead.
    """
    unknown = sorted(set(query) - shape.declared - {CSRF_FORM_FIELD})
    if not unknown:
        return
    reads = ", ".join(sorted(shape.declared)) or "nothing"
    refused = [
        ValidationError(
            name[:MAX_ECHOED_PARAM_LENGTH],
            f"is not a query parameter of this route (it reads: {reads})",
        )
        for name in unknown[:MAX_REPORTED_UNKNOWN_PARAMS]
    ]
    if len(unknown) > MAX_REPORTED_UNKNOWN_PARAMS:
        refused.append(
            ValidationError(
                "query",
                f"{len(unknown) - MAX_REPORTED_UNKNOWN_PARAMS} more unknown "
                f"parameter(s), not named",
            )
        )
    raise ValidationErrors(refused)


def _read_query[M: "QueryParams"](
    request: Request, model: type[M], shape: FormShape
) -> M:
    # query_params is bounded where it is parsed (DATA_UPLOAD_MAX_NUMBER_FIELDS
    # goes into the parser) and refuses text that is not UTF-8 with a 400.
    refuse_unknown_query(request.query_params, shape)
    return model.model_validate_strings(_form_fields(request.query_params, shape))


def read_query[M: "QueryParams"](request: Request, model: type[M]) -> M:
    """The request's query string, validated into ``model``.

    For a handler that answers a refusal itself — one that audits a refused
    request, or re-renders a page. Otherwise declare the query as a typed
    parameter, which reads it the same way before the handler runs.

    Raises:
        ValidationErrors / ValidationError: the query does not satisfy
            ``model``; uncaught, the unified 400 naming each failing field.
        HTTPException: 400 for a query string that is not UTF-8 or carries
            more fields than ``DATA_UPLOAD_MAX_NUMBER_FIELDS``.
    """
    return _read_query(request, model, form_shape(model))


def read_query_parameter(request: Request, param: QueryParameter) -> QueryParams:
    """The value dispatch passes as ``param`` — :func:`read_query` with the
    shape worked out once, when the route was resolved."""
    return _read_query(request, param.model, param.form)
