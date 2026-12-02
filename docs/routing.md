# URL Routing

HyperDjango uses a native Zig radix trie router for URL pattern matching -- 834ns per resolve for a static route, 1,036ns with one path parameter.

## Basic Routing

```python
from hyperdjango import HyperApp

app = HyperApp("myapp")


@app.get("/")
async def index(request):
    return {"message": "Home"}


@app.get("/about")
async def about(request):
    return {"page": "About"}


@app.post("/contact")
async def contact(request):
    data = await request.json()
    return {"received": True}
```

Views can return dicts or lists directly -- they are auto-serialized to JSON responses.

## Route Decorators

HyperDjango provides method-specific decorators on both `HyperApp` and `Router`:

### @app.get(pattern, name=None)

Register a GET handler:

```python
@app.get("/users")
async def list_users(request):
    return {"users": []}
```

GET routes also automatically respond to HEAD requests.

### @app.post(pattern, name=None)

Register a POST handler:

```python
@app.post("/users")
async def create_user(request):
    data = await request.json()
    return Response.json({"id": 1}, status=201)
```

### @app.put(pattern, name=None)

Register a PUT handler (full replacement):

```python
@app.put("/users/{id:int}")
async def replace_user(request, id: int):
    data = await request.json()
    return {"updated": id}
```

### @app.patch(pattern, name=None)

Register a PATCH handler (partial update):

```python
@app.patch("/users/{id:int}")
async def patch_user(request, id: int):
    data = await request.json()
    return {"patched": id}
```

### @app.delete(pattern, name=None)

Register a DELETE handler:

```python
@app.delete("/users/{id:int}")
async def delete_user(request, id: int):
    return Response.json({"deleted": id}, status=200)
```

### @app.route(pattern, methods=None, name=None)

Register a handler for multiple HTTP methods:

```python
@app.route("/items/{id:int}", methods=["GET", "PUT", "DELETE"])
async def item(request, id: int):
    if request.method == "GET":
        return await get_item(id)
    elif request.method == "PUT":
        return await update_item(request, id)
    elif request.method == "DELETE":
        return await delete_item(id)
```

If `methods` is not specified, defaults to `["GET"]`.

## Path Parameters

Capture URL segments as typed parameters. Parameters use `{name:type}` syntax.

```python
@app.get("/users/{id:int}")
async def get_user(request, id: int):
    return {"user_id": id}


@app.get("/articles/{slug:str}")
async def get_article(request, slug: str):
    return {"slug": slug}


@app.get("/files/{filepath:path}")
async def get_file(request, filepath: str):
    # filepath can contain slashes: "docs/2024/report.pdf"
    return Response.file(filepath)
```

### Built-in Converters

| Converter       | Matches                            | Example                  | Python Type |
| --------------- | ---------------------------------- | ------------------------ | ----------- |
| `str` (default) | Non-empty string without `/`       | `{name}` or `{name:str}` | `str`       |
| `int`           | `[+-]?[0-9]+` within the i64 range | `{id:int}`               | `int`       |
| `float`         | Finite decimal/exponent literal    | `{x:float}`              | `float`     |
| `bool`          | Exactly `true`, `false`, `1`, `0`  | `{on:bool}`              | `bool`      |
| `slug`          | ASCII letters, digits, `-`, `_`    | `{slug:slug}`            | `str`       |
| `uuid`          | 8-4-4-4-12 hex, either case        | `{pk:uuid}`              | `str`       |
| `path`          | Non-empty string including `/`     | `{filepath:path}`        | `str`       |

When `str` is the type, you can omit it: `{name}` is equivalent to `{name:str}`.

A segment that does not read as its converter does not match the route, so
`/items/abc`, `/items/1.5` and `/items/99999999999999999999` on `{id:int}` get
the same 404 as a path nothing serves — never a handler call with a stand-in
value. The native server, the native WebSocket upgrade and ASGI dispatch judge
a segment by one grammar (`zig/src/path_param.zig`), percent-decoded, so
`/items/%31` is `/items/1` everywhere.

That split is the contract: the path's SHAPE decides whether a route describes
the request (a segment that is not the converter's text is the 404 above), and
the handler's input bounds decide whether a well-formed value is one it takes —
an `int` id past its table's key range (`bounded_row_id`,
`Field(le=row_id_ceiling(Model))`) is a 400 naming the parameter.

