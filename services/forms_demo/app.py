"""
Forms Demo — showcasing HyperDjango's form framework.

Demonstrates:
  - Form class with 8 field types (CharField, IntegerField, EmailField, etc.)
  - Field-level validation (min/max, pattern, required/optional)
  - Per-field custom validation (clean_<fieldname>)
  - Cross-field clean() method (password confirmation, date range)
  - ModelForm auto-generated from Model definition
  - Forms bound straight from the request with ``Form.from_request`` (form
    posts and the JSON validation API alike)
  - Form rendering (as_div) with error display
  - ChoiceField from Enum
  - FormSet for batch entry
  - CSRF protection on all form posts (the token from the context processors)
  - Accounts are platform users (``hyper_users``): the registration form
    creates one through ``hyperdjango.auth.signin.register`` — the configured
    password policy is the only password rule — and signs it in; sign-in,
    sign-out and password change are ``mount_account_routes`` under ``/auth``
  - The ticket queue is staff-only: ``@guard`` with ``Require.staff()``, read
    from the session's RBAC groups

Run:
    uv run hyper service run forms_demo
"""

import sys
from datetime import date, datetime
from pathlib import Path

from hyperdjango import HTTPException, HyperApp, Response
from hyperdjango.auth import PasswordValidationError
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.auth.signin import mount_account_routes, register
from hyperdjango.auth.user import User
from hyperdjango.conf import DEFAULTS, get_setting
from hyperdjango.context_processors import RenderContext
from hyperdjango.enums import Enum
from hyperdjango.forms import (
    BooleanField,
    CharField,
    ChoiceField,
    DateField,
    EmailField,
    FloatField,
    Form,
    ModelForm,
    MultipleFileField,
    PasswordField,
)
from hyperdjango.forms import FileField as UploadField
from hyperdjango.guard import Require, guard
from hyperdjango.mixins import TimestampMixin
from hyperdjango.models import (
    Field,
    FileField,
    ImageField,
    Model,
    delete_uploaded_file,
    save_uploaded_file,
)
from hyperdjango.openapi import mount_docs
from hyperdjango.services_registry import get_service
from hyperdjango.services_runner import app_database_url
from hyperdjango.storage import default_storage
from hyperdjango.uploads import UploadPolicy, serve_upload
from hyperdjango.web_stack import WebProfile, use_web_stack

_APP_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------------------
# App setup
# ---------------------------------------------------------------------------

# Set per-app defaults (DEFAULTS tier — env vars still override)
DEFAULTS["DATABASE_URL"] = app_database_url("forms_demo")

app = HyperApp(
    title="Forms Demo",
    database=get_setting("DATABASE_URL"),
    templates=str(_APP_DIR / "templates"),
    debug=get_setting("DEBUG"),
)

auth = SessionAuth.from_settings()
use_web_stack(
    app,
    WebProfile.BROWSER,
    session=auth,
    csrf_exempt_paths=frozenset({"/api/validate/contact"}),
)

# Sign in / sign out / change password, as pages (the platform's defaults)
# and JSON. Registration is this demo's own form below, which creates the
# account through the same platform verb.
mount_account_routes(app, auth=auth, templates=True, allow_register=False)


# ---------------------------------------------------------------------------
# Enums
# ---------------------------------------------------------------------------


class Priority(Enum):
    LOW = "low"
    NORMAL = "normal"
    HIGH = "high"
    URGENT = "urgent"


class Category(Enum):
    BUG = "bug"
    FEATURE = "feature"
    QUESTION = "question"
    FEEDBACK = "feedback"


# ---------------------------------------------------------------------------
# Models
# ---------------------------------------------------------------------------


class Ticket(TimestampMixin, Model):
    class Meta:
        table = "forms_tickets"

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    description: str = Field(default="")
    category: Category = Field(default=Category.BUG)
    priority: Priority = Field(default=Priority.NORMAL)
    email: str = Field(default="")
    budget: float = Field(default=0.0)
    due_date: date | None = Field(default=None)
    is_urgent: bool = Field(default=False)
    # The platform account that filed it, when one was signed in.
    author_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL", index=True
    )


# ---------------------------------------------------------------------------
# Forms — manual Form class
# ---------------------------------------------------------------------------


