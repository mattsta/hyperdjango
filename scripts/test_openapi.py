"""
Tests for OpenAPI 3.1 schema generation with Serializer integration.
"""

# hyper-test: unit

import dataclasses
import enum
import json
import sys
import types
from typing import Annotated, Optional

from hyperdjango.app import HyperApp
from hyperdjango.exceptions import ERROR_STATUSES
from hyperdjango.openapi import (
    _component_name,
    _convert_path,
    _python_type_to_schema,
    api_input,
    api_output,
    generate_openapi,
    serializer_to_schema,
)
from hyperdjango.response import Response
from hyperdjango.serializers import Serializer, SerializerField

passed = 0
failed = 0
errors: list[str] = []


def check(name: str, condition: bool, detail: str = ""):
    global passed, failed
    if condition:
        passed += 1
    else:
        failed += 1
        msg = f"  FAIL: {name}"
        if detail:
            msg += f" — {detail}"
        errors.append(msg)
        print(msg)


# ── Type mapping ───────────────────────────────────────────────────────────

print("=== Type Mapping ===")

check("str_to_string", _python_type_to_schema(str) == {"type": "string"})
check("int_to_integer", _python_type_to_schema(int) == {"type": "integer"})
check("float_to_number", _python_type_to_schema(float)["type"] == "number")
check("bool_to_boolean", _python_type_to_schema(bool) == {"type": "boolean"})

# ── Path conversion ────────────────────────────────────────────────────────

print("\n=== Path Conversion ===")

check("simple_path", _convert_path("/users") == "/users")
check("int_param", _convert_path("/users/{id:int}") == "/users/{id}")
check("str_param", _convert_path("/articles/{slug:str}") == "/articles/{slug}")
check("path_param", _convert_path("/files/{path:path}") == "/files/{path}")
check(
    "multi_params",
    _convert_path("/users/{uid:int}/posts/{pid:int}") == "/users/{uid}/posts/{pid}",
)
check("no_type", _convert_path("/items/{id}") == "/items/{id}")

# ── Serializer to Schema ──────────────────────────────────────────────────

print("\n=== Serializer to Schema ===")


class UserSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    username: str = SerializerField(min_length=1, max_length=150)
    email: str = SerializerField(
        max_length=254, label="Email Address", help_text="User's email"
    )
    password: str = SerializerField(write_only=True, min_length=8)
    role: str = SerializerField(choices=["admin", "user", "moderator"])


# Output schema (response)
output = serializer_to_schema(UserSerializer, mode="output")
check("output_type", output["type"] == "object")
check("output_has_id", "id" in output["properties"])
check("output_has_username", "username" in output["properties"])
check("output_has_email", "email" in output["properties"])
check(
    "output_no_password", "password" not in output["properties"]
)  # write_only excluded
check("output_has_role", "role" in output["properties"])

# Check constraints on output
email_prop = output["properties"]["email"]
check("email_max_length", email_prop.get("maxLength") == 254)
check("email_label", email_prop.get("title") == "Email Address")
check("email_help", email_prop.get("description") == "User's email")

role_prop = output["properties"]["role"]
check("role_enum", role_prop.get("enum") == ["admin", "user", "moderator"])

# Input schema (request)
input_schema = serializer_to_schema(UserSerializer, mode="input")
check("input_no_id", "id" not in input_schema["properties"])  # read_only excluded
check("input_has_password", "password" in input_schema["properties"])
check("input_has_username", "username" in input_schema["properties"])
check("input_required", "username" in input_schema.get("required", []))
check("input_password_required", "password" in input_schema.get("required", []))

# Constraint on input
username_prop = input_schema["properties"]["username"]
check("username_min_length", username_prop.get("minLength") == 1)
check("username_max_length", username_prop.get("maxLength") == 150)

password_prop = input_schema["properties"]["password"]
check("password_min_length", password_prop.get("minLength") == 8)

# ── Nested Serializers ─────────────────────────────────────────────────────

print("\n=== Nested Serializers ===")


