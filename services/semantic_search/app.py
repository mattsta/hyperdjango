"""
Semantic Search — pgvector service.

Production-grade showcase of HyperDjango's native pgvector integration with
an OpenAI-compatible embeddings API:
  - VectorField with HNSW cosine index (auto-created by `hyper setup`)
  - Real dense embeddings from any OpenAI-compatible API (OpenAI, Ollama, vLLM, etc.)
  - Nearest-neighbor search via parameterized cosine distance
  - ORM QuerySet for structured filters (category, count, the author join)
  - Article CRUD with auto-embedding on submit
  - Similar articles via vector distance on detail page
  - Query timing display showing sub-millisecond HNSW performance
  - Full middleware stack with CSRF on every state-changing request

Accounts are the platform's. The service declares no user table, no password
column and no account handler: an account is a ``hyper_users`` row, the
sign-in / register / sign-out / password pages are ``mount_account_routes``
rendering this service's ``login.html`` / ``register.html``, and removing an
article is an operator action for the RBAC ``staff`` role (``@guard``). Every
page is rendered with ``app.render(..., request=request)``, so the signed-in
user and the CSRF token come from the context processors; request bodies are
declared by type (JSON API) or read with ``read_body`` (HTML forms).

Configuration (settings — HYPER_* environment variables or .env):
    EMBEDDINGS_API_URL    — Base URL for embeddings endpoint (default: https://api.openai.com/v1)
    EMBEDDINGS_API_KEY    — API key for the embeddings service (required)
    EMBEDDINGS_MODEL      — Model name (default: text-embedding-3-small)
    EMBEDDINGS_VECTOR_DIM — Embedding dimensions (default: 1536, must match model output)
    EMBEDDINGS_TIMEOUT_MS, EMBEDDINGS_MAX_RESPONSE_BYTES — the call's deadline and answer cap
    EMBEDDINGS_ALLOW_HTTP, EMBEDDINGS_ALLOWED_PRIVATE_NETWORKS — development: a
        plain-http provider on a non-public address (Ollama / vLLM on loopback)
    (the client and its checks: ``services/semantic_search/embeddings.py``)
    DATABASE_URL          — PostgreSQL connection string

Run:
    export HYPER_EMBEDDINGS_API_KEY=sk-...
    uv run hyper service run semantic_search

Supported providers:
    OpenAI:     EMBEDDINGS_API_URL=https://api.openai.com/v1  EMBEDDINGS_MODEL=text-embedding-3-small
    Ollama:     EMBEDDINGS_API_URL=http://localhost:11434/v1   EMBEDDINGS_MODEL=nomic-embed-text
                (plus EMBEDDINGS_ALLOW_HTTP=1, EMBEDDINGS_ALLOWED_PRIVATE_NETWORKS=127.0.0.1/32)
    vLLM:       EMBEDDINGS_API_URL=http://localhost:8000/v1    EMBEDDINGS_MODEL=BAAI/bge-small-en-v1.5
    Together:   EMBEDDINGS_API_URL=https://api.together.xyz/v1 EMBEDDINGS_MODEL=togethercomputer/m2-bert-80M-8k-retrieval
"""

import time
from datetime import datetime
from pathlib import Path

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.admin.fields import Fieldset
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import (
    AccountTemplates,
    RegisterBody,
    mount_account_routes,
)
from hyperdjango.auth.user import User
from hyperdjango.body import read_body
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.enums import Enum
from hyperdjango.guard import Require, guard
from hyperdjango.logging import logger
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, VectorField
from hyperdjango.openapi import mount_docs
from hyperdjango.postgres import CosineDistance
from hyperdjango.services_runner import app_database_url
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from hyperdjango.web_stack import WebProfile, use_web_stack
from services.semantic_search.embeddings import (
    EMBEDDINGS_API_KEY,
    EMBEDDINGS_API_URL,
    EMBEDDINGS_MODEL,
    VECTOR_DIM,
    embed_text,
)

_APP_DIR = Path(__file__).resolve().parent

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("semantic_search")

