# OpenAPI & API Documentation

Auto-generate OpenAPI 3.1 specs and interactive Swagger UI from your routes and serializers.

## Quick Start

```python
from hyperdjango import HyperApp
from hyperdjango.openapi import mount_docs

app = HyperApp("My API")
mount_docs(app)

# GET /docs         → Swagger UI (interactive API explorer)
# GET /openapi.json → OpenAPI 3.1 JSON spec
```

## Request Bodies

A handler declares its body once, and the document is generated from that
declaration — there is no second, documentation-only annotation to keep in step.

- **A validation model** (`hyperdjango.validation.core.BaseModel`) is declared
  as the type of a handler parameter. Dispatch reads and validates the body
  into it (JSON or a form post, by `Content-Type`), the native server
  pre-validates it under `PRE_VALIDATION`, and the operation's `requestBody` is
  the model's own JSON Schema, registered under `#/components/schemas` with
  every model it nests, for `application/json`,
  `application/x-www-form-urlencoded` and `multipart/form-data`.
- **A serializer** is declared with `@api_input(Serializer)` (below); its
  `requestBody` is `application/json`.

```python
from hyperdjango import HyperApp, Response
from hyperdjango.openapi import generate_openapi
from hyperdjango.validation.core import BaseModel, Field

app = HyperApp(title="Notes")


class Contact(BaseModel):
    email: str = Field(min_length=3)


class NoteIn(BaseModel):
    title: str = Field(min_length=1, max_length=200)
    body: str = ""
    contact: Contact | None = None


@app.post("/notes")
async def create_note(request, note: NoteIn):
    return Response.json({"title": note.title}, status=201)


spec = generate_openapi(app)
# spec["paths"]["/notes"]["post"]["requestBody"]["content"]["application/json"]
#   == {"schema": {"$ref": "#/components/schemas/NoteIn"}}
# spec["components"]["schemas"]["Contact"] is the nested model's schema
```

