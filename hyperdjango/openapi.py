"""
OpenAPI 3.1 schema generation with Serializer integration.

Auto-generates OpenAPI 3.1 spec from HyperApp routes, Serializer definitions,
and Model metadata. Serves Swagger UI for interactive API documentation.

Usage:
    from hyperdjango.openapi import mount_docs

    mount_docs(app)
    # GET /docs      → Swagger UI
    # GET /openapi.json → OpenAPI 3.1 spec

    # Or generate spec programmatically:
    from hyperdjango.openapi import generate_openapi
    spec = generate_openapi(app)
"""

import dataclasses
import enum
import inspect
import re
from dataclasses import dataclass
from typing import Annotated, TypeForm, Union, get_args, get_origin, get_type_hints

from hyperdjango.body import QueryParams, body_parameter, query_parameter
from hyperdjango.conf import WRITE_METHODS
from hyperdjango.exceptions import ERROR_STATUSES
from hyperdjango.native import fast_json_dumps, html_escape
from hyperdjango.response import Response
from hyperdjango.router import Route
from hyperdjango.serializers import Serializer, SerializerFieldInfo


@dataclass(slots=True)
class OpenAPISpecCache:
    """Pre-serialized OpenAPI spec bytes for one `mount_docs` instance.

    The spec is static per-process (routes + serializers + type hints
    never change at runtime), so `mount_docs` builds and stores the
    final JSON bytes on first request. The cached_bytes field is None
    until the first `GET /openapi.json` call, after which subsequent
    requests return the cached payload directly via Response(body=...).

    Owned by HyperApp._openapi_caches (one entry per mount_docs call).
    """

    title: str | None
    version: str
    description: str
    cached_bytes: bytes | None = None

    def invalidate(self) -> None:
        """Drop the cached payload so the next request rebuilds it."""
        self.cached_bytes = None


def invalidate_openapi_cache(app) -> None:
    """Reset all mount_docs() JSON caches for the given app.

    Useful in tests that `mount_docs()` before adding more routes and
    want to verify the added routes show up in the spec. Also useful
    if you reload routes via `hot_reload.py` at runtime.
    """
    for cache in app._openapi_caches:
        cache.invalidate()


# Return annotations that describe the HTTP envelope rather than the JSON body.
# Response is itself a dataclass, so without this it would be documented as an
# object with `body` / `status` / `headers` properties.
_OPAQUE_RETURN_TYPES = frozenset({Response})

# ── Python type → OpenAPI type mapping ──────────────────────────────────────

_TYPE_MAP: frozendict[type, dict[str, str]] = frozendict(
    {
        str: {"type": "string"},
        int: {"type": "integer"},
        float: {"type": "number", "format": "double"},
        bool: {"type": "boolean"},
    }
)

# Additional type mappings for common Python types
_TYPE_NAME_MAP: frozendict[str, dict[str, str]] = frozendict(
    {
        "str": {"type": "string"},
        "int": {"type": "integer"},
        "float": {"type": "number", "format": "double"},
        "bool": {"type": "boolean"},
        "datetime": {"type": "string", "format": "date-time"},
        "date": {"type": "string", "format": "date"},
        "time": {"type": "string", "format": "time"},
        "Decimal": {"type": "string", "format": "decimal"},
        "UUID": {"type": "string", "format": "uuid"},
        "bytes": {"type": "string", "format": "binary"},
        "dict": {"type": "object"},
        "frozendict": {"type": "object"},
        "list": {"type": "array"},
    }
)


# OpenAPI 3.1 is JSON Schema, so "may be absent/null" is the `null` type joined
# into the type keyword — not 3.0's `nullable` extension keyword.
_NULL_TYPE = "null"

# Container origins that map to a homogeneous JSON array.
_SEQUENCE_ORIGINS = frozenset({list, set, frozenset})


@dataclass(frozen=True, slots=True)
class TypeSchema:
    """A resolved annotation: its OpenAPI schema and whether it admits None.

    ``optional`` is what decides membership of an object's ``required`` list —
    an ``int | None`` field is documented as nullable AND dropped from
    ``required``, which a bare schema dict has nowhere to record.
    """

    schema: dict[str, object]
    optional: bool


def _with_null(schema: dict[str, object]) -> dict[str, object]:
    """Widen a schema so it also accepts JSON null (OpenAPI 3.1 / JSON Schema)."""
    declared = schema.get("type")
    if declared is None:
        # A $ref or a composed schema carries no type keyword to widen; the
        # 3.1 spelling for "this or null" is a union of the two.
        return {"anyOf": [schema, {"type": _NULL_TYPE}]}
    if isinstance(declared, list):
        if _NULL_TYPE not in declared:
            schema["type"] = [*declared, _NULL_TYPE]
        return schema
    schema["type"] = [declared, _NULL_TYPE]
    return schema


def _enum_member_schema(members: list[object]) -> dict[str, object]:
    """Type keyword for an enum's member values, when they agree on one."""
    member_types = {type(m) for m in members}
    if len(member_types) == 1:
        mapped = _TYPE_MAP.get(next(iter(member_types)))
        if mapped is not None:
            return dict(mapped)
    return {}


