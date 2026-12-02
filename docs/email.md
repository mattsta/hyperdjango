# Email

Send emails via SMTP, console output, or in-memory backend for testing. Supports plain text, HTML with text fallback, CC/BCC, reply-to, custom headers, and mail to the configured admins and managers.

## Quick Start

```python
from hyperdjango.mail import send_mail, configure_mail

# Configure once at startup
configure_mail(
    host="smtp.gmail.com",
    port=587,
    username="you@gmail.com",
    password="app-password",
    use_tls=True,
    default_from="you@gmail.com",
)

# Send a simple email
await send_mail(
    subject="Welcome!",
    body="Thanks for signing up.",
    recipients=["user@example.com"],
)
```

## Configuration

Mail is configured by settings. `MailConfig.from_settings()` reads every field
from its setting; the module builds the process configuration that way at
import, so an application that sets the `EMAIL_*` settings (in `settings.py`,
as `HYPER_EMAIL_*` environment variables, or in `.env`) needs no code at all.

| Setting                  | Default                 | `MailConfig` field / use                                         |
| ------------------------ | ----------------------- | ---------------------------------------------------------------- |
| `EMAIL_BACKEND`          | `"smtp"`                | `backend`: `"smtp"`, `"console"` or `"memory"`                   |
| `EMAIL_HOST`             | `"localhost"`           | `host`                                                           |
| `EMAIL_PORT`             | `25`                    | `port`                                                           |
| `EMAIL_HOST_USER`        | `""`                    | `username` (no login when empty)                                 |
| `EMAIL_HOST_PASSWORD`    | `""`                    | `password`                                                       |
| `EMAIL_USE_TLS`          | `False`                 | `use_tls`: STARTTLS after connecting (port 587)                  |
| `EMAIL_USE_SSL`          | `False`                 | `use_ssl`: implicit TLS from the start (port 465)                |
| `EMAIL_TIMEOUT_SECONDS`  | `30`                    | `timeout_seconds`: SMTP connection timeout                       |
| `DEFAULT_FROM_EMAIL`     | `"webmaster@localhost"` | `default_from`                                                   |
| `SERVER_EMAIL`           | `"root@localhost"`      | sender when a message names none; `mail_admins`/`mail_managers` |
| `EMAIL_SUBJECT_PREFIX`   | `"[HyperDjango] "`      | prepended to every subject that does not already start with it   |
| `EMAIL_SSL_CERTFILE`     | `""`                    | client certificate for TLS/SSL connections                       |
| `EMAIL_SSL_KEYFILE`      | `""`                    | its private key                                                  |
| `ADMINS`                 | `[]`                    | `(name, email)` pairs `mail_admins()` sends to                   |
| `MANAGERS`               | `[]`                    | `(name, email)` pairs `mail_managers()` sends to                 |

A message's sender is its `from_email`, else `SERVER_EMAIL`, else
`DEFAULT_FROM_EMAIL` (set `SERVER_EMAIL` to `""` to make `DEFAULT_FROM_EMAIL`
the fallback).

### `configure_mail()`

Override settings in code. Each argument given replaces its setting; the rest
are read from settings:

```python
from hyperdjango.mail import configure_mail

configure_mail(
    host="smtp.gmail.com",
    port=587,
    username="user@gmail.com",
    password="app-password",
    use_tls=True,
    default_from="noreply@myapp.com",
    timeout_seconds=30,
)
```

Its keyword arguments are the `MailConfig` fields: `host`, `port`, `username`,
`password`, `use_tls`, `use_ssl`, `default_from`, `backend`,
`timeout_seconds`.

### `get_mail_config()`

Retrieve the current configuration:

```python
from hyperdjango.mail import get_mail_config

config = get_mail_config()
print(config.host)  # "smtp.gmail.com"
print(config.backend)  # "smtp"
```

Returns the `MailConfig` dataclass in effect.

### TLS vs SSL

- **`use_tls=True`**: connect in plaintext (port 587), then upgrade with
  `STARTTLS` using a verifying context (certificate and hostname checked).
  This is the usual configuration for modern SMTP servers.
- **`use_ssl=True`**: connect with implicit TLS from the start (port 465).
- With `use_ssl=True` the `STARTTLS` step is skipped, since the connection is
  already encrypted.

### Common Provider Configurations

**Gmail (App Password)**:

```python
configure_mail(
    host="smtp.gmail.com",
    port=587,
    username="you@gmail.com",
    password="xxxx-xxxx-xxxx-xxxx",  # App password, not account password
    use_tls=True,
)
```

**Amazon SES**:

```python
configure_mail(
    host="email-smtp.us-east-1.amazonaws.com",
    port=587,
    username="AKIAIOSFODNN7EXAMPLE",
    password="wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY",
    use_tls=True,
    default_from="noreply@yourdomain.com",
)
```

