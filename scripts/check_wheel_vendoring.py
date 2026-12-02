"""Check that a release wheel carries its own OpenSSL.

The native extension links OpenSSL 3 (libssl, libcrypto) for TLS to
PostgreSQL. A release wheel vendors it: the release build's repair step
(``auditwheel repair`` on Linux, ``delocate-wheel`` on macOS) copies both
libraries into the wheel and points the extension at the copies, so an install
needs no system OpenSSL and an OpenSSL security update ships as a new wheel.

This reads the wheel itself -- the ELF / Mach-O load commands of every shared
object in it (scripts/_binary_deps.py, no platform tools, so either platform's
wheel can be checked on either host) -- and refuses it, naming why, unless:

* it is a platform wheel (``manylinux_*`` / ``musllinux_*`` or ``macosx_*``,
  not ``none-any`` and not an unrepaired ``linux_*``) and carries the release
  extension (``hyperdjango/_hyperdjango_native.cpython-*.so``);
* every dependency of every shared object resolves either INSIDE the wheel
  (``@loader_path`` / ``$ORIGIN``-relative, through the object's own runtime
  path) or to a system library (``/usr/lib``, ``/System/Library`` on macOS;
  the glibc / libgcc / libstdc++ sonames manylinux lets a wheel take from the
  system), and none to libpython;
* no runtime path (LC_RPATH / DT_RUNPATH) points outside the wheel -- a build
  host directory means nothing where the wheel is installed;
* every extension's libssl and libcrypto are the bundled copies, and the
  bundled libcrypto is OpenSSL 3.x (its version text is reported);
* every object is built for the tag's architecture;
* every macOS object's stated minimum (LC_BUILD_VERSION minos) is no newer
  than the release the tag names: a minos of 14.8.2 under ``macosx_14_0``
  installs on 14.0-14.7 and fails to load there;
* every extension carries the record of the machine it was compiled for
  (zig/src/build_target.zig), for the tag's architecture and OS, and its CPU
  is at or below the architecture's release level
  (hyperdjango/_release_target.py: x86_64 at most x86_64_v3, aarch64 Zig's
  baseline). Neither ELF nor Mach-O records the CPU features code was compiled
  for; the record is what the compiler was told, written by the build from
  the target it resolved -- a build tuned to its host's CPU states that CPU.

Run: uv run --no-sync python scripts/check_wheel_vendoring.py WHEEL [WHEEL ...]
     [--work DIR] [--json FILE]
Exit status 0 when every wheel passes; the report is printed either way.
Used by .github/workflows/release.yml after the repair step and by
scripts/test_wheel_vendoring.py.
"""

# hyper-test-scans: scratch

from __future__ import annotations

import argparse
import json
import re
import shutil
import sys
import zipfile
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _binary_deps import (  # noqa: E402
    ELF_MACHINE_ARCH,
    ELF_MAGIC,
    elf_dynamic,
    elf_machine,
    is_macho,
    macho_images,
)

from hyperdjango._release_target import (  # noqa: E402
    MACHINE_ARCH,
    cpu_refusal,
    read_build_target,
)

ROOT = Path(__file__).resolve().parents[1]

#: Where a wheel is unpacked for inspection when no --work is given.
DEFAULT_WORK = ROOT / "logs" / "wheel_vendoring" / "check"

#: The release extension's file name (not the Debug / ReleaseSafe siblings).
RELEASE_EXTENSION_RE = re.compile(r"^_hyperdjango_native\.cpython-[^.]+\.so\Z")

#: Every native extension variant the package can carry.
EXTENSION_RE = re.compile(r"^_hyperdjango_native\..*\.so\Z")

#: An OpenSSL library, by file name or soname: libssl.3.dylib,
#: libssl.so.3, libssl-1a2b3c4d.so.3 (auditwheel's hashed copy).
OPENSSL_RE = re.compile(r"^lib(ssl|crypto)(?:[.-]|\Z)")

#: The version text libcrypto carries (OPENSSL_VERSION_TEXT).
OPENSSL_VERSION_RE = re.compile(rb"OpenSSL (\d+)\.(\d+)\.(\d+)")

#: libpython, which manylinux forbids an extension to ask for.
LIBPYTHON_RE = re.compile(r"^libpython\d")

