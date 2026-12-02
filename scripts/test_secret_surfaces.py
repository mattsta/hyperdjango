"""What the operator surfaces are allowed to say about a secret.

Four defects, one subject: a signing key, and the places that write it, print
it or hint at it.

`hyper systemd install` had a fallback. With no key configured it wrote
``HYPER_SECRET_KEY=CHANGE-ME-IN-PRODUCTION`` into the 0600 EnvironmentFile and
said nothing about it, and the unit it belonged to started normally, because
the ``--prod`` guard asked only whether the key was empty and it was not. The
constant was a literal in ``hyperdjango/systemd.py`` — a published value — so
every session cookie, CSRF token, password-reset link and signed API key on
that deployment was forgeable by anybody who had read the repository. The
install printed "Installed ... (0600)" and looked like it had worked.

The fix is that the placeholder does not exist anywhere in the code: unit
generation refuses when the key cannot be resolved, names what to set, and
writes nothing — and what counts as "cannot be resolved" is
``conf.secret_key_refusal``, the ONE rule the boot validator, the ``--prod``
guard, ``hyper doctor`` and the unit generator all ask, so none of them can
call a key deployable that another refuses.

`hyper service install --dry-run` had the mirror-image problem. Which env vars
it redacts came from `secret_env_keys()`, which kept its own list; which ones
the install actually writes a credential into came from `resolve_secrets()`,
which kept another; and which ones the preview LISTS came from a third, inside
`unit_env_values`. The three disagreed. Five of the six settings in
`AUTO_RANDOM_SECRET_SETTINGS` were persisted and not redacted, so after a
single `hyper service run` or `install` the next `--dry-run` printed five real
signing keys in full — into a terminal, and from there into shell history, CI
logs and screenshots, which is precisely what the function's own docstring
said the redaction existed to prevent. The demo seed and admin passwords were
written by the install and not listed at all, on the one preview sold as
"everything install would write" and the only review step before a `sudo`.

All three now derive from `services_runner.persisted_secret_vars()`.

What the preview shows in a secret's place was itself a disclosure. A redacted
value rendered as `<redacted, N chars>`, and the length of a live signing key
is not something a review needs and is something a screenshot then carries. It
was also actively misleading: with nothing persisted, the dry run substitutes
the 22-character sentinel `<generated at install>`, which the redaction then
reported as `<redacted, 22 chars>` — so "no key exists yet" and "a dangerously
short key is configured" printed identically on the one variable where the
difference decides whether the deployment is forgeable.

The doctor had the same disclosure in a different shape. Its
`database/db_connect` FAIL result printed the first 40 characters of the DSN
as a hint — which, for `postgresql://user:password@host/db`, is the password —
and reported the driver's failure message, which quotes the whole connection
string back. That check FAILs precisely when the database is unreachable,
which is when the output gets pasted into a ticket or captured as a CI
artifact, and `hyper doctor --json` writes it to a file. Every surface that
prints a URL now goes through `hyperdjango.urlsafe`.

These checks prove: the refusal happens and is named; no file is written when
it does; the rule grades strength and not merely emptiness on all four
surfaces; the repository no longer contains the placeholder; and for every
registered service, what the install persists and what the preview redacts and
lists are the same set — with the actual persisted VALUES absent from the
rendered preview; and that neither the terminal nor the JSON rendering of a
failing `db_connect` check contains the DSN password.

# hyper-test: unit
"""

# hyper-test-scans: scratch

from __future__ import annotations

import contextlib
import io
import os
import pathlib
import subprocess
import tempfile
from collections.abc import Callable

from hyperdjango.app import HyperApp
from hyperdjango.conf import (
    SECRET_KEY_MIN_LENGTH,
    SettingsError,
    secret_key_refusal,
)
from hyperdjango.doctor import run_doctor
from hyperdjango.doctor._checks_database import check_db_connect
from hyperdjango.doctor._output import render_json, render_terminal
from hyperdjango.doctor._registry import (
    CategorySummary,
    CheckStatus,
    DoctorContext,
    DoctorReport,
)
from hyperdjango.services_registry import SERVICES, get_service
from hyperdjango.services_runner import (
    DEMO_CREDENTIAL_VARS,
    persisted_secret_vars,
)
from hyperdjango.services_systemd import (
    GENERATED_AT_INSTALL,
    READ_FROM_COMPANION,
    SECRET_KEY_VAR,
    UnitPlan,
    no_database_gate,
    redact,
    secret_env_keys,
    unit_env_values,
)
from hyperdjango.systemd import UnitRefused, app_env_values, systemd_install
from hyperdjango.testkit import check, finish, override_setting, run_main
from hyperdjango.urlsafe import (
    REDACTED,
    REDACTED_URL,
    redact_url_password,
    redact_urls_in_text,
)

