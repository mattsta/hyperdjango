#!/usr/bin/env python3
# hyper-test: unit
"""Declared bounds, the shutdown budget and the release version have one authority each.

What was wrong. Three places declared a rule and a second place then ignored it.

``SettingDefinition.min_value`` / ``max_value`` were applied only where
``validate_settings`` was called, which the env tier never is: a ``HYPER_*``
variable had its TYPE coerced and its RANGE dropped on the floor. So
``HYPER_MAX_BODY_SIZE=0`` resolved to 0 against a declared minimum of 1, the
ASGI bridge rejected every request carrying a body with 413, and the native
server — which reads 0 as "unset" — kept its own compiled default and changed
nothing. Neither layer said a word, and ``app.py`` stated the opposite as fact
in a comment ("conf rejects 0").

Both systemd unit generators (now one, ``services_systemd.render_unit``)
emitted ``TimeoutStopSec=30``, the same literal as
the native server's ``DRAIN_TIMEOUT_S``. The Python teardown — ``on_shutdown``
hooks, the background-subsystem drain, every pool disconnect — only begins once
the native drain returns, so a deployment whose in-flight requests used the
whole drain window was SIGKILLed at the exact moment the drain gave up, before
one hook ran.

``hyper release --apply`` rewrote the ``version`` line of ``pyproject.toml``
and nothing else, while ``hyperdjango/__init__.py`` held a literal
``__version__`` — the string ``hyper version``, the shell banner and every
doctor report print. After a release the running process reported the previous
version.

Enforcing the bound at the env tier then needed the second half of the rule,
because "outside the range" does not mean the same thing for every setting.
``MAX_BODY_SIZE=0`` must be refused — clamping it to its minimum of 1 byte would
413 every request carrying a body. ``THREAD_POOL_SIZE=999999`` must pass the env tier
untouched — the resolver it feeds caps an explicit value at the hard ceiling
and reports that it did, and boot validation names the fat-finger before a
server is built; refusing it at the env tier would start the server at the
DEFAULT and silence that boot refusal. Each setting declares which it is, in
one field.

What this proves. An out-of-range env value is refused by NAME at the env tier
and the default applies, or passes through for the settings that declare a
clamping resolver, whose bound boot validation still enforces; a generated unit
file's ``TimeoutStopSec`` is the native drain window plus the declared hook
budget, for two different values of that setting, and the Python mirror of the
drain window still equals the Zig constant; and ``hyper release`` moves every
version authority to the same stamp and refuses outright, writing nothing, when
two authorities disagree.

Measured peak RSS: below the runner's sampler resolution; the file writes a few
small files in temporary directories and runs two short subprocesses.
"""

import subprocess
import tempfile
from pathlib import Path

from hyperdjango.capacity import POOL_EXPLICIT_MAX, WORKER_HARD_MAX
from hyperdjango.cli import collect_version_authorities
from hyperdjango.conf import (
    DEFAULTS,
    NATIVE_DRAIN_TIMEOUT_S,
    SETTING_DEFINITIONS,
    load_env_settings,
    range_refusal,
    resolve_shutdown_budget,
    resolve_thread_count,
    validate_settings,
)
from hyperdjango.services_systemd import no_database_gate
from hyperdjango.systemd import render_app_unit
from hyperdjango.testkit import check, finish, override_setting, run_main

_REPO = Path(__file__).resolve().parent.parent
_ZIG_SERVER = _REPO / "zig" / "src" / "server.zig"


