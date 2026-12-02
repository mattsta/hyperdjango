"""A command's configuration declared once as a dataclass: file, env, flags.

``Annotated[Config, Configured(...)]`` on a command parameter
(:mod:`hyperdjango.command_config`). What this proves, by running real
commands in-process:

- precedence: dataclass defaults < the ``--config`` file < ``PREFIX_*``
  variables < flags, each layer only where it says something (an unsaid flag
  leaves the file's value standing);
- nested sections are tables in the file, ``PREFIX_SECTION_FIELD`` in the
  environment and dotted flags (``--pool.size``); a tuple field is a repeated
  flag, a frozenset field keeps its type, a bool field is ``--x`` /
  ``--no-x``;
- ``Configured(table=...)`` reads one table of a shared file;
- the file is read strictly: an unknown key (with the near miss), a value of
  the wrong type, a missing file and a file that is not TOML are usage
  errors (exit 2) naming what is wrong;
- a ``${NAME}`` in a string value of the file is the environment variable's
  value (whole or part, in arrays and tables); an unset one, or a ``${`` that
  is not a reference, is a usage error naming it; ``$${`` is a literal;
- ``--print-config`` prints the effective configuration, each key's source
  (flag, variable, file, default) as a comment after it, as TOML that reads
  back as the same values (a string with quotes, backslashes and control
  characters included), a ``SecretField`` masked, and exits 0;
- the file option is the group's when the group declares one;
- ``--help`` lists the configuration's flags and their precedence.

Peak RSS: about 60 MB; every input is a few lines.
"""

# hyper-test: unit

from __future__ import annotations

import os
import tempfile
import tomllib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated

from hyperdjango.command_config import MASKED, Configured
from hyperdjango.commands import command, command_group
from hyperdjango.site_config import SecretField
from hyperdjango.testkit import check, finish, invoke_command, run_main

#: What each run of the commands below saw, newest last.
SEEN: list[object] = []


@dataclass(frozen=True, slots=True)
class Pool:
    size: Annotated[int, "connections per worker"] = 4
    timeout: float = 2.5


@dataclass(frozen=True, slots=True)
class Settings:
    queue: Annotated[tuple[str, ...], "queues to staff"] = ("default",)
    check_interval: Annotated[float, "seconds between polls"] = 5.0
    reload: bool = False
    tags: frozenset[str] = frozenset()
    token: str = SecretField(default="")
    pool: Pool = field(default_factory=Pool)


@command(name="cfgtest run")
def run_cmd(settings: Annotated[Settings, Configured(env_prefix="CFGTEST")]) -> None:
    SEEN.append(settings)


@command(name="cfgtest tabled")
def tabled_cmd(
    settings: Annotated[Settings, Configured(env_prefix="CFGTAB", table="worker")],
) -> None:
    SEEN.append(settings)


#: Where the default-file command looks; set per check.
DEFAULT_FILE_DIR = Path(tempfile.mkdtemp(prefix="cfgtest_default_"))


@command(name="cfgtest defaulted")
def defaulted_cmd(
    settings: Annotated[
        Settings, Configured(default_file=str(DEFAULT_FILE_DIR / "app.toml"))
    ],
) -> None:
    SEEN.append(settings)


@dataclass(frozen=True, slots=True)
class GroupOpts:
    config: str | None = None


command_group("cfggroup", "a group that names the file", options=GroupOpts)


@command(name="cfggroup run")
def grouped_cmd(
    opts: GroupOpts,
    settings: Annotated[Settings, Configured(table="worker")],
) -> None:
    SEEN.append(settings)


@contextmanager
def toml_file(text: str) -> Iterator[str]:
    with tempfile.TemporaryDirectory() as tmp:
        path = Path(tmp) / "cfg.toml"
        path.write_text(text)
        yield str(path)


@contextmanager
def env(**values: str) -> Iterator[None]:
    saved = {k: os.environ.get(k) for k in values}
    os.environ.update(values)
    try:
        yield
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


def last() -> Settings:
    value = SEEN[-1]
    assert isinstance(value, Settings)
    return value