#: Directories a macOS wheel may take libraries from: the OS's own.
MACOS_SYSTEM_PREFIXES: tuple[str, ...] = ("/usr/lib/", "/System/Library/")

#: Sonames manylinux lets a wheel take from the system (the glibc family,
#: the loader, the GCC runtime) -- every other library must be in the wheel.
LINUX_SYSTEM_SONAMES: frozenset[str] = frozenset(
    {
        "libc.so.6",
        "libm.so.6",
        "libdl.so.2",
        "librt.so.1",
        "libpthread.so.0",
        "libutil.so.1",
        "libresolv.so.2",
        "libnsl.so.1",
        "libgcc_s.so.1",
        "libstdc++.so.6",
        "ld-linux-x86-64.so.2",
        "ld-linux-aarch64.so.1",
    }
)

#: Wheel platform tags whose objects are ELF / Mach-O.
_LINUX_TAG_RE = re.compile(r"^(manylinux|musllinux)_\d+_\d+_(\w+)\Z")
_MACOS_TAG_RE = re.compile(r"^macosx_(\d+)_(\d+)_(\w+)\Z")

#: A macOS tag's architecture -> the slices every object must carry.
_MACOS_TAG_ARCHES: dict[str, frozenset[str]] = {
    "arm64": frozenset({"arm64"}),
    "x86_64": frozenset({"x86_64"}),
    "universal2": frozenset({"arm64", "x86_64"}),
}


class Severity(StrEnum):
    ERROR = "error"
    WARNING = "warning"


class Platform(StrEnum):
    LINUX = "linux"
    MACOS = "macos"


class Resolved(StrEnum):
    BUNDLED = "bundled"
    SYSTEM = "system"
    UNRESOLVED = "unresolved"


@dataclass(frozen=True, slots=True)
class Finding:
    severity: Severity
    where: str
    message: str


@dataclass(frozen=True, slots=True)
class Dependency:
    """One library a shared object asks for, and what it resolves to."""

    binary: str
    name: str
    resolved: Resolved
    target: str
    """The wheel-relative path of a bundled copy, the system path or soname,
    or "" when it resolves to nothing."""


@dataclass(frozen=True, slots=True)
class WheelTags:
    distribution: str
    version: str
    python: str
    abi: str
    platforms: tuple[str, ...]


@dataclass(slots=True)
class WheelReport:
    wheel: str
    platform: Platform | None = None
    tags: WheelTags | None = None
    extensions: list[str] = field(default_factory=list)
    dependencies: list[Dependency] = field(default_factory=list)
    bundled_openssl: list[str] = field(default_factory=list)
    openssl_version: str = ""
    build_targets: dict[str, str] = field(default_factory=dict)
    """Each extension's build-target record (wheel-relative path -> text)."""
    findings: list[Finding] = field(default_factory=list)

    def error(self, where: str, message: str) -> None:
        self.findings.append(Finding(Severity.ERROR, where, message))

    def warning(self, where: str, message: str) -> None:
        self.findings.append(Finding(Severity.WARNING, where, message))

    @property
    def errors(self) -> list[Finding]:
        return [f for f in self.findings if f.severity is Severity.ERROR]

    @property
    def ok(self) -> bool:
        return not self.errors


def parse_wheel_name(name: str) -> WheelTags:
    """``{dist}-{version}(-{build})?-{python}-{abi}-{platform}.whl``."""
    if not name.endswith(".whl"):
        raise ValueError(f"{name}: not a wheel file name")
    parts = name[: -len(".whl")].split("-")
    if len(parts) not in (5, 6):
        raise ValueError(f"{name}: not a wheel file name (PEP 427)")
    return WheelTags(
        distribution=parts[0],
        version=parts[1],
        python=parts[-3],
        abi=parts[-2],
        platforms=tuple(parts[-1].split(".")),
    )


def _shared_objects(root: Path) -> list[Path]:
    """Every ELF or Mach-O file under ``root``, by its header."""
    found: list[Path] = []
    # An unpacked wheel, or a package directory with its untracked native
    # artifacts: every file in it is what is inspected, tracked or not.
    entries = root.rglob("*")  # rglob-ok: an unpacked wheel, not the repository
    for path in sorted(entries):
        if not path.is_file() or path.is_symlink():
            continue
        with path.open("rb") as f:
            head = f.read(4)
        if head == ELF_MAGIC or (len(head) == 4 and is_macho(path)):
            found.append(path)
    return found