class ContactForm(Form):
    """Contact form with 6 field types and cross-field validation."""

    name = CharField(min_length=2, label="Your Name")
    email = EmailField(label="Email Address")
    subject = CharField(min_length=5, label="Subject")
    message = CharField(
        min_length=10, widget="textarea", label="Message", attrs={"rows": 5}
    )
    priority = ChoiceField(
        choices=[(p.value, p.value.title()) for p in Priority],
        label="Priority",
    )
    budget = FloatField(
        required=False,
        min_value=0,
        label="Budget ($)",
        help_text="Optional — leave blank if not applicable",
    )
    due_date = DateField(
        required=False, label="Preferred Due Date", help_text="Must be in the future"
    )
    agree_terms = BooleanField(label="I agree to the terms")

    def clean_due_date(self):
        """Custom per-field validation: due date must be in the future."""
        val = self.cleaned_data.get("due_date")
        if val is not None and val <= date.today():
            raise ValueError("Due date must be in the future")
        return val

    def clean(self):
        """Cross-field validation: urgent priority requires a due date."""
        data = self.cleaned_data
        if data.get("priority") == "urgent" and not data.get("due_date"):
            self.add_error("due_date", "Due date is required for urgent priority")


class RegisterForm(Form):
    """Registration form with password confirmation cross-field validation."""

    username = CharField(min_length=3, label="Username")
    email = EmailField(label="Email")
    # Length and strength are the password policy's, applied when the account
    # is created — not a second rule here.
    password = PasswordField(label="Password")
    password_confirm = PasswordField(label="Confirm Password")

    def clean(self):
        """Cross-field: passwords must match."""
        data = self.cleaned_data
        if data.get("password") and data.get("password") != data.get(
            "password_confirm"
        ):
            self.add_error("password_confirm", "Passwords do not match")


# ---------------------------------------------------------------------------
# ModelForm — auto-generated from Ticket model
# ---------------------------------------------------------------------------


class TicketForm(ModelForm):
    """Auto-generated form from the Ticket model."""

    class Meta:
        model = Ticket
        fields = [
            "title",
            "description",
            "category",
            "priority",
            "email",
            "budget",
            "due_date",
            "is_urgent",
        ]

    def clean_budget(self):
        val = self.cleaned_data.get("budget")
        if val is not None and val < 0:
            raise ValueError("Budget cannot be negative")
        return val


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def _render(request, template: str, ctx: dict, status: int = 200):
    """Render a page for this request: the platform's context processors
    supply the signed-in user, ``is_staff``, the CSRF token every form echoes
    and the flash messages, under the handler's own context."""
    return app.render(template, ctx, status, request=request)


@app.get("/")
async def index(request):
    return _render(request, "index.html", {})


# --- Contact Form ---


@app.get("/contact")
async def contact_page(request):
    form = ContactForm()
    return _render(request, "contact.html", {"form": form, "success": False})


@app.post("/contact")
async def contact_submit(request):
    form = await ContactForm.from_request(request)

    if form.is_valid():
        # In production: send email, create ticket, etc.
        return _render(
            request, "contact.html", {"form": ContactForm(), "success": True}
        )

    return _render(request, "contact.html", {"form": form, "success": False})


# --- Registration Form ---


@app.get("/register")
async def register_page(request):
    form = RegisterForm()
    return _render(request, "register.html", {"form": form, "success": False})


@app.post("/register")
async def register_submit(request):
    """The form decides what it can (both passwords match, the address is an
    address); the account is the platform's ``register`` verb, which runs the
    configured password policy, answers a taken name, and signs the new
    account in."""
    form = await RegisterForm.from_request(request)

    if not form.is_valid():
        return _render(request, "register.html", {"form": form, "success": False})

    try:
        result = await register(
            request,
            form.cleaned_data["username"],
            form.cleaned_data["password"],
            auth=auth,
            email=form.cleaned_data["email"],
        )
    except PasswordValidationError as exc:
        for message in exc.messages:
            form.add_error("password", message)
        return _render(
            request, "register.html", {"form": form, "success": False}, status=400
        )
    except HTTPException as exc:
        if exc.status_code != 409:
            raise
        form.add_error("username", "Username already taken")
        return _render(
            request, "register.html", {"form": form, "success": False}, status=409
        )
    return result.apply(
        _render(request, "register.html", {"form": RegisterForm(), "success": True})
    )


# --- Ticket ModelForm ---


@app.get("/tickets")
@guard(Require.authenticated(redirect_url="/auth/login"), Require.staff())
async def ticket_list(request):
    """The ticket queue — every submitter's ticket — is for staff only."""
    tickets = await Ticket.objects.order_by("-id").limit(20).all()
    return _render(request, "tickets.html", {"tickets": tickets})


@app.get("/tickets/new")
async def ticket_new(request):
    form = TicketForm()
    return _render(request, "ticket_form.html", {"form": form, "success": False})


@app.post("/tickets/new")
async def ticket_create(request):
    form = await TicketForm.from_request(request)

    if form.is_valid():
        user = request.user
        signed_in = user is not None and user.is_authenticated
        ticket = Ticket(**form.cleaned_data, author_id=user.id if signed_in else None)
        await ticket.save()
        return _render(
            request,
            "ticket_form.html",
            {"form": TicketForm(), "success": True, "ticket_id": ticket.id},
        )

    return _render(request, "ticket_form.html", {"form": form, "success": False})


