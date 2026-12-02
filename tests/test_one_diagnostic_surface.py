"""Gate: ``hyper doctor`` is the one diagnostic surface.

What was wrong. ``manage.py hypercheck`` stood beside ``hyper doctor`` as a
second "is HyperDjango working" command. It checked nothing: it printed
constants (``[OK] pg.zig database`` whatever the database was doing) and
``dhi version: <class ...BaseModel>``.

What this holds. The Django management commands the platform ships are the
ones named below, each with what it is for, and none is a diagnostic (a name
that says check, diag, doctor or health): a check is a ``@doctor_check``,
reported by ``hyper doctor`` (``hyperdjango.doctor``).
"""

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))

from _treescan import shipped  # noqa: E402

#: Every shipped Django management command, and what it does.
MANAGEMENT_COMMANDS: dict[str, str] = {
    "hyperdjango/management/commands/hyperbench.py": "benchmarks validation "
    "against Django forms",
    "hyperdjango/serving/management/commands/dbpool.py": "the connection pool's "
    "live counters (--json, --watch)",
    "hyperdjango/serving/management/commands/poolui.py": "the pool's live web "
    "dashboard",
    "hyperdjango/serving/management/commands/runziserver.py": "serves the Django "
    "project on the native server",
}

#: Words a diagnostic command's name carries.
DIAGNOSTIC_WORDS = ("check", "diag", "doctor", "health")


def _shipped() -> set[str]:
    return {
        rel
        for path in shipped(ROOT / "hyperdjango", "*.py")
        if "/management/commands/" in (rel := path.relative_to(ROOT).as_posix())
        and path.name != "__init__.py"
    }


def test_the_management_commands_are_the_declared_ones() -> None:
    shipped = _shipped()
    assert shipped == set(MANAGEMENT_COMMANDS), (
        f"undeclared: {sorted(shipped - set(MANAGEMENT_COMMANDS))}; "
        f"gone: {sorted(set(MANAGEMENT_COMMANDS) - shipped)}"
    )


def test_no_management_command_is_a_second_doctor() -> None:
    offenders = [
        rel
        for rel in _shipped()
        if any(word in Path(rel).stem for word in DIAGNOSTIC_WORDS)
    ]
    assert not offenders, (
        "a check is a @doctor_check that hyper doctor reports, not a "
        "management command: " + ", ".join(offenders)
    )