REPO = pathlib.Path(__file__).resolve().parents[1]

#: A key long enough to satisfy the rule, so a check that is about something
#: else is never answered by the key being short.
GOOD_KEY = "p" * (SECRET_KEY_MIN_LENGTH + 11)

#: The value the generator used to write when nothing was configured. It is a
#: test fixture now and must exist nowhere else.
RETIRED_PLACEHOLDER = "CHANGE-ME-IN-PRODUCTION"

#: A password no other part of a DSN can be confused with, so "is it in the
#: output" is a question with one answer. Short on purpose: the defect this
#: guards against truncated the DSN at 40 characters, and a password long
#: enough to be cut in half by that truncation would let the leak pass a
#: substring test it should fail.
DB_PASSWORD = "Sup3rS3cret"

#: Port 1 is never a PostgreSQL; the connection fails fast and locally.
UNREACHABLE_DSN = f"postgresql://svcuser:{DB_PASSWORD}@127.0.0.1:1/prod"


class _InstallArgs:
    """The argparse.Namespace shape ``systemd_install`` reads."""

    def __init__(self, name: str) -> None:
        self.name = name
        self.user = "deploy"
        self.host = "0.0.0.0"
        self.port = 8000
        self.app = "app:app"
        self.enable = False


# ── The generator refuses, by name, and writes nothing ───────────────────────


def test_unit_generation_refuses_when_no_key_is_configured() -> None:
    raised: UnitRefused | None = None
    with override_setting("SECRET_KEY", ""):
        try:
            app_env_values()
        except UnitRefused as exc:
            raised = exc
    check("no configured key refuses to render an EnvironmentFile", raised is not None)
    if raised is None:
        return
    message = str(raised)
    check("the refusal names SECRET_KEY", "SECRET_KEY" in message, message)
    check(
        "and names the variable to set",
        "HYPER_SECRET_KEY" in message,
        message,
    )
    check(
        "and says nothing was written",
        "nothing was written" in message,
        message,
    )


def test_unit_generation_refuses_a_key_too_short_to_sign_with() -> None:
    raised: UnitRefused | None = None
    with override_setting("SECRET_KEY", RETIRED_PLACEHOLDER):
        try:
            app_env_values()
        except UnitRefused as exc:
            raised = exc
    check(
        "a 23-character key is refused, not written",
        raised is not None,
        "rendered without complaint",
    )
    if raised is None:
        return
    check(
        "and the refusal says how short it is",
        "23 characters" in str(raised),
        str(raised),
    )


def test_a_configured_key_still_renders() -> None:
    with override_setting("SECRET_KEY", GOOD_KEY):
        values = app_env_values()
    check(
        "a real key renders the file the framework reads",
        values.get("HYPER_SECRET_KEY") == GOOD_KEY,
        str(sorted(values)),
    )


def test_a_refused_install_leaves_no_files_behind() -> None:
    """The whole point of refusing: nothing on disk to install by hand later.

    ``systemd_install`` off Linux writes the unit and the secrets file into the
    working directory for inspection. A refusal must happen before any of that,
    so an operator cannot end up with a placeholder-bearing pair of files the
    command told them to `sudo cp` into place.
    """
    previous = pathlib.Path.cwd()
    raised: UnitRefused | None = None
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = pathlib.Path(tmp)
        os.chdir(tmp_dir)
        try:
            with override_setting("SECRET_KEY", ""):
                try:
                    systemd_install(_InstallArgs("nofiles-probe"))
                except UnitRefused as exc:
                    raised = exc
            written = sorted(p.name for p in tmp_dir.iterdir())
        finally:
            os.chdir(previous)
    check("the install refuses", raised is not None)
    check("and wrote no file at all", written == [], f"wrote {written}")


# ── The rule is one rule, and it grades strength ─────────────────────────────


def test_the_rule_refuses_more_than_emptiness() -> None:
    check("an empty key is refused", secret_key_refusal("") == "not set")
    short = secret_key_refusal("x" * (SECRET_KEY_MIN_LENGTH - 1))
    check(
        "a key one character under the floor is refused",
        short is not None and str(SECRET_KEY_MIN_LENGTH) in short,
        str(short),
    )
    check(
        "a key at the floor is accepted",
        secret_key_refusal("x" * SECRET_KEY_MIN_LENGTH) is None,
    )


