"""
Native build variants: three optimize modes coexist, and the one loaded is the
one asked for.

# hyper-test: unit

Run: uv run hyper-test native_build_variant

ReleaseFast compiles Zig's bounds, overflow and illegal-behaviour checks out.
An index past the end of a fixed buffer therefore writes whatever it lands on
and the process continues, so a suite that has only ever run against
ReleaseFast has never asked the question those checks answer. Building a
diagnostic mode used to OVERWRITE the production extension at the one filename
the package imports, so a machine held exactly one mode and each switch cost a
full rebuild — which is most of why the suite had never been run under Debug at
all.

Each mode now installs under its own name, and HYPER_NATIVE_BUILD selects which
file `hyperdjango._hyperdjango_native` resolves to. The dangerous failure is a
QUIET one: asking for Debug, silently getting the ReleaseFast file that is
certainly present, and reading a green run as evidence about bounds checks it
never exercised. So the refusal is the property under test as much as the
selection is.

What this proves, on outcomes a caller can observe:
  - the production variant keeps the historical untagged filename and every
    other variant is tagged, so they can sit in one directory;
  - resolving a variant whose file is absent raises, naming that variant, its
    missing path and the command that builds it — and does NOT return the
    release file sitting next to it;
  - an unrecognised HYPER_NATIVE_BUILD value is refused rather than rounded to
    the default;
  - in a real interpreter, for every variant actually built in this checkout,
    `hyperdjango.native.build_mode` reports that variant's Zig optimize mode
    and the loaded module's __file__ is that variant's file.

Reverting the refusal to a fall-back, or the finder to a no-op, fails this.

Peak RSS from the run JSON: 0.0 MB over 0 samples — the file runs in ~0.3 s,
below the sampler's half-second tick, and never builds an input larger than an
empty file.
"""

import json
import subprocess
import sys
import tempfile
from pathlib import Path

from hyperdjango._native_variant import (
    BUILD_ENV_VAR,
    RELEASE_VARIANT,
    VARIANT_BUILD_COMMANDS,
    VARIANT_OPTIMIZE_MODES,
    NativeVariantError,
    companion_library_name,
    extension_suffix,
    requested_variant,
    resolve,
    variant_filename,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: This file only spawns short probe processes and writes a few empty files; a
#: 256 MiB data ceiling on itself is far above that and far below the host.
SELF_DATA_BUDGET_BYTES = 256 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)

_PROJECT = Path(__file__).resolve().parent.parent
_PACKAGE = _PROJECT / "hyperdjango"

#: Printed by the probe below, read back as JSON by every live check.
_PROBE = """
import json, sys
import hyperdjango.native as native
print(json.dumps({
    "build_mode": native.build_mode,
    "is_release_build": native.is_release_build,
    "file": sys.modules["hyperdjango._hyperdjango_native"].__file__,
}))
"""


def _probe(variant: str | None) -> subprocess.CompletedProcess:
    """Import the package in a fresh interpreter under one HYPER_NATIVE_BUILD."""
    with tempfile.TemporaryDirectory() as tmp:
        script = Path(tmp) / "probe.py"
        script.write_text(_PROBE, encoding="utf-8")
        env = {
            "PATH": "/usr/bin:/bin",
            "HOME": str(Path.home()),
        }
        if variant is not None:
            env[BUILD_ENV_VAR] = variant
        return subprocess.run(
            [sys.executable, str(script)],
            cwd=str(_PROJECT),
            capture_output=True,
            text=True,
            timeout=120,
            env=env,
        )


def _check_filenames_can_coexist() -> None:
    """Production keeps the untagged name; every other variant is tagged."""
    suffix = extension_suffix()
    names = {v: variant_filename(v, suffix) for v in VARIANT_OPTIMIZE_MODES}
    check(
        "the production variant keeps the historical untagged filename",
        names[RELEASE_VARIANT] == f"_hyperdjango_native{suffix}",
        names[RELEASE_VARIANT],
    )
    check(
        "every variant installs under a distinct filename",
        len(set(names.values())) == len(names),
        str(names),
    )
    for variant in VARIANT_OPTIMIZE_MODES:
        if variant == RELEASE_VARIANT:
            continue
        check(
            f"the {variant} filename is tagged with its variant",
            f".{variant}" in names[variant],
            names[variant],
        )
    libs = {v: companion_library_name(v, ".dylib") for v in VARIANT_OPTIMIZE_MODES}
    check(
        "each variant's companion library carries its own install name",
        len(set(libs.values())) == len(libs),
        str(libs),
    )


