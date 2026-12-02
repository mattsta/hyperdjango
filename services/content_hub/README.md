# Content Hub

CMS service showcasing Q objects, profiles (ProfileMixin), Single-Table Inheritance, and
HyperAdmin with custom actions — built entirely on the platform's identity,
validation and serialization.

## Quick Start

```bash
uv run hyper service run content_hub
# or, by hand:
uv run hyper setup --app services.content_hub.app:app --drop --seed services.content_hub.seed:run
uv run hyper run --app services.content_hub.app:app --port 8300
```

Seed accounts: `admin` (password from `HYPER_ADMIN_PASSWORD`, staff +
superuser + editor), `editor` and `reader` (passwords from `seed_password()` —
`HYPER_SEED_PASSWORD[_<USERNAME>]`, or generated and printed).

## Features

- Single-Table Inheritance: Article, Video, Link share one `hub_contents` table with a type discriminator
- ProfileMixin: UserProfile linked 1:1 to a platform account (`hyper_users`, UNIQUE FK, cascade delete)
- Q objects: Complex queries with OR, NOT, nested conditions, multi-type filters
- Enum fields: ContentState (draft/published/archived), ContentType (article/video/link)
- CursorPagination on every list endpoint, search included
- HyperAdmin panel with custom bulk actions (publish, archive, feature — one UPDATE each)
- Admin fieldsets, search, and list filters; accounts managed by the platform user admin,
  with the hub's profile edited on the same page (`register_auth_models(user_inlines=...)`)
- Advanced search endpoint accepting a validated JSON query

## Platform Features Demonstrated

- **Platform identity** — no service user table and no password column. Accounts
  are `hyper_users` rows, and the account endpoints are the platform's
  `mount_account_routes`: registration through `create_user` (the configured
  password policy is the only rule), sign-in through `sign_in` (lockout
  counted first, one constant-time verification, the security log), password
  change through `change_password` (the account's other sessions end, this one
  is re-issued).
- **RBAC roles + `@guard`** — publishing requires the `editor` group
  (`Require.role("editor")`); the hub's reader/editor/admin label is a reading
  of the session's groups, never a stored column.
- **Validation engine** — every JSON body and the list query string is a
  `BaseModel`; a violation is the platform's 400 with an `errors` map. Each
  handler declares its body with `hyper_schema` for pre-validation.
- **`Model.to_dict(include=...)`** for every response row.
- **FILTER aggregates** — `/api/stats` is one statement: `Count(..., filter=Q(...))`
  per figure, the published-articles-or-videos OR among them.
- **Race-safe upsert** — profile updates through `update_or_create` on the
  profile's unique `user_id`.
- **CSRFMiddleware** on every state-changing request (only HyperAdmin, which
  checks its own token, is exempt).
- **Q objects**, **ProfileMixin**, **Single-Table Inheritance**, **HyperAdmin**
  Actions/Fieldsets/display callables.

## API Endpoints

```
POST /auth/register                     Open a reader account (create_user) and sign in
POST /auth/login                        Session login
POST /auth/logout                       End this session
POST /auth/password                     Change own password (change_password)
GET  /auth/me                           Current account, role, groups, profile
GET  /api/contents                      List content (Q-based filtering, cursor-paginated)
GET  /api/contents/{id}                 Content detail with author profile
POST /api/contents                      Create content (editor role required)
POST /api/search                        Advanced search with Q objects (cursor-paginated)
GET  /api/articles                      List articles only (STI auto-filter)
GET  /api/videos                        List videos only (STI auto-filter)
GET  /api/links                         List links only (STI auto-filter)
GET  /api/profiles/{user_id}            Account profile (ProfileMixin)
PUT  /api/profiles/{user_id}            Update own profile (upsert, only sent fields)
GET  /api/stats                         Content statistics (one FILTER aggregate statement)
GET  /admin/                            HyperAdmin CRUD panel
```

## Project Structure

```
content_hub/
    app.py          Models (STI + profile), request schemas, routes, HyperAdmin config
    seed.py         Platform accounts + editor role, profiles, articles, videos, links, tags
```