class AddressSerializer(Serializer):
    street: str = SerializerField()
    city: str = SerializerField()
    zip_code: str = SerializerField(max_length=10)


class ProfileSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    name: str = SerializerField(max_length=100)
    address: AddressSerializer = SerializerField(read_only=True)


schemas: dict[str, dict[str, object]] = {}
profile_schema = serializer_to_schema(ProfileSerializer, mode="output", schemas=schemas)

check("nested_ref", "$ref" in str(profile_schema["properties"].get("address", {})))
# Nested components are mode-scoped: an output-mode parent nests the
# output-mode component ("AddressSerializerOutput"), so an input parent can
# never $ref an output-shaped nested component (and vice versa).
check("nested_schema_created", "AddressSerializerOutput" in schemas)
check(
    "nested_ref_is_mode_scoped",
    profile_schema["properties"]["address"]
    == {"$ref": "#/components/schemas/AddressSerializerOutput"},
)
check("nested_has_street", "street" in schemas["AddressSerializerOutput"]["properties"])
check("nested_has_city", "city" in schemas["AddressSerializerOutput"]["properties"])
check(
    "nested_zip_max",
    schemas["AddressSerializerOutput"]["properties"]["zip_code"].get("maxLength") == 10,
)

# ── Nested serializer mode isolation (regression) ──────────────────────────
# A nested serializer used by BOTH an input and an output parent must resolve
# to two DIFFERENT, mode-correct components. Previously nested components were
# keyed by bare class name, so whichever mode was generated first "won" and the
# other mode's $ref silently pointed at a wrong-shaped component (read-only
# fields shown writable, write-only fields omitted).

print("\n=== Nested Serializer Mode Isolation ===")


class CredentialSerializer(Serializer):
    token: str = SerializerField(read_only=True)  # output only
    secret: str = SerializerField(write_only=True)  # input only
    label: str = SerializerField()  # both


class AccountSerializer(Serializer):
    cred: CredentialSerializer = SerializerField()


mode_schemas: dict[str, dict[str, object]] = {}
account_in = serializer_to_schema(AccountSerializer, mode="input", schemas=mode_schemas)
account_out = serializer_to_schema(
    AccountSerializer, mode="output", schemas=mode_schemas
)

# The parent's nested $ref must be mode-scoped.
check(
    "input_parent_refs_input_nested",
    account_in["properties"]["cred"]
    == {"$ref": "#/components/schemas/CredentialSerializerInput"},
)
check(
    "output_parent_refs_output_nested",
    account_out["properties"]["cred"]
    == {"$ref": "#/components/schemas/CredentialSerializerOutput"},
)
# Both mode components exist and are distinct.
check("input_nested_component", "CredentialSerializerInput" in mode_schemas)
check("output_nested_component", "CredentialSerializerOutput" in mode_schemas)

cred_in_props = mode_schemas["CredentialSerializerInput"]["properties"]
cred_out_props = mode_schemas["CredentialSerializerOutput"]["properties"]

# Input component: write_only present, read_only absent.
check("input_nested_has_write_only", "secret" in cred_in_props)
check("input_nested_omits_read_only", "token" not in cred_in_props)
# Output component: read_only present, write_only absent.
check("output_nested_has_read_only", "token" in cred_out_props)
check("output_nested_omits_write_only", "secret" not in cred_out_props)


# ── Default values ─────────────────────────────────────────────────────────

print("\n=== Defaults ===")


class ItemSerializer(Serializer):
    name: str = SerializerField(max_length=200)
    quantity: int = SerializerField(default=1, required=False)
    active: bool = SerializerField(default=True, required=False)


item_input = serializer_to_schema(ItemSerializer, mode="input")
check("default_quantity", item_input["properties"]["quantity"].get("default") == 1)
check("default_active", item_input["properties"]["active"].get("default") is True)
check("required_name", "name" in item_input.get("required", []))
check("not_required_quantity", "quantity" not in item_input.get("required", []))

# ── Numeric constraints ───────────────────────────────────────────────────

print("\n=== Numeric Constraints ===")