# --- JSON API for form validation ---


@app.post("/api/validate/contact")
async def validate_contact(request):
    """Validate contact form via JSON API (for HTMX/JS live validation)."""
    form = await ContactForm.from_request(request)
    valid = form.is_valid()
    return Response.json(
        {
            "valid": valid,
            "errors": form.errors if not valid else {},
            "cleaned_data": form.cleaned_data if valid else {},
        }
    )


# ---------------------------------------------------------------------------
# File Upload Showcase
# ---------------------------------------------------------------------------

# The storage the settings configure (DEFAULT_FILE_STORAGE, MEDIA_ROOT).
_upload_storage = default_storage()

#: What the upload page takes: each extension and the type it is stored and
#: served as (never the browser's declared type), 5 MB a file, ten at once.
#: The images are shown in place; everything else is a download.
DOCUMENTS = UploadPolicy(
    types={
        "txt": "text/plain; charset=utf-8",
        "csv": "text/csv; charset=utf-8",
        "pdf": "application/pdf",
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
    },
    max_file_bytes=5 * 1024 * 1024,
    max_files=10,
    inline_types={"image/png", "image/jpeg", "image/gif"},
)

#: An attachment's thumbnail: an image, checked by its signature.
THUMBNAILS = UploadPolicy(
    types={
        "png": "image/png",
        "jpg": "image/jpeg",
        "jpeg": "image/jpeg",
        "gif": "image/gif",
        "webp": "image/webp",
    },
    max_file_bytes=1024 * 1024,
    inline_types={"image/png", "image/jpeg", "image/gif", "image/webp"},
)


class Document(TimestampMixin, Model):
    class Meta:
        table = "forms_documents"

    id: int = Field(primary_key=True, auto=True)
    filename: str = Field()
    original_name: str = Field()
    content_type: str = Field(default="application/octet-stream")
    size: int = Field(default=0)
    uploaded_at: datetime = Field(default="now()")


class UploadForm(Form):
    """The upload page's form: one or more files, each held to the page's
    upload policy — the rules the form's file field states, so the handler
    checks nothing of its own and stores the type the policy decided."""

    file = MultipleFileField(
        policy=DOCUMENTS,
        error_messages={"required": "No file selected"},
    )


async def _upload_ctx(*, error: str = "", success: str = "") -> RenderContext:
    """The upload page's own context: the recent documents and the rules.
    The CSRF token its form echoes comes from the context processors."""
    documents = await Document.objects.order_by("-id").limit(20).all()
    return {
        "documents": documents,
        "allowed_extensions": ", ".join(sorted(DOCUMENTS.extensions)),
        "max_size_mb": DOCUMENTS.max_file_bytes // (1024 * 1024),
        "error": error,
        "success": success,
    }


@app.get("/upload")
async def upload_page(request):
    """File upload form page."""
    return _render(request, "upload.html", await _upload_ctx())


@app.post("/upload")
async def upload_submit(request):
    """Store every file the form accepted; re-render with its error otherwise."""
    form = await UploadForm.from_request(request)
    if not form.is_valid():
        error = "; ".join(
            message for errors in form.errors.values() for message in errors
        )
        return _render(request, "upload.html", await _upload_ctx(error=error))

    stored: list[str] = []
    for accepted in form.cleaned_data["file"]:
        stored_name = await _upload_storage.save(accepted.name, accepted.data)
        await Document(
            filename=stored_name,
            original_name=accepted.name,
            content_type=accepted.content_type,
            size=accepted.size,
        ).save()
        stored.append(f"{accepted.name} ({accepted.size} bytes)")

    return _render(
        request,
        "upload.html",
        await _upload_ctx(success="Uploaded: " + ", ".join(stored)),
    )


@app.get("/upload/{doc_id:int}/download")
async def download_file(request, doc_id: int):
    """Download an uploaded file, served as the upload policy serves it."""
    doc = await Document.objects.filter(id=doc_id).first()
    if not doc:
        raise HTTPException(404, "Document not found")
    # The stored type when the policy issues it, else opaque bytes; nosniff;
    # an image shown in place, anything else a download under its own name.
    return await serve_upload(
        _upload_storage,
        doc.filename,
        filename=doc.original_name,
        content_type=doc.content_type,
        policy=DOCUMENTS,
    )


@app.get("/api/uploads")
async def api_list_uploads(request):
    """JSON API: list all uploaded documents."""
    documents = await Document.objects.order_by("-id").limit(50).all()
    return Response.json(
        {
            "count": len(documents),
            "documents": [
                {
                    "id": d.id,
                    "filename": d.original_name,
                    "content_type": d.content_type,
                    "size": d.size,
                }
                for d in documents
            ],
        }
    )


