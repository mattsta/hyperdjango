# Notes API

The intermediate HyperDjango example: the step between `hello` and the full
REST services. A small JSON notes API in about 300 lines that declares only
what is its own — notes and categories — and takes everything else from the
platform. Read `app.py` top to bottom; it is meant to be copied.

## What it shows

| Concern               | Platform feature                                                                                                                                                                                                                       |
| --------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| Accounts              | Platform users (`hyper_users`). The account endpoints are `mount_account_routes` (`hyperdjango.auth.signin`): registration through `create_user`, which runs the configured password policy, sign-in through `sign_in`. The service has no user table, no password column and no account handler. |
| Sessions              | `SessionAuth` with a `TokenEngine` (HMAC-signed, key-versioned cookies), `login_async`/`logout_async`, session-fixation rotation.                                                                                                    |
| Brute force           | `sign_in` counts every attempt against `SessionAuth`'s lockout before a password is checked, runs exactly one verification whether or not the account exists, and writes the outcome to the security log.                                                                                   |
| Password change       | `hyperdjango.auth.change_password`: validates, writes, ends the account's other sessions after COMMIT and re-issues the changing session under a new id.                                                                          |
| Authorization         | `@guard` requirement chains. `Require.authenticated()` on writes; `Require.resource(...)` resolves the note a caller may delete. Moderators are an RBAC group holding `note.delete_any_note`, read from the session in O(1).     |
| Input validation      | Request bodies are validation-engine models (`BaseModel` + `Field`); a refusal is the platform's unified 400 with an `errors` map. Model fields carry their own bounds (`min_length`, `ge`) as database CHECKs.                      |
| Errors                | No catch-all handler: declared statuses (400/401/404/409/429) pass through, and a server fault is logged and answered with the generic 500 by the framework.                                                                        |
| Pagination            | `CursorPagination` (keyset, HMAC-signed cursors).                                                                                                                                                                                     |
| Serialization         | `Model.to_dict()`.                                                                                                                                                                                                                     |
| Atomic counters       | `update(note_count=F("note_count") + 1)` in the same transaction as the note write.                                                                                                                                                   |
| Full-text search      | `SearchVector`, `SearchQuery`, `SearchRank` in `annotate()`.                                                                                                                                                                          |
| Admin                 | `HyperAdmin` with `register_auth_models()` (users, groups, permissions) beside the notes models.                                                                                                                                      |
| Docs and probes       | `mount_docs` (`/docs`, `/openapi.json`), `mount_health`.                                                                                                                                                                             |
| Schema and seed       | Tables from the models via `hyper setup`; the seed uses the ORM, `create_user` + `seed_password()` and `ensure_admin_user()`.                                                                                                         |

## Run

```bash
uv run hyper service run notes_api
```

or by hand:

```bash
uv run hyper setup --app services.notes_api.app:app --drop --seed services.notes_api.seed:run
uv run hyper start --app services.notes_api.app:app --port "$PORT"  # the registry's: `uv run hyper service info notes_api`
```

## Accounts

The seed creates three platform users:

- `admin` — superuser (`ensure_admin_user`), signs into `/admin/`; wrote half the notes
- `alice` — a writer; wrote the other half
- `morgan` — a member of the `moderator` group, which may delete any note

No password is written anywhere. `admin` resolves `HYPER_ADMIN_PASSWORD`; the
others resolve `HYPER_SEED_PASSWORD_<USERNAME>` or `HYPER_SEED_PASSWORD`, and a
password nobody configured is generated and printed to the seed log:

```bash
HYPER_SEED_PASSWORD='violet-harbour-lantern-47' HYPER_ADMIN_PASSWORD='copper-tide-meridian-12' \
  uv run hyper setup --app services.notes_api.app:app --drop --seed services.notes_api.seed:run
```

## Routes

| Method | Path                | Who                  | What                                               |
| ------ | ------------------- | -------------------- | -------------------------------------------------- |
| POST   | `/auth/register`    | anyone               | Create an account (password policy applies), signed in |
| POST   | `/auth/login`       | anyone               | Session cookie                                     |
| POST   | `/auth/logout`      | anyone               | End this session                                   |
| POST   | `/auth/password`    | signed in            | Change own password; other sessions end            |
| GET    | `/api/notes/`       | anyone               | Notes, cursor-paginated (20 per page)              |
| GET    | `/api/notes/search` | anyone               | Top 20 by relevance for `?q=` (2+ characters)      |
| POST   | `/api/notes/`       | signed in            | Create (`title`, `body`, `category_id`)            |
| GET    | `/api/notes/{id}`   | anyone               | One note                                           |
| DELETE | `/api/notes/{id}`   | author or moderator  | Delete                                             |
| GET    | `/api/categories/`  | anyone               | Categories with note counts                        |
| GET    | `/admin/`           | staff                | HyperAdmin                                         |
| GET    | `/docs`, `/health`  | anyone               | Swagger UI, health probe                           |

## Example

```bash
BASE=http://127.0.0.1:<port>   # the URL `hyper service run notes_api` printed

curl -c jar -X POST $BASE/auth/register -H 'Content-Type: application/json' \
  -d '{"username": "bob", "password": "amber-sparrow-kettle-29"}'

curl -b jar -X POST $BASE/api/notes/ -H 'Content-Type: application/json' \
  -d '{"title": "My note", "body": "Content here", "category_id": 1}'

curl "$BASE/api/notes/search?q=pipeline"

curl -b jar -c jar -X POST $BASE/auth/password -H 'Content-Type: application/json' \
  -d '{"current_password": "amber-sparrow-kettle-29", "new_password": "linen-orbit-harvest-64"}'
```

A refused request answers with the platform's one error body:

```json
{ "detail": "...", "status": 400, "errors": { "title": ["..."] } }
```
