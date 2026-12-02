"""``load_site_config`` refuses what an operator did not mean.

A service declares its own configuration as a frozen ``SiteConfig`` subclass
loaded from TOML + ``{PREFIX}_*`` environment variables
(``hyperdjango.site_config.load_site_config``). The loader used to pass the
file through as written: a typo'd key silently disabled the setting, a quoted
number arrived as a string, an array of tables reached a nested dataclass as
raw dicts, and a top-level key written under a ``[table]`` header quietly
became part of that table. Found converting PyJobby's settings.

What this file holds, each refused by name (the file and the key):

- an unknown key, top-level or in a nested table, with the declared names,
  and a mis-cased key with the spelling it meant;
- a top-level setting written after a table header, named as such with the
  fix (move it above the first header);
- a value of the wrong type: a quoted number, a bool for an int, a scalar
  where a table goes, a list element of the wrong type, a value (from the
  file or a variable) outside a ``Literal[...]`` field's choices;
- and built, not refused: a TOML integer for a float field, a list for a
  tuple or frozenset field, an array of tables for a tuple of nested
  dataclasses, and a ``T | None`` field from the environment.

Peak RSS: under 100 MB (small TOML files, one at a time).

Run: uv run hyper-test site_config_strict
"""

# hyper-test: unit

from __future__ import annotations

import os
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

from hyperdjango.site_config import SiteConfig, load_site_config
from hyperdjango.testkit import check, finish, run_main

LOGS = Path(__file__).resolve().parent.parent / "logs"


@dataclass(frozen=True, slots=True)
class Site:
    host: str = ""
    port: int = 0


@dataclass(frozen=True, slots=True)
class Listen:
    sites: tuple[Site, ...] = ()
    paths: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class StrictConfig(SiteConfig):
    ceiling: int = 1000
    grace: float = 60.0
    label: str = ""
    tags: tuple[str, ...] = ()
    pinned: str | None = None
    mode: Literal["threads", "processes"] = "threads"
    listen: Listen = field(default_factory=Listen)


def _write(text: str) -> Path:
    LOGS.mkdir(exist_ok=True)
    path = LOGS / "test_site_config_strict.toml"
    path.write_text(text)
    return path


def _load(text: str) -> StrictConfig:
    return load_site_config(StrictConfig, "SCSTRICT", _write(text))


def _refusal(build: Callable[[], StrictConfig]) -> str | None:
    try:
        build()
    except (ValueError, TypeError) as exc:
        return str(exc)
    return None


def check_refusals() -> None:
    for what, text, expect in (
        ("an unknown top-level key", "ceilng = 5\n", "unknown setting `ceilng`"),
        (
            "a mis-cased key, with its spelling",
            "CEILING = 5\n",
            "did you mean `ceiling`",
        ),
        (
            "an unknown key in a nested table",
            "[listen]\nsitez = []\n",
            "unknown setting `listen.sitez`",
        ),
        (
            "a top-level setting written under a table header",
            "[listen]\nceiling = 5\n",
            "written after the [listen] header",
        ),
        ("a quoted number", 'ceiling = "5"\n', "`ceiling` is int, got str"),
        ("a bool for an int", "ceiling = true\n", "`ceiling` is int, got bool"),
        ("a scalar where a table goes", "listen = 3\n", "`listen` is a table"),
        (
            "a list element of the wrong type",
            "tags = [1]\n",
            "`tags[0]` is str, got int",
        ),
        (
            "a field of a table in an array of tables",
            '[listen]\nsites = [{ host = "h", port = "80" }]\n',
            "`listen.sites[0].port` is int, got str",
        ),
        (
            "an unknown key in a table of an array of tables",
            '[listen]\nsites = [{ hots = "h" }]\n',
            "unknown setting `listen.sites[0].hots`",
        ),
        (
            "a value outside a Literal field's choices, naming them",
            'mode = "fork"\n',
            "`mode` is one of 'threads', 'processes', got 'fork'",
        ),
        (
            "a Literal choice of the wrong type",
            "mode = 1\n",
            "`mode` is one of 'threads', 'processes', got 1",
        ),
    ):
        message = _refusal(lambda text=text: _load(text))
        check(
            f"refused: {what}",
            message is not None
            and expect in message
            and "test_site_config_strict.toml" in message,
            f"{message!r}",
        )


def check_built() -> None:
    loaded = _load(
        "grace = 30\n"
        'tags = ["a", "b"]\n'
        "[listen]\n"
        'paths = ["x", "y"]\n'
        'sites = [{ host = "127.0.0.1", port = 8080 }, { port = 9090 }]\n'
    )
    check(
        "a TOML integer is a float field's value",
        loaded.grace == 30.0 and isinstance(loaded.grace, float),
        f"{loaded.grace!r}",
    )
    check(
        "a list is a tuple field's value", loaded.tags == ("a", "b"), f"{loaded.tags!r}"
    )
    check(
        "a list is a frozenset field's value",
        loaded.listen.paths == frozenset({"x", "y"}),
        f"{loaded.listen.paths!r}",
    )
    check(
        "an array of tables is a tuple of nested dataclasses",
        loaded.listen.sites == (Site("127.0.0.1", 8080), Site("", 9090)),
        f"{loaded.listen.sites!r}",
    )
    os.environ["SCSTRICT_PINNED"] = "v1"
    try:
        from_env = load_site_config(StrictConfig, "SCSTRICT")
    finally:
        os.environ.pop("SCSTRICT_PINNED", None)
    check(
        "a `T | None` field is loaded from the environment",
        from_env.pinned == "v1",
        f"{from_env.pinned!r}",
    )
    check(
        "a `T | None` field left unset keeps its None default",
        load_site_config(StrictConfig, "SCSTRICT").pinned is None,
        "",
    )
    check(
        "a Literal field takes one of its choices from the file",
        _load('mode = "processes"\n').mode == "processes",
        "",
    )
    os.environ["SCSTRICT_MODE"] = "processes"
    try:
        literal_env = load_site_config(StrictConfig, "SCSTRICT").mode
    finally:
        os.environ.pop("SCSTRICT_MODE", None)
    check(
        "a Literal field takes one of its choices from the environment",
        literal_env == "processes",
        f"{literal_env!r}",
    )
    os.environ["SCSTRICT_MODE"] = "fork"
    try:
        env_refusal = _refusal(lambda: load_site_config(StrictConfig, "SCSTRICT"))
    finally:
        os.environ.pop("SCSTRICT_MODE", None)
    check(
        "a variable outside a Literal field's choices is refused by name",
        env_refusal is not None
        and "SCSTRICT_MODE is one of 'threads', 'processes', got 'fork'" in env_refusal,
        f"{env_refusal!r}",
    )


def main() -> bool:
    try:
        check_refusals()
        check_built()
    finally:
        (LOGS / "test_site_config_strict.toml").unlink(missing_ok=True)
    return finish()


if __name__ == "__main__":
    run_main(main)