**A path served by other methods is a 405.** `POST /items/7` where only `GET`
and `DELETE` serve `/items/{id:int}` answers `405 Method Not Allowed` with
`Allow: GET, HEAD, DELETE` and the unified error body, on the native server and
ASGI alike. `HEAD` is listed wherever `GET` is (the GET route answers it). The
methods are judged as a request would be, so `/items/abc` is served by no
method and stays a 404 for every one. An `OPTIONS` no route registered keeps
the "nobody claimed this" 404 (after CORS middleware has had its chance at a
preflight), and the entry point the application installs for that is not
listed in `Allow`. A route registered only under a non-standard method
(WebDAV verbs) is not listed. With the Django catch-all mounted, a request this
application does not serve goes to Django instead.

A `uuid` segment is matched in either case — RFC 4122 §3 makes UUID text
input case-insensitive, so `/items/166B4751-D702-4FB9-9A2A-CD6B69ED18D7` names
the same identifier as its lower-case spelling. The handler receives the text
as sent: the value is a `str`, and the text the client wrote is the one that
round-trips through `reverse()` and a redirect. PostgreSQL's `uuid` input reads
either case, so a lookup by it finds the row; compare with `uuid.UUID(value)`
when two spellings must be equal in Python.

### Application Converters

An application adds a converter by adding an entry to `Route.CONVERTERS` —
`(callable, pattern)` — before it registers the routes that use it:

```python
from hyperdjango.router import Route

Route.CONVERTERS["hex"] = (lambda text: int(text, 16), r"([0-9a-f]+)")


@app.get("/colors/{rgb:hex}")
async def color(request, rgb: int): ...
```

The pattern is the match test and the callable makes the value: a segment the
pattern does not fully match, or that the callable refuses by raising
`ValueError` or `TypeError`, does not match the route, and the request gets
the same 404 an unmatched path gets. Every dispatch path applies it the same
way — ASGI dispatch and the TestClient through the router's resolve, the
native server just before the handler runs (it hands the segment through as
its percent-decoded text and Python runs the converter), and the native
WebSocket upgrade before any `101`. A converter that raises anything else is a 500. Built-in converters stay native; only a route that declares an
application converter pays for a Python call.

`path` is the only converter whose value spans segments — it takes every
remaining segment of the URL, joined with `/`. Because there is nothing left
for a later segment to match, it has to be the LAST segment of the pattern;
`/docs/{rest:path}/edit` is refused at registration rather than registered as
something it does not say. A segment of `.` or `..`, in any spelling, is
refused by the match itself, so a `path` route never hands a handler a value
that walks out of the tree it names.

Type conversion happens automatically. If a value cannot be converted (e.g., `"abc"` for `int`), the route does not match and the router continues looking for other matches.

### Multiple Parameters

```python
@app.get("/users/{user_id:int}/posts/{post_id:int}")
async def user_post(request, user_id: int, post_id: int):
    return {"user": user_id, "post": post_id}


@app.get("/archive/{year:int}/{month:int}/{slug:str}")
async def archive_post(request, year: int, month: int, slug: str):
    return {"year": year, "month": month, "slug": slug}
```

## Router Class

The `Router` class provides modular route organization. Create routers for different sections of your application and mount them with prefixes.

```python
from hyperdjango.router import Router

# API routes in a separate module
api = Router()


@api.get("/users")
async def list_users(request):
    return await User.objects.all()


@api.get("/users/{id:int}")
async def get_user(request, id: int):
    return await User.objects.get(id=id)


@api.post("/users")
async def create_user(request):
    data = await request.json()
    return Response.json(await User.objects.create(**data), status=201)
```

### Router Methods

The `Router` class has the same decorator methods as `HyperApp`:

- `router.get(pattern, name=None)`
- `router.post(pattern, name=None)`
- `router.put(pattern, name=None)`
- `router.patch(pattern, name=None)`
- `router.delete(pattern, name=None)`
- `router.route(pattern, methods=None, name=None)`

## app.router.include() -- Mounting Sub-Routers

Mount a sub-router at a URL prefix:

```python
# Mount the API router at /api/v1
app.router.include("/api/v1", api)
# Routes: /api/v1/users, /api/v1/users/{id}
```

### With Namespace

Add a namespace for reverse URL resolution:

```python
app.router.include("/api/v1", api, namespace="api")
# Reverse: app.router.reverse("api:list_users") -> "/api/v1/users"
```

### Mounting Route Tuples

You can also mount a list of `(method, pattern, handler, name)` tuples:

```python
app.router.include(
    "/blog",
    [
        ("GET", "/", list_posts, "list"),
        ("GET", "/{id:int}", post_detail, "detail"),
        ("POST", "/", create_post, "create"),
    ],
    namespace="blog",
)
```

### Nested Includes

Routers can include other routers for deep nesting:

