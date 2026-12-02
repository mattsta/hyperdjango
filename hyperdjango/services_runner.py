"""Orchestration behind the ``hyper service`` CLI verb.

Takes one name from :mod:`hyperdjango.services_registry` and drives it from a
clean checkout to a serving process: native-extension gate, database resolution,
stable secret generation, ``hyper setup`` (+ seed), companion services first,
then the app itself — with every URL worth opening printed at the end and a
clean teardown on Ctrl-C.

Kept out of :mod:`hyperdjango.cli` so the common, DB-free ``hyper`` commands do
not pay for importing subprocess supervision machinery they never use; ``cli``
imports this lazily from ``cmd_service`` exactly like it does for the other
heavy subsystems.
"""

import json
import os
import secrets
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlparse, urlunparse

from hyperdjango.conf import AUTO_RANDOM_SECRET_SETTINGS, resolve_database_url
from hyperdjango.envfile import read_env_file, write_env_file
from hyperdjango.logging import logger
from hyperdjango.procsignal import stop_owned_group
from hyperdjango.runtime_files import (
    clear_pid,
    live_pid,
    prepared,
    service_log_path,
    service_process_log_path,
    signal_recorded,
    write_pid,
)
from hyperdjango.services_registry import (
    SERVICE_PORT_BLOCK,
    CompanionPath,
    CompanionToken,
    CompanionUrl,
    PrestartStep,
    Service,
    ServiceProcess,
    UnknownServiceError,
    get_service,
    launch_order,
    service_names,
)
from hyperdjango.termout import format_table

# Demo credentials. Every seed routes user passwords through ``seed_password()``
# and the admin user through ``ensure_admin_user()``, both of which resolve these
# settings before falling back to a random value printed into the seed log.
# Pinning them makes the printed credentials stable across runs.
DEMO_CREDENTIAL_VARS = ("HYPER_SEED_PASSWORD", "HYPER_ADMIN_PASSWORD")

# Paths probed once a service is up; whatever answers below 400 gets printed.
# Cheaper and more honest than declaring mounts in the registry, where they
# would silently drift from the app code.
CANDIDATE_PATHS = (
    "/",
    "/health",
    "/ready",
    "/docs",
    "/openapi.json",
    "/admin/",
    "/version",
)

# Fallback when nothing configured a database at all: the local server.
DEFAULT_DB_PREFIX = "postgres://localhost/"

_READINESS_PATH = "/_ready"
_STARTUP_TIMEOUT_S = 90.0
_SETUP_TIMEOUT_S = 300.0
_STOP_GRACE_S = 8.0


class ServiceError(RuntimeError):
    """A failure with an actionable remediation already attached to the message."""


@dataclass(frozen=True, slots=True)
class ProbedUrl:
    """One reachable URL discovered after a service came up."""

    path: str
    status: int
    label: str


def local_base_url(port: int) -> str:
    """The URL of a service ``hyper service run`` bound on ``port``."""
    return f"http://127.0.0.1:{port}"


@dataclass(slots=True)
class RunningService:
    """A live service subprocess and the facts needed to talk to it."""

    service: Service
    process: subprocess.Popen
    port: int
    log_path: Path

    @property
    def base_url(self) -> str:
        return local_base_url(self.port)


@dataclass(slots=True)
class RunningProcess:
    """One of a service's declared processes (``Service.processes``), live."""

    service: Service
    spec: ServiceProcess
    process: subprocess.Popen
    log_path: Path

    @property
    def label(self) -> str:
        return f"{self.service.name}/{self.spec.name}"


@dataclass(slots=True)
class SecretResolution:
    """Outcome of resolving one service's secrets."""

    values: dict[str, str] = field(default_factory=dict)
    generated: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)
    env_file: Path | None = None


# ── Preflight ────────────────────────────────────────────────────────────────


def ensure_native_extension() -> None:
    """Fail with the exact build command when the Zig extension is absent.

    Deliberately does NOT build: a multi-minute compile is not something a
    ``run`` verb should start behind the user's back.
    """
    try:
        # In-function import by necessity: this IS the probe. A module-level
        # import would raise at import time, before there is any handler to
        # turn ImportError into the actionable build instruction below — the
        # whole point of this function.
        import hyperdjango._hyperdjango_native  # noqa: F401
    except ImportError as exc:
        raise ServiceError(
            "native extension is not built — HyperDjango has no fallback path.\n"
            "    Build it:   uv run hyper-build\n"
            f"    Diagnose:   uv run hyper doctor --category build\n"
            f"    (import error: {exc})"
        ) from None


def derived_service_database_url(name: str) -> str:
    """The database a bundled service owns: ``hyper_service_<name>``.

    Derived from the ambient locator, so it lands on whatever server, port and
    credentials the environment already names, with the database part replaced.
    Every service gets its own so running one never drops another's tables. The
    database itself is NOT created here — ``hyper setup`` owns that DDL and
    already provisions a missing target via ``ensure_database_exists``.

    The name must be a registered service: the derived database has to be the
    same one ``hyper service run`` provisions, and looking it up is what makes
    that true rather than a convention two places spell separately.
    """
    database = get_service(name).database_name
    base = resolve_database_url()
    if not base:
        return f"{DEFAULT_DB_PREFIX}{database}"
    parsed = urlparse(base)
    return urlunparse(parsed._replace(path=f"/{database}"))


def app_database_url(name: str) -> str:
    """The database URL the bundled service ``name`` must connect to.

    The ONE rule for a service application, and the one every ``services/*/
    app.py`` calls: an explicitly configured locator wins — the e2e runner
    hands each app an isolated database that way, and ``hyper service run``
    hands it the service's own — and when nothing is configured the service
    falls back to the database it owns rather than to a shared one.

    A literal fallback is what this replaces. Sharing one dev database between
    twenty services means whichever one is set up last owns the tables, and
    ``hyper setup --drop`` for one drops another's data; worse, a service whose
    deployment simply forgot to set ``DATABASE_URL`` started up silently
    against a database it had no claim to instead of failing or standing alone.
    """
    # The name is checked before anything else: a misspelled service name is a
    # defect in the app, and it must fail where the locator is configured (the
    # e2e runner, a deployment) as surely as where it is not.
    get_service(name)
    return resolve_database_url() or derived_service_database_url(name)


