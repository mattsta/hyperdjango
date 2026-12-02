# Forms Demo

Form validation showcase with Form classes, ModelForm, cross-field validation, and server-rendered HTML forms.

## Quick Start

```bash
uv run hyper service run forms_demo     # setup + seed + serve on the registry port
```

Seeded accounts are platform users: `admin` (staff; password from
`HYPER_ADMIN_PASSWORD`) and `demo` (from `seed_password`, logged when unset).

## Features

- Form class with 8 field types: CharField, IntegerField, EmailField, PasswordField, FloatField, DateField, ChoiceField, BooleanField
- Field-level validation with min/max length, min/max value, required/optional
- Per-field custom validation via `clean_<fieldname>()` methods
- Cross-field `clean()` method (password confirmation, urgent priority requires due date)
- ModelForm auto-generated from Ticket model definition
- ChoiceField populated from Enum (Priority, Category)
- Form rendering with `as_div` and error display
- JSON API endpoint for live form validation (HTMX/JS compatible)
- CSRF protection on all form submissions (every form echoes the token the
  context processors supply)
- Registration form that creates a platform account and signs it in
- File upload with extension whitelist, size limit (5MB), into the configured storage
- Upload list with download links
- Filename sanitization (strips path traversal)

## Platform Features Demonstrated

- **Form** class with declarative field definitions
- **ModelForm** auto-generating fields from Model metadata
- **clean_fieldname()** per-field custom validators
- **clean()** cross-field validation with `add_error()`
- **CSRFMiddleware** protecting all POST routes
- **Platform accounts** (`hyper_users`): the registration form hands the
  validated data to `hyperdjango.auth.signin.register` — the configured
  password policy is the only password rule, a taken name is a 409, and the
  new account is signed in. There is no service user table.
- **`mount_account_routes`**: sign in, sign out and change password under
  `/auth` (the platform's default pages, and JSON), with the shared login
  lockout, the security log and `change_password(current_password=)`
- **RBAC staff routes**: `@guard(Require.staff())` on the ticket queue and on
  attachment deletion, read from the session's groups
- **`app.render(..., request=)`** with the context processors (user,
  `is_staff`, CSRF token, messages)
- **Template rendering** with Zig template engine
- **`default_storage()`**: uploads go to the storage `DEFAULT_FILE_STORAGE` names (the filesystem under `MEDIA_ROOT` by default; the e2e test sets `memory`)
- **`Form.from_request` with file fields**: the upload page's `MultipleFileField`
  takes every file of an `<input type=file multiple>`, and the attachment
  API's `FileField`s take one file each and refuse a second by name
- **`UploadPolicy`** (`hyperdjango.uploads`): each file field declares the
  extensions it takes and the type each is stored and served as (never the
  browser's), size bounds, and a signature check; downloads go through
  `serve_upload` — the stored type or opaque bytes, `nosniff`, and a download
  except for the images the policy shows inline

## Pages

```
GET  /                  Index page
GET  /contact           Contact form (6 field types + cross-field validation)
POST /contact           Submit contact form
GET  /register          Registration form (password confirmation validation)
POST /register          Submit registration (creates + signs in a platform account)
GET  /auth/login        Sign in (page, or JSON post)
POST /auth/logout       Sign out
GET  /auth/password     Change password (page, or JSON post)
GET  /tickets           Ticket queue (staff)
GET  /tickets/new       New ticket form (ModelForm from Ticket model)
POST /tickets/new       Submit ticket
POST /api/validate/contact  JSON validation API (for live validation)
GET  /upload               File upload form + document list
POST /upload               Upload file (multipart, validated)
GET  /upload/{id}/download Download uploaded file
GET  /api/uploads          JSON: list uploaded documents
POST /api/attachments      Upload an attachment (FileField lifecycle)
DELETE /api/attachments/{id}  Delete an attachment and its files (staff)
```

## Project Structure

```
forms_demo/
    app.py              Form classes, ModelForm, routes, validation logic
    seed.py             admin + demo platform users, sample tickets
    templates/          HTML templates (index, contact, register, tickets)
```
