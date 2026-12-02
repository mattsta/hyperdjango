# Semantic Search

pgvector-powered nearest-neighbor search with HNSW cosine indexing and OpenAI-compatible embeddings API.

## Quick Start

```bash
export HYPER_EMBEDDINGS_API_KEY=sk-...
uv run hyper service run semantic_search
```

Seeded accounts: `admin` (superuser, `staff` role; password from
`HYPER_ADMIN_PASSWORD`) and `demo` (plain; password from `seed_password`).
Without an embeddings key the site, the accounts and the admin all work; only
search, submission and the seeded articles need the key.

## Features

- VectorField with HNSW cosine index (auto-created by `hyper setup`)
- Real dense embeddings from any OpenAI-compatible API (OpenAI, Ollama, vLLM, Together)
- Nearest-neighbor search via parameterized cosine distance (`<=>` operator)
- Category-filtered vector search
- Similar articles on detail pages via vector distance
- Query timing display showing sub-millisecond HNSW performance
- Article submission with automatic embedding
- JSON API accepting text queries or raw vectors
- Server-rendered HTML with search box, results, and article pages

## Platform Features Demonstrated

- **Platform identity** — no service user table and no password column. An
  account is a `hyper_users` row; register / login / logout / password are the
  platform's `mount_account_routes` rendering this service's `login.html` and
  `register.html` (lockout counted before any password is checked, the
  configured password policy as the only password rule, `change_password`
  ending the account's other sessions). An article's author is a foreign key
  to `hyper_users`.
- **RBAC + `@guard`** — removing an article from the index is an operator
  action: `Require.staff()` admits the `staff` role, a plain account gets 403.
- **Context processors** — every page is `app.render(..., request=request)`:
  the signed-in user, `is_staff` and the CSRF token come from the platform.
- **Request bodies by type** — the JSON API declares `SearchRequest` /
  `EmbedRequest` as parameters (pre-validated, documented in OpenAPI, the
  unified 400); the HTML form reads `SubmitArticle` with `read_body` so a
  refusal re-renders the page.
- **CSRFMiddleware** on every state-changing request, the session-authenticated
  JSON API included (clients echo the `csrftoken` cookie in `X-CSRFToken`).
- **VectorField** with HNSW index and cosine distance ops; **pgvector** with
  parameterized `embedding <=> $1::vector` queries (the ORM filters by a
  distance but has no expression that annotates or orders by one, so the
  scored queries stay SQL).
- **HyperAdmin** with the platform's own user / group / permission screens.
- **Readiness probe** verifying database connectivity.

## Configuration

Settings — `HYPER_*` environment variables or a `.env` file:

```bash
EMBEDDINGS_API_URL=https://api.openai.com/v1     # Any OpenAI-compatible endpoint
EMBEDDINGS_API_KEY=sk-...                          # Required for search/submit
EMBEDDINGS_MODEL=text-embedding-3-small            # Model name
EMBEDDINGS_VECTOR_DIM=1536                         # Must match model output
DATABASE_URL=postgres://localhost/hyperdjango_test
```

Supported providers: OpenAI, Ollama (`http://localhost:11434/v1`), vLLM, Together AI.

## Pages and API

```
GET  /                      Home page with search box and recent articles
GET  /search?q=...          Nearest-neighbor search with optional category filter
GET  /article/{id}          Article detail with 5 similar articles
POST /article/{id}/delete   Remove an article (staff role)
GET  /submit                Article submission form (signed in)
POST /submit                Submit article (auto-embeds title + body)
GET  /login, /register      Account pages (platform routes, service templates)
POST /login, /register      Sign in / create an account
GET  /password              Change own password (platform page)
POST /logout                Sign out
POST /api/search            JSON search API (text or raw vector input, signed in)
POST /api/embed             Get embedding vector for text (signed in)
GET  /stats                 System stats (article count, model config, index info)
GET  /admin/                HyperAdmin dashboard
```

## HyperAdmin Panel

Admin panel at `/admin/` with:

- The platform's users, groups and permissions
- Article model: search by title/body, filter by category, ordered by created_at
- Embedding vector field excluded from admin forms (managed by the embeddings API)

## Project Structure

```
semantic_search/
    app.py          Models (VectorField), embeddings client, search routes, admin
    seed.py         Accounts, plus sample articles embedded through the API
    templates/      HTML templates (index, detail, submit, login, register)
```