def _resolve_type_schema(
    field_type: TypeForm[object],
    schemas: dict[str, dict[str, object]] | None = None,
    mode: str = "output",
    _referenced: set[str] | None = None,
) -> TypeSchema:
    """Map a Python annotation to an OpenAPI schema.

    Handles the annotation forms our models and handlers actually use:
    ``Annotated[T, ...]`` (unwrapped), ``T | None`` / ``Optional[T]`` /
    ``Union[...]`` (nullable, and dropped from ``required``), ``list[T]`` /
    ``set[T]`` / ``tuple[...]`` (a real ``items``), ``dict[K, V]``
    (``additionalProperties``), ``enum.Enum`` subclasses (member values plus
    their shared type), nested ``Serializer`` subclasses (a ``$ref`` to a
    mode-scoped component) and dataclasses (an object component).

    An annotation we cannot describe yields ``{}`` — the JSON Schema for "any
    value". Claiming ``{"type": "string"}`` for it, as an earlier mapping did,
    documents a lie that client generators then enforce.
    """
    origin = get_origin(field_type)

    if origin is Annotated:
        # The metadata arms are validation hints for other layers, not shape.
        return _resolve_type_schema(get_args(field_type)[0], schemas, mode, _referenced)

    if origin is Union:
        args = get_args(field_type)
        optional = type(None) in args
        arms = [a for a in args if a is not type(None)]
        if not arms:
            return TypeSchema(schema={"type": _NULL_TYPE}, optional=True)
        if len(arms) == 1:
            inner = _resolve_type_schema(arms[0], schemas, mode, _referenced)
            schema = _with_null(inner.schema) if optional else inner.schema
            return TypeSchema(schema=schema, optional=optional)
        variants = [
            _resolve_type_schema(a, schemas, mode, _referenced).schema for a in arms
        ]
        if optional:
            variants.append({"type": _NULL_TYPE})
        return TypeSchema(schema={"anyOf": variants}, optional=optional)

    if origin in _SEQUENCE_ORIGINS:
        args = get_args(field_type)
        schema: dict[str, object] = {"type": "array"}
        if args:
            schema["items"] = _resolve_type_schema(
                args[0], schemas, mode, _referenced
            ).schema
        if origin is not list:
            schema["uniqueItems"] = True
        return TypeSchema(schema=schema, optional=False)

    if origin is tuple:
        args = get_args(field_type)
        if len(args) == 2 and args[1] is Ellipsis:
            return TypeSchema(
                schema={
                    "type": "array",
                    "items": _resolve_type_schema(
                        args[0], schemas, mode, _referenced
                    ).schema,
                },
                optional=False,
            )
        prefix = [
            _resolve_type_schema(a, schemas, mode, _referenced).schema for a in args
        ]
        return TypeSchema(
            schema={
                "type": "array",
                "prefixItems": prefix,
                "minItems": len(prefix),
                "maxItems": len(prefix),
            },
            optional=False,
        )

    if origin is dict or origin is frozendict:
        args = get_args(field_type)
        schema = {"type": "object"}
        if len(args) == 2:
            schema["additionalProperties"] = _resolve_type_schema(
                args[1], schemas, mode, _referenced
            ).schema
        return TypeSchema(schema=schema, optional=False)

    if isinstance(field_type, type):
        if issubclass(field_type, enum.Enum):
            members = [member.value for member in field_type]
            schema = _enum_member_schema(members)
            schema["enum"] = members
            return TypeSchema(schema=schema, optional=False)

        if issubclass(field_type, Serializer) and field_type is not Serializer:
            return TypeSchema(
                schema=_nested_serializer_schema(
                    field_type, mode, schemas, _referenced
                ),
                optional=False,
            )

        if dataclasses.is_dataclass(field_type):
            return TypeSchema(
                schema=_dataclass_schema(field_type, schemas, mode, _referenced),
                optional=False,
            )

    if field_type in _TYPE_MAP:
        return TypeSchema(schema=dict(_TYPE_MAP[field_type]), optional=False)

    if isinstance(field_type, type):
        mapped = _TYPE_NAME_MAP.get(field_type.__name__)
        if mapped is not None:
            return TypeSchema(schema=dict(mapped), optional=False)

    return TypeSchema(schema={}, optional=False)


def _python_type_to_schema(field_type: type) -> dict[str, object]:
    """Convert a Python type to a standalone OpenAPI schema dict.

    Convenience wrapper over :func:`_resolve_type_schema` for callers with no
    component registry to contribute to; nested serializers and dataclasses are
    inlined rather than referenced.
    """
    return _resolve_type_schema(field_type).schema


def _dataclass_schema(
    dc_type: type,
    schemas: dict[str, dict[str, object]] | None,
    mode: str,
    _referenced: set[str] | None,
) -> dict[str, object]:
    """Describe a dataclass as an object component (or inline it, registry-free)."""
    properties: dict[str, object] = {}
    required: list[str] = []
    try:
        hints = get_type_hints(dc_type)
    # blind-except: best-effort introspection; a dataclass with unresolvable
    # forward references falls back to its raw (possibly string) annotations
    # instead of aborting the OpenAPI document build.
    except Exception:
        hints = {}
    for dc_field in dataclasses.fields(dc_type):
        resolved = _resolve_type_schema(
            hints.get(dc_field.name, dc_field.type), schemas, mode, _referenced
        )
        properties[dc_field.name] = resolved.schema
        has_default = (
            dc_field.default is not dataclasses.MISSING
            or dc_field.default_factory is not dataclasses.MISSING
        )
        if not resolved.optional and not has_default:
            required.append(dc_field.name)

    schema: dict[str, object] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    if schemas is None:
        return schema
    name = _component_name(dc_type, "")
    schemas[name] = schema
    if _referenced is not None:
        _referenced.add(name)
    return {"$ref": f"#/components/schemas/{name}"}


