"""Round-trip audit, envfile family: an environment file gives back every value it was given, or refuses it by name.

# hyper-test: unit

Run: uv run hyper-test roundtrip_envfile

What this holds
---------------
``hyperdjango.envfile`` is the one codec for ``KEY=value`` files: the systemd
``EnvironmentFile`` both installers write (``hyper systemd install``,
``hyper service install``), a service's ``.env.local``, the ``.env`` the
settings read, ``secrets-run --output``. Before it there were five codecs and
no two agreed -- ``B="has space"`` read back as ``'"has space"'`` through the
installed unit's reader, so ``load_service_environment`` handed an operator
command a different secret from the one the unit ran with.

Codecs audited over the shared corpus's text kinds and a hostile set (spaces at
either end, every quote, backslashes, ``$`` and backticks, ``#``/``;`` at the
start, ``=``, tabs, vertical tab and form feed, NEL and U+2028):

* ``render_env_file`` → ``parse_env_file`` (the text);
* ``write_env_file`` → ``read_env_file`` (the 0600 file on disk);
* the installed unit's file → ``load_service_environment`` → ``os.environ``
  (the path the finding was about);
* the project ``.env`` → ``conf.load_env_settings`` (a string setting).

The text kinds are carried. A value systemd cannot carry -- a newline, a
carriage return, NUL, U+FEFF, a noncharacter, a lone surrogate -- is refused by
name (:class:`EnvFileError`), as is a key that is not a variable name; the
corpus's U+FEFF text sample is held to that refusal separately rather than
counted as a carried string. Values are built one at a time; the largest is the
corpus's 64 KiB string. Peak RSS: ~90 MB.
"""

import os
import stat
from collections.abc import Callable
from unittest import mock

from hyperdjango.conf import load_env_settings
from hyperdjango.envfile import (
    EnvFileError,
    parse_env_file,
    read_env_file,
    render_env_file,
    render_env_line,
    write_env_file,
)
from hyperdjango.services_systemd import UNIT_ENV_HEADER, load_service_environment
from hyperdjango.testkit import check, finish, run_main, scratch_dir
from hyperdjango.testkit.roundtrip import (
    CORPUS,
    Codec,
    Kind,
    Sample,
    Value,
    run_audit,
)

SCRATCH = scratch_dir("roundtrip_envfile")
KEY = "HYPER_RT_VALUE"

_TEXT_KINDS = frozenset(
    {Kind.STR, Kind.STR_LARGE, Kind.STR_NUL, Kind.STR_CONTROL, Kind.SURROGATE}
)

#: Values a hand-rolled env-file writer or reader got wrong, each carried.
HOSTILE: tuple[Sample, ...] = (
    Sample(Kind.STR, "leading and trailing spaces", "  padded  "),
    Sample(Kind.STR, "a space inside", "has space"),
    Sample(Kind.STR, "double quote", 'q"uote'),
    Sample(Kind.STR, "quoted whole", '"already quoted"'),
    Sample(Kind.STR, "single quotes", "'single' it's"),
    Sample(Kind.STR, "backslashes", "back\\slash\\\\ and \\n literally"),
    Sample(Kind.STR, "trailing backslash", "ends with \\"),
    Sample(Kind.STR, "dollar and braces", "$HOME ${PATH} $(id)"),
    Sample(Kind.STR, "backticks", "`id`"),
    Sample(Kind.STR, "hash first", "#not a comment"),
    Sample(Kind.STR, "semicolon first", ";not a comment"),
    Sample(Kind.STR, "equals signs", "a=b==c"),
    Sample(Kind.STR, "tabs", "\tin\ttabs\t"),
    Sample(Kind.STR, "vertical tab and form feed", "v\x0bf\x0c"),
    Sample(Kind.STR, "NEL and line separator", "a\x85b\u2028c"),
    Sample(Kind.STR, "a URL with a password", "postgres://u:p%40ss@h:5/db?x=1&y=2"),
    Sample(Kind.STR, "only spaces", "   "),
)

#: The corpus's text samples, less U+FEFF (refused by systemd's grammar and
#: held to that refusal below), plus the hostile set.
SAMPLES: tuple[Sample, ...] = (
    *(s for s in CORPUS if s.kind in _TEXT_KINDS and "\ufeff" not in str(s.value)),
    *HOSTILE,
)

_REFUSALS: tuple[type[BaseException], ...] = (EnvFileError,)


def _text(sample: Sample) -> Value:
    rendered = render_env_file({KEY: str(sample.value)}, header=("audit",))
    return parse_env_file(rendered, source="audit")[KEY]


def _disk(sample: Sample) -> Value:
    path = SCRATCH / "disk.env"
    write_env_file(path, {KEY: str(sample.value)})
    return read_env_file(path)[KEY]


def _operator_command(sample: Sample) -> Value:
    """The installed unit's file, read into an operator command's environment."""
    path = SCRATCH / "unit.env"
    write_env_file(path, {KEY: str(sample.value)}, header=UNIT_ENV_HEADER)
    os.environ.pop(KEY, None)
    with mock.patch(
        "hyperdjango.services_systemd.service_environment_files",
        return_value=(path,),
    ):
        loaded = load_service_environment("hello")
    try:
        if loaded is None or KEY not in loaded.added:
            return "changed: the variable was not loaded"
        return os.environ[KEY]
    finally:
        os.environ.pop(KEY, None)