def test_the_prod_guard_asks_the_same_rule() -> None:
    """``--prod`` used to test emptiness, so a short constant started a server."""
    app = HyperApp()
    app.secret_key = RETIRED_PLACEHOLDER
    raised: SettingsError | None = None
    with override_setting("SECRET_KEY", RETIRED_PLACEHOLDER):
        try:
            app._validate_production_config(prod=True)
        except SettingsError as exc:
            raised = exc
    check(
        "prod=True refuses a key too short to sign with",
        raised is not None,
        "started anyway",
    )
    if raised is not None:
        check(
            "and names SECRET_KEY for the caller, not only in prose",
            raised.settings == ("SECRET_KEY",),
            str(raised.settings),
        )

    app.secret_key = GOOD_KEY
    accepted = True
    with override_setting("SECRET_KEY", GOOD_KEY):
        try:
            app._validate_production_config(prod=True)
        except SettingsError as exc:
            accepted = False
            check("a real key is not refused", False, str(exc))
    check("prod=True accepts a real key", accepted)


def test_the_boot_validator_asks_the_same_rule() -> None:
    app = HyperApp()
    raised: SettingsError | None = None
    with (
        override_setting("DEBUG", False),
        override_setting("SECRET_KEY", GOOD_KEY[:20]),
    ):
        try:
            app._validate_settings()
        except SettingsError as exc:
            raised = exc
    check(
        "a DEBUG-off boot refuses a 20-character key",
        raised is not None and "SECRET_KEY" in str(raised),
        str(raised) if raised else "booted",
    )


def test_the_doctor_asks_the_same_rule() -> None:
    """The tool whose job is to find this before a deploy must not disagree."""
    with (
        override_setting("DEBUG", False),
        override_setting("SECRET_KEY", RETIRED_PLACEHOLDER),
    ):
        result = _secret_key_check()
    check("the security category has a secret_key check", result is not None)
    if result is None:
        return
    check(
        "a key the boot refuses is a doctor FAIL, not a WARN",
        result.status is CheckStatus.FAIL,
        f"{result.status} — {result.message}",
    )
    check(
        "and it says the server will refuse to start",
        "refuse to start" in result.message,
        result.message,
    )


def _secret_key_check() -> object:
    report = run_doctor(output_format="json", category_filter="security")
    for category in report.categories:
        for result in category.checks:
            if result.name == "secret_key":
                return result
    return None


# ── The placeholder exists nowhere ───────────────────────────────────────────


def test_the_published_placeholder_is_gone_from_the_shipped_code() -> None:
    """A constant that signs production traffic must not be greppable.

    Scans the shipped package and the docs an operator copies from. Shipped
    means git-tracked: the working tree also holds ignored scratch — audit
    notes that quote the retired key as the evidence for retiring it — and
    those go nowhere an operator can copy from. This file carries the string
    as a fixture and lives outside the scanned roots.
    """
    tracked = subprocess.run(
        ["git", "ls-files", "-z", "--", "hyperdjango", "docs", "services"],
        cwd=REPO,
        capture_output=True,
        text=True,
        check=True,
    )
    offenders: list[str] = []
    for rel in tracked.stdout.split("\0"):
        if not rel.endswith((".py", ".md")):
            continue
        path = REPO / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except OSError, UnicodeDecodeError:
            continue
        if RETIRED_PLACEHOLDER in text:
            offenders.append(rel)
    check(
        "no shipped file carries the placeholder signing key",
        offenders == [],
        f"found in {offenders}",
    )


# ── The preview redacts and lists exactly what the install writes ────────────


def test_every_persisted_secret_is_redacted_for_every_service() -> None:
    """The guarded set and the written set are the same set, by construction."""
    unguarded: list[str] = []
    for name in sorted(SERVICES):
        service = get_service(name)
        guarded = secret_env_keys(service)
        for secret in persisted_secret_vars(service):
            if secret.env_var not in guarded:
                unguarded.append(f"{name}:{secret.env_var}")
    check(
        "no service persists a secret the preview would print",
        unguarded == [],
        f"{len(unguarded)} unguarded: {unguarded[:8]}",
    )


def test_the_preview_lists_every_var_the_install_writes() -> None:
    """A seeded service writes the demo credentials; the preview omitted them."""
    seeded = [s for s in SERVICES.values() if s.seed_path is not None]
    check("the registry has a seeded service to judge", seeded != [])
    if not seeded:
        return
    service = seeded[0]
    ports = {n: s.port for n, s in SERVICES.items()}
    preview = unit_env_values(
        service, port=service.port, host="127.0.0.1", ports=ports, persist=False
    )
    missing = [
        secret.env_var
        for secret in persisted_secret_vars(service)
        if secret.env_var not in preview
    ]
    check(
        f"{service.name}: --dry-run lists every var the install writes",
        missing == [],
        f"omitted {missing}",
    )
    check(
        "including the seed and admin credentials the seed pins",
        all(var in preview for var in DEMO_CREDENTIAL_VARS),
        sorted(preview),
    )