def _nested_serializer_schema(
    serializer_class: type,
    mode: str,
    schemas: dict[str, dict[str, object]] | None,
    _referenced: set[str] | None,
) -> dict[str, object]:
    """Register a nested serializer as a mode-scoped component and ``$ref`` it.

    A placeholder is inserted BEFORE recursing so a cycle (A→B→A) or a
    self-reference terminates against an already-present name. With no registry
    to register into, the schema is inlined — a ``$ref`` into nothing would
    dangle.
    """
    mode_suffix = "Input" if mode == "input" else "Output"
    if schemas is None:
        return serializer_to_schema(serializer_class, mode=mode)
    nested_name = _component_name(serializer_class, mode_suffix)
    if nested_name not in schemas:
        schemas[nested_name] = {}  # placeholder reserves the slot
        schemas[nested_name] = serializer_to_schema(
            serializer_class, mode=mode, schemas=schemas, _referenced=_referenced
        )
    if _referenced is not None:
        # Record that this name is reachable via a $ref so the call that
        # registered it knows to keep a real schema there.
        _referenced.add(nested_name)
    return {"$ref": f"#/components/schemas/{nested_name}"}


# Which class owns each bare component name. See _component_name.
_component_owners: dict[str, type] = {}


def _component_name(cls: type, suffix: str) -> str:
    """Component name for a serializer or dataclass, unique across modules.

    Two identically-named classes in different modules both want
    ``<Name><Mode>``. Under a bare-name scheme the first registration wins and
    the second class's ``$ref`` silently resolves to the FIRST one's shape — a
    document that describes the wrong model with no error anywhere.

    The first class to claim a bare name keeps it; any other class of that name
    is qualified with its module path (dots are legal in component keys), so
    every ``$ref`` names exactly one class. ``dict.setdefault`` is a single
    atomic operation, so two threads racing for the same bare name cannot both
    believe they won it.
    """
    base = cls.__name__
    owner = _component_owners.setdefault(base, cls)
    if owner is cls:
        return f"{base}{suffix}"
    return f"{cls.__module__}.{base}{suffix}"


# ── Serializer → Schema conversion ─────────────────────────────────────────


def serializer_to_schema(
    serializer_class,
    mode: str = "output",
    schemas: dict[str, dict[str, object]] | None = None,
    _referenced: set[str] | None = None,
) -> dict[str, object]:
    """Convert a Serializer class to an OpenAPI schema.

    Args:
        serializer_class: A Serializer subclass with _serializer_fields.
        mode: "output" (response, excludes write_only) or "input" (request, excludes read_only).
        schemas: Component schemas dict for $ref deduplication.
        _referenced: Internal accumulator of component names emitted as a
            `$ref` target during this recursion subtree. Used to detect
            self-referential / cyclic serializers — callers never pass it.

    Returns:
        OpenAPI schema dict. For a non-recursive serializer this is the
        inline `{"type": "object", "properties": {...}}` schema. For a
        self-referential / cyclic serializer the real schema is stored in
        `schemas[<Name>]` and a `{"$ref": "#/components/schemas/<Name>"}`
        is returned so the reference resolves to a stable component.
    """
    if not hasattr(serializer_class, "_serializer_fields"):
        return {"type": "object"}

    # Recursion guard for recursive / self-referential serializers.
    # A self-referential serializer (e.g. NodeSerializer with a `child:
    # NodeSerializer` field) or a cycle (A→B→A) would recurse forever
    # without a placeholder pre-inserted into `schemas`. We register THIS
    # serializer's own name in `schemas` up front so that any nested field
    # pointing back at it resolves to `#/components/schemas/<Name>` instead
    # of recursing. If our own name ends up referenced as a $ref target
    # anywhere in the subtree we return a root $ref so the real schema
    # lives at a stable component address (never an empty placeholder).
    if _referenced is None:
        _referenced = set()
    # Component names are mode-scoped ("{Name}Input" / "{Name}Output"). An
    # input-mode schema and an output-mode schema of the same serializer are
    # DIFFERENT shapes (read_only vs write_only fields, required lists), so
    # nested $refs must resolve to a mode-matching component. Keying nested
    # components by bare class name let an input schema $ref an output-shaped
    # component (read-only fields shown writable, write-only omitted).
    mode_suffix = "Input" if mode == "input" else "Output"
    self_name = _component_name(serializer_class, mode_suffix)
    self_registered = False
    if schemas is not None and self_name not in schemas:
        schemas[self_name] = {}  # placeholder reserves the slot
        self_registered = True

    properties: dict[str, dict[str, object]] = {}
    required: list[str] = []

    for field_name, field_info in serializer_class._serializer_fields.items():
        if not isinstance(field_info, SerializerFieldInfo):
            continue

        # Skip based on mode
        if mode == "output" and field_info.write_only:
            continue
        if mode == "input" and field_info.read_only:
            continue

        resolved = _resolve_type_schema(
            field_info.field_type, schemas, mode, _referenced
        )
        prop = resolved.schema
        # `allow_null` states nullability the annotation does not — a field
        # typed `str` whose column is NULLable, or one a write path may clear.
        if field_info.allow_null and not resolved.optional:
            prop = _with_null(prop)

        # Apply constraints from SerializerFieldInfo
        if field_info.min_length is not None:
            prop["minLength"] = field_info.min_length
        if field_info.max_length is not None:
            prop["maxLength"] = field_info.max_length
        if field_info.min_value is not None:
            prop["minimum"] = field_info.min_value
        if field_info.max_value is not None:
            prop["maximum"] = field_info.max_value
        if field_info.choices is not None:
            prop["enum"] = field_info.choices
        if field_info.label:
            prop["title"] = field_info.label
        if field_info.help_text:
            prop["description"] = field_info.help_text
        if field_info.default is not None and mode == "input":
            prop["default"] = field_info.default

        properties[field_name] = prop

        # Required fields (input mode only). A field whose annotation admits
        # None, or that declares allow_null, is documented as nullable and is
        # NOT required — the caller may legitimately send nothing for it.
        if (
            mode == "input"
            and field_info.required
            and field_info.default is None
            and not resolved.optional
            and not field_info.allow_null
        ):
            required.append(field_name)

    schema: dict[str, object] = {
        "type": "object",
        "properties": properties,
    }
    if required:
        schema["required"] = required

    if self_registered:
        if self_name in _referenced:
            # This serializer is self-referential / part of a cycle: some
            # nested $ref points back at `self_name`. Store the real schema
            # at the reserved slot and return a root $ref so the caller's
            # stored value (and every nested $ref) resolves to it.
            schemas[self_name] = schema
            return {"$ref": f"#/components/schemas/{self_name}"}
        # Non-recursive: nothing referenced our reserved slot. Drop the
        # stale placeholder and return the inline schema unchanged so
        # existing (non-recursive) callers see identical output.
        del schemas[self_name]

    return schema