class ProductSerializer(Serializer):
    name: str = SerializerField()
    price: float = SerializerField(min_value=0.01, max_value=99999.99)
    stock: int = SerializerField(min_value=0)


product = serializer_to_schema(ProductSerializer, mode="output")
price_prop = product["properties"]["price"]
check("price_minimum", price_prop.get("minimum") == 0.01)
check("price_maximum", price_prop.get("maximum") == 99999.99)
check("price_type", price_prop.get("type") == "number")

stock_prop = product["properties"]["stock"]
check("stock_minimum", stock_prop.get("minimum") == 0)
check("stock_type", stock_prop.get("type") == "integer")

# ── api_input / api_output decorators ──────────────────────────────────────

print("\n=== API Decorators ===")


@api_input(UserSerializer)
async def create_user(request):
    pass


@api_output(ProfileSerializer)
async def get_profile(request, id: int):
    pass


check("api_input_attr", create_user.__openapi_request__ is UserSerializer)
check("api_output_attr", get_profile.__openapi_response__ is ProfileSerializer)

# ── Serializer inheritance ─────────────────────────────────────────────────

print("\n=== Inheritance ===")


class BaseSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    created_at: str = SerializerField(read_only=True)


class ArticleSerializer(BaseSerializer):
    title: str = SerializerField(max_length=200)
    content: str = SerializerField()


article_output = serializer_to_schema(ArticleSerializer, mode="output")
check("inherited_id", "id" in article_output["properties"])
check("inherited_created_at", "created_at" in article_output["properties"])
check("own_title", "title" in article_output["properties"])
check("own_content", "content" in article_output["properties"])

article_input = serializer_to_schema(ArticleSerializer, mode="input")
check("input_no_id", "id" not in article_input["properties"])
check("input_no_created_at", "created_at" not in article_input["properties"])
check("input_has_title", "title" in article_input["properties"])

# ── PublicIDSerializer ─────────────────────────────────────────────────────

print("\n=== PublicIDSerializer ===")

from hyperdjango.serializers import PublicIDSerializer


class ArticlePubSerializer(PublicIDSerializer):
    title: str = SerializerField()
    views: int = SerializerField(read_only=True)


pub_output = serializer_to_schema(ArticlePubSerializer, mode="output")
check("pub_id_output", "id" in pub_output["properties"])
check("pub_title_output", "title" in pub_output["properties"])
check("pub_views_output", "views" in pub_output["properties"])

pub_input = serializer_to_schema(ArticlePubSerializer, mode="input")
check("pub_no_id_input", "id" not in pub_input["properties"])
check("pub_no_views_input", "views" not in pub_input["properties"])
check("pub_title_input", "title" in pub_input["properties"])

# ── Empty / edge cases ─────────────────────────────────────────────────────

print("\n=== Edge Cases ===")


# Empty serializer
class EmptySerializer(Serializer):
    pass


empty = serializer_to_schema(EmptySerializer)
check("empty_type", empty["type"] == "object")
check(
    "empty_no_required", "required" not in empty or len(empty.get("required", [])) == 0
)

# Non-serializer
check("non_serializer", serializer_to_schema(str) == {"type": "object"})

# ── Annotation forms: optional, containers, enums, Annotated ──────────────
#
# An annotation the mapper did not understand degraded to {"type": "string"},
# so `int | None` was documented as a REQUIRED STRING, `list[int]` as an
# itemless array and `dict[str, int]` as a bare object. A generated client
# enforces those lies against a server that never meant them, so each form
# below asserts the EXACT emitted schema.

print("\n=== Annotation Forms ===")


class Color(enum.Enum):
    RED = "red"
    BLUE = "blue"


class Level(enum.IntEnum):
    LOW = 1
    HIGH = 3