def service_database_url(service: Service) -> str:
    """The database ``hyper service run`` ASSIGNS this service.

    Always the service's own, whatever the ambient locator names: the runner
    is what gives each service a database of its own, so an inherited
    ``DATABASE_URL`` must not pull two of them into one. The app-facing rule is
    :func:`app_database_url`, which lets a configured locator win — and the
    runner's answer is what it passes the app, so the two agree.
    """
    return derived_service_database_url(service.name)


def check_postgres_reachable(db_url: str) -> None:
    """TCP-preflight the database server so the failure names the fix.

    A refused connection here is the single most common first-run failure and
    the message ``hyper setup`` produces for it is about DDL, not about the
    server being down.
    """
    parsed = urlparse(db_url)
    host = parsed.hostname or "localhost"
    port = parsed.port or 5432
    try:
        with socket.create_connection((host, port), timeout=3.0):
            return
    except OSError as exc:
        raise ServiceError(
            f"PostgreSQL is not accepting connections at {host}:{port} ({exc}).\n"
            "    Provision it:  make bootstrap-db\n"
            "    Or start it:   pg_ctl start   /   brew services start postgresql\n"
            "    Then verify:   uv run hyper doctor --category database"
        ) from None


# ── Secrets ──────────────────────────────────────────────────────────────────


#: The header of a service's ``.env.local``. The file itself is written and
#: read by :mod:`hyperdjango.envfile`, the one env-file codec.
LOCAL_ENV_HEADER = (
    "Generated by `hyper service run` — gitignored, safe to delete.",
    "Regenerating produces NEW secrets, which invalidates any data seeded",
    "with the old ones; re-run with --fresh after deleting this file.",
)


#: The floor a minted secret is generated at, and the length below which a
#: value found in the environment or the env file is treated as not really
#: set. ``token_urlsafe(32)`` yields ~43 characters, clearing every registry
#: ``min_length`` with room to spare.
MINTED_SECRET_BYTES = 32

#: How long a demo credential has to be to count as deliberately chosen. These
#: are seed/admin passwords, not signing keys.
DEMO_CREDENTIAL_MIN_LENGTH = 16


@dataclass(frozen=True, slots=True)
class PersistedSecret:
    """One env var the installer resolves into a service's 0600 env file.

    ``minted`` says whether a missing value can be generated (a signing key)
    or only supplied by a human (an external service credential). Either way
    the variable ends up in the installed EnvironmentFile holding a credential,
    which is the property every caller of :func:`persisted_secret_vars` cares
    about.
    """

    env_var: str
    min_length: int
    minted: bool


def persisted_secret_vars(service: Service) -> tuple[PersistedSecret, ...]:
    """Every env var an install writes a credential into, for one service.

    THE list. It was previously built three times, differently, and the three
    disagreed: :func:`resolve_secrets` persisted the registry's generated
    secrets plus ``AUTO_RANDOM_SECRET_SETTINGS`` plus the demo credentials;
    ``unit_env_values``'s dry-run branch listed the registry's secrets plus
    ``AUTO_RANDOM_SECRET_SETTINGS`` and omitted the demo credentials; and
    ``secret_env_keys`` — the set ``--dry-run`` redacts — named only
    ``HYPER_SECRET_KEY`` of the six auto-random settings.

    So after one ``hyper service run`` or ``hyper service install``, the next
    ``hyper service install --dry-run`` printed five real signing keys in full
    into the terminal, and from there into shell history, CI logs and
    screenshots: exactly what the 0600 on the real file exists to prevent, and
    exactly what the redaction's own docstring said it was for. Deriving all
    three from one function is what makes "the preview redacts every secret the
    install writes" a property of the code rather than of three lists staying
    in step by hand.
    """
    entries: list[PersistedSecret] = [
        PersistedSecret(s.env_var, s.min_length, minted=True)
        for s in service.generated_secrets
    ]
    declared = {s.env_var for s in service.secrets}
    entries.extend(
        PersistedSecret(f"HYPER_{name}", MINTED_SECRET_BYTES, minted=True)
        for name in sorted(AUTO_RANDOM_SECRET_SETTINGS)
        if f"HYPER_{name}" not in declared
    )
    if service.seed_path is not None:
        entries.extend(
            PersistedSecret(name, DEMO_CREDENTIAL_MIN_LENGTH, minted=True)
            for name in DEMO_CREDENTIAL_VARS
        )
    entries.extend(
        PersistedSecret(s.env_var, s.min_length, minted=False)
        for s in service.supplied_secrets
    )
    return tuple(entries)


def resolve_secrets(service: Service) -> SecretResolution:
    """Load, generate and persist a service's secrets — stable across runs.

    Values already present in the process environment win (an operator override
    is authoritative). Everything else is read from, or minted into, the
    service's gitignored ``.env.local`` so ``hyper setup`` and the server that
    follows it sign with identical keys.

    What gets resolved is :func:`persisted_secret_vars` — the same list the
    dry-run preview lists and the same list the preview redacts. Beyond the
    registry's declared secrets it includes every setting in
    :data:`hyperdjango.conf.AUTO_RANDOM_SECRET_SETTINGS`, because those default
    to a FRESH RANDOM VALUE PER PROCESS: without pinning them, each restart — a
    ``hyper service run`` re-run, or a systemd restart of an installed unit —
    would silently invalidate every session cookie, CSRF token and signed value
    the previous process handed out.
    """
    resolution = SecretResolution()
    path = service.env_file
    resolution.env_file = path
    stored = read_env_file(path)
    dirty = False

    for secret in persisted_secret_vars(service):
        # Asks "did the OPERATOR export this?" — a different question from
        # get_setting()'s "what value applies?", which would hand back an
        # auto-generated per-process secret and always answer yes.
        # env-boundary: operator-supplied detection, not a config read.
        ambient = os.environ.get(secret.env_var, "")
        if len(ambient) >= secret.min_length:
            resolution.values[secret.env_var] = ambient
            continue
        existing = stored.get(secret.env_var, "")
        if len(existing) >= secret.min_length:
            resolution.values[secret.env_var] = existing
            continue
        if not secret.minted:
            # An external service credential. Report it and let the caller
            # stop, rather than inventing a value that cannot possibly work.
            resolution.missing.append(secret.env_var)
            continue
        minted = secrets.token_urlsafe(max(MINTED_SECRET_BYTES, secret.min_length))
        stored[secret.env_var] = minted
        resolution.values[secret.env_var] = minted
        resolution.generated.append(secret.env_var)
        dirty = True

    if dirty:
        write_env_file(path, stored, header=LOCAL_ENV_HEADER)

    return resolution


