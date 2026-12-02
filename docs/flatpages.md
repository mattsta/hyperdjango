# Flat Pages

Simple CMS pages served from PostgreSQL with O(1) in-memory lookup. Replaces
`django.contrib.flatpages`.

---

## Overview

Flatpages are database-backed static pages (about, terms of service, privacy policy,
etc.) that can be created and updated without deploying code. A page is a
`FlatPage` row, cached in a thread-safe in-memory `FlatPageRegistry`. A route
serves them — one catch-all route serves them all — or a middleware serves one
for a request the application answered 404.

```python
from hyperdjango.flatpages import FlatPage, FlatPageMiddleware, FlatPageRegistry
```

---

## Data Model

### FlatPage

A model (`TimestampMixin`, table `hyperdjango_flatpages`). Its table is
`hyper setup`'s, like every model's: importing `hyperdjango.flatpages` registers
it, and `hyper setup --app ...` creates it.

```python
page = FlatPage(
    url="/about/",
    title="About Us",
    content="<h1>About</h1><p>Welcome to our site.</p>",
    template_name="flatpages/default.html",
    registration_required=False,
    is_active=True,
)
```

| Field                   | Type   | Default                    | Description                  |
| ----------------------- | ------ | -------------------------- | ---------------------------- |
| `url`                   | `str`  | --                         | URL path (primary key)       |
| `title`                 | `str`  | --                         | Page title (text)            |
| `content`               | `str`  | `""`                       | HTML content, as written     |
| `template_name`         | `str`  | `"flatpages/default.html"` | Template to render with      |
| `registration_required` | `bool` | `False`                    | Require authenticated user   |
| `is_active`             | `bool` | `True`                     | Only active pages are served |

`content` is HTML its author (an operator, through the admin or a seed) wrote
and is served as such; `title` is text and is escaped wherever the platform
renders it.

### Template Context

`page.to_context()` returns a dict with all fields for use in templates:

```python
ctx = page.to_context()
# {"url": "/about/", "title": "About Us", "content": "...", ...}
```

---

## FlatPageRegistry

Thread-safe in-memory registry with write-through to the `FlatPage` table.
Create one per application (or use the module's default `registry`):

```python
pages = FlatPageRegistry()


@app.on_startup
async def load_pages() -> None:
    await pages.load_all()  # the active pages, once, at boot
```

### Adding pages

```python
page = await pages.add(
    url="/about/",
    title="About Us",
    content="<h1>About</h1><p>Welcome.</p>",
    template_name="flatpages/default.html",
    registration_required=False,
)
```

Writes the page by URL (`update_or_create`: a second `add` for the same URL
updates it in place) and updates the cache. URLs are normalized to start and end
with `/`. An inactive page is written and kept out of the cache.

### Removing pages

```python
removed = await pages.remove("/about/")  # True if a row was deleted
```

### Looking up pages

```python
page = pages.lookup("/about/")  # exact URL, then trailing-slash normalised
page = pages.servable("/about/", request)  # also active, and signed in when gated
```

### Listing all pages

```python
all_pages = pages.get_all()  # list[FlatPage], sorted by URL
```

---

## Serving Pages

### A route

`pages.view()` is a handler for a route with a `{url:path}` parameter; the
parameter names the page, so it can be mounted under a prefix:

```python
app.get("/pages/{url:path}")(pages.view())  # /pages/about/ serves "/about/"
app.get("/{url:path}")(pages.view())  # every otherwise-unrouted path
```

It renders the page (through `template_engine` when given:
`pages.view(template_engine=engine)`) or answers the unified 404 — for a missing
page, an inactive one, or a gated one asked for anonymously. The module's
default registry's view is `flatpage_view`.

### FlatPageMiddleware

Serves a page for a request the APPLICATION answered 404:

```python
app.use(FlatPageMiddleware(registry=pages, template_engine=engine))
```

| Attribute         | Type                     | Description                                  |
| ----------------- | ------------------------ | -------------------------------------------- |
| `registry`        | `FlatPageRegistry`       | Where pages come from (module default)       |
| `template_engine` | `TemplateEngine \| None` | Optional template engine for rendering pages |

Under the native server an unrouted path is answered by the router itself,
before any middleware runs, so the middleware sees only 404s a routed handler
returned. Route the paths pages live under (a `{url:path}` catch-all) to make
every path reach it — or serve pages from the route directly, as above.

Composed with `RedirectMiddleware`, put the redirects INSIDE the flat pages:
both answer a 404 they were handed, so the inner one is consulted first, and a
redirect then wins over a page at the same path.

### Rendering

1. **Template engine render** — with a `template_engine`, render
   `page.template_name` (or `"flatpages/default.html"`) with
   `{"flatpage": page.to_context()}`.
2. **Exception logging** — if the template engine raises (missing template,
   syntax error, context error), the error is logged at WARNING and rendering
   falls through. The page is still served rather than returning a 500.
3. **Minimal document** — the content in
   `<html><head><title>{title}</title></head><body>{content}</body></html>`,
   the title escaped.

---

## Auth-Gated Pages

Pages with `registration_required=True` are only served to authenticated users:

```python
await pages.add(
    url="/members/",
    title="Members Only",
    content="<p>Welcome, member!</p>",
    registration_required=True,
)
```

The view and the middleware both check `request.user.is_authenticated`.
Anonymous users receive a 404, hiding the page's existence.

---

## Django Migration Guide

| Django                               | HyperDjango                            |
| ------------------------------------ | -------------------------------------- |
| `django.contrib.flatpages`           | `hyperdjango.flatpages`                |
| `FlatPage` Django model              | `FlatPage` model (`hyper setup` table) |
| `FlatpageFallbackMiddleware`         | `FlatPageMiddleware`                   |
| `views.flatpage` at `<path:url>`     | `registry.view()` at `{url:path}`      |
| Requires `django.contrib.sites`      | No site framework dependency           |
| DB query on every 404                | O(1) in-memory lookup                  |
| Template rendering via Django engine | Pluggable template engine              |