check(
    "optional_int_is_nullable_integer",
    _python_type_to_schema(int | None) == {"type": ["integer", "null"]},
    repr(_python_type_to_schema(int | None)),
)
check(
    "optional_str_via_typing_Optional",
    # The legacy Optional[...] spelling is one of the annotation FORMS under
    # test here — rewriting it to `str | None` would delete the case.
    _python_type_to_schema(Optional[str])  # noqa: UP045
    == {"type": ["string", "null"]},
)
check(
    "list_of_int_has_items",
    _python_type_to_schema(list[int])
    == {"type": "array", "items": {"type": "integer"}},
)
check(
    "nested_list_recurses",
    _python_type_to_schema(list[list[str]])
    == {"type": "array", "items": {"type": "array", "items": {"type": "string"}}},
)
check(
    "dict_has_additional_properties",
    _python_type_to_schema(dict[str, int])
    == {"type": "object", "additionalProperties": {"type": "integer"}},
)
check("bare_dict_stays_object", _python_type_to_schema(dict) == {"type": "object"})
check("bare_list_stays_array", _python_type_to_schema(list) == {"type": "array"})
check(
    "set_is_unique_array",
    _python_type_to_schema(set[str])
    == {"type": "array", "items": {"type": "string"}, "uniqueItems": True},
)
check(
    "homogeneous_tuple_is_array",
    _python_type_to_schema(tuple[int, ...])
    == {"type": "array", "items": {"type": "integer"}},
)
check(
    "fixed_tuple_uses_prefix_items",
    _python_type_to_schema(tuple[int, str])
    == {
        "type": "array",
        "prefixItems": [{"type": "integer"}, {"type": "string"}],
        "minItems": 2,
        "maxItems": 2,
    },
)
check(
    "annotated_is_unwrapped",
    _python_type_to_schema(Annotated[int, "units"]) == {"type": "integer"},
)
check(
    "annotated_optional_is_unwrapped_and_nullable",
    _python_type_to_schema(Annotated[str | None, "units"])
    == {"type": ["string", "null"]},
)
check(
    "str_enum_emits_members_and_type",
    _python_type_to_schema(Color) == {"type": "string", "enum": ["red", "blue"]},
    repr(_python_type_to_schema(Color)),
)
check(
    "int_enum_emits_integer_type",
    _python_type_to_schema(Level) == {"type": "integer", "enum": [1, 3]},
)
check(
    "list_of_enum_recurses",
    _python_type_to_schema(list[Color])
    == {"type": "array", "items": {"type": "string", "enum": ["red", "blue"]}},
)
check(
    "multi_arm_union_is_anyOf",
    _python_type_to_schema(int | str)
    == {"anyOf": [{"type": "integer"}, {"type": "string"}]},
)
check(
    "optional_multi_arm_union_adds_null_arm",
    _python_type_to_schema(int | str | None)
    == {"anyOf": [{"type": "integer"}, {"type": "string"}, {"type": "null"}]},
)
check(
    "unknown_type_is_unconstrained_not_string",
    _python_type_to_schema(object) == {},
    repr(_python_type_to_schema(object)),
)


# ── Optional / allow_null on serializer fields ─────────────────────────────

print("\n=== Nullable Serializer Fields ===")


class NullableSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    nickname: str | None = SerializerField()
    tags: list[str] = SerializerField()
    meta: dict[str, int] = SerializerField()
    favourite: Color = SerializerField()
    bio: str = SerializerField(allow_null=True)
    name: str = SerializerField()


nullable_out = serializer_to_schema(NullableSerializer, mode="output")
nullable_in = serializer_to_schema(NullableSerializer, mode="input")
props = nullable_out["properties"]

check("nullable_field_type", props["nickname"] == {"type": ["string", "null"]})
check(
    "list_field_items",
    props["tags"] == {"type": "array", "items": {"type": "string"}},
)
check(
    "dict_field_additional_properties",
    props["meta"] == {"type": "object", "additionalProperties": {"type": "integer"}},
)
check("enum_field", props["favourite"] == {"type": "string", "enum": ["red", "blue"]})
check("allow_null_widens_type", props["bio"] == {"type": ["string", "null"]})
check("plain_field_unchanged", props["name"] == {"type": "string"})

