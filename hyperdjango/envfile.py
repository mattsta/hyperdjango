"""Environment files — the ONE codec for ``KEY=value`` files.

Every environment file the platform writes or reads goes through this module:
the systemd ``EnvironmentFile`` of ``hyper systemd install`` and
``hyper service install``, a service's ``.env.local`` (``hyper service run``),
the project ``.env`` settings are read from, and the file ``secrets-run
--output`` writes. Before this module there were five codecs and no two
agreed: one writer quoted and escaped, two wrote raw values, one reader kept
the quotes and another stripped them but kept the escapes. A secret the
installer quoted reached an operator command (``hyper pager-oncall``) with
literal quote marks in it -- a different secret from the one the unit ran
with.

The contract is systemd's ``EnvironmentFile=`` grammar (systemd.exec(5)),
which the shell reads the same way, so ``set -a; . file`` gets the same
values:

* a value made only of :data:`_BARE` characters is written bare;
* anything else is written double-quoted, with ``\\``, ``"``, ``$`` and
  ````` escaped by a backslash -- the four characters that keep a special
  meaning inside double quotes for both systemd and the shell;
* a value systemd cannot carry on one line or at all -- a newline, a carriage
  return, NUL, U+FEFF, a Unicode noncharacter, a lone surrogate -- is refused
  by name;
* a key is a shell variable name (``[A-Za-z_][A-Za-z0-9_]*``) or refused.

:func:`parse_env_file` reads the grammar systemd reads on one line (its
``parse_env_file_internal`` state machine): bare text with backslash escapes
and literal quotes, single-quoted text verbatim, double-quoted text with its
four escapes, segments concatenated, surrounding whitespace dropped, ``#`` and
``;`` comment lines. It therefore reads a hand-written file the way systemd
does and :func:`render_env_file` output exactly. What it cannot read the way
systemd would -- a quoted value spanning lines, a continuation backslash, a
line with no ``=``, a key that is not a variable name -- is refused with the
file and line, never guessed at.

This module imports nothing from the platform but its enum base:
:mod:`hyperdjango.conf` reads ``.env`` through it.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from pathlib import Path

from hyperdjango.enums import Enum

__all__ = [
    "EnvFileError",
    "parse_env_file",
    "read_env_file",
    "render_env_file",
    "render_env_line",
    "write_env_file",
]

#: Characters a value may hold and still be written bare: none of them is
#: special to systemd's unquoted reader or to the shell.
_BARE = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_-.,:/@%+="
)

#: Inside double quotes these four keep their meaning, for systemd and the
#: shell alike, so each is written after a backslash.
_DOUBLE_QUOTE_ESCAPES = frozenset('\\"$`')

#: What separates lines for systemd's reader.
_NEWLINES = "\n\r"

#: What systemd's reader skips around a value.
_WHITESPACE = " \t"


class EnvFileError(ValueError):
    """A key, a value or a line the env-file grammar cannot carry exactly."""


def _check_key(key: str, *, where: str) -> str:
    if not (key.isascii() and key.isidentifier()):
        raise EnvFileError(
            f"{where}: {key[:64]!r} is not an environment variable name "
            "(letters, digits and _, not starting with a digit)"
        )
    return key


def _unwritable(value: str) -> str | None:
    """Why systemd cannot carry ``value`` exactly, or None."""
    for char in value:
        code = ord(char)
        if char == "\n":
            return "a newline (a value cannot span lines)"
        if char == "\r":
            return "a carriage return (systemd ends a line at one)"
        if code == 0:
            return "NUL"
        if code == 0xFEFF:
            return "U+FEFF, which systemd refuses in an environment file"
        if 0xD800 <= code <= 0xDFFF:
            return "a lone surrogate, which is not UTF-8"
        if 0xFDD0 <= code <= 0xFDEF or (code & 0xFFFE) == 0xFFFE:
            return f"the noncharacter U+{code:04X}, which systemd refuses"
    return None


def render_env_line(key: str, value: str) -> str:
    """One ``KEY=value`` line that :func:`parse_env_file` and systemd read
    back as exactly ``value``, or :class:`EnvFileError` naming why not."""
    _check_key(key, where="environment file")
    why = _unwritable(value)
    if why is not None:
        raise EnvFileError(
            f"{key}: a value holding {why} cannot be written to an environment file"
        )
    if all(c in _BARE for c in value):
        return f"{key}={value}"
    escaped = "".join(f"\\{c}" if c in _DOUBLE_QUOTE_ESCAPES else c for c in value)
    return f'{key}="{escaped}"'


def render_env_file(values: Mapping[str, str], *, header: tuple[str, ...] = ()) -> str:
    """The whole file: ``header`` as ``#`` comment lines, then one line per
    key in sorted order."""
    lines: list[str] = []
    for line in header:
        if any(c in _NEWLINES for c in line):
            raise EnvFileError("an environment file's header line holds a line break")
        lines.append(f"# {line}" if line else "#")
    lines.extend(render_env_line(key, values[key]) for key in sorted(values))
    return "\n".join(lines) + "\n"


class _State(Enum):
    PRE_VALUE = 1
    VALUE = 2
    VALUE_ESCAPE = 3
    SINGLE = 4
    DOUBLE = 5
    DOUBLE_ESCAPE = 6


def _parse_value(text: str, *, where: str) -> str:
    """The value after ``=`` on one line, read as systemd's env-file state
    machine reads it: whitespace before a segment is skipped, bare text keeps
    interior whitespace and drops trailing whitespace, a quote inside bare
    text is a literal character, and quoted and bare segments concatenate."""
    out: list[str] = []
    state = _State.PRE_VALUE
    # Where the run of trailing bare whitespace starts, or -1.
    trailing = -1
    for c in text:
        match state:
            case _State.PRE_VALUE:
                if c in _WHITESPACE:
                    continue
                if c == "'":
                    state = _State.SINGLE
                elif c == '"':
                    state = _State.DOUBLE
                elif c == "\\":
                    state = _State.VALUE_ESCAPE
                else:
                    state = _State.VALUE
                    trailing = -1
                    out.append(c)
            case _State.VALUE:
                if c == "\\":
                    state = _State.VALUE_ESCAPE
                    trailing = -1
                    continue
                if c not in _WHITESPACE:
                    trailing = -1
                elif trailing < 0:
                    trailing = len(out)
                out.append(c)
            case _State.VALUE_ESCAPE:
                out.append(c)
                state = _State.VALUE
            case _State.SINGLE:
                if c == "'":
                    state = _State.PRE_VALUE
                else:
                    out.append(c)
            case _State.DOUBLE:
                if c == '"':
                    state = _State.PRE_VALUE
                elif c == "\\":
                    state = _State.DOUBLE_ESCAPE
                else:
                    out.append(c)
            case _State.DOUBLE_ESCAPE:
                if c not in _DOUBLE_QUOTE_ESCAPES:
                    out.append("\\")
                out.append(c)
                state = _State.DOUBLE
    match state:
        case _State.VALUE_ESCAPE | _State.DOUBLE_ESCAPE:
            raise EnvFileError(
                f"{where}: a line ending in a backslash continues onto the "
                "next one, which this reader refuses"
            )
        case _State.SINGLE | _State.DOUBLE:
            raise EnvFileError(
                f"{where}: an unterminated quoted value (a value spanning "
                "lines is refused)"
            )
        case _State.VALUE if trailing >= 0:
            del out[trailing:]
    return "".join(out)


def parse_env_file(text: str, *, source: str) -> dict[str, str]:
    """Every ``KEY=value`` of an environment file's text.

    ``source`` names the file in a refusal (a path, or a description).
    Blank lines and lines starting with ``#`` or ``;`` are comments. A later
    assignment of a key replaces an earlier one, as systemd's does.
    """
    values: dict[str, str] = {}
    for number, raw in enumerate(text.replace("\r\n", "\n").split("\n"), 1):
        for line in raw.split("\r"):
            line = line.lstrip(_WHITESPACE)
            if not line or line[0] in "#;":
                continue
            where = f"{source}:{number}"
            key, sep, rest = line.partition("=")
            if not sep:
                raise EnvFileError(f"{where}: a line with no '=' is not an assignment")
            key = _check_key(key.rstrip(_WHITESPACE), where=where)
            values[key] = _parse_value(rest, where=where)
    return values


def read_env_file(path: Path) -> dict[str, str]:
    """:func:`parse_env_file` of the file at ``path``; an absent file is an
    empty mapping. An unreadable one raises (``PermissionError``) -- the
    caller decides whether another file can stand in."""
    if not path.is_file():
        return {}
    return parse_env_file(path.read_text(encoding="utf-8"), source=str(path))


def write_env_file(
    path: Path, values: Mapping[str, str], *, header: tuple[str, ...] = ()
) -> None:
    """Write :func:`render_env_file` to ``path``, mode 0600.

    The text is rendered first, so a value the grammar refuses leaves the
    file untouched. The file is created 0600 rather than chmod-ed after the
    write, so a secret is never briefly world-readable; a file that already
    existed with looser permissions is tightened too.
    """
    content = render_env_file(values, header=header)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(content)
    path.chmod(0o600)
