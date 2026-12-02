"""
Build the native Zig extension.

Usage:
    uv run hyper-build              # ReleaseFast build + install (default)
    uv run hyper-build --debug      # Debug build + install
    uv run hyper-build --no-install # build only, don't copy into the package

This ensures the extension is always built with the SAME Python that uv uses,
avoiding ABI mismatches between pyenv/system Python and uv's managed Python.

It builds from a SOURCE CHECKOUT (the ``zig/`` directory beside the package).
An install from a wheel has no ``zig/`` directory and needs none: it already
carries the extension, and ``hyper-build`` says so -- naming each variant the
install carries, its optimize mode and the target the binary records -- rather
than "Build script not found".
"""

import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from hyperdjango._native_variant import (
    VARIANT_OPTIMIZE_MODES,
    extension_suffix,
    variant_filename,
)
from hyperdjango._release_target import read_build_target
from hyperdjango.logging import logger


@dataclass(frozen=True, slots=True)
class CarriedExtension:
    """A native extension an install carries: which variant, the optimize
    mode it is, and the target its binary records (or that it records none)."""

    variant: str
    path: Path
    target_text: str

    @property
    def optimize_mode(self) -> str:
        return VARIANT_OPTIMIZE_MODES[self.variant]


def carried_extensions(pkg_dir: Path, suffix: str) -> tuple[CarriedExtension, ...]:
    """Every variant of the extension present in ``pkg_dir``, production first."""
    found: list[CarriedExtension] = []
    for variant in VARIANT_OPTIMIZE_MODES:
        path = pkg_dir / variant_filename(variant, suffix)
        if not path.is_file():
            continue
        target = read_build_target(path.read_bytes())
        found.append(
            CarriedExtension(
                variant=variant,
                path=path,
                target_text=target.text if target is not None else "not recorded",
            )
        )
    return tuple(found)


def no_source_answer(pkg_dir: Path, build_script: Path, suffix: str) -> tuple[int, str]:
    """What ``hyper-build`` says, and its exit code, where there is no source
    to build from: an install that carries the extension (0 -- nothing to
    do), or one that carries none (1, naming both facts)."""
    carried = carried_extensions(pkg_dir, suffix)
    if not carried:
        return 1, (
            f"No native extension in {pkg_dir} and no source to build one from "
            f"({build_script} does not exist). Install a wheel built for this "
            f"platform, or build from a source checkout with `uv run hyper-build`."
        )
    lines = [
        "This install already carries the native extension; there is nothing "
        f"to build (hyper-build builds from a source checkout's zig/ "
        f"directory, and {build_script.parent} is not here):"
    ]
    lines.extend(
        f"  {e.path.name}: build mode {e.optimize_mode}, target {e.target_text}"
        for e in carried
    )
    return 0, "\n".join(lines)


def main() -> None:
    # Find build_hyperdjango.py relative to this file
    pkg_dir = Path(__file__).resolve().parent
    project_dir = pkg_dir.parent
    build_script = project_dir / "zig" / "build_hyperdjango.py"

    if not build_script.exists():
        code, message = no_source_answer(pkg_dir, build_script, extension_suffix())
        if code:
            logger.error("{message}", message=message)
        else:
            logger.info("{message}", message=message)
        sys.exit(code)

    # Forward all args to the build script, using THIS Python interpreter.
    forwarded = list(sys.argv[1:])

    # hyper-build installs into the package by default (ReleaseFast + install).
    # `--no-install` opts out; it's consumed here, not understood by the Zig build.
    if "--no-install" in forwarded:
        forwarded.remove("--no-install")
    elif "--install" not in forwarded:
        forwarded.append("--install")

    args = [sys.executable, str(build_script)] + forwarded

    result = subprocess.run(args, cwd=str(project_dir))
    sys.exit(result.returncode)
