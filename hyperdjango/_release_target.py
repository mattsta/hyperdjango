"""The machine a release wheel's native extension is compiled for.

A wheel runs on every machine its platform tag admits, so a release build
names its target instead of taking the build host's (zig/build.zig states the
rule):

* CPU: x86_64 release builds target x86-64-v3 (AVX2, FMA, BMI2); aarch64
  release builds Zig's ``baseline`` for the OS -- ``generic`` (ARMv8-A with
  NEON) on Linux, ``apple_m1`` (the first Apple silicon, so every arm64 Mac)
  on macOS. A local build keeps the host's own CPU.
* macOS minimum: ``<major>.0`` -- the release the wheel tag names
  (``macosx_<major>_0``; hatchling and delocate tag a macOS 11+ wheel by its
  major release) -- never the host's exact version.

``zig/build_hyperdjango.py --relocatable`` passes these to ``zig build``; the
extension carries the CPU it was compiled for (zig/src/build_target.zig), and
``scripts/check_wheel_vendoring.py`` refuses a wheel whose extension was built
above its architecture's release level, or whose stated macOS minimum is above
its tag.
"""

import platform
import re
import struct
import subprocess
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.immortal_compat import immortal

#: ``platform.machine()`` spellings -> Zig's architecture name.
MACHINE_ARCH: frozendict[str, str] = frozendict(
    {"x86_64": "x86_64", "aarch64": "aarch64", "arm64": "aarch64"}
)

#: The ``-Dcpu`` a release build passes, by Zig architecture.
RELEASE_CPU_FLAG: frozendict[str, str] = frozendict(
    {"x86_64": "x86_64_v3", "aarch64": "baseline"}
)

#: The Zig CPU models a release extension may be compiled for, lowest first,
#: by (architecture, OS) as the extension's record names them. The last is the
#: model ``RELEASE_CPU_FLAG`` resolves to there; anything not listed is above
#: the release level.
_X86_64_LADDER: tuple[str, ...] = ("x86_64", "x86_64_v2", "x86_64_v3")
RELEASE_CPU_MODELS: frozendict[tuple[str, str], tuple[str, ...]] = frozendict(
    {
        ("x86_64", "linux"): _X86_64_LADDER,
        ("x86_64", "macos"): _X86_64_LADDER,
        ("aarch64", "linux"): ("generic",),
        ("aarch64", "macos"): ("generic", "apple_m1"),
    }
)

#: The record zig/src/build_target.zig exports into the extension.
_RECORD_RE = immortal(
    re.compile(
        rb"hyperdjango-build-target/1 arch=(\w+) os=(\w+) abi=(\w+) cpu=(\w+) "
        rb"cpu_extra=([\w,]*)\0"
    )
)

#: A MACOSX_DEPLOYMENT_TARGET a release build accepts: a major release.
_DEPLOYMENT_RE = immortal(re.compile(r"([0-9]+)(?:\.0)?\Z"))
_MAJOR_RE = immortal(re.compile(r"([0-9]+)(?:\.[0-9]+)*\Z"))


class ReleaseTargetError(ValueError):
    """A release build was asked for a target it cannot state honestly."""


@dataclass(frozen=True, slots=True)
class BuildTarget:
    """What an extension states it was compiled for."""

    arch: str
    os: str
    abi: str
    cpu: str
    cpu_extra: tuple[str, ...]

    @property
    def text(self) -> str:
        extra = ",".join(self.cpu_extra)
        return f"{self.arch}-{self.os}-{self.abi} cpu={self.cpu} cpu_extra={extra}"


def release_cpu_flag(machine: str) -> str:
    """The ``-Dcpu`` value a release build on ``machine`` passes."""
    arch = MACHINE_ARCH.get(machine)
    if arch is None:
        raise ReleaseTargetError(
            f"no release CPU level is stated for machine {machine!r} "
            f"(known: {', '.join(sorted(MACHINE_ARCH))}); add one to "
            f"hyperdjango/_release_target.py"
        )
    return RELEASE_CPU_FLAG[arch]


def macos_deployment_target(host_version: str, deployment_env: str | None) -> str:
    """The macOS minimum a release extension states: ``<major>.0``.

    ``deployment_env`` is MACOSX_DEPLOYMENT_TARGET when set -- the variable
    hatchling tags the wheel from -- and must name a major release (``14`` or
    ``14.0``): a wheel tag for macOS 11+ carries only the major release, so a
    minor minimum could not be stated by the tag and is refused, not rounded.
    Otherwise the host's major release (``platform.mac_ver()[0]``).
    """
    if deployment_env:
        m = _DEPLOYMENT_RE.match(deployment_env.strip())
        if m is None:
            raise ReleaseTargetError(
                f"MACOSX_DEPLOYMENT_TARGET={deployment_env!r}: a release wheel's "
                f"tag names a major macOS release (macosx_<major>_0), so the "
                f"minimum must be one too (e.g. 14 or 14.0)"
            )
        return f"{int(m.group(1))}.0"
    m = _MAJOR_RE.match(host_version)
    if m is None:
        raise ReleaseTargetError(
            f"cannot read the host's macOS release: {host_version!r}"
        )
    return f"{int(m.group(1))}.0"


