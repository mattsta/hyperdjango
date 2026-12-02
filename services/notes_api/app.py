"""
Notes API — the intermediate HyperDjango example.

The step between ``hello`` and the full REST services: a small JSON API that
builds everything it needs from the platform and declares nothing the platform
already owns.

  - Accounts are platform users (``hyper_users``), and the account endpoints
    are the platform's: ``mount_account_routes`` serves register / login /
    logout / password over ``hyperdjango.auth.signin`` — the login lockout
    counted before any password is checked, one constant-time verification,
    the security log, session rotation, the configured password policy as the
    only password rule, and ``change_password`` ending the account's other
    sessions. The service has no user table and no account handler.
  - Sessions: ``SessionAuth`` with a ``TokenEngine`` (signed, key-versioned
    cookies).
  - Authorization: ``@guard`` requirement chains; a moderator is an RBAC group
    holding the ``note.delete_any_note`` permission, read from the session.
  - Request bodies declared by type: a handler parameter typed as a
    validation model (``creds: Credentials``) is read — JSON or a form post —
    and validated before the handler runs, documented in OpenAPI, and checked
    natively before the GIL (``PRE_VALIDATION``); a refusal is the platform's
    unified 400 with an ``errors`` map.
  - ``CursorPagination``, ``to_dict()``, a category's note count kept by the
    database (``Meta.counters``), full-text search declared once on the model
    (``Meta.search``: its GIN index and its query come from one spec).
  - HyperAdmin (with the platform's own user/group/permission screens),
    OpenAPI docs, health probes.

Run:
    uv run hyper service run notes_api

API:
    POST   /auth/register        Register (username + password), signed in
    POST   /auth/login           Log in (session cookie)
    POST   /auth/logout          Log out
    POST   /auth/password        Change own password (other sessions end)
    GET    /api/notes/           List notes (cursor-paginated)
    GET    /api/notes/search     Full-text search (?q=)
    POST   /api/notes/           Create note (signed in)
    GET    /api/notes/{id}       Get one note
    DELETE /api/notes/{id}       Delete note (author, or a moderator)
    GET    /api/categories/      Categories with note counts
    GET    /health               Health check
    GET    /admin/               HyperAdmin panel
"""

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes
from hyperdjango.auth.user import User
from hyperdjango.body import QueryParams
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.counters import CounterCache
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import Field, Model, row_id_ceiling
from hyperdjango.openapi import mount_docs
from hyperdjango.postgres import SearchSpec
from hyperdjango.rest import CursorPagination
from hyperdjango.services_runner import app_database_url
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.web_stack import WebProfile, use_web_stack

# Per-app defaults (DEFAULTS tier — HYPER_* env vars still override).
DEFAULTS["DATABASE_URL"] = app_database_url("notes_api")
# The declared request bodies are also checked in the native server, before a
# certainly-wrong body competes for the interpreter.
DEFAULTS["PRE_VALIDATION"] = True

app = HyperApp(title="Notes API", database=get_setting("DATABASE_URL"))
auth = SessionAuth.from_settings()
use_web_stack(app, WebProfile.API, session=auth)

# The one permission this service defines: held by the "moderator" group (see
# seed.py), materialized into the session at login, checked without a query.
DELETE_ANY_NOTE = "note.delete_any_note"


# ---------------------------------------------------------------------------
# Models — the account is the platform's User; notes point at it.
# ---------------------------------------------------------------------------


class Category(TimestampMixin, Model):
    class Meta:
        table = "notes_categories"

    id: int = Field(primary_key=True, auto=True)
    name: str = Field(unique=True)
    # Kept by the database: Note's Meta.counters trigger moves it in the
    # statement that inserts or deletes a note, whoever writes it.
    note_count: int = Field(default=0, ge=0)


class Note(TimestampMixin, Model):
    class Meta:
        table = "notes_notes"
        # The search document: hyper setup creates its GIN index, and
        # Note.objects.search() matches with the same vector.
        search = SearchSpec(fields=("title", "body"), weights={"title": "A"})
        counters = (CounterCache(Category, "note_count", fk="category_id"),)

    id: int = Field(primary_key=True, auto=True)
    title: str = Field(min_length=1)
    body: str = Field(default="")
    author_id: int = Field(foreign_key=User, on_delete="CASCADE", index=True)
    category_id: int = Field(foreign_key=Category)