# ── Spec generation ─────────────────────────────────────────────────────────


def generate_openapi(
    app,
    title: str | None = None,
    version: str = "1.0.0",
    description: str = "",
) -> dict[str, object]:
    """Generate an OpenAPI 3.1 spec from a HyperApp.

    Inspects all registered routes and their handlers for:
    - Path parameters (from URL patterns)
    - Request body schemas (a validation model typed as a handler parameter,
      or a Serializer bound with @api_input)
    - Response schemas (from return type hints or Serializer usage)
    - Docstrings for summaries and descriptions

    Args:
        app: HyperApp instance with registered routes.
        title: API title (defaults to app.title).
        version: API version string.
        description: API description.

    Returns:
        OpenAPI 3.1 spec as a dict (JSON-serializable).
    """
    schemas: dict[str, dict[str, object]] = {}

    spec: dict[str, object] = {
        "openapi": "3.1.0",
        "info": {
            "title": title or app.title,
            "version": version,
            "description": description,
        },
        "paths": {},
        "components": {"schemas": schemas},
    }

    # Group routes by path
    ctx = _spec_context(app)
    path_map: dict[str, dict[str, object]] = {}
    # Each guarded operation and its requirement names, for its own security.
    guarded: list[tuple[dict[str, object], tuple[str, ...]]] = []
    for route in app.router.routes():
        # A declared HTML surface (the admin panel, a server-rendered section)
        # answers pages and HTML error bodies. Documenting it as JSON
        # operations describes the opposite of what it does.
        if app.is_html_surface(route.pattern):
            continue
        openapi_path = _convert_path(route.pattern)
        if openapi_path not in path_map:
            path_map[openapi_path] = {}

        method = route.method.lower()
        operation = _build_operation(route, schemas, ctx)
        path_map[openapi_path][method] = operation
        guard_names = _guard_requirement_names(route.handler)
        if guard_names:
            guarded.append((operation, guard_names))

    spec["paths"] = path_map

    # Add security schemes if auth middleware is configured
    security_schemes = _detect_security_schemes(app)
    if security_schemes:
        spec["components"]["securitySchemes"] = security_schemes
        # Emit a top-level `security` requirement referencing the declared
        # schemes. Without this, OpenAPI treats securitySchemes as merely
        # *available* and marks EVERY operation public — generated docs and
        # clients would then omit auth on all endpoints. Routes carry no
        # per-operation auth metadata here, so we apply a sensible global
        # default: each scheme is a separate requirement object, i.e. any one
        # of the detected schemes (session OR API key) satisfies the
        # requirement (OpenAPI 3.x OR-of-requirements semantics).
        spec["security"] = [{name: []} for name in security_schemes]
        for operation, names in guarded:
            security = _operation_security(names, security_schemes)
            if security is not None:
                operation["security"] = security

    return spec


#: The requirement a scoped route's guard carries (``Require.org_scope``),
#: named ``org_scope:<scope>``; and the one a sessions-only route carries.
_SCOPE_REQUIREMENT_PREFIX = "org_scope:"
_SESSION_REQUIREMENT = "session"


def _guard_requirement_names(handler) -> tuple[str, ...]:
    """The requirement names of the ``@guard`` on ``handler``'s wrapper
    chain (empty: unguarded), walked as :func:`_is_guarded` walks it."""
    seen: set[int] = set()
    current = handler
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        fn_dict = current.__dict__
        spec = fn_dict.get("_guard_spec")
        if spec is not None:
            return spec.requirement_names
        current = fn_dict.get("__wrapped__")
    return ()


def _operation_security(
    names: tuple[str, ...], schemes: dict[str, dict[str, str]]
) -> list[dict[str, list[str]]] | None:
    """One guarded operation's ``security``, from its guard: a sessions-only
    route (``Require.session()``) is the session scheme alone; a route whose
    guard grants API keys by scope (``Require.org_scope``) is a session OR
    an API key holding every scope it names -- the scopes listed on the key
    scheme, so a reader of the document (and docs generated from it) sees
    what a key must carry. None when the guard says neither: the document's
    default stands."""
    session = "sessionAuth" in schemes
    if _SESSION_REQUIREMENT in names:
        return [{"sessionAuth": []}] if session else None
    scopes = [
        n[len(_SCOPE_REQUIREMENT_PREFIX) :]
        for n in names
        if n.startswith(_SCOPE_REQUIREMENT_PREFIX)
    ]
    if not scopes:
        return None
    security: list[dict[str, list[str]]] = [{"sessionAuth": []}] if session else []
    if "apiKeyAuth" in schemes:
        security.append({"apiKeyAuth": scopes})
    return security or None