required_in = nullable_in.get("required", [])
check("optional_annotation_not_required", "nickname" not in required_in)
check("allow_null_field_not_required", "bio" not in required_in)
check("plain_field_still_required", "name" in required_in)


# ── Response schemas from return annotations ──────────────────────────────

print("\n=== Response Annotations ===")


class BookSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    title: str = SerializerField(max_length=200)


@dataclasses.dataclass
class HealthReport:
    status: str
    checks: dict[str, bool]
    uptime_seconds: int = 0


spec_app = HyperApp(title="Annotation API")


@spec_app.get("/books")
async def list_books(request) -> list[BookSerializer]:
    return []


@spec_app.get("/books/{id:int}")
async def get_book(request, id: int) -> BookSerializer:
    return None


@spec_app.get("/health")
async def health(request) -> HealthReport:
    return None


@spec_app.get("/count")
async def count(request) -> int:
    return 0


@spec_app.get("/colors")
async def colors(request) -> list[Color]:
    return []


@spec_app.get("/opaque")
async def opaque(request) -> Response:
    return Response.json({})


spec = generate_openapi(spec_app, version="1.2.3")
spec_schemas = spec["components"]["schemas"]
paths = spec["paths"]


def response_schema(path: str, status: str = "200") -> dict:
    return paths[path]["get"]["responses"][status]["content"]["application/json"][
        "schema"
    ]


check(
    "list_of_serializer_is_array_of_ref",
    response_schema("/books")
    == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/BookSerializerOutput"},
    },
    repr(response_schema("/books")),
)
check("list_items_ref_resolves", "BookSerializerOutput" in spec_schemas)
check(
    "single_serializer_is_ref",
    response_schema("/books/{id}")
    == {"$ref": "#/components/schemas/BookSerializerOutput"},
)
check(
    "dataclass_return_is_component_ref",
    response_schema("/health") == {"$ref": "#/components/schemas/HealthReport"},
    repr(response_schema("/health")),
)
health_component = spec_schemas.get("HealthReport", {})
check(
    "dataclass_component_properties",
    health_component.get("properties", {}).get("checks")
    == {"type": "object", "additionalProperties": {"type": "boolean"}},
    repr(health_component),
)
check(
    "dataclass_required_excludes_defaulted_field",
    health_component.get("required") == ["status", "checks"],
    repr(health_component.get("required")),
)
check("scalar_return_maps", response_schema("/count") == {"type": "integer"})
check(
    "list_of_enum_return",
    response_schema("/colors")
    == {"type": "array", "items": {"type": "string", "enum": ["red", "blue"]}},
)
check(
    "response_annotation_stays_opaque_object",
    response_schema("/opaque") == {"type": "object"},
    repr(response_schema("/opaque")),
)


# ── Spec-wide $ref resolution ─────────────────────────────────────────────
#
# A $ref into a component that was never registered (or left as an empty
# placeholder) is a spec no client generator can consume. Walk the WHOLE
# document rather than the handful of refs a targeted assertion would reach.

print("\n=== Spec-wide $ref resolution ===")


def collect_refs(node: object, out: list[str]) -> None:
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                out.append(value)
            else:
                collect_refs(value, out)
    elif isinstance(node, list):
        for item in node:
            collect_refs(item, out)


all_refs: list[str] = []
collect_refs(spec, all_refs)
dangling = [
    ref
    for ref in all_refs
    if ref.rsplit("/", 1)[-1] not in spec_schemas
    or spec_schemas[ref.rsplit("/", 1)[-1]] == {}
]
check("spec_emits_refs", bool(all_refs))
check("every_ref_resolves", not dangling, f"dangling={dangling}")

try:
    json.dumps(spec)
    check("spec_is_json_serializable", True)
except (TypeError, ValueError) as exc:
    check("spec_is_json_serializable", False, str(exc))


# ── Shared Error component + where 400 is declared ────────────────────────
#
# The unified {"detail","status","errors"} body was inlined by value into every
# error response, so nothing in the document said all errors share one contract
# and a generator emitted a separate anonymous model per response. It is now one
# component every error response $refs.