def _rel(root: Path, path: Path) -> str:
    return path.relative_to(root).as_posix()


def _inside(root: Path, path: Path) -> Path | None:
    """``path`` resolved, when it exists inside ``root``."""
    resolved = path.resolve()
    if resolved.is_file() and resolved.is_relative_to(root.resolve()):
        return resolved
    return None


def _check_macos(
    root: Path,
    binary: Path,
    tag_arches: frozenset[str],
    tag_version: tuple[int, int] | None,
    report: WheelReport,
) -> None:
    where = _rel(root, binary)
    images = macho_images(binary)
    arches = {image.arch for image in images}
    missing = tag_arches - arches
    if missing:
        report.error(
            where, f"has no {sorted(missing)} slice for the tag (has {sorted(arches)})"
        )
    seen: set[str] = set()
    for image in images:
        for rpath in image.rpaths:
            if not rpath.startswith("@loader_path"):
                report.error(where, f"runtime path outside the wheel: LC_RPATH {rpath}")
                continue
            directory = binary.parent / rpath.removeprefix("@loader_path").lstrip("/")
            if not directory.resolve().is_relative_to(root.resolve()):
                report.error(where, f"runtime path leaves the wheel: LC_RPATH {rpath}")
        if tag_version is not None and image.min_macos is not None:
            if image.min_macos > (*tag_version, 0):
                stated = ".".join(map(str, image.min_macos))
                report.error(
                    where,
                    f"{image.arch} states macOS {stated} as its minimum; the tag "
                    f"admits {tag_version[0]}.{tag_version[1]}, where it would "
                    f"install and fail to load",
                )
        for name in image.needed:
            if name in seen:
                continue
            seen.add(name)
            report.dependencies.append(
                _resolve_macos(root, binary, image.rpaths, name, report)
            )


def _resolve_macos(
    root: Path, binary: Path, rpaths: tuple[str, ...], name: str, report: WheelReport
) -> Dependency:
    where = _rel(root, binary)
    candidates: list[Path] = []
    if name.startswith("@loader_path/"):
        candidates.append(binary.parent / name.removeprefix("@loader_path/"))
    elif name.startswith("@rpath/"):
        leaf = name.removeprefix("@rpath/")
        for rpath in rpaths:
            if rpath.startswith("@loader_path"):
                base = binary.parent / rpath.removeprefix("@loader_path").lstrip("/")
                candidates.append(base / leaf)
    elif name.startswith("@executable_path/"):
        report.error(
            where,
            f"{name}: an extension's @executable_path is the interpreter's directory",
        )
        return Dependency(where, name, Resolved.UNRESOLVED, "")
    elif name.startswith(MACOS_SYSTEM_PREFIXES):
        return Dependency(where, name, Resolved.SYSTEM, name)
    elif name.startswith("/"):
        report.error(where, f"{name}: an absolute path on the build host")
        return Dependency(where, name, Resolved.UNRESOLVED, "")
    for candidate in candidates:
        found = _inside(root, candidate)
        if found is not None:
            return Dependency(
                where, name, Resolved.BUNDLED, _rel(root.resolve(), found)
            )
    report.error(where, f"{name}: resolves to nothing inside the wheel")
    return Dependency(where, name, Resolved.UNRESOLVED, "")