# ── Environment composition ──────────────────────────────────────────────────


def compose_env(
    service: Service,
    *,
    port: int,
    secrets_values: dict[str, str],
    companion_tokens: dict[str, str],
) -> dict[str, str]:
    """Build the child environment for one service's setup and server processes.

    Both processes get the SAME mapping — that is the whole point: a seed that
    signs tokens with one key and a server that verifies with another is the
    single most confusing failure mode this command exists to remove.
    """
    # Builds the child process's environment block: inherit, then override.
    # env-boundary: subprocess plumbing, not a configuration read.
    env = os.environ.copy()
    env["DATABASE_URL"] = service_database_url(service)
    # HYPER_DATABASE_URL outranks DATABASE_URL in resolve_database_url(); clear
    # any ambient one so it cannot override the per-service database.
    env.pop("HYPER_DATABASE_URL", None)
    env["HYPER_PORT"] = str(port)
    env.update(secrets_values)
    env.update(companion_tokens)
    for entry in service.resolved_env():
        env.setdefault(entry.name, entry.value)
    return env


def seeded_companion_token(binding: CompanionToken) -> str:
    """The token ``binding`` names from its companion's seeded ``tokens.json``,
    or "" when the companion was not seeded (or minted no such identity)."""
    tokens_path = get_service(binding.companion).tokens_path
    if not tokens_path.is_file():
        return ""
    tokens = json.loads(tokens_path.read_text(encoding="utf-8"))
    return str(tokens.get(binding.token_key, ""))


def resolve_companion_tokens(
    bindings: tuple[CompanionToken, ...], *, owner: str, service: Service
) -> dict[str, str]:
    """Read companion-minted tokens out of the seeded ``tokens.json`` files.

    ``owner`` names who asked (the service, or ``service/step``) in a refusal;
    ``service`` is the one whose ``--fresh`` re-run re-seeds the companion.
    """
    resolved: dict[str, str] = {}
    for binding in bindings:
        companion = get_service(binding.companion)
        tokens_path = companion.tokens_path
        if not tokens_path.is_file():
            raise ServiceError(
                f"{owner} needs the {binding.token_key!r} token minted by "
                f"{companion.name}'s seed, but {tokens_path} does not exist.\n"
                f"    Re-seed the companion:  uv run hyper service run "
                f"{service.name} --fresh"
            )
        tokens = json.loads(tokens_path.read_text(encoding="utf-8"))
        token = tokens.get(binding.token_key, "")
        if not token:
            raise ServiceError(
                f"{companion.name} minted no {binding.token_key!r} identity "
                f"(looked in {tokens_path})."
            )
        resolved[binding.env_var] = token
    return resolved


def companion_token_env(service: Service) -> dict[str, str]:
    """The tokens ``service``'s own bindings name, from its companions' seeds."""
    return resolve_companion_tokens(
        service.companion_tokens, owner=service.name, service=service
    )


def resolve_companion_urls(
    bindings: tuple[CompanionUrl, ...], running: dict[str, RunningService]
) -> dict[str, str]:
    """Fill each :class:`CompanionUrl` from the port that companion bound.

    Resolved from the live process rather than from the registry's declared port
    so a ``--port`` override still produces a correct URL.
    """
    resolved: dict[str, str] = {}
    for binding in bindings:
        live = running.get(binding.companion)
        if live is not None:
            resolved[binding.env_var] = live.base_url
    return resolved


def companion_url_env(
    service: Service, running: dict[str, RunningService]
) -> dict[str, str]:
    """The URLs ``service``'s own bindings name, from its live companions."""
    return resolve_companion_urls(service.companion_urls, running)


def resolve_companion_paths(
    bindings: tuple[CompanionPath, ...], *, owner: str, service: Service
) -> dict[str, str]:
    """Each :class:`CompanionPath` as the absolute path of the file its
    companion exposes -- refused by name when the companion's seed has not
    written it, rather than handing the owner a path to nothing."""
    resolved: dict[str, str] = {}
    for binding in bindings:
        companion = get_service(binding.companion)
        path = companion.exposed_file(binding.exposed)
        if not path.is_file():
            raise ServiceError(
                f"{owner} needs {binding.exposed!r}, which {companion.name} "
                f"exposes at {path}, but its seed has not written it.\n"
                f"    Re-seed the companion:  uv run hyper service run "
                f"{service.name} --fresh"
            )
        resolved[binding.env_var] = str(path)
    return resolved


def companion_path_env(service: Service) -> dict[str, str]:
    """The paths ``service``'s own bindings name, from its companions."""
    return resolve_companion_paths(
        service.companion_paths, owner=service.name, service=service
    )


def companion_env(
    service: Service, running: dict[str, RunningService]
) -> dict[str, str]:
    """Every value ``service``'s own companion bindings carry: its tokens,
    its companions' live URLs, and the paths of the files they expose."""
    env = companion_token_env(service)
    env.update(companion_url_env(service, running))
    env.update(companion_path_env(service))
    return env


