"""A HYPER_* mapping setting is a JSON object, or it is refused by name.

# hyper-test: unit

Run: uv run hyper-test settings_env_dict

What was wrong
--------------
``conf._coerce_value`` knew bool, int, float and list. A ``dict`` setting --
``MESSAGE_PROVIDER_ORDER``, the channel providers' order, which an installed
service can only be given through its environment file -- fell through to
"str: return as-is": ``HYPER_MESSAGE_PROVIDER_ORDER={"sms": ["acme"]}``
loaded as the 17-character string, and the send path read a string where it
expects a mapping.

What this proves
----------------
A JSON object loads as that mapping; a value that is not a JSON object
(malformed JSON, an array, a bare word) is left out of the loaded settings
with the loader's "Ignoring malformed env setting" error naming the
variable.

Peak RSS: under 60 MB -- no I/O beyond the loader.
"""

from __future__ import annotations

import logging
from pathlib import Path

from hyperdjango.conf import load_env_settings
from hyperdjango.testkit import check, finish, run_main

SETTING = "MESSAGE_PROVIDER_ORDER"
ENV_KEY = f"HYPER_{SETTING}"
NO_DOTENV = Path(__file__).resolve().parent / "no-such-dotenv-for-env-dict.env"

REFUSED = ('{"sms": ["acme"]', '["acme"]', "acme", "")


class _Capture(logging.Handler):
    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def test_an_object_loads() -> None:
    loaded = load_env_settings(
        env={ENV_KEY: '{"sms": ["acme", "twilio"]}'}, dotenv_path=NO_DOTENV
    )
    check(
        "a JSON object loads as the mapping",
        loaded.get(SETTING) == {"sms": ["acme", "twilio"]},
        repr(loaded.get(SETTING)),
    )


def test_anything_else_is_refused() -> None:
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


def main() -> bool:
    test_an_object_loads()
    test_anything_else_is_refused()
    return finish()


if __name__ == "__main__":
    run_main(main)