```python
# users/routes.py
users = Router()


@users.get("/")
async def list_users(request):
    return {"users": []}


@users.get("/{id:int}")
async def get_user(request, id: int):
    return {"id": id}


# api/routes.py
api = Router()
api.include("/users", users, namespace="users")

# app.py
app.router.include("/api/v1", api, namespace="api")
# Reverse: app.router.reverse("api:users:get_user", id=42) -> "/api/v1/users/42"
```

## URL Namespacing

Name your routes for reverse URL lookup:

```python
@app.get("/articles/", name="article_list")
async def article_list(request):
    return render(request, "articles/list.html")


@app.get("/articles/{id:int}/", name="article_detail")
async def article_detail(request, id: int):
    return render(request, "articles/detail.html")
```

When routes are included with a namespace, names are prefixed: `namespace:name`.

## Reverse URL Lookup

Generate URLs from route names:

```python
# Simple reverse
url = app.router.reverse("article_detail", id=42)
# "/articles/42/"

# Namespaced reverse
url = app.router.reverse("blog:detail", id=7)
# "/blog/7"
```

### reverse() API

```python
url = app.router.reverse(name, **kwargs)
```

- `name` -- Route name string (supports `namespace:name` format)
- `**kwargs` -- Path parameter values to substitute
- Returns the URL path string
- Raises `ValueError` if the route name is not found

### In Templates

```
{{ url_for("article_detail", id=42) }}
```

## WebSocket Routes

Register WebSocket handlers with `@app.websocket()`:

```python
@app.websocket("/ws/chat/{room}")
async def chat(ws):
    await ws.accept()
    room = ws.path_params["room"]
    while True:
        msg = await ws.receive_text()
        await ws.send_text(f"[{room}] {msg}")
```

WebSocket handlers receive a `WebSocket` object (not a `Request`), and are always
called with exactly that one argument. The `ws` object provides:

- `await ws.accept()` -- Accept the WebSocket connection
- `await ws.receive_text()` -- Receive a text message
- `await ws.receive_bytes()` -- Receive binary data
- `await ws.send_text(data)` -- Send a text message
- `await ws.send_bytes(data)` -- Send binary data
- `async for msg in ws.iter_text()` -- Iterate over text messages
- `await ws.close(code=1000)` -- Close the connection

WebSocket routes resolve through the same radix trie HTTP routes use, so they
support the same path parameters, the same `{name:converter}` annotations and the
same trailing `*rest` wildcard. Captured values arrive as `ws.path_params`,
converted to the declared type; a segment that fails its converter is a `404`
written before the handshake. The connection also carries `ws.query_params`,
`ws.cookies` and a `ws.client_ip` resolved by the trusted-proxy policy — see
[WebSockets](websocket.md).

## Channel Routes

Bridge WebSocket connections to the Channel layer for pub/sub:

```python
@app.channel("/ws/notifications/{user_id}")
async def on_message(text, channel, ws):
    # Messages received from the client
    await channel.publish({"user": ws.path_params["user_id"], "text": text})
```

Channel routes automatically:

1. Accept the WebSocket connection
2. Subscribe to a channel derived from the URL path
3. Forward published messages to the WebSocket client
4. Call your handler when the client sends a message

The channel name is derived from the **whole** pattern with each parameter
replaced by its captured value, joined with `:` — `/ws/chat/{room}` with
`room=general` subscribes to `ws:chat:general`, and `/ws/chat/lobby` subscribes
to a different channel again. That is what gives you a room per URL with no
wiring, and what keeps `/ws/chat/{room}` and `/ws/game/{room}` from sharing a
channel when both are asked for `lobby`.

Name it yourself with `channel_name=`; `{param}` placeholders in that name are
substituted the same way. `guard=` takes the same pre-upgrade policy callable
`@app.websocket()` takes.

```python
# Auto-publishes received text as JSON
@app.channel("/ws/chat/{room}", channel_name="chat:{room}")
async def on_connect(ws, channel):
    print(f"Client connected to {channel.name}")
```

## Health Check Routes

Mount liveness and readiness probes:

```python
app.mount_health()
# GET /health -> liveness (always 200 if process is running)
# GET /ready  -> readiness (checks DB + custom checks)
```

Customize paths:

```python
app.mount_health("/healthz", "/readyz")
```

### Liveness Response

```json
{ "status": "ok" }
```

Always returns 200 if the process is alive.

### Readiness Response

```json
{
  "status": "ok",
  "checks": {
    "database": "ok",
    "cache": "ok"
  }
}
```

Returns 200 if all checks pass, 503 if any check fails. The database check runs `SELECT 1` automatically when a database is configured.

### Custom Health Checks

Register custom checks via `app._health_checks`:

```python
async def check_cache():
    try:
        await cache.get("health_check_key")
        return True
    except Exception:
        return False


app._health_checks["cache"] = check_cache
```