def _dotenv(sample: Sample) -> Value:
    """The project .env, read by the settings layer as a string setting."""
    path = SCRATCH / ".env"
    write_env_file(path, {"HYPER_TELEMETRY_SERVICE_NAME": str(sample.value)})
    got = load_env_settings(env={}, dotenv_path=path)
    return got.get("TELEMETRY_SERVICE_NAME", "changed: the setting was not read")


def _codec(
    name: str, trip: Callable[[Sample], Value], covers: tuple[str, ...]
) -> Codec:
    return Codec(
        name=name,
        trip=trip,
        carries=frozenset({Kind.STR, Kind.STR_LARGE}),
        covers=covers,
        refusals=_REFUSALS,
        kinds=_TEXT_KINDS,
    )


def _codecs() -> list[Codec]:
    return [
        _codec(
            "envfile text",
            _text,
            (
                "hyperdjango/envfile.py:render_env_file",
                "hyperdjango/envfile.py:parse_env_file",
            ),
        ),
        _codec(
            "envfile on disk",
            _disk,
            (
                "hyperdjango/envfile.py:write_env_file",
                "hyperdjango/envfile.py:read_env_file",
            ),
        ),
        _codec(
            "installed unit -> operator command",
            _operator_command,
            ("hyperdjango/services_systemd.py:load_service_environment",),
        ),
    ]


def _refused(value: str) -> str:
    try:
        render_env_line(KEY, value)
    except EnvFileError as exc:
        return str(exc)
    return ""


def test_unwritable_values_are_refused_by_name() -> None:
    for label, value, word in (
        ("a newline", "a\nb", "newline"),
        ("a carriage return", "a\rb", "carriage return"),
        ("NUL", "a\x00b", "NUL"),
        ("U+FEFF", "\ufeffx", "U+FEFF"),
        ("a noncharacter", "a\ufffeb", "noncharacter"),
        ("a lone surrogate", "a\ud800b", "surrogate"),
    ):
        why = _refused(value)
        check(f"{label} is refused, naming it", word in why and KEY in why, why)


def test_bad_keys_are_refused() -> None:
    for key in ("", "1A", "A-B", "A B", "Ä", "A=B"):
        raised = ""
        try:
            render_env_line(key, "v")
        except EnvFileError as exc:
            raised = str(exc)
        check(f"key {key!r} is refused", "not an environment variable name" in raised)


def test_a_refused_value_leaves_the_file_untouched() -> None:
    path = SCRATCH / "keep.env"
    write_env_file(path, {"A": "kept"})
    refused = False
    try:
        write_env_file(path, {"A": "x\ny"})
    except EnvFileError:
        refused = True
    check("a newline value is refused", refused)
    check("the earlier file is intact", read_env_file(path) == {"A": "kept"})
    mode = stat.S_IMODE(path.stat().st_mode)
    check("the file is 0600", mode == 0o600, oct(mode))


def test_systemd_grammar_reads_hand_written_files() -> None:
    """What systemd reads from a file it did not get from us, we read the same."""
    text = (
        "# comment\n"
        "; comment too\n"
        "\n"
        "  BARE = value with  inner   space   \n"
        "SINGLE='verbatim \\n $X'\n"
        'DOUBLE="esc \\" \\\\ \\$ \\` keep \\q"\n'
        "MIXED=\"a\" 'b' c\n"
        'LITERAL=a"b"\n'
        "EMPTY=\n"
        "ESCAPED=a\\ b\\\\\n"
        "TWICE=1\nTWICE=2\n"
    )
    got = parse_env_file(text, source="hand")
    want = {
        "BARE": "value with  inner   space",
        "SINGLE": "verbatim \\n $X",
        "DOUBLE": 'esc " \\ $ ` keep \\q',
        "MIXED": "abc",
        "LITERAL": 'a"b"',
        "EMPTY": "",
        "ESCAPED": "a b\\",
        "TWICE": "2",
    }
    check("systemd's grammar, read as systemd reads it", got == want, repr(got))
    for bad, word in (
        ("NOEQ\n", "no '='"),
        ('OPEN="never closed\n', "unterminated"),
        ("CONT=a\\\n", "backslash"),
        ("export A=1\n", "not an environment variable name"),
    ):
        raised = ""
        try:
            parse_env_file(bad, source="bad.env")
        except EnvFileError as exc:
            raised = str(exc)
        check(
            f"{bad.strip()!r} is refused by file and line",
            "bad.env:1" in raised and word in raised,
            raised,
        )


def test_the_dotenv_settings_layer_reads_exactly() -> None:
    for sample in HOSTILE:
        got = _dotenv(sample)
        check(f".env setting: {sample.label}", got == sample.value, repr(got))


def main() -> bool:
    SCRATCH.mkdir(parents=True, exist_ok=True)
    run_audit(_codecs(), corpus=SAMPLES)
    test_unwritable_values_are_refused_by_name()
    test_bad_keys_are_refused()
    test_a_refused_value_leaves_the_file_untouched()
    test_systemd_grammar_reads_hand_written_files()
    test_the_dotenv_settings_layer_reads_exactly()
    return finish()


if __name__ == "__main__":
    run_main(main)