def release_zig_flags(
    machine: str, system: str, host_macos: str, deployment_env: str | None
) -> list[str]:
    """The ``zig build`` flags naming a release build's target."""
    flags = [f"-Dcpu={release_cpu_flag(machine)}"]
    if system == "Darwin":
        minimum = macos_deployment_target(host_macos, deployment_env)
        flags.append(f"-Dtarget=native-macos.{minimum}")
    return flags


def read_build_target(data: bytes) -> BuildTarget | None:
    """The build-target record in an extension's bytes, or None."""
    m = _RECORD_RE.search(data)
    if m is None:
        return None
    arch, os_tag, abi, cpu, extra = (g.decode("ascii") for g in m.groups())
    return BuildTarget(
        arch=arch,
        os=os_tag,
        abi=abi,
        cpu=cpu,
        cpu_extra=tuple(f for f in extra.split(",") if f),
    )


#: Mach-O magic numbers (64-bit thin, little-endian as stored) and the
#: universal header's, and the load commands that state a macOS minimum.
_MH_MAGIC_64 = 0xFEEDFACF
_FAT_MAGIC = 0xCAFEBABE
_LC_BUILD_VERSION = 0x32
_LC_VERSION_MIN_MACOSX = 0x24
#: The most load commands one image is read for (a real extension has dozens).
_MACHO_COMMANDS_MAX = 4096


def _version(packed: int) -> tuple[int, int, int]:
    return (packed >> 16, (packed >> 8) & 0xFF, packed & 0xFF)


def read_macos_minimum(data: bytes) -> tuple[int, int, int] | None:
    """The macOS release a Mach-O image states as its minimum (its
    ``LC_BUILD_VERSION`` minos, or an older ``LC_VERSION_MIN_MACOSX``); the
    first slice of a universal binary. None for anything that is not one."""
    if len(data) < 32:
        return None
    offset = 0
    if struct.unpack_from(">I", data, 0)[0] == _FAT_MAGIC:
        if len(data) < 28:
            return None
        offset = struct.unpack_from(">I", data, 16)[0]
    if (
        len(data) < offset + 32
        or struct.unpack_from("<I", data, offset)[0] != _MH_MAGIC_64
    ):
        return None
    ncmds = struct.unpack_from("<I", data, offset + 16)[0]
    cursor = offset + 32
    for _ in range(min(ncmds, _MACHO_COMMANDS_MAX)):
        if len(data) < cursor + 8:
            return None
        cmd, size = struct.unpack_from("<II", data, cursor)
        if cmd == _LC_BUILD_VERSION and len(data) >= cursor + 16:
            return _version(struct.unpack_from("<I", data, cursor + 12)[0])
        if cmd == _LC_VERSION_MIN_MACOSX and len(data) >= cursor + 12:
            return _version(struct.unpack_from("<I", data, cursor + 8)[0])
        if size < 8:
            return None
        cursor += size
    return None


#: The CPU features x86-64-v3 adds over v2 (AVX2, FMA, BMI1/2, F16C, MOVBE,
#: LZCNT): a host lacking any runs a v3 extension into an illegal instruction.
X86_64_V3_FEATURES: tuple[str, ...] = (
    "avx2",
    "fma",
    "bmi1",
    "bmi2",
    "f16c",
    "movbe",
    "lzcnt",
)


def _host_cpu_features() -> frozenset[str]:
    """The host CPU's feature names, lowercase (Linux /proc/cpuinfo; macOS
    sysctl), with LZCNT under its own name (Linux calls it ``abm``)."""
    found: set[str] = set()
    cpuinfo = Path("/proc/cpuinfo")
    if cpuinfo.is_file():
        for line in cpuinfo.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.startswith("flags"):
                found.update(line.partition(":")[2].split())
                break
        if "abm" in found:
            found.add("lzcnt")
        if "bmi1" not in found and "bmi" in found:
            found.add("bmi1")
        return frozenset(found)
    for key in (
        "machdep.cpu.features",
        "machdep.cpu.leaf7_features",
        "machdep.cpu.extfeatures",
    ):
        answer = subprocess.run(
            ["sysctl", "-n", key], capture_output=True, text=True, check=False
        )
        found.update(word.lower() for word in answer.stdout.split())
    if "bmi1" not in found and "bmi" in found:
        found.add("bmi1")
    if "fma" not in found and "fma3" in found:
        found.add("fma")
    return frozenset(found)


def host_supports_x86_64_v3() -> bool | None:
    """Whether this host's CPU runs x86-64-v3 code; None on a host that is
    not x86_64 (where the question does not arise)."""
    if MACHINE_ARCH.get(platform.machine()) != "x86_64":
        return None
    features = _host_cpu_features()
    return all(f in features for f in X86_64_V3_FEATURES)


def cpu_refusal(target: BuildTarget) -> str | None:
    """Why ``target``'s CPU is above its release level, or None when it is not."""
    ladder = RELEASE_CPU_MODELS.get((target.arch, target.os))
    if ladder is None:
        return f"no release CPU level is stated for {target.arch}-{target.os}"
    if target.cpu not in ladder:
        return (
            f"is compiled for CPU {target.cpu}, above the {target.arch}-{target.os} "
            f"release level {ladder[-1]} (a build tuned to its build host's CPU)"
        )
    if target.cpu_extra:
        return (
            f"is compiled for CPU {target.cpu} plus {', '.join(target.cpu_extra)}, "
            f"above the {target.arch}-{target.os} release level {ladder[-1]}"
        )
    return None