def check_env_tier_enforces_declared_bounds() -> None:
    below = load_env_settings(env={"HYPER_MAX_BODY_SIZE": "0"})
    check(
        "HYPER_MAX_BODY_SIZE=0 is refused: it never reaches the override cache",
        "MAX_BODY_SIZE" not in below,
        f"{below}",
    )
    # A clamping setting is passed through untouched by the ENV tier: its
    # resolver folds the value to the hard ceiling (`test_capacity_scaling`
    # proves that), and boot validation still names the fat-finger before a
    # server is built (`test_startup_validation`, `test_secret_key_refusal`).
    # Clamping it here would silence the boot refusal those files guard.
    above = load_env_settings(env={"HYPER_THREAD_POOL_SIZE": "99999"})
    check(
        "HYPER_THREAD_POOL_SIZE=99999 passes through: the resolver clamps it",
        above.get("THREAD_POOL_SIZE") == 99999,
        f"{above}",
    )
    check(
        "and boot validation still refuses it by name",
        any(
            "THREAD_POOL_SIZE" in e
            for e in validate_settings({"THREAD_POOL_SIZE": 99999})
        ),
        f"resolver ceiling {WORKER_HARD_MAX}",
    )
    pool = load_env_settings(env={"HYPER_POOL_SIZE": "99999"})
    check(
        "HYPER_POOL_SIZE=99999 passes through the same way",
        pool.get("POOL_SIZE") == 99999,
        f"{pool}; resolver ceiling {POOL_EXPLICIT_MAX}",
    )
    auto = load_env_settings(env={"HYPER_THREAD_POOL_SIZE": "0"})
    check(
        "HYPER_THREAD_POOL_SIZE=0 means auto and is inside the range",
        auto.get("THREAD_POOL_SIZE") == 0,
        f"{auto}",
    )
    inside = load_env_settings(env={"HYPER_MAX_BODY_SIZE": "1048576"})
    check(
        "a value inside the declared range still resolves",
        inside.get("MAX_BODY_SIZE") == 1048576,
        f"{inside}",
    )
    malformed = load_env_settings(env={"HYPER_MAX_BODY_SIZE": "banana"})
    check(
        "a malformed value is still refused the way it always was",
        "MAX_BODY_SIZE" not in malformed,
        f"{malformed}",
    )

    body = SETTING_DEFINITIONS["MAX_BODY_SIZE"]
    check(
        "the refusal names the bound it broke",
        range_refusal(body, 0) == "value 0 is below minimum 1",
        f"{range_refusal(body, 0)}",
    )
    check(
        "a value inside the range has no refusal",
        range_refusal(body, 1048576) is None,
    )
    pool_min = SETTING_DEFINITIONS["POOL_MIN_SIZE"]
    check(
        "the maximum is enforced by the same rule",
        range_refusal(pool_min, 99999)
        == f"value 99999 is above maximum {pool_min.max_value}",
        f"{range_refusal(pool_min, 99999)}",
    )
    check(
        "a non-numeric value is not a range question",
        range_refusal(SETTING_DEFINITIONS["LOG_LEVEL"], "INFO") is None,
    )

    # The other half of the same declaration: a setting whose resolver clamps
    # says so. The bound is still a bound — boot validation refuses a value
    # past it by name — only the ENV tier's handling differs (pass-through,
    # checked above), because the resolver folds it and the boot check names it.
    threads = SETTING_DEFINITIONS["THREAD_POOL_SIZE"]
    check(
        "a clamping setting declares that it clamps",
        threads.out_of_range == "clamp",
        f"{threads.out_of_range}",
    )
    check(
        "and a value past its bound is still named by the one range rule",
        range_refusal(threads, 99999)
        == f"value 99999 is above maximum {threads.max_value}",
        f"{range_refusal(threads, 99999)}",
    )


def check_every_env_default_is_inside_its_own_bounds() -> None:
    """The bound now bites, so a shipped default outside it would break boot."""
    offenders = [
        f"{name}={value!r} {range_refusal(defn, value)}"
        for name, defn in SETTING_DEFINITIONS.items()
        if (value := DEFAULTS.get(name, defn.default)) is not None
        and range_refusal(defn, value) is not None
    ]
    check(
        "every shipped default satisfies the bounds it declares",
        offenders == [],
        f"{offenders}",
    )


def _unit_stop_timeout(unit: str) -> int:
    for line in unit.splitlines():
        if line.startswith("TimeoutStopSec="):
            return int(line.split("=", 1)[1])
    raise AssertionError(f"no TimeoutStopSec in unit:\n{unit}")


def _render_systemd_unit() -> str:
    return render_app_unit(
        service_name="hyperdjango-demo",
        app="app:app",
        host="0.0.0.0",
        port=8000,
        run_as="hyper",
        workdir=Path("/srv/demo"),
        env_path=Path("/etc/hyperdjango/demo.env"),
        python="/usr/bin/python3",
        postgres=no_database_gate("test"),
        thread_capacity=resolve_thread_count(),
    )


def check_stop_timeout_is_drain_plus_hook_budget() -> None:
    check(
        "the Python mirror of the native drain window equals the Zig constant",
        f"const DRAIN_TIMEOUT_S: u64 = {NATIVE_DRAIN_TIMEOUT_S};"
        in _ZIG_SERVER.read_text(encoding="utf-8"),
        f"NATIVE_DRAIN_TIMEOUT_S={NATIVE_DRAIN_TIMEOUT_S}",
    )

    for budget in (15, 90):
        with override_setting("SHUTDOWN_HOOK_BUDGET_SECONDS", budget):
            resolved = resolve_shutdown_budget()
            check(
                f"the budget with SHUTDOWN_HOOK_BUDGET_SECONDS={budget} is drain + hooks",
                resolved.stop_timeout_seconds == NATIVE_DRAIN_TIMEOUT_S + budget,
                f"{resolved}",
            )
            stop = _unit_stop_timeout(_render_systemd_unit())
            check(
                f"the generated unit's TimeoutStopSec is {NATIVE_DRAIN_TIMEOUT_S}+{budget}",
                stop == NATIVE_DRAIN_TIMEOUT_S + budget,
                f"TimeoutStopSec={stop}",
            )
            check(
                "the stop timeout outlasts the native drain, leaving room for the "
                "shutdown hooks and pool disconnect",
                stop > NATIVE_DRAIN_TIMEOUT_S,
                f"TimeoutStopSec={stop} vs drain {NATIVE_DRAIN_TIMEOUT_S}",
            )