def prestart_bindings(
    service: Service, step: PrestartStep, urls: dict[str, str]
) -> dict[str, str]:
    """The values one prestart step's own bindings carry: its tokens and
    paths, and ``urls`` (its companions' URLs, already resolved)."""
    owner = f"{service.name}/{step.name}"
    bindings = resolve_companion_tokens(
        step.companion_tokens, owner=owner, service=service
    )
    bindings.update(urls)
    bindings.update(
        resolve_companion_paths(step.companion_paths, owner=owner, service=service)
    )
    return bindings


def prestart_env(
    service: Service, step: PrestartStep, running: dict[str, RunningService]
) -> dict[str, str]:
    """The environment one prestart step runs with: the ambient one plus
    the bindings the STEP declares, and nothing of the app's.

    The app's composed environment (:func:`compose_env`) is never the base:
    its signing secrets are not the step's to hold, and the step's
    credentials (an operator token) are not the app's. Each process is
    handed only what it declares.
    """
    # env-boundary: subprocess plumbing, not a configuration read.
    env = os.environ.copy()
    env.update(
        prestart_bindings(
            service, step, resolve_companion_urls(step.companion_urls, running)
        )
    )
    return env


def recorded_prestart_bindings(service: Service, step: PrestartStep) -> dict[str, str]:
    """What ``step`` was handed, resolved against the run in progress: its
    companions' URLs from the ports that run recorded (``running.json``).

    For a program that acts as the step's principal on a mesh another
    terminal is running (live_config's rotation demo); refused by name when
    no run of ``service`` has recorded its companions.
    """
    ports = read_run_state(service)
    missing = sorted({b.companion for b in step.companion_urls} - set(ports))
    if missing:
        raise ServiceError(
            f"{service.name} is not running (no recorded port for "
            f"{', '.join(missing)}).\n"
            f"    Start it:  uv run hyper service run {service.name}"
        )
    urls = {b.env_var: local_base_url(ports[b.companion]) for b in step.companion_urls}
    return prestart_bindings(service, step, urls)


# ── Process lifecycle ────────────────────────────────────────────────────────


def run_setup(service: Service, env: dict[str, str], *, fresh: bool, seed: bool):
    """Create tables (and optionally seed) via the platform's own DDL authority.

    Shells out to ``hyper setup`` rather than calling ``cmd_setup`` in-process so
    the child gets the composed environment cleanly and the user sees exactly the
    command they could have typed themselves.
    """
    cmd = [sys.executable, "-m", "hyperdjango.cli", "setup", "--app", service.app_path]
    if fresh:
        cmd.extend(["--drop", "--yes"])
    if seed and service.seed_path:
        cmd.extend(["--seed", service.seed_path])
    logger.info("  $ {cmd}", cmd=" ".join(cmd[2:]))
    result = subprocess.run(
        cmd,
        env=env,
        cwd=_repo_root(),
        capture_output=True,
        text=True,
        timeout=_SETUP_TIMEOUT_S,
    )
    if result.returncode != 0:
        tail = "\n".join((result.stdout + result.stderr).strip().splitlines()[-25:])
        raise ServiceError(
            f"`hyper setup` failed for {service.name} (exit {result.returncode}).\n"
            f"{tail}\n"
            "    If the database server is down:  make bootstrap-db\n"
            "    For a broader diagnosis:         uv run hyper doctor"
        )
    return result.stdout + result.stderr


def _repo_root() -> Path:
    return Path(__file__).resolve().parent.parent


def check_port_free(service: Service, port: int) -> None:
    """Refuse to start when something already holds the port.

    Without this the readiness poll can be satisfied by a STRANGER — a stale
    server from a previous run answers ``/_ready`` on the same port, the launch
    is reported as successful, and the process actually started dies unnoticed
    with EADDRINUSE. Detect the occupied port up front and say who to stop.
    """
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=1.0):
            pass
    except OSError:
        return
    raise ServiceError(
        f"port {port} is already in use, so {service.name} cannot bind it.\n"
        f"    Stop a service left running here:  uv run hyper service stop "
        f"{service.name}\n"
        f"    Or stop any HyperDjango server:     uv run hyper stop --port {port}\n"
        f"    Or pick another port:               uv run hyper service run "
        f"{service.name} --port <N>"
    )