Every operation with a declared body also documents the unified 400 its
refusal answers with. See [Request bodies](patterns.md#request-bodies) for the
form rules and `read_body` for a handler that answers its own refusal.

## Serializer-Driven Schemas

The OpenAPI generator reads Serializer field metadata to produce accurate request/response schemas with constraints, types, and descriptions.

### Defining Serializers

```python
from hyperdjango.serializers import Serializer, SerializerField


class UserSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    username: str = SerializerField(min_length=1, max_length=150)
    email: str = SerializerField(
        max_length=254,
        label="Email Address",
        help_text="User's primary email",
    )
    password: str = SerializerField(write_only=True, min_length=8)
    role: str = SerializerField(choices=["admin", "user", "moderator"])
```

### Binding Serializers to Routes

Use `@api_input` and `@api_output` decorators to bind serializers to routes:

```python
from hyperdjango.openapi import api_input, api_output


@app.post("/users")
@api_input(UserCreateSerializer)
@api_output(UserSerializer)
async def create_user(request):
    data = await request.json()
    serializer = UserCreateSerializer(input_data=data)
    if serializer.is_valid():
        user = await User.objects.create(**serializer.validated_data)
        return UserSerializer(obj=user).data
    return Response.json(serializer.errors, status=400)


@app.get("/users/{id:int}")
@api_output(UserSerializer)
async def get_user(request, id: int):
    user = await User.objects.get(id=id)
    return UserSerializer(obj=user).data
```

### Generated Schema

The UserSerializer above produces:

**Response schema** (excludes write_only fields):

```json
{
  "type": "object",
  "properties": {
    "id": { "type": "integer" },
    "username": { "type": "string", "minLength": 1, "maxLength": 150 },
    "email": {
      "type": "string",
      "maxLength": 254,
      "title": "Email Address",
      "description": "User's primary email"
    },
    "role": { "type": "string", "enum": ["admin", "user", "moderator"] }
  }
}
```

**Request schema** (excludes read_only fields, includes required array):

```json
{
  "type": "object",
  "properties": {
    "username": { "type": "string", "minLength": 1, "maxLength": 150 },
    "email": { "type": "string", "maxLength": 254 },
    "password": { "type": "string", "minLength": 8 },
    "role": { "type": "string", "enum": ["admin", "user", "moderator"] }
  },
  "required": ["username", "email", "password", "role"]
}
```

Note how `id` is excluded from input (read_only) and `password` is excluded from output (write_only).

## Nested Serializers

Nested serializers generate `$ref` components:

```python
class AddressSerializer(Serializer):
    street: str = SerializerField()
    city: str = SerializerField()
    zip_code: str = SerializerField(max_length=10)


class ProfileSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    name: str = SerializerField(max_length=100)
    address: AddressSerializer = SerializerField(read_only=True)
```

Generates:

```json
{
  "ProfileSerializerOutput": {
    "type": "object",
    "properties": {
      "id": { "type": "integer" },
      "name": { "type": "string", "maxLength": 100 },
      "address": { "$ref": "#/components/schemas/AddressSerializer" }
    }
  },
  "AddressSerializer": {
    "type": "object",
    "properties": {
      "street": { "type": "string" },
      "city": { "type": "string" },
      "zip_code": { "type": "string", "maxLength": 10 }
    }
  }
}
```

## Field Constraints

All SerializerField constraints are mapped to OpenAPI:

| SerializerField Option | OpenAPI Schema                            |
| ---------------------- | ----------------------------------------- |
| `min_length=N`         | `minLength: N`                            |
| `max_length=N`         | `maxLength: N`                            |
| `min_value=N`          | `minimum: N`                              |
| `max_value=N`          | `maximum: N`                              |
| `choices=[...]`        | `enum: [...]`                             |
| `label="..."`          | `title: "..."`                            |
| `help_text="..."`      | `description: "..."`                      |
| `default=value`        | `default: value` (input schemas only)     |
| `read_only=True`       | Excluded from input schema                |
| `write_only=True`      | Excluded from output schema               |
| `required=True`        | Added to `required` array (input schemas) |

## Type Mapping

| Python Type  | OpenAPI Type | Format      |
| ------------ | ------------ | ----------- |
| `str`        | `string`     | —           |
| `int`        | `integer`    | —           |
| `float`      | `number`     | `double`    |
| `bool`       | `boolean`    | —           |
| `datetime`   | `string`     | `date-time` |
| `date`       | `string`     | `date`      |
| `time`       | `string`     | `time`      |
| `Decimal`    | `string`     | `decimal`   |
| `UUID`       | `string`     | `uuid`      |
| `bytes`      | `string`     | `binary`    |
| `dict`       | `object`     | —           |
| `frozendict` | `object`     | —           |
| `list`       | `array`      | —           |

### Composite annotations

Container, union and enum annotations are mapped structurally rather than
flattened to a scalar. The generated document is OpenAPI 3.1 (JSON Schema), so
"may be null" is the `null` type joined into `type` — not 3.0's `nullable`
keyword.

| Python annotation       | OpenAPI schema                                                    |
| ----------------------- | ----------------------------------------------------------------- | --------- |
| `int \| None`           | `{"type": ["integer", "null"]}` — and dropped from `required`     |
| `Optional[str]`         | `{"type": ["string", "null"]}`                                    |
| `int \| str`            | `{"anyOf": [{"type": "integer"}, {"type": "string"}]}`            |
| `list[int]`             | `{"type": "array", "items": {"type": "integer"}}`                 |
| `set[str]`              | array with `uniqueItems: true`                                    |
| `tuple[int, ...]`       | array with a single `items`                                       |
| `tuple[int, str]`       | array with `prefixItems` plus `minItems`/`maxItems`               |
| `dict[str, int]`        | `{"type": "object", "additionalProperties": {"type": "integer"}}` |
| `frozendict[str, int]`  | `{"type": "object", "additionalProperties": {"type": "integer"}}` |
| `Annotated[T, ...]`     | the schema of `T` (metadata arms are ignored)                     |
| an `enum.Enum` subclass | `{"type": <member type>, "enum": [<member values>]}`              |
| a `Serializer` subclass | `{"$ref": "#/components/schemas/<Name>Input                       | Output"}` |
| a dataclass             | `{"$ref": ...}` to a generated object component                   |

An annotation none of these describe emits `{}` — the JSON Schema for "any
value". A generated client enforces whatever the document says, so an unmapped
type is left unconstrained rather than declared a string it is not.

`SerializerField(allow_null=True)` states nullability the annotation does not
carry (a `str` field over a NULLable column, or one a write path may clear): the
schema is widened to accept null and the field leaves `required`.

Handler return annotations go through the same mapping, so
`-> list[BookSerializer]` documents an array of `$ref`s and `-> HealthReport`
(a dataclass) registers and references a component. `-> Response` describes the
HTTP envelope rather than a body and stays an unconstrained object.

## Path Parameters

Path parameters from URL patterns are auto-detected with correct types:

```python
@app.get("/users/{id:int}")
async def get_user(request, id: int): ...
```

Generates:

```json
{
  "parameters": [
    {
      "name": "id",
      "in": "path",
      "required": true,
      "schema": { "type": "integer" }
    }
  ]
}
```

## Error Responses

Standard error responses are auto-generated:

- **400** — Validation error, on every operation that accepts a request body:
  POST/PUT/PATCH always, plus any other method whose handler declares a request
  serializer (a bulk `DELETE` taking a list of ids). A failed path-parameter
  conversion is deliberately **not** documented as 400 — the router treats an
  unconvertible parameter as a non-match, so it answers 404.
- **404** — Not found, on a route addressing a single object (one carrying a
  path parameter). A collection endpoint answers "nothing matched" with an
  empty list and has no way to produce a 404.
- **405** — only where a method is really refused: a route registered under a
  method its class-based handler does not implement. `APIRouter` registers one
  route per method a viewset implements, so an unsupported method there matches
  no route and the answer is a 404 — publishing a 405 for it would send a
  client down a branch that never arrives, while the 404 it does get reads as
  "resource gone" rather than "wrong method".
- **406** — content negotiation, on every REST (viewset/APIView) operation.
- **415** — body parsing, on every REST operation that reads a body.
- POST routes get **201** instead of **200**
- DELETE routes get **204** (no body)

Routes under a declared HTML surface are not documented at all. `HyperAdmin`
declares its own mount — `app.mark_html_surface(prefix)`, which any
server-rendered section of your own can call too — because the panel answers
HTML pages and HTML 400/403/404 bodies: describing those as JSON operations
sharing the `Error` component would say the opposite of what they do.

Every error response shares one `Error` component rather than repeating the body
shape inline, so a generated client gets a single error model instead of one
anonymous model per response:

```json
{
  "components": {
    "schemas": {
      "Error": {
        "type": "object",
        "properties": {
          "detail": { "type": "string" },
          "status": { "type": "integer" },
          "errors": { "type": "object" }
        },
        "required": ["detail", "status"]
      }
    }
  },
  "paths": {
    "/books/{id}": {
      "get": {
        "responses": {
          "404": {
            "description": "Not found",
            "content": {
              "application/json": {
                "schema": { "$ref": "#/components/schemas/Error" }
              }
            }
          }
        }
      }
    }
  }
}
```

## Component Names

Serializer components are named `<ClassName>Input` / `<ClassName>Output` — the
two modes are different shapes (read-only vs write-only fields, different
`required` lists), so each gets its own component and nested `$ref`s resolve to
the mode that matches their parent.

Two identically-named classes in different modules would otherwise both claim
the same component name, and the second one's `$ref` would silently resolve to
the first one's shape. The first class to claim a bare name keeps it; any other
class of that name is qualified with its module path
(`myapp.api.BookSerializerOutput`), so every `$ref` names exactly one class.

## Authentication Schemes

The generator auto-detects auth middleware and adds security scheme definitions:

```json
{
  "components": {
    "securitySchemes": {
      "sessionAuth": {
        "type": "apiKey",
        "in": "cookie",
        "name": "session"
      },
      "apiKeyAuth": {
        "type": "apiKey",
        "in": "header",
        "name": "X-API-Key"
      }
    }
  }
}
```

Each guarded operation also states its own `security`, read from its
`@guard(...)`: a route guarded by `Require.org_scope("pager.services.write")`
lists that scope on the API-key scheme beside the session (a person is not
scope-limited) -- `[{"sessionAuth": []}, {"apiKeyAuth": ["pager.services.write"]}]`
-- and a sessions-only route (`Require.session()` / `session_caller()`) names
the session scheme alone. An operation whose guard says neither keeps the
document's default. Generated docs and clients read the scope a key must
carry for each route from there.

## Tags

Routes are auto-tagged by their first URL segment:

- `/users/...` → tag: `users`
- `/articles/...` → tag: `articles`
- `/api/v1/...` → tag: `api`

## Customization

### mount_docs() Options

```python
mount_docs(
    app,
    path="/docs",  # Swagger UI URL
    openapi_path="/openapi.json",  # JSON spec URL
    title="My API",  # Override app title
    version="2.0.0",  # API version
    description="Production API for My Service",
)
```

### Programmatic Spec Generation

```python
from hyperdjango.openapi import generate_openapi

spec = generate_openapi(
    app,
    title="My API",
    version="1.0.0",
    description="API documentation",
)

# spec is a dict — serialize to JSON, YAML, or use directly
import json

print(json.dumps(spec, indent=2))
```

### serializer_to_schema()

Convert any Serializer to an OpenAPI schema programmatically:

```python
from hyperdjango.openapi import serializer_to_schema

# Output schema (for responses)
output = serializer_to_schema(UserSerializer, mode="output")

# Input schema (for requests)
input_schema = serializer_to_schema(UserSerializer, mode="input")
```

## Complete Example

```python
from hyperdjango import HyperApp, Response
from hyperdjango.serializers import Serializer, SerializerField, PublicIDSerializer
from hyperdjango.openapi import mount_docs, api_input, api_output
from hyperdjango.shortcuts import get_object_or_404

app = HyperApp("Blog API", database="postgres://localhost/blog")


# Serializers
class ArticleCreateSerializer(Serializer):
    title: str = SerializerField(min_length=1, max_length=200, label="Title")
    content: str = SerializerField(label="Content", help_text="Markdown supported")
    published: bool = SerializerField(default=False)


class ArticleSerializer(PublicIDSerializer):
    title: str = SerializerField()
    content: str = SerializerField()
    published: bool = SerializerField()
    views: int = SerializerField(read_only=True)
    created_at: str = SerializerField(read_only=True)


# Routes
@app.get("/articles")
@api_output(ArticleSerializer)
async def list_articles(request):
    """List all published articles."""
    articles = await Article.objects.filter(published=True).all()
    return ArticleSerializer(obj=articles, many=True).data


@app.post("/articles")
@api_input(ArticleCreateSerializer)
@api_output(ArticleSerializer)
async def create_article(request):
    """Create a new article."""
    serializer = ArticleCreateSerializer(input_data=await request.json())
    if not serializer.is_valid():
        return Response.json(serializer.errors, status=400)
    article = await Article.objects.create(**serializer.validated_data)
    return Response.json(ArticleSerializer(obj=article).data, status=201)


@app.get("/articles/{id:int}")
@api_output(ArticleSerializer)
async def get_article(request, id: int):
    """Get a single article by ID."""
    article = await get_object_or_404(Article, id=id)
    return ArticleSerializer(obj=article).data


# Mount docs
mount_docs(app, title="Blog API", version="1.0.0")

app.run()
```

Visit `http://localhost:8000/docs` to see the interactive Swagger UI with full schema documentation.