def mount_docs(
    app,
    path: str = "/docs",
    openapi_path: str = "/openapi.json",
    title: str | None = None,
    version: str = "1.0.0",
    description: str = "",
) -> None:
    """Mount OpenAPI docs endpoints on the app.

    Adds:
    - GET {openapi_path} → JSON OpenAPI 3.1 spec (cached — see below)
    - GET {path} → Swagger UI HTML page

    Performance: the OpenAPI spec is static per-process (determined by
    routes, serializers, and type hints — none of which change at
    runtime). The first request to {openapi_path} builds and caches
    the spec as pre-serialized JSON bytes; subsequent requests return
    the cached bytes directly. Measured:

    - `generate_openapi(bookstore_api_app)` direct: ~1.83 ms
      (`typing.get_type_hints` alone is 18 % of that).
    - `GET /openapi.json` cold: ~2.37 ms (build + json.dumps).
    - `GET /openapi.json` warm (this cache): ~50 μs (cached bytes
      passed straight to Response).

    This is a ~40-50× throughput improvement on the cached path with
    zero API change.

    Cache invalidation: lazy rebuild on first request. If routes are
    added AFTER mount_docs is called (the common case — `mount_docs`
    typically runs early in app setup before most `@app.get` routes
    are defined), the cache is populated on the very first request
    where all routes have been registered. To force a rebuild at
    runtime (e.g. in tests), call `invalidate_openapi_cache(app)`.

    Args:
        app: HyperApp instance.
        path: URL path for the Swagger UI page.
        openapi_path: URL path for the JSON spec endpoint.
        title: API title override.
        version: API version.
        description: API description.
    """
    # Typed spec cache owned by the app. Appended to the app's
    # _openapi_caches list so invalidate_openapi_cache(app) can reset
    # every mount_docs cache for the app in a single pass.
    cache = OpenAPISpecCache(title=title, version=version, description=description)
    app._openapi_caches.append(cache)

    @app.get(openapi_path, name="openapi_spec")
    async def openapi_json(request):
        # Bind the bytes to a local ONCE: a concurrent invalidate_openapi_cache
        # can reset cache.cached_bytes to None between the guard and the Response,
        # which would otherwise send body=None.
        body = cache.cached_bytes
        if body is None:
            spec = generate_openapi(
                app,
                title=cache.title,
                version=cache.version,
                description=cache.description,
            )
            body = fast_json_dumps(spec)
            cache.cached_bytes = body
        return Response(
            body=body,
            status=200,
            content_type="application/json",
        )

    @app.get(path, name="swagger_ui")
    async def docs_page(request):
        # NOTE: the Swagger UI CSS/JS below are loaded from the jsDelivr CDN.
        # This requires outbound internet access at doc-view time and pins a
        # third-party origin. For air-gapped/CSP-strict deployments, vendor the
        # swagger-ui-dist assets locally and serve them via StaticFilesMiddleware,
        # then point these <link>/<script> tags at the local prefix. Left as CDN
        # for now (low priority — the docs page is a developer convenience).
        doc_title = html_escape(title or app.title)
        html = f"""<!DOCTYPE html>
<html><head>
<title>{doc_title} - API Docs</title>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<link rel="stylesheet" href="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui.css">
</head><body>
<div id="swagger-ui"></div>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-bundle.js"></script>
<script src="https://cdn.jsdelivr.net/npm/swagger-ui-dist@5/swagger-ui-standalone-preset.js"></script>
<script>
SwaggerUIBundle({{
    url: "{openapi_path}",
    dom_id: "#swagger-ui",
    deepLinking: true,
    presets: [SwaggerUIBundle.presets.apis, SwaggerUIStandalonePreset],
    plugins: [SwaggerUIBundle.plugins.DownloadUrl],
    layout: "StandaloneLayout",
    defaultModelsExpandDepth: 2,
    defaultModelExpandDepth: 2,
}})
</script>
</body></html>"""
        return Response.html(html)


# ── Internal helpers ────────────────────────────────────────────────────────


def _convert_path(pattern: str) -> str:
    """Convert {param:type} to OpenAPI {param} format."""
    return re.sub(r"\{(\w+)(?::\w+)?\}", r"{\1}", pattern)


# The framework's unified error body shape. Registered ONCE per document as a
# component and referenced by $ref from every 4xx/5xx response: inlining it by
# value repeated the same object in every operation (and shared one mutable dict
# across the whole spec), so a reader could not tell that all errors are the
# same contract and a generator emitted a separate anonymous model per response.
_ERROR_COMPONENT = "Error"


def _error_schema() -> dict[str, object]:
    """A fresh unified {"detail", "status", "errors"} error body schema.

    Its description names every status that shares it, read from the framework's
    own ``ERROR_STATUSES`` list, so the component states the full contract even
    for a reader who only looks at the component.
    """
    shared = ", ".join(str(code) for code in sorted(ERROR_STATUSES))
    return {
        "description": (
            f"The one error body every failure uses. Emitted for {shared} and for 500."
        ),
        "type": "object",
        "properties": {
            "detail": {"type": "string"},
            "status": {"type": "integer"},
            "errors": {"type": "object"},
        },
        "required": ["detail", "status"],
    }


