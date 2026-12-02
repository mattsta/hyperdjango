"""Doctor checks: Python Environment."""

import importlib.util
import sys

from hyperdjango.doctor._registry import (
    CheckResult,
    CheckStatus,
    DoctorContext,
    doctor_check,
)
from hyperdjango.freethreading import gil_enabled, gil_report, third_party_extensions


@doctor_check("python", "python_version", order=10)
def check_python_version(ctx: DoctorContext) -> list[CheckResult]:
    """The interpreter's version. FAIL below 3.15: the platform requires CPython
    3.15 (free-threaded)."""
    v = sys.version_info
    version_str = f"{v.major}.{v.minor}.{v.micro}"
    if v >= (3, 15):
        return [
            CheckResult(
                name="python_version",
                category="python",
                status=CheckStatus.PASS,
                message=f"Python {version_str}",
            )
        ]
    return [
        CheckResult(
            name="python_version",
            category="python",
            status=CheckStatus.FAIL,
            message=f"Python {version_str} — requires 3.15+",
            hint="Pin 3.15t in .python-version and run `uv sync`",
        )
    ]


@doctor_check("python", "free_threaded", order=20)
def check_free_threaded(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the GIL is disabled in this process (with --app, after loading the
    application). FAIL when it is enabled: every thread serializes -- a C
    extension that does not declare free-threading support re-enables it."""
    # With --app the application and everything it imports are loaded, so this
    # is the serving process's state: a C extension that does not declare
    # free-threading support re-enables the GIL for every thread, silently.
    loaded = "after loading the application" if ctx.app is not None else "at startup"
    if not gil_enabled():
        return [
            CheckResult(
                name="free_threaded",
                category="python",
                status=CheckStatus.PASS,
                message=f"Free-threaded: the GIL is disabled {loaded}",
                detail="third-party C extensions loaded: "
                + (", ".join(third_party_extensions()) or "none"),
            )
        ]
    return [
        CheckResult(
            name="free_threaded",
            category="python",
            status=CheckStatus.FAIL,
            message=f"The GIL is enabled {loaded} — every thread serializes",
            detail=gil_report(),
            hint="Run on the 3.15t free-threaded build, and keep C extensions "
            "that do not declare free-threading support out of the serving process",
        )
    ]


@doctor_check("python", "jit", order=25)
def check_jit(ctx: DoctorContext) -> list[CheckResult]:
    """Whether CPython's experimental JIT is built in and on in this process.

    The JIT has not been measured on this platform's free-threaded build (the
    pinned interpreter does not include it), so a process running with it on
    is running a configuration nobody has measured — said, not refused."""
    jit = sys._jit  # noqa: SLF001 — CPython's one reading of the JIT's state
    if jit.is_enabled():
        return [
            CheckResult(
                name="jit",
                category="python",
                status=CheckStatus.WARN,
                message="The experimental JIT is on in this process — not "
                "measured on this platform's free-threaded build",
                hint="Unset PYTHON_JIT unless a measurement of this workload "
                "with and without it says otherwise",
            )
        ]
    built = (
        "built in, off in this process"
        if jit.is_available()
        else "not built into this interpreter (PYTHON_JIT has no effect)"
    )
    return [
        CheckResult(
            name="jit",
            category="python",
            status=CheckStatus.PASS,
            message=f"The experimental JIT is {built}",
        )
    ]


@doctor_check("python", "required_packages", order=30)
def check_required_packages(ctx: DoctorContext) -> list[CheckResult]:
    """Whether the packages the platform cannot run without are importable
    (argon2 for password hashing). FAIL naming what is missing."""
    required = ["argon2"]
    missing: list[str] = []
    for pkg in required:
        if importlib.util.find_spec(pkg) is None:
            missing.append(pkg)

    if not missing:
        return [
            CheckResult(
                name="required_packages",
                category="python",
                status=CheckStatus.PASS,
                message=f"Required packages: {', '.join(required)}",
            )
        ]
    return [
        CheckResult(
            name="required_packages",
            category="python",
            status=CheckStatus.FAIL,
            message=f"Missing: {', '.join(missing)}",
            hint=f"Install: uv add {' '.join(missing)}",
        )
    ]


@doctor_check("python", "optional_packages", order=40)
def check_optional_packages(ctx: DoctorContext) -> list[CheckResult]:
    """Which optional integrations are importable (Django ORM bridge, Jinja2).
    Informational: always PASS."""
    optional = {"django": "Django ORM bridge", "jinja2": "Jinja2 templates"}
    found: list[str] = []
    for pkg, desc in optional.items():
        if importlib.util.find_spec(pkg) is not None:
            found.append(pkg)

    return [
        CheckResult(
            name="optional_packages",
            category="python",
            status=CheckStatus.PASS,
            message=f"Optional: {', '.join(found)}"
            if found
            else "No optional packages",
        )
    ]