**Mailgun**:

```python
configure_mail(
    host="smtp.mailgun.org",
    port=587,
    username="postmaster@yourdomain.com",
    password="your-mailgun-password",
    use_tls=True,
)
```

**SendGrid**:

```python
configure_mail(
    host="smtp.sendgrid.net",
    port=587,
    username="apikey",
    password="SG.your-api-key",
    use_tls=True,
)
```

## Backends

### SMTP Backend (Production)

The default backend. Sends real emails via SMTP:

```python
configure_mail(backend="smtp", host="smtp.gmail.com", ...)
```

Connection flow:

1. If `use_ssl`: connect with `SMTP_SSL` (implicit SSL)
2. Else: connect with `SMTP`, then `STARTTLS` if `use_tls`
3. Login with `username`/`password` if provided
4. `sendmail()` to all recipients (To + CC + BCC)
5. `quit()` to close connection

### Console Backend (Development)

Prints emails to stdout instead of sending. Useful for development:

```python
configure_mail(backend="console")

await send_mail(
    subject="Test",
    body="Hello",
    recipients=["user@example.com"],
)
```

Output:

```
============================================================
EMAIL: Test
From: noreply@localhost
To: user@example.com
============================================================
Hello
============================================================
```

HTML body is printed separately if present:

```
--- HTML ---
<h1>Hello</h1>
```

### Memory Backend (Testing)

Stores sent emails in an in-memory list. Perfect for automated tests:

```python
configure_mail(backend="memory")

await send_mail(
    subject="Test",
    body="Hello",
    recipients=["user@example.com"],
)

# Access sent messages
from hyperdjango.mail import get_outbox, clear_outbox

outbox = get_outbox()
assert len(outbox) == 1
assert outbox[0].subject.endswith("Test")  # EMAIL_SUBJECT_PREFIX is prepended
assert "user@example.com" in outbox[0].recipients

# Clear between tests
clear_outbox()
```

The outbox is thread-safe (protected by a lock).

## `send_mail()`

Convenience function for sending a single email:

```python
from hyperdjango.mail import send_mail

success = await send_mail(
    subject="Order Confirmation",
    body="Your order #123 has been confirmed.",
    recipients=["customer@example.com"],
    from_email="orders@myapp.com",
    html_body="<h1>Order Confirmed</h1><p>Order #123</p>",
    cc=["accounting@myapp.com"],
    bcc=["archive@myapp.com"],
)
```

### Parameters

| Parameter    | Type                | Default  | Description                                                  |
| ------------ | ------------------- | -------- | ------------------------------------------------------------ |
| `subject`    | `str`               | required | Email subject line                                           |
| `body`       | `str`               | required | Plain text body                                              |
| `recipients` | `list[str]`         | required | List of recipient email addresses (To field)                 |
| `from_email` | `str`               | `""`     | Sender address. Falls back to `default_from` from config.    |
| `html_body`  | `str`               | `""`     | Optional HTML body. Creates `multipart/alternative` message. |
| `cc`         | `list[str] \| None` | `None`   | CC recipients                                                |
| `bcc`        | `list[str] \| None` | `None`   | BCC recipients (not visible in headers)                      |

Returns `True` on success, `False` on failure. Uses the globally configured backend.

## `EmailMessage`

For full control over email construction:

```python
from hyperdjango.mail import EmailMessage

msg = EmailMessage(
    subject="Invoice #456",
    body="Please find your invoice attached.",
    recipients=["customer@example.com"],
    from_email="billing@myapp.com",
    cc=["accounting@myapp.com"],
    bcc=["archive@myapp.com"],
    reply_to="support@myapp.com",
    headers={"X-Priority": "1", "X-Mailer": "HyperDjango"},
)

success = await msg.send()
```

### Fields

| Field        | Type             | Default  | Description                                   |
| ------------ | ---------------- | -------- | --------------------------------------------- |
| `subject`    | `str`            | required | Subject line                                  |
| `body`       | `str`            | required | Plain text body                               |
| `recipients` | `list[str]`      | required | To addresses                                  |
| `from_email` | `str`            | `""`     | Sender address (falls back to config default) |
| `html_body`  | `str`            | `""`     | HTML body (creates multipart/alternative)     |
| `cc`         | `list[str]`      | `[]`     | CC addresses                                  |
| `bcc`        | `list[str]`      | `[]`     | BCC addresses (sent to but not in headers)    |
| `reply_to`   | `str`            | `""`     | Reply-To address                              |
| `headers`    | `dict[str, str]` | `{}`     | Extra MIME headers                            |

### `send()`

Send the email using the globally configured backend. Returns `True` on success.

```python
success = await msg.send()
```

### MIME Construction

The `EmailMessage` builds the MIME message automatically:

- **Plain text only** (`html_body` empty): Single `MIMEText("plain")` message
- **HTML + plain text** (`html_body` set): `MIMEMultipart("alternative")` with both `text/plain` and `text/html` parts. Email clients display whichever they prefer (HTML-capable clients show HTML, others show plain text).

Headers set automatically:

- `Subject`
- `From`
- `To` (comma-separated recipients)
- `Cc` (if cc provided)
- `Reply-To` (if reply_to provided)
- Custom headers from `headers` dict

BCC recipients are included in the `sendmail` call but not in the message headers.

## HTML Email

### Inline HTML

```python
msg = EmailMessage(
    subject="Newsletter",
    body="This week's news in plain text.",
    html_body="""
    <html>
    <body>
        <h1>This Week's News</h1>
        <p>Here are the highlights...</p>
    </body>
    </html>
    """,
    recipients=["subscriber@example.com"],
    from_email="news@myapp.com",
)
await msg.send()
```

### With Template Rendering

Render both bodies with the application's template engine
(`app.template_engine.render(name, context)` returns the rendered text):

```python
context = {
    "user_name": "Alice",
    "activation_url": "https://myapp.com/activate/abc123",
}

msg = EmailMessage(
    subject="Welcome to MyApp!",
    body=app.template_engine.render("emails/welcome.txt", context),
    html_body=app.template_engine.render("emails/welcome.html", context),
    recipients=["alice@example.com"],
    from_email="welcome@myapp.com",
)
await msg.send()
```

## Bulk Email

There is no batch-send function: each `EmailMessage.send()` opens its own SMTP
connection (in a worker thread, so the event loop keeps running). Send a batch
by creating the messages and sending each one:

```python
from hyperdjango.mail import EmailMessage

for user in users:
    msg = EmailMessage(
        subject="Monthly Report",
        body=f"Hi {user.username}, here is your report.",
        html_body=app.template_engine.render("emails/report.html", {"user": user}),
        recipients=[user.email],
        from_email="reports@myapp.com",
        headers={"List-Unsubscribe": f"<mailto:unsub+{user.id}@myapp.com>"},
    )
    await msg.send()
```

For a large or retried batch, send from a background job so a slow SMTP server
never holds a request.

## Mail to Admins and Managers

`mail_admins()` and `mail_managers()` send to every address in the `ADMINS` /
`MANAGERS` settings (lists of `(name, email)` pairs), from `SERVER_EMAIL`
unless `from_email=` is given:

```python
from hyperdjango.mail import mail_admins, mail_managers

await mail_admins("Disk almost full", "The uploads volume is at 95%.")
await mail_managers("New signup", "acme.example joined the Team plan.")
```

Both return `False` without sending when the list is empty, and otherwise what
`send_mail` returns.

## Password Reset Email

`hyperdjango.auth.password_reset` implements the whole flow over the platform
accounts (`hyper_users`) with HMAC-signed, time-limited tokens:

```python
from hyperdjango.auth.password_reset import (
    confirm_password_reset,
    request_password_reset,
)


@app.post("/password/forgot")
async def forgot(request):
    form = await request.form()
    await request_password_reset(email=form["email"], base_url="https://myapp.com")
    # Always the same answer, whether or not the address has an account.
    return Response.json(
        {"detail": "If the address has an account, a link is on its way."}
    )


@app.post("/reset/{user_id:int}/{token}")
async def reset(request, user_id: int, token: str):
    form = await request.form()
    ok, message = await confirm_password_reset(
        user_id=user_id, token=token, new_password=form["password"]
    )
    return Response.json({"detail": message}, status=200 if ok else 400)
```

- `request_password_reset(email, base_url, secret_key=None, from_email="")`
  looks up the active account with that email, mails a link to
  `<base_url>/reset/<user_id>/<token>/` (plain text and HTML, the username
  HTML-escaped) and records `PASSWORD_RESET_REQUESTED` in the security log. It
  returns `True` whether or not an account matched, so the response cannot be
  used to enumerate addresses.
- `confirm_password_reset(user_id, token, new_password, secret_key=None)`
  returns `(success, message)`. An unknown user or a token that does not verify
  is `(False, "Invalid or expired reset link.")` (the bad token is recorded as
  `INVALID_TOKEN`); a password the validators refuse is `(False, <their
  messages>)`. On success the password is changed, every session the account
  holds is ended and `PASSWORD_RESET_COMPLETED` is recorded.

A token is valid for `PASSWORD_RESET_TIMEOUT_SECONDS` (default `259200`, three
days) and is spent by its use: it is bound to the password hash it was issued
against, so it stops verifying once the password changes, and two concurrent
confirmations of one token cannot both succeed.

### Custom Reset Email

To send your own message, make the token with `PasswordResetTokenGenerator`
and build the link yourself. The secret is `SECRET_KEY` unless you pass one;
an empty or placeholder secret is refused with `ValueError`:

```python
from hyperdjango.auth.password_reset import get_token_generator

generator = get_token_generator()  # signed with SECRET_KEY
token = generator.make_token(user)
reset_url = f"https://myapp.com/reset/{user.id}/{token}/"

msg = EmailMessage(
    subject="Reset Your Password",
    body=f"Click here to reset: {reset_url}",
    html_body=app.template_engine.render(
        "emails/reset.html", {"user": user, "reset_url": reset_url}
    ),
    recipients=[user.email],
    from_email="noreply@myapp.com",
)
await msg.send()
```

`generator.check_token(user, token)` verifies one; `confirm_password_reset`
does that and the password change together. `user` is any object with the
account's `id`, `password_hash` and `last_login`, such as a platform `User`.

## Testing

### Memory Backend

Use the memory backend to capture sent emails in tests:

```python
from hyperdjango.mail import configure_mail, send_mail, get_outbox, clear_outbox

# Setup
configure_mail(backend="memory")


async def test_welcome_email():
    clear_outbox()

    await send_mail(
        subject="Welcome!",
        body="Hello",
        recipients=["user@test.com"],
    )

    outbox = get_outbox()
    assert len(outbox) == 1

    msg = outbox[0]
    assert msg.subject.endswith("Welcome!")  # EMAIL_SUBJECT_PREFIX is prepended
    assert msg.body == "Hello"
    assert "user@test.com" in msg.recipients
```

### Testing HTML Content

```python
async def test_html_email():
    clear_outbox()

    msg = EmailMessage(
        subject="Invoice",
        body="Your invoice.",
        html_body="<h1>Invoice</h1>",
        recipients=["user@test.com"],
        cc=["copy@test.com"],
    )
    await msg.send()

    outbox = get_outbox()
    assert len(outbox) == 1
    assert outbox[0].html_body == "<h1>Invoice</h1>"
    assert outbox[0].cc == ["copy@test.com"]
```

### Testing Password Reset

```python
from hyperdjango.auth.password_reset import request_password_reset


async def test_password_reset():
    clear_outbox()

    await request_password_reset(email="alice@test.com", base_url="https://test.com")

    outbox = get_outbox()
    assert len(outbox) == 1
    assert "https://test.com/reset/" in outbox[0].body
```

## Custom Headers

Add extra MIME headers to the email. `send()` refuses with `ValueError`,
before any backend runs: a CR or LF in any header name or value (header
injection); a `Bcc` header (it would show the blind copies to everyone — use
`bcc=`); and the headers the message owns, `Subject`, `From`, `To`, `Cc` and
`Reply-To` (use their arguments).

```python
msg = EmailMessage(
    subject="Order #123",
    body="Your order is confirmed.",
    recipients=["customer@example.com"],
    headers={
        "X-Priority": "1",
        "X-Mailer": "MyApp/1.0",
        "Message-ID": "<order-123@myapp.com>",
        "List-Unsubscribe": "<mailto:unsub@myapp.com>",
        "References": "<original-msg-id@myapp.com>",
    },
)
await msg.send()
```

Common headers:

| Header             | Description                                           |
| ------------------ | ----------------------------------------------------- |
| `X-Priority`       | Email priority (1=high, 3=normal, 5=low)              |
| `X-Mailer`         | Identify your sending application                     |
| `Message-ID`       | Unique message identifier                             |
| `In-Reply-To`      | Message ID of the email being replied to              |
| `References`       | Chain of message IDs for threading                    |
| `List-Unsubscribe` | One-click unsubscribe support (required by some ESPs) |

## Complete Example

```python
from hyperdjango import HyperApp
from hyperdjango.mail import configure_mail, send_mail, EmailMessage

app = HyperApp("myapp")

# Configure at startup
configure_mail(
    host="smtp.gmail.com",
    port=587,
    username="noreply@myapp.com",
    password="app-password",
    use_tls=True,
    default_from="MyApp <noreply@myapp.com>",
)


@app.post("/contact")
async def contact(request):
    data = await request.json()
    msg = EmailMessage(
        subject=f"Contact: {data['subject']}",
        body=data["message"],
        recipients=["support@myapp.com"],
        from_email=data["email"],
        reply_to=data["email"],
        headers={"X-Contact-Form": "true"},
    )
    success = await msg.send()

    if success:
        return Response.json({"status": "sent"})
    return Response.json({"status": "failed"}, status=500)


@app.post("/newsletter/subscribe")
async def subscribe(request):
    data = await request.json()
    await send_mail(
        subject="Welcome to our newsletter!",
        body="You're now subscribed.",
        html_body="<h1>Welcome!</h1><p>You're now subscribed to our newsletter.</p>",
        recipients=[data["email"]],
    )
    return Response.json({"status": "subscribed"})
```