def _error_response(
    status: int,
    schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    """An OpenAPI response object for ``status``, referencing the shared Error
    component. The description comes from ``ERROR_STATUSES`` — the same list the
    framework's own status rule is written in — so a status can never be
    published with a description that disagrees with what it means."""
    if _ERROR_COMPONENT not in schemas:
        schemas[_ERROR_COMPONENT] = _error_schema()
    return {
        "description": ERROR_STATUSES[status],
        "content": {
            "application/json": {
                "schema": {"$ref": f"#/components/schemas/{_ERROR_COMPONENT}"}
            }
        },
    }


@dataclass(frozen=True, slots=True)
class _SpecContext:
    """Document-wide facts that decide which error statuses an operation can
    answer with.

    Both are properties of the APPLICATION, not of one route: whether callers
    are authenticated at all (so any operation can answer 401) and whether a
    rate limiter is installed (so any operation can answer 429). Routes
    contribute the rest themselves.
    """

    authenticates: bool
    rate_limits: bool


def _spec_context(app) -> _SpecContext:
    """Read the two application-wide facts out of the installed stack."""
    names = [type(mw).__name__ for mw in app._middleware._middleware]
    return _SpecContext(
        authenticates=any(
            "Auth" in name or "Session" in name or "APIKey" in name for name in names
        ),
        rate_limits=any("RateLimit" in name or "Throttle" in name for name in names),
    )


def _dispatch_methods_of(handler) -> frozenset[str] | None:
    """The lower-cased methods a by-method dispatcher answers, or None.

    ``ViewSet.as_view`` / ``APIView.as_view`` / ``View.as_view`` publish this on
    the closure they return. It is what separates a method this route REFUSES
    (405) from one the router never matches at all (404).
    """
    return handler.__dict__.get("dispatch_methods")


def _view_class_of(handler):
    """The ViewSet/APIView class behind a route handler, or None.

    ``ViewSet.as_view`` stores it on the returned closure, so a viewset route's
    permission and throttle declarations are readable from the route alone.
    """
    return handler.__dict__.get("view_class")


def _is_guarded(handler) -> bool:
    """True when a ``@guard(...)`` decorator sits anywhere in the wrapper chain.

    Walks ``__wrapped__`` the way the guard scanner does; a guarded route can
    refuse with 403 (and, unauthenticated, 401).
    """
    seen: set[int] = set()
    current = handler
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        fn_dict = current.__dict__
        if "_guard_spec" in fn_dict:
            return True
        current = fn_dict.get("__wrapped__")
    return False


def _error_statuses_for(
    route, ctx: _SpecContext, accepts_input: bool, *, validates_query: bool = False
) -> list[int]:
    """Every error status THIS operation can actually answer with.

    Derived, never assumed: declaring a status an endpoint cannot produce
    misleads a generated client exactly as much as omitting one it can (the
    reason a collection endpoint is not given a 404).
    """
    handler = route.handler
    view_class = _view_class_of(handler)
    statuses: list[int] = []

    # 400 — the operation accepts input, so the input can fail validation. That
    # is every write method plus any other method whose handler declares a
    # request serializer, which is NOT the same set as the operations carrying a
    # requestBody: a write handler that declares no shape still validates
    # whatever it reads by hand and still answers 400. A failed path-parameter
    # conversion is deliberately NOT a 400: the router treats an unconvertible
    # parameter as a non-match, which is the 404 below. A declared query model
    # (hyperdjango.body.QueryParams) is validated input too, on any method.
    if accepts_input or validates_query:
        statuses.append(400)

    # 401 — the application authenticates callers, so any operation can refuse
    # for want of a credential. The document already declares the schemes;
    # this declares what happens when they are absent or rejected.
    if ctx.authenticates or _is_guarded(handler):
        statuses.append(401)

    # 403 — the operation checks a policy: a @guard chain, or a viewset with
    # permission classes other than the open default.
    permission_classes = (
        () if view_class is None else view_class.__dict__.get("permission_classes", ())
    )
    restricted = any(cls.__name__ != "AllowAny" for cls in permission_classes)
    if _is_guarded(handler) or restricted:
        statuses.append(403)

    # 404 — the operation addresses a single object, which is exactly a route
    # carrying a path parameter. A collection endpoint answers "nothing
    # matched" with an empty list and has no way to produce a 404.
    if route.param_names:
        statuses.append(404)

    # 405 — only where a method is REALLY refused. A handler that dispatches by
    # method answers 405 for a method it has no action for, but the router
    # registers one route per (method, pattern), so a method the handler does
    # not implement usually has no route to match and the request is a 404 —
    # which is a different remedy (address another resource vs use another
    # method) and cannot be documented under this operation at all. The one
    # case that IS this operation is a route registered under a method its
    # handler does not dispatch: then 405 is the only answer it can give.
    dispatch_methods = _dispatch_methods_of(handler)
    if dispatch_methods is not None and route.method.lower() not in dispatch_methods:
        statuses.append(405)

    # 406 — content negotiation runs for every REST view, so any of them can
    # refuse an Accept header naming only media types it cannot render.
    if view_class is not None:
        statuses.append(406)

    # 409 — a conflict with existing state is only possible where state is
    # written.
    if route.method in WRITE_METHODS or route.method == "DELETE":
        statuses.append(409)

    # 415 — the REST body parser refuses a Content-Type it cannot parse, which
    # is reachable exactly where the operation reads a body.
    if view_class is not None and accepts_input:
        statuses.append(415)

    # 429 — a rate limiter is installed application-wide, or the viewset
    # declares its own throttles.
    throttles = (
        () if view_class is None else view_class.__dict__.get("throttle_classes", ())
    )
    if ctx.rate_limits or throttles:
        statuses.append(429)

    return statuses


def _build_operation(
    route,
    schemas: dict[str, dict[str, object]],
    ctx: _SpecContext,
) -> dict[str, object]:
    """Build an OpenAPI operation from a route."""
    handler = route.handler
    doc = inspect.getdoc(handler) or ""

    operation: dict[str, object] = {
        "operationId": route.name or handler.__name__,
    }

    # Summary and description from docstring
    if doc:
        lines = doc.strip().split("\n")
        operation["summary"] = lines[0]
        if len(lines) > 1:
            operation["description"] = doc
    else:
        operation["summary"] = route.name or handler.__name__

    # Tags from route path prefix
    path_parts = route.pattern.strip("/").split("/")
    if path_parts and path_parts[0]:
        tag = path_parts[0]
        if not tag.startswith("{"):
            operation["tags"] = [tag]

    # Path parameters
    if route.param_names:
        # A `:path` parameter is the one whose value contains `/`, and OpenAPI
        # has no way to say that in a schema — every path parameter is a string
        # there. So the document says it in words, on the parameter that has
        # it, and marks the slashes as reserved characters a caller sends
        # literally rather than percent-encoding.
        spanning = {
            match.group(1)
            for match in Route.PARAM_PATTERN.finditer(route.pattern)
            if match.group(2) == "path"
        }
        params: list[dict[str, object]] = []
        for i, name in enumerate(route.param_names):
            converter = route.param_converters[i]
            param_type = (
                "integer"
                if converter is int
                else "number"
                if converter is float
                else "boolean"
                if converter is bool
                else "string"
            )
            parameter: dict[str, object] = {
                "name": name,
                "in": "path",
                "required": True,
                "schema": {"type": param_type},
            }
            if name in spanning:
                parameter["description"] = (
                    "Matches every remaining path segment, so the value may "
                    "contain '/'. A segment of '.' or '..', in any spelling, "
                    "is refused."
                )
                parameter["allowReserved"] = True
            params.append(parameter)
        operation["parameters"] = params

    # Query parameters: each field of the query model the handler declares
    # (hyperdjango.body.QueryParams) is one ``in: query`` parameter, with the
    # schema the model's own JSON Schema gives that field.
    query = query_parameter(route)
    if query is not None:
        query_params = _query_model_parameters(query.model, schemas)
        if query_params:
            operation["parameters"] = [*operation.get("parameters", ()), *query_params]

    # Request body. An operation carries one exactly when its handler declares
    # the shape — a validation model as a typed parameter, or a serializer
    # bound with @api_input — whatever its method is: a bulk DELETE that
    # accepts a list of ids does, a detail DELETE does not, and neither does a
    # POST that reads nothing off the wire. Omitting the member IS the OpenAPI
    # spelling of "this operation takes no body"; declaring an unconstrained
    # object instead says the opposite, that the endpoint accepts any JSON
    # document, which is a shape no consumer can use and a "Try it out" body
    # Swagger offers to send to an endpoint that will ignore it.
    #
    # A body model is read by its content type (hyperdjango.body), so the
    # operation accepts it as JSON and as either form encoding; a serializer
    # body is read as JSON only.
    body = body_parameter(route)
    if body is not None:
        declared_body = _register_body_model_component(body.model, schemas)
        media_types = _BODY_MODEL_MEDIA_TYPES
    else:
        declared_body = _extract_request_schema(handler, schemas)
        media_types = ("application/json",)
    if declared_body is not None:
        operation["requestBody"] = {
            "required": True,
            "content": {
                media_type: {"schema": declared_body} for media_type in media_types
            },
        }

    # Response schema
    response_schema = _extract_response_schema(handler, schemas)
    responses: dict[str, dict[str, object]] = {}

    if route.method == "POST":
        responses["201"] = {
            "description": "Created",
            "content": {"application/json": {"schema": response_schema}},
        }
    elif route.method == "DELETE":
        responses["204"] = {"description": "Deleted"}
    else:
        responses["200"] = {
            "description": "Successful response",
            "content": {"application/json": {"schema": response_schema}},
        }

    # Error responses — the unified {"detail","status"} body, as one shared
    # component, for every status THIS operation can answer with. Which ones
    # those are is decided by _error_statuses_for from the route and the
    # application; the descriptions come from the framework's own status list.
    accepts_input = route.method in WRITE_METHODS or declared_body is not None
    for status in _error_statuses_for(
        route, ctx, accepts_input, validates_query=query is not None
    ):
        responses[str(status)] = _error_response(status, schemas)

    operation["responses"] = responses
    return operation


def _register_serializer_component(
    serializer_class,
    mode: str,
    schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Register a top-level serializer as a mode-scoped component and $ref it.

    Component names are ``{Name}Input`` / ``{Name}Output`` — matching the
    mode-scoped naming ``serializer_to_schema`` uses for its own (self_name)
    and nested components. A recursive serializer stores its real schema at
    ``schema_name`` itself and returns a self-``$ref``; in that case we must
    NOT overwrite the stored schema with the returned reference.
    """
    schema_name = _component_name(
        serializer_class, "Input" if mode == "input" else "Output"
    )
    ref = {"$ref": f"#/components/schemas/{schema_name}"}
    if schema_name not in schemas:
        built = serializer_to_schema(serializer_class, mode=mode, schemas=schemas)
        # For a recursive serializer, `built` is exactly this component's own
        # $ref and the real schema is already stored at schema_name — leave it.
        if built != ref:
            schemas[schema_name] = built
    return ref


# Where a component lives, as a model's JSON Schema reference template.
_COMPONENT_REF = "#/components/schemas/{model}"

# The media types a body model is read from: JSON, and either form encoding.
_BODY_MODEL_MEDIA_TYPES: tuple[str, ...] = (
    "application/json",
    "application/x-www-form-urlencoded",
    "multipart/form-data",
)


def _model_document(
    model: type, schemas: dict[str, dict[str, object]]
) -> dict[str, object]:
    """``model``'s JSON Schema with its references pointed at
    ``#/components/schemas``, the models it nests registered there.

    A nested model keeps the name the model's schema gives it; a second,
    different schema under a name already registered is refused rather than
    left to make one ``$ref`` describe two models.
    """
    document = dict(model.model_json_schema(ref_template=_COMPONENT_REF))
    definitions = document.pop("$defs", {})
    for def_name, definition in definitions.items():
        existing = schemas.setdefault(def_name, definition)
        if existing != definition:
            raise ValueError(
                f"OpenAPI component {def_name!r} is claimed by two different "
                f"models (one nested in {model.__qualname__}); rename one of them"
            )
    return document


def _query_model_parameters(
    model: type[QueryParams], schemas: dict[str, dict[str, object]]
) -> list[dict[str, object]]:
    """One ``in: query`` parameter per field of a query model.

    Named as the query string names it (the field's alias, as the model's JSON
    Schema keys it), required exactly when the model requires it, with the
    field's own schema — a list field is an ``array``, sent as the key repeated
    (OpenAPI's default ``form`` style, exploded).
    """
    document = _model_document(model, schemas)
    properties = document.get("properties", {})
    required = frozenset(document.get("required", ()))
    return [
        {
            "name": name,
            "in": "query",
            "required": name in required,
            "schema": schema,
        }
        for name, schema in properties.items()
    ]


def _register_body_model_component(
    model: type,
    schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Register a request-body model as a component and ``$ref`` it.

    The schema is the model's own JSON Schema (``model_json_schema``), with its
    references pointed at ``#/components/schemas`` so the models it nests
    become components beside it — in the same registry the serializers use.
    The root takes the collision-safe component name; a nested model keeps the
    name the model's schema gives it, and a second, different schema under a
    name already registered is refused rather than left to make one ``$ref``
    describe two models.
    """
    name = _component_name(model, "")
    document = _model_document(model, schemas)
    if "$ref" in document:
        # A recursive model: its real schema is the definition the reference
        # names, registered above.
        return document
    schemas.setdefault(name, document)
    return {"$ref": _COMPONENT_REF.format(model=name)}


def _extract_request_schema(
    handler,
    schemas: dict[str, dict[str, object]],
) -> dict[str, object] | None:
    """The serializer body a handler binds with ``@api_input``, or None.

    None is distinct from an unconstrained object: it means the handler takes no
    body at all, which is what lets a detail DELETE stay body-free while a bulk
    DELETE that declares a serializer is documented (and gets a 400).

    Only the decorator is read. A parameter annotated with a serializer class
    is not a body declaration: dispatch injects a validation-engine model named
    as a parameter's type (``hyperdjango.body``, documented by the caller) and
    nothing for a serializer, so documenting one would describe a body the
    handler is never given.
    """
    # dynamic-attr: handler is an arbitrary route function; __openapi_request__ is present only when the optional @api_input decorator was applied
    serializer_class = getattr(
        handler, "__openapi_request__", None
    )  # set by @api_input decorator
    if (
        serializer_class is not None
        and isinstance(serializer_class, type)
        and issubclass(serializer_class, Serializer)
    ):
        return _register_serializer_component(serializer_class, "input", schemas)

    return None


def _extract_response_schema(
    handler,
    schemas: dict[str, dict[str, object]],
) -> dict[str, object]:
    """Extract response schema from handler's return type or Serializer."""

    # Check __openapi_response__ attribute
    # dynamic-attr: handler is an arbitrary route function; __openapi_response__ is present only when the optional @api_output decorator was applied
    serializer_class = getattr(
        handler, "__openapi_response__", None
    )  # set by @api_output decorator
    if (
        serializer_class is not None
        and isinstance(serializer_class, type)
        and issubclass(serializer_class, Serializer)
    ):
        return _register_serializer_component(serializer_class, "output", schemas)

    # Check return type hint
    try:
        hints = get_type_hints(handler)
    # blind-except: best-effort introspection; a handler with unresolvable annotations yields an empty response schema instead of aborting the OpenAPI document build.
    except Exception:
        hints = {}

    return_type = hints.get("return")
    if return_type is not None and return_type not in _OPAQUE_RETURN_TYPES:
        if isinstance(return_type, type) and issubclass(return_type, Serializer):
            return _register_serializer_component(return_type, "output", schemas)

        # Everything else — `list[BookSerializer]`, `dict[str, int]`, an Enum,
        # a dataclass, `str | None` — goes through the full annotation mapper,
        # which registers any component it references.
        resolved = _resolve_type_schema(return_type, schemas, "output", set())
        if resolved.schema:
            return resolved.schema

    # No usable annotation (the common `-> Response` case): an unconstrained
    # JSON object is the most the signature supports.
    return {"type": "object"}


def _detect_security_schemes(app) -> dict[str, dict[str, str]]:
    """Detect auth middleware and generate security scheme definitions."""
    schemes: dict[str, dict[str, str]] = {}

    # Check for session auth
    middleware_list = (
        app._middleware._middleware
        if hasattr(app, "_middleware") and app._middleware
        else []
    )
    for mw in middleware_list:
        mw_name = type(mw).__name__ if hasattr(mw, "__class__") else ""
        if "Session" in mw_name:
            schemes["sessionAuth"] = {
                "type": "apiKey",
                "in": "cookie",
                "name": "session",
                "description": "Session-based authentication via signed cookie",
            }
        if "APIKey" in mw_name:
            schemes["apiKeyAuth"] = {
                "type": "apiKey",
                "in": "header",
                "name": "X-API-Key",
                "description": "API key authentication",
            }

    return schemes


# ── Decorators for explicit schema binding ──────────────────────────────────


def api_input(serializer_class):
    """Decorator to bind a Serializer as the request body schema.

    Usage:
        @app.post("/users")
        @api_input(UserCreateSerializer)
        async def create_user(request):
            ...
    """

    def decorator(func):
        func.__openapi_request__ = serializer_class
        return func

    return decorator


def api_output(serializer_class):
    """Decorator to bind a Serializer as the response body schema.

    Usage:
        @app.get("/users/{id:int}")
        @api_output(UserSerializer)
        async def get_user(request, id: int):
            ...
    """

    def decorator(func):
        func.__openapi_response__ = serializer_class
        return func

    return decorator
