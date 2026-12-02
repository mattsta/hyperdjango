""" "No limit" is None, and its one spelling in text is ``none``.

A value whose "no limit" exists (a nullable setting, a ``T | None`` config
field, an ``int | None`` flag) takes None in Python and the literal ``none``
(:data:`hyperdjango.conf.NONE_LITERAL`) wherever it is written as text: a
``HYPER_*`` variable, a site/command TOML file, its ``PREFIX_*`` variable, a
command-line flag. ``0`` is not a spelling of none, and neither is an empty
value -- an unset shell variable expands to empty, and a typo must not
silently remove a limit.

What this proves, on one value of each kind (no database, no server):

* conf: ``HYPER_QUERY_TIMEOUT_MS=none`` is None; an empty value is refused
  (the setting keeps its default);
* site config: ``default_timeout_seconds = "none"`` in a jobs.toml
  ``[worker]`` table, and ``JOBS_WORKER_DEFAULT_TIMEOUT_SECONDS=none``, are
  None; a text field's ``"none"`` stays text;
* flags: ``hyper jobs worker --default-timeout-seconds none`` is None over a
  file that says 3600, and the help shows ``<int|none>``;
* the job deadline refuses 0 at every door (worker setting, enqueue, class);
* every registered setting whose description speaks of no limit (unlimited,
  no limit, no cap, no maximum) is nullable and never offers 0 as that
  spelling; the six that used to (TASK_MAX_PENDING_PER_OWNER,
  FILE_UPLOAD_MAX_SIZE, HTTP_MAX_PENDING, WEBSOCKET_MAX_CONNECTIONS,
  ORG_SESSION_MAX_MEMBERSHIPS, ORG_INVITES_PER_HOUR) read ``none`` as None and
  refuse 0 -- HTTP_MAX_PENDING's 0 is ``auto``, a different thing.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import hyperdjango.jobs.commands  # noqa: F401 -- registers the `hyper jobs` commands
from hyperdjango.commands import _parse_args, format_help, get_command
from hyperdjango.conf import (
    NONE_LITERAL,
    SETTING_DEFINITIONS,
    load_env_settings,
    range_refusal,
)
from hyperdjango.jobs.client import JobClient
from hyperdjango.jobs.config import WorkerSettings, load_jobs_config
from hyperdjango.jobs.pj import Job


def test_the_literal() -> None:
    assert NONE_LITERAL == "none"


def test_a_nullable_setting_reads_none_and_refuses_empty(tmp_path: Path) -> None:
    dotenv = tmp_path / ".env"  # an empty .env, so the cwd's is not read
    dotenv.write_text("")
    spelled = load_env_settings({"HYPER_QUERY_TIMEOUT_MS": "none"}, dotenv)
    assert "QUERY_TIMEOUT_MS" in spelled and spelled["QUERY_TIMEOUT_MS"] is None
    empty = load_env_settings({"HYPER_QUERY_TIMEOUT_MS": ""}, dotenv)
    assert "QUERY_TIMEOUT_MS" not in empty, "an empty value is not None"


def _jobs_toml(tmp_path: Path, worker: str) -> str:
    path = tmp_path / "jobs.toml"
    path.write_text(f"[worker]\n{worker}\n", encoding="utf-8")
    return str(path)


def test_a_toml_file_spells_none(tmp_path: Path) -> None:
    path = _jobs_toml(tmp_path, 'default_timeout_seconds = "none"')
    assert load_jobs_config(path).worker.default_timeout_seconds is None


def test_a_variable_spells_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("JOBS_WORKER_DEFAULT_TIMEOUT_SECONDS", NONE_LITERAL)
    path = _jobs_toml(tmp_path, "default_timeout_seconds = 3600")
    assert load_jobs_config(path).worker.default_timeout_seconds is None


def test_a_text_field_keeps_the_word(tmp_path: Path) -> None:
    path = tmp_path / "jobs.toml"
    path.write_text('app_version = "none"\n', encoding="utf-8")
    assert load_jobs_config(path).app_version == "none"


def test_a_flag_spells_none(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    path = _jobs_toml(tmp_path, "default_timeout_seconds = 3600")
    cmd = get_command("jobs worker")
    assert cmd is not None
    parsed = _parse_args(cmd, ["-c", path, "--default-timeout-seconds", "none"])
    assert isinstance(parsed, dict), parsed
    settings = [v for v in parsed.values() if isinstance(v, WorkerSettings)]
    assert len(settings) == 1 and settings[0].default_timeout_seconds is None
    unsaid = _parse_args(cmd, ["-c", path])
    assert isinstance(unsaid, dict), unsaid
    kept = [v for v in unsaid.values() if isinstance(v, WorkerSettings)]
    assert kept[0].default_timeout_seconds == 3600, "an unsaid flag keeps the file"
    assert "--default-timeout-seconds <float|none>" in format_help(cmd)


def test_a_non_nullable_flag_refuses_the_word(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    cmd = get_command("jobs worker")
    assert cmd is not None
    parsed = _parse_args(cmd, ["--max-attempts", "none"])
    assert isinstance(parsed, str) and "--max-attempts" in parsed


@pytest.mark.parametrize("bad", [0, -5])
def test_zero_is_no_spelling_of_none_for_a_job_deadline(bad: int) -> None:
    with pytest.raises(ValueError, match="default_timeout_seconds"):
        WorkerSettings(default_timeout_seconds=bad)
    with pytest.raises(ValueError, match="timeout_seconds"):
        JobClient.build_enqueue_row("J", timeout_seconds=bad)
    with pytest.raises(ValueError, match="timeout"):
        type("ZeroDeadline", (Job,), {"timeout_seconds": bad, "__module__": __name__})


#: Words a setting's description uses for "no limit".
_SAYS_NO_LIMIT = re.compile(r"unlimited|no limit|no cap\b|no maximum", re.IGNORECASE)
#: A description offering 0 as that spelling.
_ZERO_AS_NONE = re.compile(
    r"\b0 (=|means) *(unlimited|no |none|disable)|\b0 (imposes|disables)"
    r"|`0` (=|disables)",
    re.IGNORECASE,
)

#: The settings that spelled "no limit" 0 and now spell it ``none``.
_NO_LONGER_ZERO = (
    "TASK_MAX_PENDING_PER_OWNER",
    "FILE_UPLOAD_MAX_SIZE",
    "HTTP_MAX_PENDING",
    "WEBSOCKET_MAX_CONNECTIONS",
    "ORG_SESSION_MAX_MEMBERSHIPS",
    "ORG_INVITES_PER_HOUR",
)


def test_every_no_limit_setting_is_nullable_and_never_zero() -> None:
    speaking = {
        name: defn
        for name, defn in SETTING_DEFINITIONS.items()
        if _SAYS_NO_LIMIT.search(defn.description)
    }
    assert speaking, "the scan found no setting: the pattern reads nothing"
    not_nullable = sorted(n for n, d in speaking.items() if not d.nullable)
    assert not not_nullable, (
        f"settings describing a 'no limit' that cannot be None: {not_nullable}"
    )
    zero = sorted(n for n, d in speaking.items() if _ZERO_AS_NONE.search(d.description))
    assert not zero, f"settings offering 0 as 'no limit': {zero}"


@pytest.mark.parametrize("name", _NO_LONGER_ZERO)
def test_the_former_zero_settings_read_none_and_refuse_zero(
    name: str, tmp_path: Path
) -> None:
    defn = SETTING_DEFINITIONS[name]
    assert defn.nullable, name
    dotenv = tmp_path / ".env"
    dotenv.write_text("")
    spelled = load_env_settings({f"HYPER_{name}": NONE_LITERAL}, dotenv)
    assert name in spelled and spelled[name] is None, spelled
    if name == "HTTP_MAX_PENDING":
        # 0 is auto (workers x 8) here, not a spelling of no limit
        assert range_refusal(defn, 0) is None
        return
    assert range_refusal(defn, 0) is not None, f"{name}=0 must be refused"
    zero = load_env_settings({f"HYPER_{name}": "0"}, dotenv)
    assert name not in zero, f"HYPER_{name}=0 must not be taken as a value"