def check_precedence() -> None:
    run = invoke_command(["cfgtest", "run"])
    check(
        "no file, no env, no flags: the defaults",
        run.exit_code == 0 and last() == Settings(),
        run.output,
    )

    with toml_file(
        'check_interval = 1.5\nqueue = ["mail", "sms"]\n[pool]\nsize = 9\n'
    ) as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        s = last()
        check(
            "the file sets what it says, defaults stand for the rest",
            run.exit_code == 0
            and s.check_interval == 1.5
            and s.queue == ("mail", "sms")
            and s.pool == Pool(size=9, timeout=2.5),
            (run.output, s),
        )
        with env(CFGTEST_CHECK_INTERVAL="3", CFGTEST_POOL_SIZE="12"):
            invoke_command(["cfgtest", "run", "--config", path])
            s = last()
            check(
                "the environment overrides the file (nested: PREFIX_SECTION_FIELD)",
                s.check_interval == 3.0
                and s.pool.size == 12
                and s.queue == ("mail", "sms"),
                s,
            )
            invoke_command(
                [
                    "cfgtest",
                    "run",
                    "--config",
                    path,
                    "--check-interval",
                    "0.25",
                    "--pool.size",
                    "2",
                ]
            )
            s = last()
            check(
                "a flag overrides the environment; dotted for a nested field",
                s.check_interval == 0.25 and s.pool.size == 2,
                s,
            )
            check(
                "an unsaid flag leaves the lower layers standing",
                s.queue == ("mail", "sms"),
                s,
            )

    invoke_command(
        ["cfgtest", "run", "--queue", "a", "--queue", "b", "--reload", "--tags", "x"]
    )
    s = last()
    check(
        "a tuple field is a repeated flag, a bool a flag, a frozenset keeps its type",
        s.queue == ("a", "b") and s.reload is True and s.tags == frozenset({"x"}),
        s,
    )
    with toml_file("reload = true\n") as path:
        invoke_command(["cfgtest", "run", "--config", path, "--no-reload"])
        check(
            "--no-x turns off what the file turned on", last().reload is False, last()
        )


def check_table() -> None:
    with toml_file('name = "shared"\n[worker]\ncheck_interval = 7.0\n') as path:
        run = invoke_command(["cfgtest", "tabled", "--config", path])
        check(
            "Configured(table=) reads its table and ignores the rest of the file",
            run.exit_code == 0 and last().check_interval == 7.0,
            run.output,
        )


def check_refusals() -> None:
    with toml_file("check_intervall = 1\n") as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "an unknown key is a usage error naming the near miss",
            run.exit_code == 2 and "check_intervall" in run.stderr,
            run.stderr,
        )
    with toml_file('check_interval = "soon"\n') as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a value of the wrong type is a usage error naming the key",
            run.exit_code == 2 and "check_interval" in run.stderr,
            run.stderr,
        )
    run = invoke_command(["cfgtest", "run", "--config", "/nonexistent/cfg.toml"])
    check(
        "a missing file is a usage error",
        run.exit_code == 2 and "does not exist" in run.stderr,
        run.stderr,
    )
    with toml_file("this is = = not toml\n") as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a file that is not TOML is a usage error",
            run.exit_code == 2 and "not TOML" in run.stderr,
            run.stderr,
        )
    run = invoke_command(["cfgtest", "run", "--pool.size", "many"])
    check("a flag of the wrong type is a usage error", run.exit_code == 2, run.stderr)


def check_print_config() -> None:
    before = len(SEEN)
    with toml_file(
        'token = "s3cret-value"\nqueue = ["mail"]\n[pool]\nsize = 3\n'
    ) as path:
        run = invoke_command(
            [
                "cfgtest",
                "run",
                "--config",
                path,
                "--check-interval",
                "9",
                "--print-config",
            ]
        )
    check(
        "--print-config exits 0 without running the command",
        run.exit_code == 0 and len(SEEN) == before,
        run.output,
    )
    printed = tomllib.loads(run.stdout)
    check(
        "the printed TOML reads back as the effective configuration",
        printed["check_interval"] == 9.0
        and printed["queue"] == ["mail"]
        and printed["pool"] == {"size": 3, "timeout": 2.5},
        run.stdout,
    )
    check(
        "a secret is masked",
        printed["token"] == MASKED and "s3cret" not in run.stdout,
        run.stdout,
    )
    check(
        "each key's source follows it: the flag, the file, the default",
        "check_interval = 9.0  # --check-interval" in run.stdout
        and f"size = 3  # {path}" in run.stdout
        and "timeout = 2.5  # default" in run.stdout
        and "reload = false  # default" in run.stdout,
        run.stdout,
    )
    os.environ["CFGTEST_RELOAD"] = "true"
    try:
        run = invoke_command(["cfgtest", "run", "--print-config"])
    finally:
        del os.environ["CFGTEST_RELOAD"]
    check(
        "a key its variable set names the variable",
        "reload = true  # CFGTEST_RELOAD" in run.stdout,
        run.stdout,
    )
    run = invoke_command(["cfgtest", "tabled", "--print-config"])
    check(
        "a tabled configuration prints under its table",
        run.exit_code == 0 and "worker" in tomllib.loads(run.stdout),
        run.stdout,
    )


