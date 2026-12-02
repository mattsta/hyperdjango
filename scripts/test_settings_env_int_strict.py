"""A HYPER_* integer is a bare run of ASCII digits, or it is refused by name.

The environment loader coerced integer settings with ``int(raw)``, which is a
Python-literal parser: it accepts ``"1_000"``, ``"+5"``, ``" 5 "`` and any
Unicode decimal digit (``"٥"`` is five). The native readers of the same
variables take a bare run of ASCII digits and nothing else, so one process
could hold two answers to "is this knob set" — and a typo such as ``1_0000``
for ``10000`` became a number nobody wrote. The rule is now digits only, with a
leading ``-`` only where the setting's declared range admits a negative; any
other spelling is dropped through the loader's existing named error ("Ignoring
malformed env setting HYPER_<NAME>") and the setting keeps its default.

What this proves: each refused spelling leaves the setting out of the loaded
overrides and produces the named error; a plain digit string still loads; the
negative sign is accepted only when the caller says the range admits it.

# hyper-test: unit
"""

from __future__ import annotations

import logging
from pathlib import Path

from hyperdjango.conf import _coerce_value, load_env_settings
from hyperdjango.testkit import check, finish, run_main

# A declared int setting with a minimum of 0 and plenty of headroom.
SETTING = "JSON_MAX_DEPTH"
ENV_KEY = f"HYPER_{SETTING}"
# No .env file: the only source is the env dict each case passes.
NO_DOTENV = Path(__file__).resolve().parent / "no-such-dotenv-for-strict-int.env"

REFUSED = (
    "1_000",  # underscore grouping
    "+5",  # explicit plus
    " 5 ",  # surrounding whitespace
    "5 ",  # trailing whitespace
    "٥",  # ARABIC-INDIC DIGIT FIVE
    "５",  # FULLWIDTH DIGIT FIVE
    "-5",  # negative, and this setting's range does not admit one
    "",  # empty
    "0x10",  # a base prefix
    "5.0",  # a float spelling
)


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_refused_spellings() -> None:
    conf_logger = logging.getLogger("hyperdjango.conf")
    for spelling in REFUSED:
        capture = _Capture()
        conf_logger.addHandler(capture)
        try:
            loaded = load_env_settings(env={ENV_KEY: spelling}, dotenv_path=NO_DOTENV)
        finally:
            conf_logger.removeHandler(capture)
        check(
            f"{spelling!r} is not loaded",
            SETTING not in loaded,
            f"loaded {loaded.get(SETTING)!r}",
        )
        check(
            f"{spelling!r} is refused by the variable's name",
            any(
                "Ignoring malformed env setting" in m and ENV_KEY in m
                for m in capture.messages
            ),
            f"messages={capture.messages}",
        )


def test_a_plain_digit_run_still_loads() -> None:
    loaded = load_env_settings(env={ENV_KEY: "500"}, dotenv_path=NO_DOTENV)
    check("'500' loads as 500", loaded.get(SETTING) == 500, f"loaded={loaded}")
    loaded = load_env_settings(env={ENV_KEY: "0500"}, dotenv_path=NO_DOTENV)
    check("'0500' is digits and loads as 500", loaded.get(SETTING) == 500, str(loaded))


def test_the_negative_sign_follows_the_declared_range() -> None:
    check(
        "a range admitting negatives takes '-5'",
        _coerce_value("-5", int, allow_negative=True) == -5,
    )
    for spelling, allow in (("-5", False), ("--5", True), ("-", True), ("- 5", True)):
        try:
            got: object = _coerce_value(spelling, int, allow_negative=allow)
        except ValueError:
            got = None
        check(
            f"{spelling!r} (allow_negative={allow}) is refused",
            got is None,
            f"got {got!r}",
        )


def main() -> bool:
    test_refused_spellings()
    test_a_plain_digit_run_still_loads()
    test_the_negative_sign_follows_the_declared_range()
    return finish()


if __name__ == "__main__":
    run_main(main)
