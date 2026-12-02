"""A settings read never sees the environment tier half-cleared.

``get_setting`` resolves Django settings, then ``HYPER_*`` environment
variables, then ``DEFAULTS``. The Django tier is published by swapping one
reference, and the comment there says why: the read-flag-then-read-dict shape
it replaced let a concurrent invalidation slip an emptied dict between a
reader's two reads, and the reader then returned the DEFAULT for a setting the
operator had configured. The environment tier still had exactly that shape —
a ``_ENV_OVERRIDES_POPULATED`` flag beside a dict that ``clear_settings_cache``
set False and then emptied.

Two ways to lose: a reader that observes the flag False repopulates the dict
and sets the flag True, and the clear that is in flight then empties a dict
every later reader believes is populated; or a reader simply reads the dict
between the clear and the next repopulation. Either way a process running with
``HYPER_APPEND_SLASH=false`` set is told APPEND_SLASH is True, which is the
shipped default, and takes the branch the operator configured away.

``clear_settings_cache`` is called by ``testkit.override_setting`` on both
entry and exit, so this fires in test processes — alongside AppRunner threads,
pool heartbeats and task workers, as the unreproducible kind of flake.

The environment tier is published the same way as the Django tier now: a fresh
dict, one assignment, and the not-yet-scanned state encoded in the reference
itself.

What this proves, with ``HYPER_APPEND_SLASH=false`` set in the environment:

  * readers running concurrently with repeated cache invalidations NEVER see
    the shipped default — every read is the configured value;
  * ``is_explicitly_set`` agrees with them throughout, so a guard that asks
    where a value came from is not told "nowhere" mid-swap;
  * and a single-threaded read after a clear still resolves the override, so
    the fix did not simply stop invalidating.

Reverting the tier to flag-then-mutate fails the first check: the reader
threads observe True — the DEFAULT — while a clear is in flight.

Measured peak RSS: 95 MB (from the run JSON ``peak_rss_mb``).

# hyper-test: unit
"""

import os
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.conf import (  # noqa: E402
    DEFAULTS,
    clear_settings_cache,
    get_setting,
    is_explicitly_set,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The setting to race on: a bool the router reads on every resolve, whose
#: shipped default is the opposite of what the environment says here.
NAME = "APPEND_SLASH"
ENV_VAR = "HYPER_APPEND_SLASH"

READERS = 6
CLEARERS = 2
READS_PER_READER = 20000
CLEARS = 4000


def check_a_reader_never_sees_the_default() -> None:
    default = DEFAULTS[NAME]
    check(
        "the shipped default is the opposite of the configured value",
        default is True,
        f"DEFAULTS[{NAME}] is {default!r} — this test needs them to differ",
    )

    previous = os.environ.get(ENV_VAR)
    os.environ[ENV_VAR] = "false"
    clear_settings_cache()
    try:
        check(
            "the environment override resolves at all",
            get_setting(NAME) is False,
            f"got {get_setting(NAME)!r} with {ENV_VAR}=false set",
        )
        check(
            "and it is reported as explicitly set",
            is_explicitly_set(NAME),
            "is_explicitly_set said the value came from DEFAULTS",
        )

        wrong_values: list[object] = []
        wrong_origin = [0]
        stop = threading.Event()

        def reader() -> None:
            for _ in range(READS_PER_READER):
                value = get_setting(NAME)
                if value is not False:
                    wrong_values.append(value)
                if not is_explicitly_set(NAME):
                    wrong_origin[0] += 1
            stop.set()

        def clearer() -> None:
            for _ in range(CLEARS):
                if stop.is_set():
                    return
                clear_settings_cache()

        threads = [threading.Thread(target=reader) for _ in range(READERS)]
        threads += [threading.Thread(target=clearer) for _ in range(CLEARERS)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        total = READERS * READS_PER_READER
        check(
            f"{total} concurrent reads under {CLEARS} invalidations all saw the "
            f"configured value",
            not wrong_values,
            f"{len(wrong_values)} reads returned {set(map(repr, wrong_values))} "
            f"— the DEFAULT, while the environment said false",
        )
        check(
            "and every one of them was reported as explicitly set",
            wrong_origin[0] == 0,
            f"{wrong_origin[0]} reads were told the value came from DEFAULTS",
        )

        clear_settings_cache()
        check(
            "the override still resolves after the last clear",
            get_setting(NAME) is False,
            f"got {get_setting(NAME)!r}",
        )
    finally:
        if previous is None:
            os.environ.pop(ENV_VAR, None)
        else:
            os.environ[ENV_VAR] = previous
        clear_settings_cache()


def main() -> bool:
    print("=" * 70)
    print("Settings: the environment tier is published, never half-cleared")
    print("=" * 70)
    check_a_reader_never_sees_the_default()
    return finish()


if __name__ == "__main__":
    run_main(main)
