"""Doctor checks: File System — the directories this deployment is configured with.

Every check here used to join a literal name onto ``Path.cwd()``, which is the
application's layout only when the doctor happens to be run from the source
tree. Run from /etc, or from a systemd ``WorkingDirectory`` that is not the
checkout, it answered about a directory the application never reads: SKIP on a
static root that exists elsewhere, and — in the framework checkout, where
`templates/` exists and holds no application templates — "PASS templates/ found
(0 .html files)", a green line about nothing.

So each check resolves its path from the setting that names it where one exists
(``STATIC_ROOT``, ``STATICFILES_DIRS``) and otherwise from the default the
component itself declares, relative to the working directory; and every verdict
names the absolute path it inspected, so a reader can see at once when it is
the wrong one. A directory that exists and holds nothing is not evidence of a
configured setup, and says SKIP rather than PASS.
"""

import os
from dataclasses import dataclass, fields
from pathlib import Path

from hyperdjango.conf import get_setting
from hyperdjango.digits import ascii_digits
from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.migrations import MigrationFileManager
from hyperdjango.templating import TemplateEngine

#: How a migration file is named on disk, by either producer: the file manager
#: writes SQL, `makemigrations` writes Python, and both number them.
MIGRATION_SUFFIXES = (".sql", ".py")


@dataclass(frozen=True, slots=True)
class InspectedDir:
    """One directory a check looked at, and what named it."""

    path: Path
    source: str

    def __str__(self) -> str:
        return f"{self.path} (from {self.source})"


def _declared_default(cls: type, name: str, fallback: str) -> str:
    """The default a component declares for one of its own directories.

    Read off the dataclass field rather than restated here, so the doctor
    inspects the directory the component would actually use. A slotted
    dataclass keeps that default on the field rather than as a class
    attribute, which is why this goes through ``fields``.
    """
    for field in fields(cls):
        if field.name == name and isinstance(field.default, str):
            return field.default
    return fallback


def _template_dir() -> InspectedDir:
    """Where a template engine in this working directory would read from."""
    declared = _declared_default(TemplateEngine, "template_dir", "templates")
    return InspectedDir(
        path=(Path.cwd() / declared).resolve(), source="TemplateEngine default"
    )


def _migrations_dir() -> InspectedDir:
    """Where the migration file manager in this working directory would write."""
    return InspectedDir(
        path=(Path.cwd() / MigrationFileManager().dir).resolve(),
        source="MigrationFileManager default",
    )


def _static_dirs() -> list[InspectedDir]:
    """Every static directory this deployment's settings name.

    ``STATIC_ROOT`` is where collectstatic writes and where a production server
    serves from; ``STATICFILES_DIRS`` are the sources it collects from. With
    neither set, the conventional `static/` beside the working directory is
    what a development server would find.
    """
    found: list[InspectedDir] = []
    root = str(get_setting("STATIC_ROOT") or "")
    if root:
        found.append(InspectedDir(path=Path(root).resolve(), source="STATIC_ROOT"))
    for entry in get_setting("STATICFILES_DIRS") or []:
        found.append(
            InspectedDir(path=Path(str(entry)).resolve(), source="STATICFILES_DIRS")
        )
    if not found:
        found.append(
            InspectedDir(
                path=(Path.cwd() / "static").resolve(), source="working directory"
            )
        )
    return found


@doctor_check("filesystem", "template_dir", order=10)
def check_template_dir(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the template directory exists here and holds templates. SKIP when
    there is none."""
    inspected = _template_dir()
    if not inspected.path.is_dir():
        return [
            CheckResult(
                name="template_dir",
                category="filesystem",
                status=CheckStatus.SKIP,
                message="No template directory here",
                detail=f"looked in {inspected}",
            )
        ]
    count = sum(1 for _ in inspected.path.rglob("*.html"))
    if not count:
        return [
            CheckResult(
                name="template_dir",
                category="filesystem",
                status=CheckStatus.SKIP,
                message="Template directory holds no templates",
                detail=f"looked in {inspected}",
            )
        ]
    return [
        CheckResult(
            name="template_dir",
            category="filesystem",
            status=CheckStatus.PASS,
            message=f"{count} template(s) found",
            detail=str(inspected),
        )
    ]


@doctor_check("filesystem", "static_dir", order=20)
def check_static_dir(ctx: DoctorContext) -> list[CheckResult]:
    """Whether each static directory exists. WARN for one a setting names that is
    not there; SKIP when the conventional one is simply absent."""
    results: list[CheckResult] = []
    for inspected in _static_dirs():
        if inspected.path.is_dir():
            results.append(
                CheckResult(
                    name="static_dir",
                    category="filesystem",
                    status=CheckStatus.PASS,
                    message=f"Static directory found ({inspected.source})",
                    detail=str(inspected.path),
                )
            )
            continue
        configured = inspected.source != "working directory"
        results.append(
            CheckResult(
                name="static_dir",
                category="filesystem",
                # A path the settings NAME and the filesystem does not have is a
                # misconfiguration; a missing conventional directory is just an
                # application that serves no static files.
                status=CheckStatus.WARN if configured else CheckStatus.SKIP,
                message=(
                    f"{inspected.source} names a directory that does not exist"
                    if configured
                    else "No static directory here"
                ),
                detail=str(inspected.path),
                hint=(
                    "Create it, run `hyper collectstatic`, or correct the setting"
                    if configured
                    else ""
                ),
            )
        )
    return results


@doctor_check("filesystem", "bytecode_cache", order=30)
def check_bytecode_cache(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the template bytecode cache directory is writable. WARN when it
    exists and is not: every process recompiles its templates."""
    cache_dir = _template_dir().path / "__pycache__" / "hztc"
    if not cache_dir.exists():
        return [
            CheckResult(
                name="bytecode_cache",
                category="filesystem",
                status=CheckStatus.SKIP,
                message="No bytecode cache directory (created on first render)",
                detail=f"would be {cache_dir}",
            )
        ]
    count = sum(1 for _ in cache_dir.glob("*.hztc"))
    if os.access(cache_dir, os.W_OK):
        return [
            CheckResult(
                name="bytecode_cache",
                category="filesystem",
                status=CheckStatus.PASS,
                message=f"Bytecode cache writable ({count} cached templates)",
                detail=str(cache_dir),
            )
        ]
    return [
        CheckResult(
            name="bytecode_cache",
            category="filesystem",
            status=CheckStatus.WARN,
            message="Bytecode cache not writable",
            detail=str(cache_dir),
            hint=f"Fix permissions: chmod 755 {cache_dir}",
        )
    ]


@doctor_check("filesystem", "migrations_dir", order=40)
def check_migrations_dir(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the migrations directory exists here and holds migrations. SKIP
    when there is none."""
    inspected = _migrations_dir()
    if not inspected.path.is_dir():
        return [
            CheckResult(
                name="migrations_dir",
                category="filesystem",
                status=CheckStatus.SKIP,
                message="No migrations directory here",
                detail=f"looked in {inspected}",
            )
        ]
    count = sum(
        1
        for f in inspected.path.iterdir()
        if f.suffix in MIGRATION_SUFFIXES and ascii_digits(f.name[:1])
    )
    if not count:
        return [
            CheckResult(
                name="migrations_dir",
                category="filesystem",
                status=CheckStatus.SKIP,
                message="Migrations directory holds no migrations",
                detail=f"looked in {inspected}",
            )
        ]
    return [
        CheckResult(
            name="migrations_dir",
            category="filesystem",
            status=CheckStatus.PASS,
            message=f"{count} migration file(s) found",
            detail=str(inspected),
        )
    ]