def _check_linux(root: Path, binary: Path, tag_arch: str, report: WheelReport) -> None:
    where = _rel(root, binary)
    machine = elf_machine(binary)
    arch = ELF_MACHINE_ARCH.get(machine or -1, f"e_machine:{machine}")
    if arch != tag_arch:
        report.error(where, f"is built for {arch}; the tag is {tag_arch}")
    deps = elf_dynamic(binary)
    origin_dirs: list[Path] = []
    for entry in deps.runpath:
        if not entry:
            continue
        if entry.startswith(("$ORIGIN", "${ORIGIN}")):
            rest = entry.removeprefix("${ORIGIN}").removeprefix("$ORIGIN").lstrip("/")
            directory = binary.parent / rest
            if not directory.resolve().is_relative_to(root.resolve()):
                report.error(where, f"runtime path leaves the wheel: {entry}")
            origin_dirs.append(directory)
        else:
            report.error(where, f"runtime path outside the wheel: {entry}")
    for name in deps.needed:
        if LIBPYTHON_RE.match(name):
            report.error(where, f"{name}: asks for libpython, which manylinux forbids")
            report.dependencies.append(Dependency(where, name, Resolved.UNRESOLVED, ""))
            continue
        found = next(
            (
                f
                for f in (_inside(root, d / name) for d in origin_dirs)
                if f is not None
            ),
            None,
        )
        if found is not None:
            report.dependencies.append(
                Dependency(where, name, Resolved.BUNDLED, _rel(root.resolve(), found))
            )
        elif name in LINUX_SYSTEM_SONAMES:
            report.dependencies.append(Dependency(where, name, Resolved.SYSTEM, name))
        else:
            report.error(
                where,
                f"{name}: not in the wheel, and not a library manylinux lets a "
                f"wheel take from the system",
            )
            report.dependencies.append(Dependency(where, name, Resolved.UNRESOLVED, ""))


def openssl_kind(name: str) -> str | None:
    """ "ssl" or "crypto" for an OpenSSL library's file name or soname."""
    match = OPENSSL_RE.match(Path(name).name)
    return match.group(1) if match else None


def _check_openssl(root: Path, report: WheelReport) -> None:
    """Every extension's libssl and libcrypto are bundled, and the bundled
    libcrypto is OpenSSL 3.x."""
    bundled: set[str] = set()
    for ext in report.extensions:
        libs = {
            kind: dep
            for dep in report.dependencies
            if dep.binary == ext and (kind := openssl_kind(dep.name)) is not None
        }
        for lib in ("ssl", "crypto"):
            dep = libs.get(lib)
            if dep is None:
                report.error(ext, f"does not link lib{lib} (OpenSSL)")
            elif dep.resolved is not Resolved.BUNDLED:
                report.error(
                    ext, f"OpenSSL is not bundled: {dep.name} ({dep.resolved})"
                )
            else:
                bundled.add(dep.target)
    report.bundled_openssl = sorted(bundled)
    crypto = [p for p in report.bundled_openssl if openssl_kind(p) == "crypto"]
    if not crypto:
        return
    data = (root.resolve() / crypto[0]).read_bytes()
    match = OPENSSL_VERSION_RE.search(data)
    if match is None:
        report.error(crypto[0], "carries no OpenSSL version text")
        return
    report.openssl_version = match.group(0).decode()
    if int(match.group(1)) != 3:
        report.error(
            crypto[0],
            f"is {report.openssl_version}; the driver is written against OpenSSL 3",
        )


def _check_build_target(
    root: Path, binary: Path, platform: Platform, arches: set[str], report: WheelReport
) -> None:
    """The extension states the machine it was compiled for, and that machine
    is the tag's, at or below the architecture's release CPU level."""
    where = _rel(root, binary)
    target = read_build_target(binary.read_bytes())
    if target is None:
        report.error(
            where,
            "carries no build-target record (zig/src/build_target.zig): "
            "the CPU it was compiled for cannot be read",
        )
        return
    report.build_targets[where] = target.text
    if target.os != platform.value:
        report.error(where, f"is compiled for {target.os}; the wheel is {platform}")
    if arches and target.arch not in arches:
        report.error(
            where, f"is compiled for {target.arch}; the tag is {sorted(arches)}"
        )
    refusal = cpu_refusal(target)
    if refusal is not None:
        report.error(where, refusal)


