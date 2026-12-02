# REST API Example

A Blog REST API built entirely on the platform's own building blocks: platform
accounts (`hyper_users`) with RBAC roles, the default `SessionAuth`, signed
admin API keys, serializers that drive both validation and the OpenAPI spec,
opaque post IDs, cursor pagination, CORS and the security audit log.

The service declares no user table and no password column. What the blog knows
about an account beyond the account itself lives in `AuthorProfile`, one row per
platform user.

## Run

```bash
uv run hyper service run rest_api
```

This creates the service's database, runs `hyper setup` with the seed, and
serves on the registry's port (`uv run hyper service info rest_api`). The seed
ensures the platform admin (staff + superuser, password from
`HYPER_ADMIN_PASSWORD`) and a demo author `writer` whose password
is printed by `seed_password()`.

## Endpoints

| Method | Path                     | Auth               | Description                                |
| ------ | ------------------------ | ------------------ | ------------------------------------------ |
| POST   | `/auth/register`         | None               | Register (platform user + `author` role)   |
| POST   | `/auth/login`            | None               | Sign in (creates a session)                |
| POST   | `/auth/logout`           | Session            | Sign out (destroys the session)            |
| POST   | `/auth/password`         | Session            | Change password (ends other sessions)      |
| GET    | `/api/me`                | Session            | The account and its author profile         |
| PUT    | `/api/me`                | Session            | Update display name / bio                  |
| GET    | `/api/posts`             | None               | Published posts + your drafts (cursor)     |
| GET    | `/api/posts/{pid}`       | None               | A published post, or your own draft        |
| POST   | `/api/posts`             | Session, `author`  | Create a post                              |
| PUT    | `/api/posts/{pid}`       | Session, `author`  | Update your post                           |
| DELETE | `/api/posts/{pid}`       | Session, `author`  | Delete your post                           |
| POST   | `/api/posts/{pid}/publish` | Session, `author` | Publish your post                        |
| POST   | `/api/admin/keys`        | Session, `staff`   | Mint an admin API key (shown once; `name`, `scopes`, `expires_in_seconds`) |
| GET    | `/api/admin/keys`        | Session, `staff`   | List your keys (prefixes only)             |
| DELETE | `/api/admin/keys/{kid}`  | Session, `staff`   | Revoke one of your keys                    |
| GET    | `/api/admin/stats`       | API key, `staff`   | Account and post counts                    |
| GET    | `/api/admin/users`       | API key, `staff`   | List accounts (cursor-paginated)           |
| GET    | `/api/security/recent`   | Session, `staff`   | Recent security events                     |
| GET    | `/api/security/failed-logins` | Session, `staff` | Failed sign-ins in the last hour       |
| GET    | `/health`                | None               | Health check                               |
| GET    | `/docs`                  | None               | OpenAPI documentation                      |

## Auth

- **Session auth**: sign in via `/auth/login`, then send the session cookie.
- **API keys**: a staff account mints a key with `POST /api/admin/keys` (the
  platform's `mount_user_api_key_routes`: every key expires, an account holds a
  bounded number, a key cannot mint a key, each minting and revocation is in
  the security log) and sends it as `Authorization: Bearer sk_blog_…` or `X-API-Key: sk_blog_…`.
  `UserAPIKeyAuth` makes the key its owner: `request.user` is the minting
  account with its roles as they stand now, so the admin routes ask
  `Require.staff()` of a key exactly as of a session, and deactivating the
  account or revoking its `staff` role stops its keys on the next request.
  Revoking a key (`DELETE /api/admin/keys/{kid}`) takes effect on the next
  request too. Keys are signed with a key derived from the
  deployment's `SECRET_KEY` (or `API_KEY_SECRETS`, newest first, to rotate);
  a production process with neither refuses to start.
- **Opaque IDs**: post and key IDs are HMAC-signed with a key derived from the
  deployment's `SECRET_KEY` (or `PUBLIC_ID_SECRETS`, newest first, to rotate) —
  no key is written in the source, so reading it forges nothing.
- **Drafts**: a new post is a draft, listed and readable by its author alone
  (`Post.visible_to`), until the author publishes it.
