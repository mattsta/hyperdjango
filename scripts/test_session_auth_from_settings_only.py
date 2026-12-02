"""An application's SessionAuth is built from its settings, everywhere.

# hyper-test: unit

Run: uv run hyper-test session_auth_from_settings_only

What was wrong
--------------
``SessionAuth.from_settings()`` is the one way an application builds its
session authentication: the cookie keys come from ``SESSION_SIGNING_KEYS``
(newest first, so rotation is a settings change) or ``SECRET_KEY``, and outside
DEBUG a missing or weak secret is refused by name. Three things still taught
or used the old shape, ``SessionAuth(secret=...)``:

* ``hyperdjango.auth.sessions`` built a module-level ``session_auth`` at IMPORT
  time from ``SESSION_SECRET`` — whose default is a fresh random value per
  process — and ``hyperdjango.auth`` exported it. Nothing in the platform used
  it; anyone who did got cookies that stopped verifying at every restart and
  differed between workers, with no refusal anywhere.
* ``app.oauth2()`` with no SessionAuth installed created one keyed by the
  OAuth2 state secret, outside the settings' key family and its rotation.
* The auth, sessions, tenancy, RBAC-tutorial, tutorial, auth-guide,
  security-guide, CSRF, messages, middleware, idempotency and patterns pages
  and the README showed ``SessionAuth(secret="your-secret-key", ...)`` —
  literal secrets in code, hand-built TokenEngines, and keyword arguments
  (``cookie_secure=``) the constructor does not take.

What this proves
----------------
* Neither ``hyperdjango.auth`` nor ``hyperdjango.auth.sessions`` defines a
  ``session_auth`` instance.
* ``app.oauth2()`` wires a SessionAuth keyed by the settings' session secret.
* No fenced example in ``docs/`` or the README constructs ``SessionAuth(``
  directly; each uses ``SessionAuth.from_settings(``.

Memory: reads the documentation tree one file at a time; the run JSON records
a peak RSS of 152 MB, the cost of importing the platform.
"""

import re
from pathlib import Path

from _treescan import read_source, repo_files

import hyperdjango.auth as auth_pkg
import hyperdjango.auth.sessions as sessions_mod
from hyperdjango.app import HyperApp
from hyperdjango.signing import session_auth_hash_secrets
from hyperdjango.testkit import check, finish, run_main

REPO_ROOT = Path(__file__).resolve().parent.parent

#: A direct construction: ``SessionAuth(`` not preceded by ``.`` and not the
#: class statement or a type annotation.
_DIRECT = re.compile(r"(?<![\w.])SessionAuth\(")
_FENCE = re.compile(r"^\s*```")


def _python_blocks(text: str) -> list[tuple[int, str]]:
    """(first line number, source) of every fenced ```python block."""
    blocks: list[tuple[int, str]] = []
    inside = False
    start = 0
    lines: list[str] = []
    for number, line in enumerate(text.splitlines(), start=1):
        if not inside and line.strip().startswith("```python"):
            inside, start, lines = True, number + 1, []
        elif inside and _FENCE.match(line):
            blocks.append((start, "\n".join(lines)))
            inside = False
        elif inside:
            lines.append(line)
    return blocks


def test_no_module_level_instance() -> None:
    check(
        "hyperdjango.auth.sessions defines no session_auth instance",
        "session_auth" not in vars(sessions_mod),
    )
    check(
        "hyperdjango.auth exports no session_auth instance",
        "session_auth" not in vars(auth_pkg) and "session_auth" not in auth_pkg.__all__,
    )


def test_oauth2_default_session_auth() -> None:
    app = HyperApp()
    app.debug = True
    oauth = app.oauth2([], secret="an-explicit-oauth-state-secret")
    session = oauth._session_auth
    check("app.oauth2() installs a SessionAuth", session is not None)
    check(
        "keyed by the settings' session secret, not the OAuth2 state secret",
        session is not None and session.secret == session_auth_hash_secrets()[0],
    )


def test_docs_build_from_settings() -> None:
    # What the repository ships: a developer's ignored notes are not docs.
    shipped = repo_files(REPO_ROOT)
    pages = [
        page
        for page in [
            REPO_ROOT / "README.md",
            *sorted((REPO_ROOT / "docs").rglob("*.md")),
        ]
        if page.resolve() in shipped
    ]
    offenders: list[str] = []
    for page in pages:
        text = read_source(page)
        if text is None:
            continue
        for start, source in _python_blocks(text):
            for offset, line in enumerate(source.splitlines()):
                if _DIRECT.search(line) and not line.lstrip().startswith("class "):
                    offenders.append(
                        f"{page.relative_to(REPO_ROOT)}:{start + offset}: {line.strip()}"
                    )
    check("the documentation has pages to scan", len(pages) > 50, str(len(pages)))
    check(
        "no documented example constructs SessionAuth( directly",
        not offenders,
        "\n".join(offenders),
    )


def main() -> bool:
    test_no_module_level_instance()
    test_oauth2_default_session_auth()
    test_docs_build_from_settings()
    return finish()


if __name__ == "__main__":
    run_main(main)