def _check_absent_variant_refuses_by_name() -> None:
    """A variant that is not built raises, and never yields another variant.

    Driven against a directory holding ONLY the release file — the exact shape
    of a checkout where someone asks for Debug without building it. Returning
    the release file here is the silent failure this whole mechanism exists to
    prevent, so it is asserted as an outcome: what came back, not merely that
    something was raised.
    """
    suffix = extension_suffix()
    with tempfile.TemporaryDirectory() as tmp:
        pkg = Path(tmp)
        release_file = pkg / variant_filename(RELEASE_VARIANT, suffix)
        release_file.write_bytes(b"")

        resolved = resolve(RELEASE_VARIANT, pkg, suffix)
        check(
            "the built variant resolves to its own file",
            resolved.path == release_file and resolved.name == RELEASE_VARIANT,
            str(resolved),
        )

        for variant in ("debug", "releasesafe"):
            raised: NativeVariantError | None = None
            returned: str | None = None
            try:
                returned = str(resolve(variant, pkg, suffix).path)
            except NativeVariantError as exc:
                raised = exc
            check(
                f"an unbuilt {variant} variant does not resolve to the release file",
                returned is None,
                f"returned {returned}",
            )
            check(
                f"an unbuilt {variant} variant is refused",
                raised is not None,
                "no NativeVariantError raised",
            )
            if raised is None:
                continue
            message = str(raised)
            check(
                f"the {variant} refusal names the variant",
                variant in message,
                message,
            )
            check(
                f"the {variant} refusal names the file it wanted",
                variant_filename(variant, suffix) in message,
                message,
            )
            check(
                f"the {variant} refusal names the command that builds it",
                VARIANT_BUILD_COMMANDS[variant] in message,
                message,
            )


def _check_unrecognised_value_is_refused() -> None:
    """A typo'd HYPER_NATIVE_BUILD is an error, not a silent default."""
    check(
        "an unset variable means the production variant",
        requested_variant({}) == RELEASE_VARIANT,
        requested_variant({}),
    )
    check(
        "an empty variable means the production variant",
        requested_variant({BUILD_ENV_VAR: "  "}) == RELEASE_VARIANT,
        requested_variant({BUILD_ENV_VAR: "  "}),
    )
    check(
        "case and padding do not change which variant is named",
        requested_variant({BUILD_ENV_VAR: " Debug "}) == "debug",
        requested_variant({BUILD_ENV_VAR: " Debug "}),
    )
    rounded: str | None = None
    try:
        rounded = requested_variant({BUILD_ENV_VAR: "relesefast"})
    except ValueError as exc:
        message = str(exc)
        check(
            "a typo'd variant names the accepted values",
            all(v in message for v in VARIANT_OPTIMIZE_MODES),
            message,
        )
    check(
        "a typo'd variant is not rounded to a variant that exists",
        rounded is None,
        f"rounded to {rounded}",
    )


def _check_loaded_mode_follows_the_variable() -> None:
    """Every variant built in this checkout loads, and reports itself."""
    suffix = extension_suffix()
    built = [
        variant
        for variant in sorted(VARIANT_OPTIMIZE_MODES)
        if (_PACKAGE / variant_filename(variant, suffix)).is_file()
    ]
    # A checkout holds whichever variants were built: a developer's all three,
    # CI's Debug rung only Debug. Each outcome below is checked for the set
    # that is actually here.
    check("at least one variant is built", bool(built), f"built variants: {built}")
    print(f"  variants built in this checkout: {', '.join(built)}")

    default = _probe(None)
    if RELEASE_VARIANT not in built:
        check(
            "with no production build, an unset variable refuses, naming it",
            default.returncode != 0
            and RELEASE_VARIANT in default.stderr
            and "not built" in default.stderr,
            default.stderr[-400:],
        )
    else:
        check(
            "an unset variable imports the package cleanly",
            default.returncode == 0,
            default.stderr[-400:],
        )
    if default.returncode == 0:
        payload = json.loads(default.stdout.strip().splitlines()[-1])
        check(
            "an unset variable loads the production file",
            Path(payload["file"]).name == variant_filename(RELEASE_VARIANT, suffix),
            payload["file"],
        )

    for variant in built:
        result = _probe(variant)
        check(
            f"{BUILD_ENV_VAR}={variant} imports the package cleanly",
            result.returncode == 0,
            result.stderr[-400:],
        )
        if result.returncode != 0:
            continue
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        check(
            f"{BUILD_ENV_VAR}={variant} loads that variant's file",
            Path(payload["file"]).name == variant_filename(variant, suffix),
            payload["file"],
        )
        check(
            f"{BUILD_ENV_VAR}={variant} reports the loaded optimize mode",
            payload["build_mode"] == VARIANT_OPTIMIZE_MODES[variant],
            f"build_mode={payload['build_mode']}, "
            f"expected {VARIANT_OPTIMIZE_MODES[variant]}",
        )
        check(
            f"{BUILD_ENV_VAR}={variant} reports is_release_build consistently",
            payload["is_release_build"] == (variant != "debug"),
            f"is_release_build={payload['is_release_build']}",
        )

    unbuilt = [v for v in sorted(VARIANT_OPTIMIZE_MODES) if v not in built]
    for variant in unbuilt:
        result = _probe(variant)
        check(
            f"{BUILD_ENV_VAR}={variant} fails when that variant is not built",
            result.returncode != 0,
            result.stdout[-400:],
        )
        check(
            f"{BUILD_ENV_VAR}={variant} says which build is missing",
            variant in result.stderr and "not built" in result.stderr,
            result.stderr[-400:],
        )


def main() -> int:
    _check_filenames_can_coexist()
    _check_absent_variant_refuses_by_name()
    _check_unrecognised_value_is_refused()
    _check_loaded_mode_follows_the_variable()
    return finish()


if __name__ == "__main__":
    run_main(main)