# ---------------------------------------------------------------------------
# Request bodies — a handler names one as a parameter's type; dispatch reads
# and validates it, and a refusal is the unified 400.
# ---------------------------------------------------------------------------


class NoteIn(BaseModel):
    title: str = VField(min_length=1, strip_whitespace=True)
    body: str = VField(default="")
    category_id: int = VField(ge=1, le=row_id_ceiling(Category))


class SearchParams(QueryParams):
    """GET /api/notes/search — the search text, bounded: it becomes a
    full-text query, and an unbounded one is a parse of whatever was sent."""

    q: str = VField(min_length=2, max_length=200, strip_whitespace=True)


# ---------------------------------------------------------------------------
# Auth
# ---------------------------------------------------------------------------


@app.get("/")
async def root(request):
    return Response.redirect("/admin/")


# register / login / logout / password, JSON, with typed bodies.
mount_account_routes(app, auth=auth)


# ---------------------------------------------------------------------------
# Notes
# ---------------------------------------------------------------------------


class NotePagination(CursorPagination):
    page_size = 20
    ordering = "-id"


@app.get("/api/notes/")
async def list_notes(request):
    paginator = NotePagination()
    notes = await paginator.paginate_queryset(Note.objects, request)
    return paginator.get_paginated_response([n.to_dict() for n in notes])


@app.get("/api/notes/search")
async def search_notes(request, params: SearchParams):
    """The 20 most relevant notes matching ``?q=`` (title + body, ranked;
    web-search syntax: quotes, ``or``, ``-word``)."""
    # A relevance top-N, not a listing: a rank is no stable keyset cursor.
    results = await (
        Note.objects.search(params.q, mode="websearch")
        .order_by("-rank", "-id")
        .limit(20)
        .all()
    )
    return Response.json([n.to_dict() for n in results])


@app.post("/api/notes/")
@guard(Require.authenticated())
async def create_note(request, data: NoteIn):
    """Create a note (its category's count follows in the same statement)."""
    if not await Category.objects.filter(id=data.category_id).exists():
        raise HTTPException(404, "Category not found")
    note = Note(
        title=data.title,
        body=data.body,
        author_id=request.user.id,
        category_id=data.category_id,
    )
    await note.save()
    return Response.json(note.to_dict(), status=201)


@app.get("/api/notes/{note_id:int}")
async def get_note(request, note_id: int):
    note = await Note.objects.filter(id=note_id).first()
    if note is None:
        raise HTTPException(404, "Note not found")
    return Response.json(note.to_dict())


async def _deletable_note(request, ctx, note_id: int) -> Note | None:
    """The note, when the caller wrote it or may delete any note; else None (404)."""
    notes = Note.objects.filter(id=note_id)
    if not request.user.has_perm(DELETE_ANY_NOTE):
        notes = notes.filter(author_id=request.user.id)
    return await notes.first()


@app.delete("/api/notes/{note_id:int}")
@guard(
    Require.authenticated(),
    Require.resource("note", resolver=_deletable_note, from_path="note_id"),
)
async def delete_note(request, note_id: int):
    note = request.guard.note
    deleted = await Note.objects.filter(id=note.id).delete()
    if not deleted:
        raise HTTPException(404, "Note not found")
    return Response.json({"deleted": True})


@app.get("/api/categories/")
async def list_categories(request):
    categories = await Category.objects.order_by("name").all()
    return Response.json([c.to_dict() for c in categories])


# ---------------------------------------------------------------------------
# Admin, docs, health
# ---------------------------------------------------------------------------

admin = HyperAdmin(app, prefix="/admin", title="Notes Admin")
admin.register_auth_models()
admin.register(
    Category, list_display=["id", "name", "note_count"], search_fields=["name"]
)
admin.register(
    Note,
    list_display=["id", "title", "author_id", "category_id", "created_at"],
    search_fields=["title"],
    ordering="-created_at",
)

app.mount_health()
mount_docs(app)