DATABASE_URL = get_setting("DATABASE_URL")

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

app = HyperApp(
    title="Semantic Search",
    database=DATABASE_URL,
    templates=str(_APP_DIR / "templates"),
    debug=get_setting("DEBUG"),
)

# Middleware (outermost first). CSRF covers the JSON API too: it is
# authenticated by the session cookie, so a cross-site page could otherwise
# spend a signed-in visitor's embeddings budget. API clients echo the
# csrftoken cookie in X-CSRFToken.
auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    rate_limit=True,
)

# HyperAdmin — auto-CRUD panel
admin = HyperAdmin(
    app,
    prefix="/admin",
    title="Semantic Search Admin",
)

# ---------------------------------------------------------------------------
# Models — the account is the platform's User; an article points at it.
# ---------------------------------------------------------------------------


class Category(Enum):
    GENERAL = "general"
    WEB = "web"
    DATABASE = "database"
    API = "api"
    ML = "ml"
    DEVOPS = "devops"
    PYTHON = "python"
    SECURITY = "security"


CATEGORY_VALUES: tuple[str, ...] = tuple(c.value for c in Category)


class Article(TimestampMixin, Model):
    class Meta:
        table = "vs_articles"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    body: str = Field(default="")
    category: Category = Field(default=Category.GENERAL)
    author_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    embedding: list[float] = VectorField(
        dimensions=VECTOR_DIM,
        index_type="hnsw",
        index_ops="vector_cosine_ops",
        index_params={"m": 16, "ef_construction": 64},
    )


# ---------------------------------------------------------------------------
# Startup hook — the embeddings configuration
# ---------------------------------------------------------------------------


@app.on_startup
async def _startup():
    # pgvector and the article table are `hyper setup`'s (it creates the
    # extension the model needs); `hyper doctor --app` reports them missing
    # (database/extensions, database/app_tables). What only this service knows
    # is whether it can reach an embeddings provider.
    if not EMBEDDINGS_API_KEY:
        logger.warning(
            "EMBEDDINGS_API_KEY not set — search and article creation will fail. "
            "Set it to use OpenAI, Ollama, or any compatible provider."
        )
    else:
        logger.info(
            "Embeddings: {model} via {url} ({dim}-dim)",
            model=EMBEDDINGS_MODEL,
            url=EMBEDDINGS_API_URL,
            dim=VECTOR_DIM,
        )


# ---------------------------------------------------------------------------
# Request bodies
# ---------------------------------------------------------------------------


class Registration(RegisterBody):
    """The platform's registration body, with this service's rule for a
    username. The password's only rule is the configured policy."""

    username: str = VField(
        min_length=1, max_length=30, pattern=r"^[a-zA-Z0-9_-]+$", strip_whitespace=True
    )


class SubmitArticle(BaseModel):
    """The ``/submit`` form."""

    title: str = VField(min_length=1, max_length=300, strip_whitespace=True)
    body: str = VField(default="", max_length=10000, strip_whitespace=True)
    category: Category = VField(default=Category.GENERAL)


class SearchRequest(BaseModel):
    """``POST /api/search``: a text to embed, or a raw vector."""

    text: str = VField(default="", max_length=10000)
    vector: list[float] | None = None
    category: Category | None = None
    limit: int = VField(default=10, ge=1, le=50)


class EmbedRequest(BaseModel):
    """``POST /api/embed``."""

    text: str = VField(min_length=1, max_length=10000)


def _similarity(distance: float) -> float:
    """Cosine distance as a percentage match."""
    return round(max(0, 1.0 - distance) * 100, 1)


# Nearest-neighbour search is an ORDER BY the cosine distance — the operator
# of the embedding column's vector_cosine_ops HNSW index, so the ordering is
# an index scan — with the distance annotated as the score these pages show.


