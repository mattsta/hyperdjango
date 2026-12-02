"""Validation gate: no bundled service falls back to a database it shares.

Eighteen of the twenty database-backed services resolved their locator as
``get_setting("DATABASE_URL") or "postgres://localhost/hyperdjango_test"``, and
the other two named ``hypernews`` and ``chat``. A service started with nothing
configured therefore connected to a database it had no claim to, alongside
however many other services had the same literal. ``hyper setup --drop`` for one
of them dropped another's tables; a seed for one wrote rows another's admin
listed; and a deployment that simply forgot to set ``DATABASE_URL`` came up
looking healthy on somebody else's data instead of failing or standing alone.
It is also the exact shape the isolated-locator gate refuses in tests, for the
same reason.

There is one rule now, in one helper. ``app_database_url(name)`` lets an
explicitly configured locator win — that is how the e2e runner hands each app
an isolated database and how ``hyper service run`` hands it the service's own —
and otherwise derives ``hyper_service_<name>`` on whatever server the
environment names, the same database the runner provisions. The service name
is looked up in the registry, so an app and the runner cannot disagree about
which database belongs to it.

This gate holds the tree to that: every database-backed service resolves
through the helper, for its own name, and no module under ``services/`` carries
a connection literal to fall back to. The helper's own rule is exercised
directly — configured wins, unset derives, the derivation keeps the server it
was given, and an unregistered name is refused.

Reverting the fix fails this: restore the literal in any service and both the
scan and that service's row fail.
"""

import pathlib
import sys
import urllib.parse

import pytest

from hyperdjango import conf
from hyperdjango.services_registry import SERVICES, UnknownServiceError
from hyperdjango.services_runner import app_database_url, derived_service_database_url

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
from _treescan import shipped  # noqa: E402
from _under_conversion import exempt  # noqa: E402

_SERVICES = _ROOT / "services"

#: A PostgreSQL connection literal in a service module. No module under
#: ``services/`` may spell one: databases are assigned by the platform's runner
#: (``hyper service run``), and a service is handed a locator or uses the one
#: it owns.
_LITERALS = ("postgres://", "postgresql://")

#: Every service that connects to a database, by name.
_DB_SERVICES: tuple[str, ...] = tuple(
    service.name for service in SERVICES.values() if service.needs_database
)


def _relative(path: pathlib.Path) -> str:
    return path.relative_to(_SERVICES).as_posix()


def test_no_service_module_carries_a_connection_literal() -> None:
    offenders: list[str] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        if exempt(path, "test_services_no_shared_db_fallback"):
            continue
        relative = _relative(path)
        source = path.read_text(encoding="utf-8", errors="replace")
        for line_no, line in enumerate(source.splitlines(), start=1):
            if any(literal in line for literal in _LITERALS):
                offenders.append(f"{relative}:{line_no}: {line.strip()}")
    assert offenders == [], (
        "a service must be handed its locator or use the database it owns, "
        "never fall back to a literal one other services also name:\n"
        + "\n".join(offenders)
    )


@pytest.mark.parametrize("name", _DB_SERVICES)
def test_each_database_backed_service_resolves_through_the_one_helper(
    name: str,
) -> None:
    app_file = _SERVICES / name / "app.py"
    assert app_file.is_file(), f"{name} declares a database but has no app.py"
    source = app_file.read_text(encoding="utf-8")
    assert f'app_database_url("{name}")' in source, (
        f"services/{name}/app.py must resolve its database with "
        f'app_database_url("{name}") — the one rule, for its own name'
    )


def test_a_configured_locator_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    """The e2e runner's isolated database and ``hyper service run``'s both arrive here."""
    monkeypatch.setitem(conf.DEFAULTS, "DATABASE_URL", "")
    monkeypatch.setenv("DATABASE_URL", "postgres://someone@db.test:6000/isolated_run")
    monkeypatch.delenv("HYPER_DATABASE_URL", raising=False)
    assert (
        app_database_url("hypernews") == "postgres://someone@db.test:6000/isolated_run"
    )


def test_an_unconfigured_service_stands_alone(
    monkeypatch: pytest.MonkeyPatch, tmp_path: pathlib.Path
) -> None:
    """With nothing configured the service gets the database it owns."""
    monkeypatch.setitem(conf.DEFAULTS, "DATABASE_URL", "")
    for variable in ("DATABASE_URL", "HYPER_DATABASE_URL", "PGDATABASE"):
        monkeypatch.delenv(variable, raising=False)
    # A `.env` in the working directory is one of the tiers the resolver reads.
    monkeypatch.chdir(tmp_path)

    for name in ("hypernews", "bookstore_api", "rest_api"):
        url = app_database_url(name)
        assert urllib.parse.urlparse(url).path == f"/hyper_service_{name}", url

    resolved = {app_database_url(name) for name in _DB_SERVICES}
    assert len(resolved) == len(_DB_SERVICES), (
        "two services resolved to the same database with nothing configured"
    )


def test_the_derived_url_keeps_the_server_it_was_given(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Only the database part is replaced — host, port and credentials stay."""
    monkeypatch.setitem(conf.DEFAULTS, "DATABASE_URL", "")
    monkeypatch.setenv("DATABASE_URL", "postgres://user:pw@db.test:6000/ambient")
    monkeypatch.delenv("HYPER_DATABASE_URL", raising=False)
    url = derived_service_database_url("notes_api")
    parsed = urllib.parse.urlparse(url)
    assert parsed.hostname == "db.test"
    assert parsed.port == 6000
    assert parsed.username == "user"
    assert parsed.path == "/hyper_service_notes_api"


def test_an_unregistered_name_is_refused() -> None:
    """The app and the runner agree because both ask the registry."""
    with pytest.raises(UnknownServiceError):
        app_database_url("not_a_service")