def check_strings_round_trip() -> None:
    hostile = 'q"uo\\te\nnew\tline\x01ctl\x7fdel é ☃ ]] = ['
    run = invoke_command(["cfgtest", "run", "--queue", hostile, "--print-config"])
    check(
        "a string with quotes, backslashes and control characters prints as "
        "TOML that reads back as itself",
        run.exit_code == 0 and tomllib.loads(run.stdout)["queue"] == [hostile],
        run.stdout,
    )


def check_group_file_option() -> None:
    with toml_file("[worker]\ncheck_interval = 4.0\n") as path:
        run = invoke_command(["cfggroup", "--config", path, "run"])
        check(
            "a group's option names the file when the group declares it",
            run.exit_code == 0 and last().check_interval == 4.0,
            run.output,
        )


def check_default_file() -> None:
    default = DEFAULT_FILE_DIR / "app.toml"
    default.unlink(missing_ok=True)
    run = invoke_command(["cfgtest", "defaulted"])
    check(
        "an absent default file is no error",
        run.exit_code == 0 and last() == Settings(),
        run.output,
    )
    default.write_text("check_interval = 8.0\n")
    invoke_command(["cfgtest", "defaulted"])
    check("a present default file is read", last().check_interval == 8.0, last())
    with toml_file("check_interval = 2.0\n") as path:
        invoke_command(["cfgtest", "defaulted", "--config", path])
        check(
            "a named file wins over the default", last().check_interval == 2.0, last()
        )
    default.unlink()


def check_help() -> None:
    run = invoke_command(["cfgtest", "run", "--help"])
    check(
        "--help lists the configuration's flags and its precedence",
        run.exit_code == 0
        and "--pool.size" in run.stdout
        and "--check-interval" in run.stdout
        and "CFGTEST_*" in run.stdout
        and "--print-config" in run.stdout,
        run.stdout,
    )


def check_env_references() -> None:
    with (
        env(CFGREF_TOKEN="tok-123", CFGREF_QUEUE="mail"),
        toml_file(
            'token = "${CFGREF_TOKEN}"\n'
            'queue = ["${CFGREF_QUEUE}", "pre-${CFGREF_QUEUE}-post"]\n'
            "[pool]\n"
            "size = 3\n"
        ) as path,
    ):
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a ${NAME} is its variable's value: a whole value, part of one, in an array",
            run.exit_code == 0
            and last().token == "tok-123"
            and last().queue == ("mail", "pre-mail-post"),
            run.output,
        )
    with env(CFGREF_TOKEN="tok-123"), toml_file('token = "$${CFGREF_TOKEN}"\n') as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "$${ is a literal ${",
            run.exit_code == 0 and last().token == "${CFGREF_TOKEN}",
            run.output,
        )
    os.environ.pop("CFGREF_UNSET_VARIABLE", None)
    with toml_file('token = "${CFGREF_UNSET_VARIABLE}"\n') as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "an unset variable is a usage error naming it, never an empty string",
            run.exit_code == 2
            and "CFGREF_UNSET_VARIABLE" in run.stderr
            and "not set" in run.stderr,
            run.stderr,
        )
    with env(CFGREF_EMPTY=""), toml_file('token = "${CFGREF_EMPTY}"\n') as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a variable set to the empty string is that string",
            run.exit_code == 0 and last().token == "",
            run.output,
        )
    with toml_file('token = "${not closed"\n') as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a ${ that is not a reference is refused, naming the key",
            run.exit_code == 2 and "token" in run.stderr,
            run.stderr,
        )
    with env(CFGREF_POOL="9"), toml_file('[pool]\nsize = "${CFGREF_POOL}"\n') as path:
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a reference is a string: an int field refuses it by name",
            run.exit_code == 2 and "pool.size" in run.stderr,
            run.stderr,
        )
    with (
        env(CFGREF_TOKEN="$${CFGREF_OTHER}"),
        toml_file('token = "${CFGREF_TOKEN}"\n') as path,
    ):
        run = invoke_command(["cfgtest", "run", "--config", path])
        check(
            "a value from the environment is inserted as it is, not expanded again",
            run.exit_code == 0 and last().token == "$${CFGREF_OTHER}",
            run.output,
        )


def check_declaration() -> None:
    try:

        @command(name="cfgtest bad")
        def bad(settings: Annotated[int, Configured()]) -> None:
            return None

        refused = False
    except TypeError:
        refused = True
    check("Configured on something that is not a dataclass is refused", refused)


def main() -> bool:
    check_precedence()
    check_table()
    check_refusals()
    check_print_config()
    check_strings_round_trip()
    check_group_file_option()
    check_default_file()
    check_env_references()
    check_help()
    check_declaration()
    return finish()


if __name__ == "__main__":
    run_main(main)