def test_a_persisted_value_never_reaches_the_rendered_preview() -> None:
    """The end-to-end property, on the values themselves.

    Stands in a persisted env file for a service — the state a checkout is in
    after one `hyper service run` — and asserts that none of the values it
    holds appears anywhere in the text the preview prints. Asserting on the
    VALUES is the point: a guarded-set comparison passes if both lists are
    wrong in the same way.
    """
    service = get_service("bookstore_api")
    ports = {n: s.port for n, s in SERVICES.items()}
    persisted = {
        secret.env_var: f"PERSISTED-{secret.env_var}-{'z' * 40}"
        for secret in persisted_secret_vars(service)
    }
    preview = unit_env_values(
        service, port=service.port, host="127.0.0.1", ports=ports, persist=False
    )
    preview.update(persisted)
    plan = UnitPlan(
        service=service,
        unit_name="probe.service",
        unit_path=pathlib.Path("/dev/null"),
        env_path=pathlib.Path("/dev/null"),
        port=service.port,
        requires=(),
        part_of=(),
        postgres=no_database_gate(),
        content="",
        env_values=preview,
        env_content="",
        secret_keys=secret_env_keys(service),
    )
    rendered = plan.env_preview
    leaked = [var for var, value in persisted.items() if value in rendered]
    check(
        "no persisted secret value appears in the rendered preview",
        leaked == [],
        f"{len(leaked)} leaked: {leaked}",
    )
    check(
        "and every one of them is named, so the preview is still a review",
        all(var in rendered for var in persisted),
        rendered,
    )


# ── A redaction discloses nothing, including a length ────────────────────────


def test_redaction_never_reveals_how_long_the_secret_is() -> None:
    keys = frozenset({SECRET_KEY_VAR})
    shown = {
        length: redact(SECRET_KEY_VAR, "k" * length, keys)
        for length in (1, 12, 43, 200)
    }
    check(
        "every length redacts to the same text",
        len(set(shown.values())) == 1,
        str(shown),
    )
    only = next(iter(set(shown.values())))
    check(
        "and that text carries no digits to read a length out of",
        not any(ch.isdigit() for ch in only),
        only,
    )


def test_an_unset_secret_is_distinguishable_from_a_short_one() -> None:
    """The placeholder says what it is; a real key says nothing about itself."""
    keys = frozenset({SECRET_KEY_VAR})
    placeholder = redact(SECRET_KEY_VAR, GENERATED_AT_INSTALL, keys)
    real = redact(SECRET_KEY_VAR, "k" * len(GENERATED_AT_INSTALL), keys)
    check(
        "an unminted secret renders as the placeholder itself",
        placeholder == GENERATED_AT_INSTALL,
        placeholder,
    )
    check(
        "a real key of the same length renders differently",
        placeholder != real,
        f"{placeholder!r} vs {real!r}",
    )
    companion = redact(
        "HYPERSECRET_TOKEN", READ_FROM_COMPANION, frozenset({"HYPERSECRET_TOKEN"})
    )
    check(
        "a companion token placeholder survives too",
        companion == READ_FROM_COMPANION,
        companion,
    )


def test_a_fresh_checkout_preview_shows_the_placeholder_for_the_signing_key() -> None:
    """End to end on the shape an operator actually reads first."""
    service = get_service("benchmark_app")
    ports = {n: s.port for n, s in SERVICES.items()}
    values = unit_env_values(
        service, port=service.port, host="127.0.0.1", ports=ports, persist=False
    )
    values[SECRET_KEY_VAR] = GENERATED_AT_INSTALL
    plan = UnitPlan(
        service=service,
        unit_name="probe.service",
        unit_path=pathlib.Path("/dev/null"),
        env_path=pathlib.Path("/dev/null"),
        port=service.port,
        requires=(),
        part_of=(),
        postgres=no_database_gate(),
        content="",
        env_values=values,
        env_content="",
        secret_keys=secret_env_keys(service),
    )
    line = next(
        ln
        for ln in plan.env_preview.splitlines()
        if ln.startswith(f"{SECRET_KEY_VAR}=")
    )
    check(
        "the key nothing has minted yet says so",
        line == f"{SECRET_KEY_VAR}={GENERATED_AT_INSTALL}",
        line,
    )