## Static File Routes

There is one static file server, `StaticFilesMiddleware`
([Static Files](static-files.md)): ETag and `If-None-Match` / `If-Modified-Since`
304s, `Cache-Control`, gzip, a bounded in-memory cache, and a refusal of any
path that leaves its directories. It serves under `STATIC_URL`'s path
(`/static/` by default).

### One directory: `static=`

```python
app = HyperApp("myapp", static="static")
# Serves /static/* from the static/ directory
```

`static=` builds a `StaticFilesMiddleware` over the directory. It answers a
`GET` or `HEAD` under the static path that no route claimed (on the native
server, through the route `run()` registers for that path); a path outside it
is never looked up in the directory.

### More directories, or the collected root

For several source directories, the `collectstatic` root with content-hashed
names, or long-lived immutable caching, install the middleware yourself:

```python
from hyperdjango.staticfiles import StaticFilesMiddleware

app.use(
    StaticFilesMiddleware(
        static_root="staticfiles",
        max_age=31536000,
        immutable=True,
    )
)
```

## File-Based Routes

A directory of view modules (`HyperApp(views=...)`, else the
`FILE_ROUTING_DIR` setting, default `views`) is a route table by convention,
read by one scanner (`hyperdjango.routing.scan`) for both fronts: a HyperApp
(`hyperdjango.routing.file_router`) and Django urlpatterns
(`hyperdjango.routing.discover_file_routes`). One tree gives the same paths,
names and parameter types on both:

| File                  | HyperApp route           | Django route           | Name         |
| --------------------- | ------------------------ | ---------------------- | ------------ |
| `views/index.py`      | `/`                      | `''`                   | `index`      |
| `views/about.py`      | `/about`                 | `about/`               | `about`      |
| `views/users/[id].py` | `/users/{id:int}`        | `users/<int:id>/`      | `users-id`   |
| `views/blog/[slug].py`| `/blog/{slug:slug}`      | `blog/<slug:slug>/`    | `blog-slug`  |
| `views/api/health.py` | `/api/health`            | `api/health/`          | `api-health` |

A segment `[name]` (or `{name}`) is a parameter typed by its name: `id`, `pk`,
`year`, `month`, `day` are `int`, `slug` is `slug`, `uuid` is `uuid`, anything
else `str`. Files and directories starting with `_` or `.` are skipped. A
module exports `get` … `delete` (one route per method), or `view` for every
method; a Django tree may also export a class-based view.

## Route Listing

View all registered routes with the CLI:

```bash
uv run hyper routes
```

Output:

```
GET  /                    index
GET  /articles/           article_list
GET  /articles/{id:int}/  article_detail
POST /articles/           article_create
GET  /api/v1/users        list_users
GET  /api/v1/users/{id}   get_user
```

Shows method, pattern, and handler/route name for every registered route.

## Wildcard Patterns

The `path` converter acts as a wildcard, matching everything including slashes:

```python
@app.get("/docs/{filepath:path}")
async def serve_docs(request, filepath: str):
    # filepath matches: "guide/getting-started"
    #                    "api/v2/reference.html"
    return Response.file(f"docs/{filepath}")
```

## Performance

The native Zig radix trie router delivers:

- **834ns** static, **1,036ns** with one path parameter, **1,456ns** with three
- **Zero allocations** for static routes
- **Compile-time optimized** pattern matching
- **O(log n)** parameterized routing instead of linear regex scanning

The router is finalized (compressed paths, sorted children) once, when the application prepares to serve: `app.run()`, every other serving path's startup, or the first request a `TestClient` sends. All routes must be registered before then. (`app.listen()` is unrelated: it subscribes to a PostgreSQL `LISTEN` channel.)

### Static vs Dynamic Routes

Static routes (no parameters) use a hash map for O(1) lookup. Dynamic routes (with `{param}` segments) use the radix trie. The native extension is required, so there is no regex fallback.

### Benchmarks

| Operation             | Time     | Notes                      |
| --------------------- | -------- | -------------------------- |
| Static route resolve  | ~100ns   | Hash map lookup            |
| Dynamic route resolve | ~1,036ns | Radix trie traversal       |
| Route registration    | ~1us     | One-time cost at startup   |
| Finalization          | ~10us    | Called once before serving |

## Class-Based View Registration

CBVs use `as_view()` to create a handler compatible with the router:

```python
from hyperdjango.views import ListView, DetailView

app.get("/products/")(ProductList.as_view())
app.get("/products/{id:int}/")(ProductDetail.as_view())
app.route("/products/new", methods=["GET", "POST"])(ProductCreate.as_view())
```

See [Class-Based Views](class-based-views.md) for full documentation.