print("\n=== Error Component ===")


class DeleteRequestSerializer(Serializer):
    ids: list[int] = SerializerField()


error_app = HyperApp(title="Error API")


@error_app.get("/things")
async def list_things(request) -> list[BookSerializer]:
    return []


@error_app.get("/things/{id:int}")
async def get_thing(request, id: int) -> BookSerializer:
    return None


@error_app.post("/things")
@api_input(BookSerializer)
async def create_thing(request) -> BookSerializer:
    return None


@error_app.delete("/things/{id:int}")
async def delete_thing(request, id: int):
    return None


@error_app.delete("/things")
@api_input(DeleteRequestSerializer)
async def bulk_delete_things(request):
    return None


@error_app.put("/things/{id:int}")
async def replace_thing(request, id: int):
    """A write handler that declares no body shape at all."""
    return None


error_spec = generate_openapi(error_app)
error_schemas = error_spec["components"]["schemas"]
error_paths = error_spec["paths"]

ERROR_REF = {"$ref": "#/components/schemas/Error"}

check("error_is_a_component", "Error" in error_schemas)
_error_component = dict(error_schemas.get("Error") or {})
_error_component_description = _error_component.pop("description", "")
check(
    "error_component_is_the_unified_body",
    _error_component
    == {
        "type": "object",
        "properties": {
            "detail": {"type": "string"},
            "status": {"type": "integer"},
            "errors": {"type": "object"},
        },
        "required": ["detail", "status"],
    },
    repr(error_schemas.get("Error")),
)
check(
    "error_component_names_every_status_that_shares_it",
    all(str(code) in _error_component_description for code in ERROR_STATUSES),
    _error_component_description,
)


def error_body(path: str, method: str, status: str) -> object:
    return error_paths[path][method]["responses"][status]["content"][
        "application/json"
    ]["schema"]


check(
    "get_404_refs_error_component",
    error_body("/things/{id}", "get", "404") == ERROR_REF,
    repr(error_body("/things/{id}", "get", "404")),
)
check(
    "post_400_refs_error_component",
    error_body("/things", "post", "400") == ERROR_REF,
)
check(
    "no_inline_error_schemas_remain",
    all(
        "detail" not in str(response.get("content", {}))
        or error_body(path, method, status) == ERROR_REF
        for path, ops in error_paths.items()
        for method, op in ops.items()
        for status, response in op["responses"].items()
        if int(status) >= 400
    ),
)

# A GET declares no body, so it can never fail validation — no 400.
check("get_has_no_400", "400" not in error_paths["/things"]["get"]["responses"])
check("get_detail_has_404", "404" in error_paths["/things/{id}"]["get"]["responses"])

# A detail DELETE takes no body: 204 + 404, still no 400.
delete_detail = error_paths["/things/{id}"]["delete"]
check("detail_delete_has_204", "204" in delete_detail["responses"])
check("detail_delete_has_404", "404" in delete_detail["responses"])
check("detail_delete_has_no_400", "400" not in delete_detail["responses"])
check("detail_delete_has_no_body", "requestBody" not in delete_detail)

# A bulk DELETE that declares a request serializer DOES accept input, so it can
# fail validation — it gets both the documented body and the 400.
bulk_delete = error_paths["/things"]["delete"]
check("bulk_delete_has_request_body", "requestBody" in bulk_delete)
check(
    "bulk_delete_body_refs_its_serializer",
    bulk_delete["requestBody"]["content"]["application/json"]["schema"]
    == {"$ref": "#/components/schemas/DeleteRequestSerializerInput"},
    repr(bulk_delete.get("requestBody")),
)
check("bulk_delete_has_400", "400" in bulk_delete["responses"])
check("bulk_delete_400_refs_error", error_body("/things", "delete", "400") == ERROR_REF)

# 404 belongs to operations that address ONE object. A collection endpoint
# answers "nothing matched" with an empty list, so it can never produce one.
check("list_get_has_no_404", "404" not in error_paths["/things"]["get"]["responses"])
check("list_post_has_no_404", "404" not in error_paths["/things"]["post"]["responses"])
check("bulk_delete_has_no_404", "404" not in bulk_delete["responses"])
check("detail_put_has_404", "404" in error_paths["/things/{id}"]["put"]["responses"])

