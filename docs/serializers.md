# Serializers

Standalone API serializer layer for shaping request/response data. Supports read/write separation, nested serialization, computed fields, validation, and type coercion.

## Quick Start

```python
from hyperdjango.serializers import Serializer, SerializerField


class UserSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    username: str = SerializerField(min_length=1, max_length=150)
    email: str = SerializerField(max_length=254)
    password: str = SerializerField(write_only=True, min_length=8)


# Serialize (object -> dict for API response)
serializer = UserSerializer(
    obj={"id": 1, "username": "alice", "email": "a@b.com", "password": "hashed"}
)
data = serializer.data
# {"id": 1, "username": "alice", "email": "a@b.com"}  -- password excluded (write_only)

# Deserialize (input dict -> validated data)
serializer = UserSerializer(
    input_data={"username": "alice", "email": "a@b.com", "password": "secret123"}
)
if serializer.is_valid():
    clean = serializer.validated_data
    # {"username": "alice", "email": "a@b.com", "password": "secret123"}  -- id excluded (read_only)
else:
    errors = serializer.errors
```

## SerializerField Options

```python
SerializerField(
    read_only=False,  # Include in output only (not accepted in input)
    write_only=False,  # Accept in input only (not in output)
    required=True,  # Must be present in input (ignored for read_only)
    default=None,  # Default value when missing from input
    source="get_name",  # Source attribute or method name on the object
    min_length=None,  # Minimum string length
    max_length=None,  # Maximum string length
    min_value=None,  # Minimum numeric value
    max_value=None,  # Maximum numeric value
    choices=None,  # Allowed values list
    label=None,  # Human-readable label (for OpenAPI)
    help_text=None,  # Description (for OpenAPI)
)
```

## Computed Fields

Use the `source` parameter to point to a method on the serializer.

```python
class UserSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    first_name: str = SerializerField()
    last_name: str = SerializerField()
    full_name: str = SerializerField(read_only=True, source="compute_full_name")

    def compute_full_name(self, obj):
        return f"{obj.get('first_name', '')} {obj.get('last_name', '')}".strip()


serializer = UserSerializer(obj={"id": 1, "first_name": "Alice", "last_name": "Smith"})
serializer.data["full_name"]  # "Alice Smith"
```

The method receives whatever was passed as `obj`, a dict or a model instance;
handle both when the serializer is used for both:

```python
class ArticleSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    title: str = SerializerField()
    summary: str = SerializerField(read_only=True, source="compute_summary")

    def compute_summary(self, obj):
        content = obj.get("content", "") if isinstance(obj, dict) else obj.content
        return content[:100] + "..." if len(content) > 100 else content
```

## Nested Serializers

Annotate a field with another Serializer subclass for nested serialization.

```python
class AddressSerializer(Serializer):
    city: str = SerializerField()
    country: str = SerializerField()


class UserSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    name: str = SerializerField()
    address: AddressSerializer = SerializerField(read_only=True)


user = {"id": 1, "name": "Alice", "address": {"city": "NYC", "country": "US"}}
serializer = UserSerializer(obj=user)
serializer.data
# {"id": 1, "name": "Alice", "address": {"city": "NYC", "country": "US"}}
```

Nested lists are handled automatically when the source value is a list.

## Many Mode

Serialize/deserialize lists of objects.

```python
users = [
    {"id": 1, "username": "alice", "email": "a@b.com"},
    {"id": 2, "username": "bob", "email": "b@b.com"},
]
serializer = UserSerializer(obj=users, many=True)
data = serializer.data  # List of dicts
```

## Validation

### Field-Level Validation

Constraints are checked automatically during `is_valid()`:

```python
class ProductSerializer(Serializer):
    name: str = SerializerField(min_length=1, max_length=200)
    price: float = SerializerField(min_value=0)
    status: str = SerializerField(choices=["draft", "active", "archived"])


serializer = ProductSerializer(
    input_data={"name": "", "price": -5, "status": "invalid"}
)
serializer.is_valid()  # False
serializer.errors
# {"name": "Minimum length is 1", "price": "Minimum value is 0",
#  "status": "Must be one of: ['draft', 'active', 'archived']"}
```

### Unknown Fields Are Refused

A key the serializer does not declare is refused by name — `is_valid()` is
False and `errors` carries `{"seats": "Unknown field"}`, which a REST view
answers with a 400. A client that sends a field an endpoint does not take
learns so, instead of the key vanishing and the request reporting success for
a change it never made. A declared `read_only` field is known: it is ignored
on input, so a client may send back the representation it read.

A serializer that deliberately takes arbitrary keys (a proxy, a free-form
metadata bag) opts out:

```python
class WebhookPayloadSerializer(Serializer):
    allow_unknown_fields = True
    event: str = SerializerField(max_length=64)
```

### Model-Backed Fields Use the Model's Validator

A `ModelSerializer` field derived from a model column is checked by that
column's own compiled validator — the one the model's constructor and every
ORM write run — so everything the `Field(...)` declares applies: exclusive
`gt`/`lt`, `pattern`, enum membership, lengths, and the control-character
refusal, including for a column an abstract parent or mixin declares. The
`min_value`/`max_value`/`min_length`/`max_length` a `ModelSerializer` field
carries are the documented projection of that declaration (what the OpenAPI
document states) plus anything `extra_kwargs` adds, which is enforced on top.

