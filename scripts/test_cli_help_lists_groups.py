#!/usr/bin/env python3
# hyper-test: unit
"""``hyper --help`` names every command, and a broken command module is named.

What was wrong: ``hyper --help`` listed only the argparse-built commands --
neither the platform's command groups (``jobs``, outside argparse) nor any
plugin command (``HYPER_COMMANDS``, a project ``commands`` module, the
``hyperdjango.commands`` entry points). A command module that failed to import
(a bundled service's, refused for want of ``SECRET_KEY``) made its commands
answer "Unknown command … No custom commands found", the cause only in an
earlier WARNING. HyperPager's operator commands printed options with no help
(``--at <str>``) and took ``--service 0`` as "not given".

What this proves:
* the help's closing section lists every ``PLATFORM_COMMAND_GROUPS`` word with
  its line, and a plugin command with its help;
* a present-but-broken command module is named, with its reason, on the
  unknown-command answer and in the help;
* every option of the HyperPager operator commands carries help, and the
  service and schedule ids are ``none`` when not given;
* a bundled service's operator commands read the service's environment file
  (``load_service_environment``): the user unit's file wins over
  ``.env.local``, a variable the process already has is kept.

Measured peak RSS: ~120 MB.
"""

import os
import subprocess
import sys

from hyperdjango.commands import PLATFORM_COMMAND_GROUPS
from hyperdjango.services_systemd import (
    UNIT_PREFIX,
    load_service_environment,
    service_environment_files,
)
from hyperdjango.testkit import check, finish, run_main, scratch_dir

SCRATCH = scratch_dir("cli_help_lists_groups")
PLUGINS = SCRATCH / "plugins"


def _hyper(*args: str, **env: str) -> subprocess.CompletedProcess[str]:
    """``hyper <args>`` as an operator runs it, with ``env`` added."""
    return subprocess.run(
        [sys.executable, "-m", "hyperdjango.cli", *args],
        capture_output=True,
        text=True,
        timeout=120,
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                [str(PLUGINS), os.environ.get("PYTHONPATH", "")]
            ),
            **env,
        },
    )


def test_help_lists_groups_and_plugins() -> None:
    PLUGINS.mkdir(parents=True, exist_ok=True)
    (PLUGINS / "b6_good_cmds.py").write_text(
        "from hyperdjango.commands import command\n\n"
        "@command(name='b6-hello', help='Say hello from a plugin')\n"
        "def hello() -> None:\n    print('hello')\n"
    )
    (PLUGINS / "b6_broken_cmds.py").write_text(
        "raise RuntimeError('this command module is deliberately broken')\n"
    )
    shown = _hyper("--help", HYPER_COMMANDS="b6_good_cmds,b6_broken_cmds")
    text = shown.stdout
    check(
        "the help lists every platform command group with its line",
        all(
            word in text and group.help.split(":")[0] in text
            for word, group in PLATFORM_COMMAND_GROUPS.items()
        ),
        text[-1500:],
    )
    check(
        "the help lists a plugin command with its help",
        "b6-hello" in text and "Say hello from a plugin" in text,
        text[-800:],
    )
    check(
        "the help names the module that failed to import, with its reason",
        "command module b6_broken_cmds failed to import: RuntimeError: this "
        "command module is deliberately broken" in text,
        text[-800:],
    )
    unknown = _hyper("b6-nothing", HYPER_COMMANDS="b6_broken_cmds")
    check(
        "an unknown command names the broken module and its reason, exit 2",
        unknown.returncode == 2
        and "command module b6_broken_cmds failed to import" in unknown.stderr,
        unknown.stderr,
    )


def test_pager_commands_have_option_help() -> None:
    shown = _hyper(
        "pager-oncall", "--help", HYPER_COMMANDS="services.hyperpager.commands"
    )
    options = [line for line in shown.stdout.splitlines() if line.startswith("  --")]
    check(
        "every pager-oncall option carries help",
        options and all(len(line.split("  ")) >= 3 for line in options),
        shown.stdout + shown.stderr,
    )
    check(
        "--service and --schedule are none when not given (no 0 sentinel)",
        "--service <int|none>" in shown.stdout
        and "--schedule <int|none>" in shown.stdout,
        shown.stdout,
    )


def test_service_environment_file() -> None:
    home = SCRATCH / "home"
    user_env = home / ".config" / "hyperdjango" / f"{UNIT_PREFIX}hello.env"
    user_env.parent.mkdir(parents=True, exist_ok=True)
    user_env.write_text(
        "HYPER_B6_PROBE_ADDED=from-the-unit\nHYPER_B6_PROBE_KEPT=file\n"
    )
    saved_home = os.environ.get("HOME", "")
    # env-boundary: the user unit's environment directory is under HOME, and
    # the probe variables are what the file supplies to the process.
    os.environ["HOME"] = str(home)
    os.environ["HYPER_B6_PROBE_KEPT"] = "process"
    try:
        files = service_environment_files("hello")
        loaded = load_service_environment("hello")
        added = os.environ.get("HYPER_B6_PROBE_ADDED")
        kept = os.environ.get("HYPER_B6_PROBE_KEPT")
    finally:
        os.environ["HOME"] = saved_home
        # env-boundary: removing the variables this check exported.
        os.environ.pop("HYPER_B6_PROBE_ADDED", None)
        os.environ.pop("HYPER_B6_PROBE_KEPT", None)
    check(
        "the files are the system unit's, the user unit's, then .env.local",
        len(files) == 3
        and str(files[0]).startswith("/etc/hyperdjango")
        and files[1] == user_env
        and files[2].name == ".env.local",
        repr(files),
    )
    check(
        "the user unit's file is read: a missing variable is added, a set one kept",
        loaded is not None
        and loaded.path == user_env
        and loaded.added == ("HYPER_B6_PROBE_ADDED",)
        and added == "from-the-unit"
        and kept == "process",
        repr((loaded, added, kept)),
    )


def main() -> bool:
    test_help_lists_groups_and_plugins()
    test_pager_commands_have_option_help()
    test_service_environment_file()
    return finish()


if __name__ == "__main__":
    run_main(main)