# An operation carries a requestBody exactly when its handler declared the
# shape, and a declared body is always required. A write handler that declares
# none takes no body, which OpenAPI spells by omitting the member — not by an
# unconstrained object, which says the opposite.
check(
    "declared_body_is_required",
    error_paths["/things"]["post"]["requestBody"]["required"] is True,
    repr(error_paths["/things"]["post"].get("requestBody")),
)
check(
    "declared_bulk_delete_body_is_required",
    bulk_delete["requestBody"]["required"] is True,
    repr(bulk_delete.get("requestBody")),
)
check(
    "undeclared_write_emits_no_request_body",
    "requestBody" not in error_paths["/things/{id}"]["put"],
    repr(error_paths["/things/{id}"]["put"].get("requestBody")),
)
# It still answers 400: a handler that declares no serializer validates what it
# reads by hand, so the status survives the body's removal from the document.
check(
    "undeclared_write_still_has_400",
    "400" in error_paths["/things/{id}"]["put"]["responses"],
    str(sorted(error_paths["/things/{id}"]["put"]["responses"])),
)

# Every $ref in this document resolves too.
error_refs: list[str] = []
collect_refs(error_spec, error_refs)
error_dangling = [
    ref
    for ref in error_refs
    if ref.rsplit("/", 1)[-1] not in error_schemas
    or error_schemas[ref.rsplit("/", 1)[-1]] == {}
]
check("error_spec_refs_resolve", not error_dangling, f"dangling={error_dangling}")


# ── Component-name collisions across modules ──────────────────────────────
#
# Two serializers with the SAME class name in different modules both want
# "<Name>Output". Under a bare-name scheme the first one registered wins and the
# second's $ref silently resolves to the first one's shape.

print("\n=== Component Name Collisions ===")


class CollidingSerializer(Serializer):
    first_only: str = SerializerField()


_other_module = types.ModuleType("hyper_test_other_module")


class _Colliding2(Serializer):
    second_only: int = SerializerField()


# Same class NAME, different module — exactly the shape that used to collide.
_Colliding2.__name__ = "CollidingSerializer"
_Colliding2.__qualname__ = "CollidingSerializer"
_Colliding2.__module__ = _other_module.__name__

collision_schemas: dict[str, dict[str, object]] = {}
first_ref = serializer_to_schema(
    CollidingSerializer, mode="output", schemas=collision_schemas
)
second_schema = serializer_to_schema(
    _Colliding2, mode="output", schemas=collision_schemas
)

first_name = _component_name(CollidingSerializer, "Output")
second_name = _component_name(_Colliding2, "Output")

check(
    "colliding_names_differ",
    first_name != second_name,
    f"{first_name} vs {second_name}",
)
check("first_claimer_keeps_bare_name", first_name == "CollidingSerializerOutput")
check(
    "second_is_module_qualified",
    second_name == "hyper_test_other_module.CollidingSerializerOutput",
    second_name,
)
check(
    "each_component_keeps_its_own_fields",
    set(first_ref["properties"]) == {"first_only"}
    and set(second_schema["properties"]) == {"second_only"},
    f"{first_ref} / {second_schema}",
)
check(
    "same_class_is_stable_across_calls",
    _component_name(CollidingSerializer, "Output") == first_name
    and _component_name(_Colliding2, "Output") == second_name,
)
check(
    "mode_suffix_still_scopes_the_name",
    _component_name(CollidingSerializer, "Input") == "CollidingSerializerInput",
)


# ── Summary ────────────────────────────────────────────────────────────────

print(f"\n{'=' * 60}")
print(f"OpenAPI tests: {passed} passed, {failed} failed")
if errors:
    print("\nFailures:")
    for e in errors:
        print(e)
print(f"{'=' * 60}")

sys.exit(0 if failed == 0 else 1)