def _scratch_release_tree(tmp: Path, pyproject_version: str, dunder: str) -> Path:
    pyproject = tmp / "pyproject.toml"
    pyproject.write_text(
        f'[project]\nname = "demo"\nversion = "{pyproject_version}"\n',
        encoding="utf-8",
    )
    package = tmp / "hyperdjango"
    package.mkdir(exist_ok=True)
    (package / "__init__.py").write_text(
        f'"""demo package."""\n\n__version__ = "{dunder}"\n', encoding="utf-8"
    )
    return pyproject


def _run_release(pyproject: Path, apply: bool) -> subprocess.CompletedProcess[str]:
    argv = ["uv", "run", "hyper", "release", "--pyproject", str(pyproject)]
    if apply:
        argv.append("--apply")
    return subprocess.run(argv, capture_output=True, text=True, timeout=120)


def check_release_moves_every_version_authority() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        pyproject = _scratch_release_tree(tmp, "0.18.0", "0.18.0")
        dunder_file = tmp / "hyperdjango" / "__init__.py"

        found = collect_version_authorities(pyproject)
        check(
            "both files are recognised as version authorities",
            [a.label for a in found]
            == ["pyproject.toml", "hyperdjango/__init__.py __version__"],
            f"{[a.label for a in found]}",
        )

        dry = _run_release(pyproject, apply=False)
        check("a dry run exits 0", dry.returncode == 0, dry.stderr[-400:])
        check(
            "a dry run names every authority it would move",
            "pyproject.toml" in dry.stdout and "__version__" in dry.stdout,
            dry.stdout,
        )
        check(
            "a dry run writes nothing",
            'version = "0.18.0"' in pyproject.read_text()
            and '__version__ = "0.18.0"' in dunder_file.read_text(),
        )

        applied = _run_release(pyproject, apply=True)
        check("apply exits 0", applied.returncode == 0, applied.stderr[-400:])
        moved = collect_version_authorities(pyproject)
        stamps = {a.version for a in moved}
        check(
            "every authority now states the same, freshly minted stamp",
            len(stamps) == 1
            and len(next(iter(stamps))) == 17
            and next(iter(stamps)).isdigit(),
            f"{[(a.label, a.version) for a in moved]}",
        )
        check(
            "the package file keeps everything but its version line",
            '"""demo package."""' in dunder_file.read_text(),
            dunder_file.read_text(),
        )


def check_release_refuses_authorities_that_disagree() -> None:
    with tempfile.TemporaryDirectory() as td:
        tmp = Path(td)
        pyproject = _scratch_release_tree(tmp, "0.18.0", "0.17.3")
        dunder_file = tmp / "hyperdjango" / "__init__.py"

        refused = _run_release(pyproject, apply=True)
        check(
            "a disagreeing pair is refused non-zero",
            refused.returncode != 0,
            f"rc={refused.returncode} {refused.stdout}",
        )
        both = refused.stdout + refused.stderr
        check(
            "the refusal names both versions it found",
            "0.18.0" in both and "0.17.3" in both,
            both[-600:],
        )
        check(
            "nothing is written when the authorities disagree",
            'version = "0.18.0"' in pyproject.read_text()
            and '__version__ = "0.17.3"' in dunder_file.read_text(),
        )


def check_this_repo_agrees_with_itself() -> None:
    found = collect_version_authorities(_REPO / "pyproject.toml")
    stated = {a.label: a.version for a in found}
    check(
        "this checkout's version authorities agree",
        len(set(stated.values())) == 1,
        f"{stated}",
    )


def main() -> int:
    check_env_tier_enforces_declared_bounds()
    check_every_env_default_is_inside_its_own_bounds()
    check_stop_timeout_is_drain_plus_hook_budget()
    check_release_moves_every_version_authority()
    check_release_refuses_authorities_that_disagree()
    check_this_repo_agrees_with_itself()
    return finish()


if __name__ == "__main__":
    run_main(main)