### Cross-Field Validation

Override `validate()` for multi-field checks.

```python
class DateRangeSerializer(Serializer):
    start: str = SerializerField()
    end: str = SerializerField()

    def validate(self, data):
        if data["start"] > data["end"]:
            raise ValueError("start must be before end")
        return data
```

## Type Coercion

Input values are automatically coerced to match the annotated type:

| Annotation | Coercion                            |
| ---------- | ----------------------------------- |
| `int`      | `int(value)`                        |
| `float`    | `float(value)`                      |
| `bool`     | String `"true"/"1"/"yes"` -> `True` |
| `str`      | `str(value)`                        |

Invalid coercions produce an error (e.g., `"abc"` for `int`).

## Partial Updates

`partial=True` skips the required-field checks for PATCH-style updates: only
the fields present are validated, and `validated_data` holds only those.

```python
serializer = ArticleSerializer(input_data={"title": "New Title"}, partial=True)
if serializer.is_valid():
    # Only "title" in validated_data — other fields not required
    await update_article(article_id, serializer.validated_data)
```

## Context

Pass extra data to computed fields via context.

```python
serializer = UserSerializer(obj=user, context={"request": request})
# Access in compute methods: self.context["request"]
```

## Inheritance

Serializer fields are inherited from parent classes.

```python
class BaseSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    created_at: str = SerializerField(read_only=True)


class ArticleSerializer(BaseSerializer):
    title: str = SerializerField(max_length=200)
    content: str = SerializerField()
    # Inherits id and created_at from BaseSerializer
```

## Field Subsetting

Control which fields appear in output:

```python
class UserSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    username: str = SerializerField()
    email: str = SerializerField()
    bio: str = SerializerField()


# Full serialization
full = UserSerializer(obj=user)
# {"id": 1, "username": "alice", "email": "a@b.com", "bio": "..."}


# For list views, use a separate lightweight serializer
class UserListSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    username: str = SerializerField()
```

## Saving

`save()` turns validated input into an instance: it calls `update(instance,
validated_data)` when the serializer was built with `obj=`, else
`create(validated_data)`. Keyword arguments to `save()` are merged into the
validated data first, which is how server-side values (the owner, the tenant)
are added without trusting the client for them. Both hooks are coroutines you
implement; the base class raises `NotImplementedError`. Calling `save()` before
`is_valid()` raises `RuntimeError`.

```python
class ArticleSerializer(Serializer):
    id: int = SerializerField(read_only=True)
    title: str = SerializerField(max_length=200)
    body: str = SerializerField()

    async def create(self, validated_data):
        article = Article(**validated_data)
        await article.save()
        return article

    async def update(self, instance, validated_data):
        for name, value in validated_data.items():
            setattr(instance, name, value)  # field names come from validated_data
        await instance.save()
        return instance


serializer = ArticleSerializer(input_data=payload)
serializer.is_valid(raise_exception=True)
article = await serializer.save(author_id=request.user.id)
```

`ModelSerializer` (in `hyperdjango.rest`) implements both hooks for its model.

### Relational fields

`is_valid()` is synchronous, but a relational field (`PrimaryKeyRelatedField`,
`SlugRelatedField`) has to ask the database whether the referenced row exists.
`await serializer.avalidate_relations()` is that second phase: run it after
`is_valid()` returns True. It replaces each relational value in
`validated_data` with the resolved one (a slug becomes a primary key) or records
a field error, and returns whether no error was recorded. A serializer with no
relational fields returns at once, so calling it unconditionally is cheap. The
REST create/update mixins call it for you.

```python
serializer = BookSerializer(input_data=payload)
if serializer.is_valid() and await serializer.avalidate_relations():
    book = await serializer.save()
else:
    return Response.json({"errors": serializer.errors}, status=400)
```

## API Reference

### Serializer

`Serializer(obj=None, input_data=None, many=False, partial=False, context=None)`

| Property/Method                     | Description                                                                                                  |
| ----------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `.data`                             | Serialized output (dict, or list for `many=True`)                                                            |
| `.is_valid(raise_exception=False)`  | Validate `input_data`; returns bool. With `raise_exception=True` a refusal raises the unified 400 (`HTTPException` carrying the `errors` map) |
| `.validated_data`                   | Validated input; `RuntimeError` before `is_valid()`                                                          |
| `.errors`                           | Validation errors dict (field name → message); `RuntimeError` before `is_valid()`                            |
| `.validate(data)`                   | Override for cross-field validation; raise `ValueError` to refuse                                            |
| `await .avalidate_relations()`      | Second, async phase for relational fields (above); returns bool                                              |
| `await .save(**kwargs)`             | `update()` when built with `obj=`, else `create()`, with `kwargs` merged into the validated data             |
| `await .create(validated_data)`     | Override: build and return a new instance                                                                     |
| `await .update(instance, validated_data)` | Override: apply the data to `instance` and return it                                                   |
| `allow_unknown_fields`              | Class attribute, default `False`: an undeclared input key is refused by name                                 |