async def _nearest(
    distance: CosineDistance, category: Category | None, limit: int
) -> tuple[list[dict[str, str | int | float | datetime]], float]:
    """The ``limit`` articles nearest the query vector and the query's time in ms."""
    t0 = time.perf_counter()
    qs = Article.objects.annotate(distance=distance)
    if category is not None:
        qs = qs.filter(category=category)
    rows = (
        await qs.order_by("distance")
        .limit(limit)
        .values("id", "title", "body", "category", "created_at", "distance")
        .all()
    )
    return rows, round((time.perf_counter() - t0) * 1000, 2)


def _query_distance(vector: list[float]) -> CosineDistance:
    """The cosine distance to a caller's vector, or a 400 naming what is wrong
    with it (empty, too long, not finite numbers)."""
    try:
        return CosineDistance("embedding", vector)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, str(exc)) from exc


# ---------------------------------------------------------------------------
# Routes: accounts — the platform's, rendering this service's pages
# ---------------------------------------------------------------------------

mount_account_routes(
    app,
    auth=auth,
    templates=AccountTemplates(login="login.html", register="register.html"),
    prefix="",
    register_body=Registration,
)


# ---------------------------------------------------------------------------
# Routes: Search + Browse
# ---------------------------------------------------------------------------


@app.get("/")
async def index(request):
    """Home page: search box + recent articles."""
    total_articles = await Article.objects.count()
    recent_articles = await Article.objects.order_by("-id").limit(10).all()
    recent = [
        {
            "id": a.id,
            "title": a.title,
            "body": a.body,
            "category": a.category.value,
            "created_at": a.created_at,
        }
        for a in recent_articles
    ]
    return app.render(
        "index.html",
        {
            "results": [],
            "recent": recent,
            "query": "",
            "category": "",
            "categories": CATEGORY_VALUES,
            "total": 0,
            "total_articles": total_articles,
            "timing_ms": 0,
        },
        request=request,
    )


@app.get("/search")
async def search(request):
    """Nearest-neighbor search with optional category filter."""
    q = request.query("q", "")
    cat = request.query("category", "")
    if not q:
        return Response.redirect("/")
    # Anything but a known category ("", "all", a typo) searches them all.
    category = Category(cat) if cat in CATEGORY_VALUES else None

    rows, timing_ms = await _nearest(
        CosineDistance("embedding", await embed_text(q)), category, 20
    )
    total_articles = await Article.objects.count()
    results = [
        {
            "id": r["id"],
            "title": r["title"],
            "body": r["body"][:300],
            "category": r["category"],
            "created_at": r["created_at"],
            "similarity": _similarity(r["distance"]),
        }
        for r in rows
    ]
    return app.render(
        "index.html",
        {
            "results": results,
            "recent": [],
            "query": q,
            "category": "" if category is None else category.value,
            "categories": CATEGORY_VALUES,
            "total": len(results),
            "total_articles": total_articles,
            "timing_ms": timing_ms,
        },
        request=request,
    )


# ---------------------------------------------------------------------------
# Routes: Article CRUD
# ---------------------------------------------------------------------------


def _submit_page(request, error: str = "", status: int = 200) -> Response:
    return app.render(
        "submit.html",
        {"categories": CATEGORY_VALUES, "error": error},
        status,
        request=request,
    )


@app.get("/submit")
@guard(Require.authenticated(redirect_url="/login"))
async def submit_page(request):
    return _submit_page(request)


@app.post("/submit")
@guard(Require.authenticated(redirect_url="/login"))
async def submit_article(request):
    try:
        data = await read_body(request, SubmitArticle)
    except (ValidationError, ValidationErrors) as exc:
        return _submit_page(request, error=str(exc), status=400)
    vec = await embed_text(data.title + " " + data.body)
    # The VectorField serializes the raw list[float]; TimestampMixin sets
    # created_at.
    await Article(
        title=data.title,
        body=data.body,
        category=data.category,
        author_id=request.user.id,
        embedding=vec,
    ).save()
    return Response.redirect("/", status=303)


