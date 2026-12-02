"""Validation gate: framework modules log through the platform logger.

The platform ships its own logging package and installs a stdlib bridge at
import time, so a ``logging.getLogger`` line is not invisible — it reaches the
same sinks. The problem the bridge does not solve is that the SOURCE then
carries two conventions, and they are not interchangeable:

    logger.info("replica %s recovered", alias)     # stdlib: %-style
    logger.info("replica {alias} recovered", alias=alias)   # platform: braces

The platform logger formats with ``message.format(*args, **kwargs)``. Hand it a
``%``-style message and the placeholders are emitted verbatim and every argument
is silently dropped; hand the stdlib a brace-style message with keyword
arguments and it raises ``TypeError`` at the call. This has already cost the
platform a real regression: a shared helper written for one convention was
called by a module that had just switched to the other, and a failing signal
receiver logged the literal string ``signal %r receiver %r raised %s`` with the
receiver, the exception and the traceback all discarded — which is the entire
record that a receiver failed.

So an author must know which logger a file holds before writing a line in it,
and guessing wrong is silent data loss. One convention removes the question.

This gate is a ratchet: a NEW ``logging.getLogger`` in ``hyperdjango/`` fails
it, and the modules that still hold one are named below with the reason. The
list has shrunk to the one entry that is structural and permanent, and an entry
added to it needs a reason of that kind — a module that CANNOT take the
platform logger, never one that has simply not been converted yet.

The stdlib logging API is of course still used inside the logging package
itself — that is what the bridge is made of — and by the module-level constants
in ``conf.py``, which the logging package imports and therefore cannot import
back.
"""

import re
import sys
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import shipped  # noqa: E402

_PACKAGE = Path(__file__).resolve().parent.parent / "hyperdjango"

# A call that makes a stdlib logger. Matches `logging.getLogger(`,
# `_stdlib_logging.getLogger(` and any other alias of the stdlib module.
_GET_LOGGER = re.compile(r"\b[A-Za-z_][A-Za-z0-9_]*\.getLogger\s*\(")

# Directories that ARE the bridge, or are imported by it. Nothing inside them
# can route through the platform logger, because the platform logger is what
# they build or what they are a dependency of.
_BRIDGE = ("logging/",)

# Modules still holding a stdlib logger, and why. A new entry needs a reason of
# the same kind — a module that CANNOT take the platform logger, not one that
# has simply not been converted yet.
_ALLOWED = {
    # Structural: hyperdjango/logging/__init__.py imports get_setting from
    # here, so importing the platform logger here is an import cycle. This
    # module's own logging is the one place the stdlib call is permanent.
    "conf.py": "imported by the logging package; taking its logger is a cycle",
}


def _sources() -> list[Path]:
    return sorted(p for p in shipped(_PACKAGE, "*.py"))


def _relative(path: Path) -> str:
    return str(path.relative_to(_PACKAGE))


def _offenders() -> list[tuple[str, int, str]]:
    found: list[tuple[str, int, str]] = []
    for path in _sources():
        relative = _relative(path)
        if relative.startswith(_BRIDGE):
            continue
        for lineno, line in enumerate(
            path.read_text(encoding="utf-8").splitlines(), start=1
        ):
            if _GET_LOGGER.search(line):
                found.append((relative, lineno, line.strip()))
    return found


def test_no_new_module_takes_a_stdlib_logger():
    unexpected = [
        f"{relative}:{lineno}: {text}"
        for relative, lineno, text in _offenders()
        if relative not in _ALLOWED
    ]
    assert not unexpected, (
        "the platform logger is the platform's convention, and it formats with "
        "str.format — a %-style message emitted through it prints its "
        "placeholders and drops every argument. Use "
        "`from hyperdjango.logging import logger` and brace-style fields:\n\n"
        + "\n".join(unexpected)
    )


def test_every_carve_out_is_still_needed():
    """A converted module must leave the list, or the list stops meaning anything."""
    held = {relative for relative, _lineno, _text in _offenders()}
    stale = sorted(set(_ALLOWED) - held)
    assert not stale, (
        "these modules no longer hold a stdlib logger — drop them from "
        f"_ALLOWED: {stale}"
    )


def test_a_module_on_the_platform_logger_does_not_format_with_percent():
    """The other half of the hazard: brace-style logger, %-style message.

    A file that imports the platform logger and then writes ``%s`` in a log
    message gets a line with the placeholder still in it and the argument gone.
    Only the message literal is examined — a ``%`` inside an f-string field or a
    percent sign in prose is not a format placeholder.
    """
    call = re.compile(
        r"\blogger\.(?:trace|debug|info|success|warning|error|critical|exception)\(\s*"
        r"(?:f?\"[^\"]*\"|f?'[^']*')"
    )
    placeholder = re.compile(r"%[-#0 +]?[0-9.*]*[hlL]?[diouxXeEfFgGcrsa]")
    offenders: list[str] = []
    for path in _sources():
        relative = _relative(path)
        if relative.startswith(_BRIDGE) or relative in _ALLOWED:
            continue
        text = path.read_text(encoding="utf-8")
        if "from hyperdjango.logging import logger" not in text:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            match = call.search(line)
            if match and placeholder.search(match.group(0)):
                offenders.append(f"{relative}:{lineno}: {line.strip()}")
    assert not offenders, (
        "the platform logger formats with str.format, so a %-placeholder is "
        "printed literally and its argument is dropped:\n\n" + "\n".join(offenders)
    )


_SERVICES = Path(__file__).resolve().parent.parent / "services"

#: A loguru import: the bundled services log through the platform logger,
#: which formats, filters, levels and routes them with every other line.
_LOGURU = re.compile(r"^\s*(?:from\s+loguru\b|import\s+loguru\b)", re.MULTILINE)


def test_services_log_through_the_platform_logger():
    """The bundled services hold no loguru logger and no stdlib logger.

    PyJobby arrived on loguru and a stdlib ``logging.basicConfig``; each
    process then wrote its own format to its own sink, out of reach of
    LOG_LEVEL / LOG_FORMAT (json) and the telemetry log correlation. Its
    conversion moved every module onto the platform logger; this keeps every
    service there.
    """
    offenders: list[str] = []
    for path in sorted(shipped(_SERVICES, "*.py")):
        if ".venv" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        relative = path.relative_to(_SERVICES.parent).as_posix()
        for lineno, line in enumerate(text.splitlines(), start=1):
            if _LOGURU.match(line) or _GET_LOGGER.search(line):
                offenders.append(f"{relative}:{lineno}: {line.strip()}")
    assert not offenders, (
        "a service logs through `from hyperdjango.logging import logger` "
        "(brace-style fields), never loguru or a stdlib logger:\n"
        + "\n".join(offenders)
    )