def inspect_tree(
    root: Path, platform: Platform, tag_platforms: tuple[str, ...], report: WheelReport
) -> WheelReport:
    """Check the shared objects under ``root`` (an unpacked wheel, or a
    package directory with ``tag_platforms`` empty to skip the tag checks)."""
    report.platform = platform
    objects = _shared_objects(root)
    report.extensions = [_rel(root, p) for p in objects if EXTENSION_RE.match(p.name)]
    if not any(RELEASE_EXTENSION_RE.match(Path(e).name) for e in report.extensions):
        report.error(
            ".", "carries no release extension (_hyperdjango_native.cpython-*.so)"
        )
    if platform is Platform.MACOS:
        tag_arches: frozenset[str] = frozenset()
        tag_version: tuple[int, int] | None = None
        for tag in tag_platforms:
            m = _MACOS_TAG_RE.match(tag)
            if m:
                tag_arches |= _MACOS_TAG_ARCHES.get(m.group(3), frozenset({m.group(3)}))
                version = (int(m.group(1)), int(m.group(2)))
                tag_version = (
                    version if tag_version is None else min(tag_version, version)
                )
        for binary in objects:
            _check_macos(root, binary, tag_arches, tag_version, report)
        target_arches = {MACHINE_ARCH.get(a, a) for a in tag_arches}
    else:
        arches = {m.group(2) for t in tag_platforms if (m := _LINUX_TAG_RE.match(t))}
        for binary in objects:
            for arch in sorted(arches) or [
                ELF_MACHINE_ARCH.get(elf_machine(binary) or -1, "")
            ]:
                _check_linux(root, binary, arch, report)
        target_arches = {MACHINE_ARCH.get(a, a) for a in arches}
    for binary in objects:
        if EXTENSION_RE.match(binary.name):
            _check_build_target(root, binary, platform, target_arches, report)
    _check_openssl(root, report)
    return report


def inspect_wheel(wheel: Path, work: Path) -> WheelReport:
    """Unpack ``wheel`` under ``work`` and check it."""
    report = WheelReport(wheel=wheel.name)
    try:
        tags = parse_wheel_name(wheel.name)
    except ValueError as exc:
        report.error(wheel.name, str(exc))
        return report
    report.tags = tags
    if any(_MACOS_TAG_RE.match(t) for t in tags.platforms):
        platform = Platform.MACOS
    elif any(_LINUX_TAG_RE.match(t) for t in tags.platforms):
        platform = Platform.LINUX
    elif tags.platforms == ("any",):
        report.error(
            wheel.name,
            "is tagged pure (none-any): the native extension needs a platform wheel",
        )
        return report
    elif any(t.startswith("linux_") for t in tags.platforms):
        report.error(
            wheel.name,
            "is tagged linux_*: not repaired (auditwheel retags it manylinux_*)",
        )
        return report
    else:
        report.error(
            wheel.name, f"has no platform tag this check knows: {tags.platforms}"
        )
        return report
    target = work / wheel.name.removesuffix(".whl")
    if target.exists():
        shutil.rmtree(target)
    target.mkdir(parents=True)
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(target)
    return inspect_tree(target, platform, tags.platforms, report)


def format_report(report: WheelReport) -> str:
    lines = [f"wheel: {report.wheel}"]
    if report.tags is not None:
        lines.append(
            f"  tags: {report.tags.python}-{report.tags.abi}-{'.'.join(report.tags.platforms)}"
            f" ({report.platform})"
        )
    for ext in report.extensions:
        lines.append(f"  extension: {ext}")
        if ext in report.build_targets:
            lines.append(f"    compiled for: {report.build_targets[ext]}")
    for dep in report.dependencies:
        if dep.binary in report.extensions or openssl_kind(dep.binary) is not None:
            arrow = f"{dep.resolved} {dep.target}" if dep.target else str(dep.resolved)
            lines.append(f"    {dep.binary}: {dep.name} -> {arrow}")
    if report.bundled_openssl:
        lines.append(f"  bundled OpenSSL: {', '.join(report.bundled_openssl)}")
    if report.openssl_version:
        lines.append(f"  OpenSSL version: {report.openssl_version}")
    for finding in report.findings:
        lines.append(
            f"  {finding.severity.upper()}: {finding.where}: {finding.message}"
        )
    verdict = "OK" if report.ok else f"FAILED ({len(report.errors)} errors)"
    lines.append(f"  verdict: {verdict}")
    return "\n".join(lines)


def main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("wheels", nargs="+", type=Path)
    parser.add_argument(
        "--work",
        type=Path,
        default=DEFAULT_WORK,
        help="where wheels are unpacked (default logs/wheel_vendoring/check)",
    )
    parser.add_argument(
        "--json", type=Path, default=None, help="also write the reports here"
    )
    args = parser.parse_args(argv)
    reports = [inspect_wheel(wheel, args.work) for wheel in args.wheels]
    for report in reports:
        print(format_report(report))
    if args.json is not None:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps([asdict(r) for r in reports], indent=2) + "\n")
    return 0 if all(r.ok for r in reports) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