@app.get("/article/{id:int}")
async def article_detail(request, id):
    article = (
        await Article.objects.join_related(author="author_id").filter(id=id).first()
    )
    if article is None:
        raise HTTPException(404, "Article not found")

    # The five articles nearest this one's own embedding, itself excluded.
    t0 = time.perf_counter()
    similar = (
        await Article.objects.exclude(id=id)
        .annotate(distance=CosineDistance("embedding", article.embedding))
        .order_by("distance")
        .limit(5)
        .values("id", "title", "category", "distance")
        .all()
    )
    similar_ms = round((time.perf_counter() - t0) * 1000, 2)

    return app.render(
        "detail.html",
        {
            "article": {
                "id": article.id,
                "title": article.title,
                "body": article.body,
                "category": article.category.value,
                "created_at": article.created_at,
                "author": article.author.username,
            },
            "similar": [
                {
                    "id": s["id"],
                    "title": s["title"],
                    "category": s["category"],
                    "similarity": _similarity(s["distance"]),
                }
                for s in similar
            ],
            "similar_ms": similar_ms,
        },
        request=request,
    )


@app.post("/article/{id:int}/delete")
@guard(Require.staff())
async def delete_article(request, id):
    """Remove an article from the index — an operator action (staff role)."""
    if not await Article.objects.filter(id=id).delete():
        raise HTTPException(404, "Article not found")
    return Response.redirect("/", status=303)


# ---------------------------------------------------------------------------
# Routes: JSON API
# ---------------------------------------------------------------------------


@app.post("/api/search")
@guard(Require.authenticated())
async def api_search(request, data: SearchRequest):
    """JSON API: search by text or raw vector. Requires authentication."""
    if data.text:
        query_vec = await embed_text(data.text)
    elif data.vector is not None:
        if len(data.vector) != VECTOR_DIM:
            raise HTTPException(400, f"Vector must have {VECTOR_DIM} dimensions")
        query_vec = data.vector
    else:
        raise HTTPException(400, "Provide 'text' or 'vector'")

    rows, timing_ms = await _nearest(
        _query_distance(query_vec), data.category, data.limit
    )
    return Response.json(
        {
            "query": data.text or "<vector>",
            "timing_ms": timing_ms,
            "results": [
                {
                    "id": r["id"],
                    "title": r["title"],
                    "body": r["body"][:200],
                    "category": r["category"],
                    "similarity": _similarity(r["distance"]),
                }
                for r in rows
            ],
        }
    )


@app.post("/api/embed")
@guard(Require.authenticated())
async def api_embed(request, data: EmbedRequest):
    """Return the embedding vector for a text input. Requires authentication."""
    vec = await embed_text(data.text)
    return Response.json(
        {
            "text": data.text,
            "model": EMBEDDINGS_MODEL,
            "dimensions": len(vec),
            "vector": vec,
        }
    )


@app.get("/stats")
async def stats(request):
    """System stats: article count, model config, index info."""
    total = await Article.objects.count()
    return Response.json(
        {
            "articles": total,
            "vector_dimensions": VECTOR_DIM,
            "embeddings_model": EMBEDDINGS_MODEL,
            "embeddings_api": EMBEDDINGS_API_URL,
            "index_type": "hnsw",
            "distance_metric": "cosine",
            "configured": bool(EMBEDDINGS_API_KEY),
        }
    )


app.mount_health()
mount_docs(app)


# ---------------------------------------------------------------------------
# HyperAdmin model registration
# ---------------------------------------------------------------------------

# Accounts, roles and permissions: the platform's self-managing user admin
# (password changes through change_password, grants through the checker).
admin.register_auth_models()

admin.register(
    Article,
    list_display=["id", "title", "category", "author_id", "created_at"],
    search_fields=["title", "body"],
    list_filter=["category"],
    ordering="-created_at",
    exclude_fields=["embedding"],
    fieldsets=[
        Fieldset(title="Article", fields=["title", "body", "category"]),
        Fieldset(title="Author", fields=["author_id"]),
        Fieldset(title="Metadata", fields=["created_at"], classes=["collapse"]),
    ],
)


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=8200)
