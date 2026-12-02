"""The platform's default account pages (sign in, register, change password).

Rendered by :func:`hyperdjango.auth.signin.mount_account_routes` when the
service has no template of its own at ``auth/login.html``,
``auth/register.html`` or ``auth/password.html``. A service overrides a page by
putting a file at that path in its templates directory — usually one that
``{% extends %}`` its own base — and receives the same context: the context
processors' names (``csrf_token``, ``csrf_field``, ``user``, ``messages``, …),
``form`` (submitted values, never a password), ``errors`` (field → messages),
``error`` (one message for the whole form), ``next``, ``login_field`` and
``urls`` (``login``, ``logout``, ``register``, ``password``).
"""

_HEAD = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{title}</title>
<style>
:root {{ color-scheme: light dark; --fg: #1d1d1f; --bg: #f5f5f7; --card: #fff;
  --muted: #6e6e73; --line: #d2d2d7; --accent: #0a66c2; --bad: #b3261e; }}
@media (prefers-color-scheme: dark) {{ :root {{ --fg: #f5f5f7; --bg: #111;
  --card: #1c1c1e; --muted: #a1a1a6; --line: #38383a; --accent: #4c9aff;
  --bad: #ff6b60; }} }}
body {{ margin: 0; font: 16px/1.5 system-ui, sans-serif; color: var(--fg);
  background: var(--bg); display: grid; place-items: center; min-height: 100vh; }}
main {{ width: min(360px, calc(100vw - 32px)); background: var(--card);
  border: 1px solid var(--line); border-radius: 12px; padding: 24px; }}
h1 {{ font-size: 1.4rem; margin: 0 0 16px; }}
label {{ display: block; margin: 12px 0 4px; font-weight: 600; }}
input {{ width: 100%; box-sizing: border-box; padding: 8px 10px; font: inherit;
  border: 1px solid var(--line); border-radius: 8px; background: transparent;
  color: inherit; }}
button {{ margin-top: 16px; width: 100%; padding: 10px; font: inherit;
  font-weight: 600; border: 0; border-radius: 8px; background: var(--accent);
  color: #fff; cursor: pointer; }}
.error {{ color: var(--bad); margin: 4px 0 0; font-size: .9rem; }}
.alt {{ margin-top: 16px; color: var(--muted); font-size: .9rem; }}
a {{ color: var(--accent); }}
</style>
</head>
<body>
<main>
"""

_TAIL = """</main>
</body>
</html>
"""

_FIELD_ERRORS = """{%- for message in errors.get(NAME, []) %}
<p class="error">{{ message }}</p>
{%- endfor %}"""


def _errors(name: str) -> str:
    return _FIELD_ERRORS.replace("NAME", repr(name))


_FORM_OPEN = """{% if error %}<p class="error" role="alert">{{ error }}</p>{% endif %}
<form method="post" action="ACTION">
<input type="hidden" name="{{ csrf_field }}" value="{{ csrf_token }}">
{% if next %}<input type="hidden" name="next" value="{{ next }}">{% endif %}
"""

DEFAULT_LOGIN_TEMPLATE = (
    _HEAD.format(title="Sign in")
    + "<h1>Sign in</h1>\n"
    + _FORM_OPEN.replace("ACTION", "{{ urls.login }}")
    + """<label for="login">{% if login_field == 'email' %}Email{% else %}Username{% endif %}</label>
<input id="login" name="{{ login_field }}" value="{{ form.get(login_field, '') }}" autocomplete="username" required autofocus>
"""
    + _errors("username")
    + _errors("email")
    + """
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="current-password" required>
"""
    + _errors("password")
    + """
<button type="submit">Sign in</button>
</form>
{% if urls.register %}<p class="alt">No account? <a href="{{ urls.register }}">Register</a></p>{% endif %}
"""
    + _TAIL
)

DEFAULT_REGISTER_TEMPLATE = (
    _HEAD.format(title="Register")
    + "<h1>Create an account</h1>\n"
    + _FORM_OPEN.replace("ACTION", "{{ urls.register }}")
    + """<label for="username">Username</label>
<input id="username" name="username" value="{{ form.get('username', '') }}" autocomplete="username" required autofocus>
"""
    + _errors("username")
    + """
<label for="email">Email</label>
<input id="email" name="email" type="email" value="{{ form.get('email', '') }}" autocomplete="email">
"""
    + _errors("email")
    + """
<label for="password">Password</label>
<input id="password" name="password" type="password" autocomplete="new-password" required>
"""
    + _errors("password")
    + """
<button type="submit">Register</button>
</form>
<p class="alt">Already registered? <a href="{{ urls.login }}">Sign in</a></p>
"""
    + _TAIL
)

DEFAULT_PASSWORD_TEMPLATE = (
    _HEAD.format(title="Change password")
    + "<h1>Change password</h1>\n"
    + _FORM_OPEN.replace("ACTION", "{{ urls.password }}")
    + """<label for="current_password">Current password</label>
<input id="current_password" name="current_password" type="password" autocomplete="current-password" required autofocus>
"""
    + _errors("current_password")
    + """
<label for="new_password">New password</label>
<input id="new_password" name="new_password" type="password" autocomplete="new-password" required>
"""
    + _errors("new_password")
    + _errors("password")
    + """
<button type="submit">Change password</button>
</form>
"""
    + _TAIL
)