# ── A DSN that reaches an operator has no password in it ─────────────────────


def test_the_url_redactor_keeps_everything_actionable_and_nothing_secret() -> None:
    masked = redact_url_password(UNREACHABLE_DSN)
    check("the password is gone", DB_PASSWORD not in masked, masked)
    check("the replacement is the platform's one spelling", REDACTED in masked, masked)
    for part in ("postgresql://", "svcuser", "127.0.0.1", ":1", "/prod"):
        check(
            f"{part!r} survives, because it is what to act on", part in masked, masked
        )
    passwordless = "postgresql://svcuser@db.internal:5432/prod"
    check(
        "a URL with no password is returned unchanged",
        redact_url_password(passwordless) == passwordless,
        redact_url_password(passwordless),
    )
    check(
        "a URL too malformed to parse is withheld, not passed through",
        redact_url_password("postgresql://[::1") == REDACTED_URL,
        redact_url_password("postgresql://[::1"),
    )


def test_the_text_redactor_finds_a_dsn_quoted_inside_a_sentence() -> None:
    """The driver quotes the connection string back in its failure message."""
    message = (
        f"Failed to connect to database: {UNREACHABLE_DSN} "
        "(err=ConnectionTimedOut, after 9 attempt(s))"
    )
    masked = redact_urls_in_text(message)
    check("the quoted password is gone", DB_PASSWORD not in masked, masked)
    check("the rest of the sentence survives", "ConnectionTimedOut" in masked, masked)
    check("and so does the host it could not reach", "127.0.0.1:1" in masked, masked)


def test_a_failing_db_connect_check_leaks_no_password_anywhere() -> None:
    """Drives the real check against an unreachable DSN and reads both outputs.

    Both renderings are judged, not just the hint: `--json` writes the message
    to a file and the terminal prints it, and the driver's own message quotes
    the DSN it was handed.
    """
    ctx = DoctorContext(database_url=UNREACHABLE_DSN)
    results = check_db_connect(ctx)
    check("the check reports a failure to connect", results != [])
    if not results:
        return
    result = results[0]
    check(
        "it is a FAIL, so this is the path an operator actually meets",
        result.status is CheckStatus.FAIL,
        f"{result.status} — {result.message}",
    )
    check(
        "the hint carries no password",
        DB_PASSWORD not in result.hint,
        result.hint,
    )
    check(
        "and the hint still names the database to check",
        "/prod" in result.hint,
        result.hint,
    )
    check(
        "the message carries no password either",
        DB_PASSWORD not in result.message,
        result.message,
    )


def test_neither_doctor_rendering_contains_the_password() -> None:
    """Both renderings of a real failing check, not of a hoped-for one.

    The report is assembled from the result the check actually produced
    against the unreachable DSN, rather than from a whole ``run_doctor`` pass:
    a run resolves its own DATABASE_URL, so a run that connected to something
    else would render a PASS and this would assert nothing at all.
    """
    results = check_db_connect(DoctorContext(database_url=UNREACHABLE_DSN))
    check(
        "there is a failing check to render",
        results != [] and results[0].status is CheckStatus.FAIL,
        str(results),
    )
    if not results or results[0].status is not CheckStatus.FAIL:
        return
    report = DoctorReport(
        categories=[
            CategorySummary(
                name="database",
                display_name="Database",
                checks=list(results),
                failed=1,
            )
        ],
        total_failed=1,
    )
    rendered_json = _captured(render_json, report)
    rendered_terminal = _captured(render_terminal, report)
    check(
        "the --json output an operator files carries no password",
        DB_PASSWORD not in rendered_json,
        [ln for ln in rendered_json.splitlines() if "onnect" in ln][:2],
    )
    check(
        "nor does the terminal output they paste into a ticket",
        DB_PASSWORD not in rendered_terminal,
        [ln for ln in rendered_terminal.splitlines() if "onnect" in ln][:2],
    )
    check(
        "and both still say which database could not be reached",
        "/prod" in rendered_json and "/prod" in rendered_terminal,
        rendered_terminal,
    )


def _captured(render: Callable[[DoctorReport], None], report: DoctorReport) -> str:
    """What a renderer writes to stdout — the bytes an operator actually gets."""
    buffer = io.StringIO()
    with contextlib.redirect_stdout(buffer):
        render(report)
    return buffer.getvalue()


def main() -> bool:
    for name, fn in sorted(globals().items()):
        if name.startswith("test_") and callable(fn):
            fn()
    return finish()


if __name__ == "__main__":
    run_main(main)