def start_service(service: Service, env: dict[str, str], port: int) -> RunningService:
    """Launch one service server and block until it reports ready."""
    check_port_free(service, port)
    script = (
        f"import {service.module} as _m; "
        f"_m.{service.attribute}.run(host='127.0.0.1', port={port})"
    )
    log_path = prepared(service_log_path(service.name, port))
    # The child inherits the log file; this process's copy is closed as soon
    # as the child holds it, so a run that starts many services (a mesh,
    # companions) does not keep one open descriptor per log for its life.
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            [sys.executable, "-c", script],
            env=env,
            cwd=_repo_root(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    # The same pid file `hyper start` writes, so `hyper stop`/`status` see a
    # service too (hyperdjango.runtime_files).
    write_pid(port, process.pid)
    running = RunningService(service, process, port, log_path)
    try:
        _await_ready(running)
    except ServiceError:
        stop_service(running)
        raise
    return running


def _await_ready(running: RunningService) -> None:
    deadline = time.monotonic() + _STARTUP_TIMEOUT_S
    url = running.base_url + _READINESS_PATH
    while time.monotonic() < deadline:
        if running.process.poll() is not None:
            tail = _tail(running.log_path)
            raise ServiceError(
                f"{running.service.name} exited during startup "
                f"(code {running.process.returncode}).\n{tail}\n"
                f"    Full log: {running.log_path.resolve()}"
            )
        status = _probe(url)
        if status is not None and status < 400:
            return
        time.sleep(0.2)
    tail = _tail(running.log_path)
    raise ServiceError(
        f"{running.service.name} did not become ready within "
        f"{_STARTUP_TIMEOUT_S:.0f}s on port {running.port}.\n{tail}\n"
        f"    Full log: {running.log_path.resolve()}"
    )


def _tail(path: Path, lines: int = 25) -> str:
    if not path.is_file():
        return "    (no log output)"
    tail = path.read_text(encoding="utf-8", errors="replace").splitlines()[-lines:]
    return "\n".join(f"    {line}" for line in tail)


def _probe(url: str, timeout: float = 2.0) -> int | None:
    """HTTP status for ``url``, or ``None`` when the connection failed.

    An HTTP error response is still an answer — a 401 on ``/admin/`` proves the
    route exists — so ``HTTPError`` contributes its code rather than being
    treated as unreachable.
    """
    try:
        with urllib.request.urlopen(url, timeout=timeout) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        return exc.code
    except urllib.error.URLError, OSError, ValueError:
        return None


def probe_urls(running: RunningService) -> tuple[ProbedUrl, ...]:
    """Discover which of the well-known paths this service actually serves."""
    found: list[ProbedUrl] = []
    labels = {
        "/": "app root",
        "/health": "liveness probe",
        "/ready": "readiness probe",
        "/docs": "Swagger UI",
        "/openapi.json": "OpenAPI spec",
        "/admin/": "HyperAdmin panel",
        "/version": "version endpoint",
    }
    for path in CANDIDATE_PATHS:
        status = _probe(running.base_url + path)
        if status is not None and status < 400:
            found.append(ProbedUrl(path, status, labels[path]))
    return tuple(found)


def _stop_process_group(process: subprocess.Popen, label: str) -> None:
    """SIGTERM ``process``'s group, escalating to SIGKILL after the grace --
    only while it is our unreaped child (``hyperdjango.procsignal``)."""
    stop_owned_group(process, grace_s=_STOP_GRACE_S, kill_wait_s=3.0)
    if process.poll() is None:
        logger.warning(
            "{name}: process {pid} did not exit after SIGKILL",
            name=label,
            pid=process.pid,
        )


def stop_service(running: RunningService) -> None:
    """Stop the service's process group, then clear the PID file."""
    _stop_process_group(running.process, running.service.name)
    clear_pid(running.port)


def installed_command(service: Service, kind: str, name: str, command: str) -> Path:
    """The console script a declared command runs, from this environment's
    ``bin``; one that is not installed is refused by name."""
    path = Path(sys.executable).parent / command
    if not path.exists():
        raise ServiceError(
            f"{service.name}: {kind} {name!r} runs {command!r}, which "
            f"is not installed in this environment ({path}).\n"
            f"    Install it with `uv sync`, then re-run."
        )
    return path


def run_prestart(service: Service, step: PrestartStep, env: dict[str, str]) -> None:
    """Run one prestart step to completion, its output in its own log; a
    step that fails (or outlasts the setup budget) stops the run before the
    app starts, with the log's tail in the refusal."""
    command = installed_command(service, "prestart step", step.name, step.command)
    log_path = prepared(service_process_log_path(service.name, step.name))
    argv = [str(command), *step.argv_args(str(service.runtime_dir))]
    logger.info("  $ {cmd}", cmd=" ".join([step.command, *argv[1:]]))
    with log_path.open("w", encoding="utf-8") as log_file:
        try:
            result = subprocess.run(
                argv,
                env=env,
                cwd=_repo_root(),
                stdout=log_file,
                stderr=subprocess.STDOUT,
                timeout=_SETUP_TIMEOUT_S,
            )
        except subprocess.TimeoutExpired:
            raise ServiceError(
                f"{service.name}: prestart step {step.name!r} did not finish "
                f"within {_SETUP_TIMEOUT_S:.0f}s.\n{_tail(log_path)}\n"
                f"    Full log: {log_path.resolve()}"
            ) from None
    if result.returncode != 0:
        raise ServiceError(
            f"{service.name}: prestart step {step.name!r} failed "
            f"(exit {result.returncode}).\n{_tail(log_path)}\n"
            f"    Full log: {log_path.resolve()}"
        )


def start_process(
    service: Service, spec: ServiceProcess, env: dict[str, str]
) -> RunningProcess:
    """Start one of ``service``'s declared processes, in a process group of
    its own, logging to its own file. A console script that is not installed
    in this environment is refused by name."""
    command = installed_command(service, "process", spec.name, spec.command)
    log_path = prepared(service_process_log_path(service.name, spec.name))
    with log_path.open("w", encoding="utf-8") as log_file:
        process = subprocess.Popen(
            [str(command), *spec.argv_args(str(service.runtime_dir))],
            env=env,
            cwd=_repo_root(),
            stdout=log_file,
            stderr=subprocess.STDOUT,
            start_new_session=True,
        )
    return RunningProcess(service, spec, process, log_path)


def stop_process(running: RunningProcess) -> None:
    """Stop one declared process's group."""
    _stop_process_group(running.process, running.label)


# ── Seed credential reporting ────────────────────────────────────────────────


def extract_credentials(setup_output: str) -> tuple[str, ...]:
    """Pull the credential lines a seed printed out of its output.

    Seeds surface generated passwords through ``seed_password()`` /
    ``ensure_admin_user()`` log lines; echoing them back means the user never has
    to go digging through scrollback for the login they need.
    """
    interesting = ("password", "token", "api key", "credential")
    lines = []
    for raw in setup_output.splitlines():
        lowered = raw.lower()
        if any(word in lowered for word in interesting):
            lines.append(raw.strip())
    return tuple(dict.fromkeys(lines))


# ── Commands ─────────────────────────────────────────────────────────────────


def _out(message: str = "") -> None:
    """Plain stdout — tables and URL lists are data, not log records.

    Flushed unconditionally: ``hyper service run`` is routinely redirected to a
    file or a CI log, where block-buffered stdout would hold the URL report
    hostage until the process exits — which, for a foreground server, is never.
    """
    print(message, flush=True)


def cmd_list() -> int:
    """Tabulate every registered service."""
    names = service_names()
    _out(
        f"{len(names)} bundled services (ports {SERVICE_PORT_BLOCK.start}-"
        f"{SERVICE_PORT_BLOCK.stop - 1}):"
    )
    _out()
    rows: list[list[str]] = []
    for name in names:
        service = get_service(name)
        needs = []
        if service.needs_database:
            needs.append("db")
        if service.secrets:
            needs.append("secrets")
        if service.companions:
            needs.append("companion")
        rows.append(
            [name, str(service.port), ",".join(needs) or "-", service.description]
        )
    for line in format_table(
        ["NAME", "PORT", "NEEDS", "DEMONSTRATES"], rows, max_width=160
    ):
        _out(f"  {line}")
    _out()
    _out("  uv run hyper service info <name>   full detail + manual commands")
    _out("  uv run hyper service run <name>    setup, seed and serve")
    return 0


def _manual_wiring(
    urls: tuple[CompanionUrl, ...],
    tokens: tuple[CompanionToken, ...],
    paths: tuple[CompanionPath, ...],
) -> list[str]:
    """``VAR=value`` words for a set of companion bindings, as a person would
    type them: the companion's registry port, a ``jq`` read of its seeded
    token, the absolute path of the file it exposes."""
    wiring = [
        f"{b.env_var}=http://127.0.0.1:{get_service(b.companion).port}" for b in urls
    ]
    wiring.extend(
        f"{b.env_var}=$(jq -r '.\"{b.token_key}\"' "
        f"{get_service(b.companion).tokens_path})"
        for b in tokens
    )
    wiring.extend(
        f"{b.env_var}={get_service(b.companion).exposed_file(b.exposed)}" for b in paths
    )
    return wiring


def cmd_info(name: str) -> int:
    """Print everything needed to run one service, manual commands included."""
    service = get_service(name)
    order = launch_order(name)

    _out(f"{service.name} — {service.description}")
    _out()
    _out(f"  directory     {service.directory}")
    _out(f"  app           {service.app_path}")
    _out(f"  seed          {service.seed_path or '(none)'}")
    _out(f"  port          {service.port}")
    _out(
        f"  database      {service.database_name if service.needs_database else '(none)'}"
    )
    _out(f"  tags          {', '.join(service.tags)}")
    if service.prestart:
        _out(
            "  prestart      "
            + ", ".join(
                f"{s.name} ({' '.join((s.command, *s.args))})" for s in service.prestart
            )
        )
    if service.processes:
        _out(
            "  processes     "
            + ", ".join(f"{p.name} ({p.program})" for p in service.processes)
        )
    if service.companions:
        _out(f"  companions    {', '.join(service.companions)}")
    if service.exposes:
        _out("  exposes")
        for exposed in service.exposes:
            _out(f"      {exposed.name} -> {service.exposed_file(exposed.name)}")
            if exposed.description:
                _out(f"          {exposed.description}")
    if service.secrets:
        _out("  secrets")
        for requirement in service.secrets:
            origin = (
                "generated + persisted" if requirement.generated else "YOU MUST SET"
            )
            _out(
                f"      {requirement.env_var} (>={requirement.min_length} chars, "
                f"{origin})"
            )
            _out(f"          {requirement.purpose}")
    if service.extra_env:
        _out("  extra env")
        for entry in service.resolved_env():
            _out(f"      {entry.name}={entry.value}")
    if service.notes:
        _out()
        _out(f"  note: {service.notes}")

    _out()
    _out("Equivalent manual commands:")
    _out()
    for step in order:
        db = f"DATABASE_URL={service_database_url(step)}"
        # Registry-declared environment belongs on BOTH commands: it is what
        # redirects a seed's minted tokens to the path the wiring below reads
        # them from. Omit it and the seed writes somewhere else entirely.
        extra = [f"{entry.name}={entry.value}" for entry in step.resolved_env()]
        runtime = str(step.runtime_dir)
        # Sibling services reuse the same variable NAMES with different
        # values, so each one's secrets are loaded in a shell of its own.
        subshell = bool(step.secrets or step.seed_path)
        opened = False
        if step.needs_database:
            if subshell:
                _out(f"  # {step.name}: load its own secrets first (subshell!) —")
                _out(f"  #   ( set -a; . {step.env_file}; set +a")
                opened = True
            seed = f" --seed {step.seed_path}" if step.seed_path else ""
            setup_prefix = " ".join([db, *extra])
            _out(
                f"  {setup_prefix} uv run hyper setup --app {step.app_path} "
                f"--drop{seed}"
            )
        if step.prestart:
            # A step's credentials are its own: its command runs outside the
            # shell holding the app's secrets, and the app's shell never
            # holds the step's.
            if opened:
                _out("  #   )")
                opened = False
            for prestart in step.prestart:
                wiring = _manual_wiring(
                    prestart.companion_urls,
                    prestart.companion_tokens,
                    prestart.companion_paths,
                )
                args = " ".join(prestart.argv_args(runtime))
                _out(
                    f"  # {step.name}: prestart {prestart.name} — {prestart.description}"
                )
                _out(f"  {' '.join(wiring)} uv run {prestart.command} {args}".rstrip())
        if subshell and not opened:
            _out(f"  # {step.name}: load its own secrets first (subshell!) —")
            _out(f"  #   ( set -a; . {step.env_file}; set +a")
        wiring = _manual_wiring(
            step.companion_urls, step.companion_tokens, step.companion_paths
        )
        prefix = " ".join([db, *extra, *wiring])
        _out(f"  {prefix} uv run hyper start --app {step.app_path} --port {step.port}")
        for spec in step.processes:
            args = " ".join(spec.argv_args(runtime))
            _out(f"  {prefix} uv run {spec.command} {args}".rstrip())
        if subshell:
            _out("  #   )")
    _out()
    _out(f"  ...or just:  uv run hyper service run {service.name}")
    return 0


def _state_path(service: Service) -> Path:
    """Where a run records the ports it ACTUALLY bound (gitignored)."""
    return service.runtime_dir / "running.json"


def write_run_state(service: Service, ports: dict[str, int]) -> None:
    """Record the ports a run bound so ``stop`` can find them again.

    The registry port is only a DEFAULT — ``--port`` overrides it — so a stop
    that looked only at the registry would silently fail to find a service
    started on an overridden port.
    """
    service.runtime_dir.mkdir(parents=True, exist_ok=True)
    _state_path(service).write_text(json.dumps(ports, indent=2), encoding="utf-8")


def read_run_state(service: Service) -> dict[str, int]:
    """Ports recorded by the last run, or ``{}`` when there is no record."""
    path = _state_path(service)
    if not path.is_file():
        return {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
    except ValueError, OSError:
        return {}
    return {str(k): int(v) for k, v in loaded.items()}


def cmd_stop(name: str) -> int:
    """Stop a service and its companions.

    Ports come from the last run's recorded state when available, falling back
    to the registry defaults — so ``--port`` overrides and plain runs both stop.
    """
    order = launch_order(name)
    recorded = read_run_state(get_service(name))
    stopped = 0
    for service in order:
        port = recorded.get(service.name, service.port)
        # live_pid removes a dead service's file, and one whose pid another
        # process took since; the group is signalled only while the recorded
        # process is still the one there.
        pid = live_pid(port)
        if pid is None:
            continue
        if signal_recorded(port, signal.SIGTERM, group=True):
            logger.success(
                "Stopped {name} (PID {pid}, port {port})",
                name=service.name,
                pid=pid,
                port=port,
            )
            stopped += 1
        else:
            logger.info(
                "{name}: PID {pid} is no longer the service — clearing its PID file",
                name=service.name,
                pid=pid,
            )
        clear_pid(port)
    _state_path(get_service(name)).unlink(missing_ok=True)
    if stopped == 0:
        logger.info("Nothing running for {name}", name=name)
        return 1
    return 0


def cmd_run(name: str, *, port: int | None, no_seed: bool, fresh: bool) -> int:
    """From nothing to serving — the one command."""
    service = get_service(name)

    logger.info("Checking native extension...")
    ensure_native_extension()
    logger.success("  native extension present")

    order = launch_order(name)

    # 1. Secrets for every service in the launch order, before anything starts.
    resolutions: dict[str, SecretResolution] = {}
    for step in order:
        resolution = resolve_secrets(step)
        resolutions[step.name] = resolution
        if resolution.missing:
            raise ServiceError(
                f"{step.name} needs {', '.join(resolution.missing)} and no random "
                "value can substitute for it (external service credential).\n"
                f"    Export it, or add it to {step.env_file}, then re-run.\n"
                f"    See {step.directory / 'README.md'} for what it is."
            )
        if resolution.generated:
            logger.success(
                "  {name}: generated {vars} -> {path}",
                name=step.name,
                vars=", ".join(resolution.generated),
                path=resolution.env_file,
            )
        elif resolution.env_file is not None:
            logger.info(
                "  {name}: reusing secrets from {path}",
                name=step.name,
                path=resolution.env_file,
            )

    # 2. Database preflight once, against the service's own resolved URL.
    if any(step.needs_database for step in order):
        check_postgres_reachable(service_database_url(service))
        logger.success("  PostgreSQL reachable")

    ports = {step.name: step.port for step in order}
    if port is not None:
        ports[service.name] = port
    for step in order:
        step.runtime_dir.mkdir(parents=True, exist_ok=True)

    running: dict[str, RunningService] = {}
    processes: list[RunningProcess] = []
    credentials: list[str] = []
    try:
        for step in order:
            logger.info("── {name} ─────────────────", name=step.name)
            # Companions are launched first, so by the time a dependent is
            # reached its companion's seed has already written tokens.json
            # (and the files it exposes) and its server is already bound —
            # all resolve here, once, and the SAME env goes to `hyper setup`
            # and to the server process.
            env = compose_env(
                step,
                port=ports[step.name],
                secrets_values=resolutions[step.name].values,
                companion_tokens=companion_env(step, running),
            )
            if step.needs_database:
                logger.info(
                    "  creating tables{seed}...",
                    seed="" if no_seed or not step.seed_path else " + seeding",
                )
                output = run_setup(
                    step,
                    env,
                    fresh=fresh or needs_initial_setup(step),
                    seed=not no_seed,
                )
                credentials.extend(extract_credentials(output))
                logger.success("  database ready ({db})", db=step.database_name)
                # The seed may have just minted companion tokens; re-resolve so
                # a dependent started later reads the fresh values.
                env = compose_env(
                    step,
                    port=ports[step.name],
                    secrets_values=resolutions[step.name].values,
                    companion_tokens=companion_env(step, running),
                )
            # The deployment steps between the companions and this app (key
            # publication), each on ITS bindings only -- never on `env`.
            for prestart in step.prestart:
                logger.info("  prestart {name}...", name=prestart.name)
                run_prestart(step, prestart, prestart_env(step, prestart, running))
                logger.success("  prestart {name} done", name=prestart.name)
            logger.info("  starting on port {port}...", port=ports[step.name])
            running[step.name] = start_service(step, env, ports[step.name])
            logger.success("  {name} is serving", name=step.name)
            # The work the app does not do itself (a worker fleet, a
            # scheduler), started once the app is ready, on the same env.
            for spec in step.processes:
                logger.info("  starting {proc}...", proc=spec.name)
                processes.append(start_process(step, spec, env))
                logger.success(
                    "  {name}/{proc} is running", name=step.name, proc=spec.name
                )

        write_run_state(service, {n: live.port for n, live in running.items()})
        _report(service, running, credentials, resolutions)
        for live_process in processes:
            _out(f"  {live_process.label}  log: {live_process.log_path.resolve()}")
        supervise(running, processes)
    finally:
        for live_process in reversed(processes):
            logger.info("Stopping {label}...", label=live_process.label)
            stop_process(live_process)
        for step in reversed(order):
            live = running.get(step.name)
            if live is not None:
                logger.info("Stopping {name}...", name=step.name)
                stop_service(live)
        _state_path(service).unlink(missing_ok=True)
        logger.success("All processes stopped.")
    return 0


def needs_initial_setup(service: Service) -> bool:
    """True when this service has never been set up in this checkout.

    A first run drops so the tables match the current models; later runs keep
    the data unless the user asks for ``--fresh``.
    """
    return not service.runtime_dir.joinpath(".setup-done").exists()


def mark_setup_complete(service: Service) -> None:
    service.runtime_dir.mkdir(parents=True, exist_ok=True)
    service.runtime_dir.joinpath(".setup-done").write_text("", encoding="utf-8")


def _report(
    service: Service,
    running: dict[str, RunningService],
    credentials: list[str],
    resolutions: dict[str, SecretResolution],
) -> None:
    """Print every URL worth opening and every credential the seed produced."""
    _out()
    _out("=" * 66)
    _out(f"  {service.name} is running")
    _out("=" * 66)
    for name, live in running.items():
        mark_setup_complete(live.service)
        role = "main app" if name == service.name else "companion"
        _out()
        _out(f"  {name}  ({role})  {live.base_url}")
        for url in probe_urls(live):
            _out(f"      {(live.base_url + url.path).ljust(38)} {url.label}")
        _out(f"      log: {live.log_path.resolve()}")
    # Pinned demo credentials are reported directly rather than scraped: when
    # HYPER_SEED_PASSWORD is set (which this command always does), the seed
    # takes it silently and prints nothing, so scraping alone would leave the
    # user with a login they cannot guess.
    demo: dict[str, str] = {}
    for name in running:
        for var in DEMO_CREDENTIAL_VARS:
            value = resolutions[name].values.get(var, "")
            if value:
                demo[var] = value
    if demo:
        _out()
        _out("  Demo credentials (same for every seeded user):")
        for var, value in sorted(demo.items()):
            _out(f"      {var.removeprefix('HYPER_').ljust(16)} {value}")
        _out("      admin panel: user 'admin' + HYPER_ADMIN_PASSWORD above")
    if credentials:
        _out()
        _out("  Additional credentials printed by the seed:")
        for line in credentials:
            _out(f"      {line}")
    files = [str(r.env_file) for r in resolutions.values() if r.env_file is not None]
    if files:
        _out()
        _out("  Generated secrets persisted to:")
        for path in files:
            _out(f"      {path}")
    _out()
    _out("  Press Ctrl-C to stop everything.")
    _out("=" * 66)
    _out()


def supervise(
    running: dict[str, RunningService], processes: Sequence[RunningProcess] = ()
) -> None:
    """Block until a shutdown signal **or until any supervised process exits**.

    Watching the children (rather than sleeping on Ctrl-C alone) is what makes
    this a supervisor instead of a timer. It covers both directions of the same
    problem: a ``hyper service stop`` issued from another terminal, and a
    service that dies on its own at runtime. Either way the remaining processes
    are torn down by the caller's ``finally`` instead of being left orphaned
    behind a parent that is asleep with nothing left to supervise.

    SIGINT and SIGTERM are handled EXPLICITLY rather than relying on Python's
    default ``KeyboardInterrupt``: this process has imported the native
    extension (the build gate does), which installs its own signal handlers, so
    the default disposition is not ours to assume. Registering our own also
    means ``hyper service run`` answers SIGTERM — what systemd, ``docker stop``
    and CI timeouts actually send — and not only Ctrl-C.
    """
    stop = threading.Event()
    received: list[int] = []

    def _handle(signum: int, _frame) -> None:
        received.append(signum)
        stop.set()

    previous = {
        sig: signal.signal(sig, _handle) for sig in (signal.SIGINT, signal.SIGTERM)
    }
    try:
        while not stop.is_set():
            watched = [
                (name, live.process, live.log_path) for name, live in running.items()
            ]
            watched += [(p.label, p.process, p.log_path) for p in processes]
            for name, process, log_path in watched:
                if process.poll() is None:
                    continue
                _out()
                logger.warning(
                    "{name} exited (code {code}) — shutting the rest down.",
                    name=name,
                    code=process.returncode,
                )
                logger.info("  log: {path}", path=log_path.resolve())
                return
            # Short wait, not sleep: a signal ends it immediately instead of
            # after the remainder of a poll interval.
            stop.wait(0.5)
        _out()
        logger.info(
            "Received {sig} — shutting down.",
            sig=signal.Signals(received[0]).name if received else "shutdown",
        )
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def dispatch(args) -> int:
    """Route ``hyper service <verb>``. Unknown names fail loudly with the list."""
    verb = args.service_command
    try:
        if verb == "list":
            return cmd_list()
        if verb == "info":
            return cmd_info(args.name)
        if verb == "stop":
            return cmd_stop(args.name)
        if verb == "run":
            return cmd_run(
                args.name, port=args.port, no_seed=args.no_seed, fresh=args.fresh
            )
    except UnknownServiceError as exc:
        logger.error(str(exc))
        return 2
    except ServiceError as exc:
        logger.error(str(exc))
        return 1
    logger.error("Usage: hyper service {list|info|run|stop|install|uninstall} [name]")
    return 2


__all__ = [
    "ServiceError",
    "ProbedUrl",
    "RunningService",
    "SecretResolution",
    "cmd_info",
    "cmd_list",
    "cmd_run",
    "cmd_stop",
    "companion_env",
    "compose_env",
    "prestart_env",
    "run_prestart",
    "dispatch",
    "ensure_native_extension",
    "mark_setup_complete",
    "needs_initial_setup",
    "app_database_url",
    "derived_service_database_url",
    "service_database_url",
    "extract_credentials",
    "LOCAL_ENV_HEADER",
    "read_run_state",
    "resolve_secrets",
    "supervise",
    "write_run_state",
]
