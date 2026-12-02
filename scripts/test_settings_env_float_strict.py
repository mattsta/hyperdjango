"""A HYPER_* float setting is a plain, finite ASCII decimal, or it is refused by name.

# hyper-test: unit

Run: uv run hyper-test settings_env_float_strict

What was wrong
--------------
``conf._coerce_value`` parsed float settings with ``float()``, which takes
``"inf"``, ``"nan"``, ``"1_0"``, surrounding whitespace and non-ASCII digits.
``nan`` then compares false with every bound, so a range check could not
refuse it, and a typo reached the setting as a number nobody wrote. Integers
were already held to a bare run of ASCII digits; floats were not.

What this proves
----------------
Each refused spelling is left out of the loaded settings with the loader's
"Ignoring malformed env setting" error naming the variable; plain decimals
(integer part, fraction, exponent) still load; a leading ``-`` is taken only
where the declared range admits a negative value.

Peak RSS: under 60 MB — no I/O beyond the loader.
"""

from __future__ import annotations

import logging
from pathlib import Path

from hyperdjango.conf import _coerce_value, load_env_settings
from hyperdjango.testkit import check, finish, run_main

# A declared float setting whose range is [0, 1].
SETTING = "TELEMETRY_SAMPLE_RATIO"
ENV_KEY = f"HYPER_{SETTING}"
NO_DOTENV = Path(__file__).resolve().parent / "no-such-dotenv-for-strict-float.env"

REFUSED = (
    "nan",
    "inf",
    "-inf",
    "1_0",  # underscore grouping
    " 0.5",  # surrounding whitespace
    "0.5 ",
    "٠.٥",  # ARABIC-INDIC digits
    "0x1p-1",  # a hex float
    "1e999",  # overflows to infinity
    "-0.5",  # negative, and this range does not admit one
    "",
    ".",
    "e5",
)

LOADS = (("0.25", 0.25), ("1", 1.0), (".5", 0.5), ("5e-1", 0.5), ("0.", 0.0))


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


def test_plain_decimals_load() -> None:
    for spelling, want in LOADS:
        loaded = load_env_settings(env={ENV_KEY: spelling}, dotenv_path=NO_DOTENV)
        check(
            f"{spelling!r} loads as {want}",
            loaded.get(SETTING) == want,
            f"loaded={loaded}",
        )


def test_the_negative_sign_follows_the_declared_range() -> None:
    check(
        "a range admitting negatives takes '-1.5'",
        _coerce_value("-1.5", float, allow_negative=True) == -1.5,
    )
    try:
        got: object = _coerce_value("-1.5", float, allow_negative=False)
    except ValueError:
        got = None
    check("'-1.5' outside the range is refused", got is None, f"got {got!r}")


def main() -> bool:
    test_refused_spellings()
    test_plain_decimals_load()
    test_the_negative_sign_follows_the_declared_range()
    return finish()


if __name__ == "__main__":
    run_main(main)