# ---------------------------------------------------------------------------
# FileField Lifecycle Showcase
# ---------------------------------------------------------------------------

_attachment_storage = default_storage()


class Attachment(TimestampMixin, Model):
    """Model with FileField + ImageField — demonstrates save/delete lifecycle."""

    class Meta:
        table = "forms_attachments"
        file_storage = _attachment_storage

    id: int = Field(primary_key=True, auto=True)
    title: str = Field()
    document: str = FileField(upload_to="documents/")
    thumbnail: str = ImageField(upload_to="thumbnails/")
    # The platform account that uploaded it, when one was signed in.
    uploaded_by_id: int | None = Field(
        default=None, foreign_key=User, on_delete="SET NULL", index=True
    )


class AttachmentForm(Form):
    """An attachment's multipart body: a title, the document and an optional
    thumbnail, each held to its upload policy before anything is stored."""

    title = CharField(required=False, initial="Untitled", max_length=200)
    document = UploadField(
        policy=DOCUMENTS, error_messages={"required": "document file required"}
    )
    thumbnail = UploadField(policy=THUMBNAILS, required=False)


@app.post("/api/attachments")
async def api_create_attachment(request):
    """Upload attachment with FileField lifecycle.

    Demonstrates: a multipart body read by Form.from_request, FileField
    save_uploaded_file(), ImageField extension validation, cleanup on
    validation failure.
    """
    form = await AttachmentForm.from_request(request)
    if not form.is_valid():
        raise HTTPException(400, "Invalid attachment", errors=form.errors)
    doc_file = form.cleaned_data["document"]
    thumb_file = form.cleaned_data["thumbnail"]

    user = request.user
    signed_in = user is not None and user.is_authenticated
    attachment = Attachment(
        title=form.cleaned_data["title"], uploaded_by_id=user.id if signed_in else None
    )

    await save_uploaded_file(attachment, "document", doc_file.data, doc_file.name)

    if thumb_file is not None:
        try:
            await save_uploaded_file(
                attachment, "thumbnail", thumb_file.data, thumb_file.name
            )
        except ValueError as e:
            await delete_uploaded_file(attachment, "document")
            raise HTTPException(400, str(e))

    await attachment.save()

    return Response.json(
        {
            "id": attachment.id,
            "title": attachment.title,
            "document_url": _attachment_storage.url(attachment.document),
            "thumbnail_url": _attachment_storage.url(attachment.thumbnail)
            if attachment.thumbnail
            else None,
            "size": doc_file.size,
        },
        status=201,
    )


@app.get("/api/attachments/{att_id:int}/download")
async def api_download_attachment(request, att_id: int):
    """Download attachment file with Content-Disposition."""
    att = await Attachment.objects.filter(id=att_id).first()
    if not att or not att.document:
        raise HTTPException(404, "Attachment not found")

    # The column holds only the storage name, so the type is the policy's for
    # its extension — the table's, never a client's.
    filename = att.document.rsplit("/", 1)[-1]
    return await serve_upload(
        _attachment_storage,
        att.document,
        filename=filename,
        content_type=DOCUMENTS.type_for_name(filename),
        policy=DOCUMENTS,
    )


@app.delete("/api/attachments/{att_id:int}")
@guard(Require.authenticated(), Require.staff())
async def api_delete_attachment(request, att_id: int):
    """Delete an attachment and its files (staff only).

    The staff requirement is read from the session's RBAC groups — no query,
    no flag on the account.
    """
    att = await Attachment.objects.filter(id=att_id).first()
    if not att:
        raise HTTPException(404, "Attachment not found")

    # The row names its files; deleting it removes them (Meta.file_storage),
    # after the delete commits.
    await att.delete()
    return Response.json({"deleted": True, "id": att_id})


@app.get("/api/attachments")
async def api_list_attachments(request):
    """List attachments with file URLs."""
    attachments = await Attachment.objects.order_by("-id").limit(50).all()
    return Response.json(
        {
            "count": len(attachments),
            "attachments": [
                {
                    "id": a.id,
                    "title": a.title,
                    "document_url": _attachment_storage.url(a.document)
                    if a.document
                    else None,
                    "thumbnail_url": _attachment_storage.url(a.thumbnail)
                    if a.thumbnail
                    else None,
                }
                for a in attachments
            ],
        }
    )


# --- Health ---


app.mount_health()
mount_docs(app)


if __name__ == "__main__":
    _port = int(sys.argv[1]) if len(sys.argv) > 1 else get_service("forms_demo").port
    app.run(port=_port)
