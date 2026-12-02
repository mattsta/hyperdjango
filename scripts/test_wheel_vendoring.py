"""A release wheel carries its own OpenSSL.

What is required: the native extension links OpenSSL 3 (libssl, libcrypto)
for TLS to PostgreSQL, and a release wheel VENDORS it -- the release build's
repair step copies both libraries into the wheel and points the extension at
the copies, so an install needs no system OpenSSL and a security update ships
as a new wheel (.github/workflows/release.yml: auditwheel on Linux, delocate
on macOS).

A release wheel also runs on every machine its tag admits: its extension is
compiled for the architecture's release CPU level (x86_64: x86_64_v3;
aarch64: Zig's baseline -- generic on Linux, apple_m1 on macOS), never the
build host's own CPU, and on macOS it states the major release the tag names
as its minimum (minos <major>.0 under macosx_<major>_0), never the host's
exact version (hyperdjango/_release_target.py, zig/build.zig).

What this proves, in two parts:

1. scripts/check_wheel_vendoring.py refuses what is not vendored or not
   portable. The checkout's own extensions (development builds, linked against
   the build host's OpenSSL and compiled for its CPU) are reported "OpenSSL is
   not bundled" and refused as above the release CPU level, which each reads
   from the build-target record the extension carries
   (zig/src/build_target.zig); on macOS a minimum above the tag is refused; a
   wheel tagged pure (none-any) or unrepaired (linux_*) is refused by name.
   The release flags zig/build_hyperdjango.py --relocatable passes are stated
   per machine, and the CPU rule is held on records for every release
   architecture. Runs on any host with the extension built.

2. The macOS release path end to end, as release.yml runs it: the extension
   is built ReleaseFast with --relocatable into a staged copy of the package
   (zig/build_hyperdjango.py --package-dir, the checkout's extensions are not
   touched) and carries no runtime path into the build host; ``uv build
   --wheel`` makes a platform wheel the checker refuses (OpenSSL linked from
   the build host); the extension states apple_m1 (Zig's aarch64 baseline on
   macOS) with no feature beyond it, and minos <major>.0 -- the release the
   wheel tag names; ``delocate-wheel --require-archs <arch>`` repairs it; the
   checker passes the repaired wheel (every OpenSSL dependency resolves to a
   bundled copy, no runtime path leaves the wheel, the bundled libcrypto is
   3.x); and the wheel installed into a fresh venv imports with no DYLD_*
   variable set and maps only the wheel's own libssl/libcrypto
   (scripts/wheel_import_probe.py).

   Part 2 runs only where its tools are: macOS, `uv`, and delocate -- the
   `wheel-repair` dependency group, which the default sync leaves out. It is
   reported SKIP otherwise. To run it:

       uv run --group wheel-repair hyper-test wheel_vendoring

   The Linux repair (auditwheel in a manylinux_2_34 image) runs only in
   release.yml; the same checker and probe verify it there.

Outputs live under logs/wheel_vendoring/test/ (staged package, build and
repair transcripts, raw and repaired wheels, the venv).

Peak RSS from the run JSON: 140 MB with the Zig cache warm (2026-11-07: the
relocatable build differs from `hyper-build`'s only at the link). A cold run
is the Zig compiler building the ReleaseFast library, under the 4 GB ceiling
declared below, as the cross-build test's is.
"""

# hyper-test: unit
# hyper-test-timeout: 1200
# hyper-test-concurrency: low
# hyper-test-max-rss-mb: 4096

from __future__ import annotations

import importlib.machinery
import json
import platform
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _binary_deps import macho_images  # noqa: E402
from check_wheel_vendoring import (  # noqa: E402
    Platform,
    Severity,
    WheelReport,
    format_report,
    inspect_tree,
    inspect_wheel,
)

from hyperdjango._release_target import (  # noqa: E402
    RELEASE_CPU_MODELS,
    BuildTarget,
    ReleaseTargetError,
    cpu_refusal,
    read_build_target,
    release_zig_flags,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "logs" / "wheel_vendoring" / "test"
BUILD_SCRIPT = ROOT / "zig" / "build_hyperdjango.py"
PROBE = ROOT / "scripts" / "wheel_import_probe.py"

#: What the staged package copy leaves out: every native artifact (the
#: relocatable build installs its own) and bytecode.
STAGE_IGNORE = shutil.ignore_patterns("*.so", "*.dylib", "__pycache__", "*.pyc")

#: The files a wheel build reads from the project root besides the package.
STAGE_FILES: tuple[str, ...] = ("pyproject.toml", "hatch_build.py", ".python-version")

#: The environment the probe runs in: nothing that names a library directory.
PROBE_PATH = "/usr/bin:/bin"


def _run(cmd: list[str], log: Path, cwd: Path = ROOT) -> int:
    with log.open("a", encoding="utf-8") as out:
        out.write("$ " + " ".join(cmd) + "\n")
        out.flush()
        return subprocess.run(
            cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT
        ).returncode


def _errors(report: WheelReport) -> list[str]:
    return [f"{f.where}: {f.message}" for f in report.errors]


def checker_refuses_unvendored() -> None:
    print("\n--- the checker refuses what is not vendored ---")
    host = Platform.MACOS if sys.platform == "darwin" else Platform.LINUX
    report = inspect_tree(
        ROOT / "hyperdjango", host, (), WheelReport(wheel="checkout hyperdjango/")
    )
    release = [
        e for e in report.extensions if e.startswith("_hyperdjango_native.cpython")
    ]
    if release:
        not_bundled = [
            f
            for f in report.errors
            if f.where in release and f.message.startswith("OpenSSL is not bundled")
        ]
        check(
            "a development build's OpenSSL is reported not bundled",
            len(not_bundled) == 2,
            "\n".join(_errors(report)),
        )
    else:
        # A checkout holding only a diagnostic variant (CI's ReleaseSafe and
        # Debug rungs build one): the checker must refuse it by name.
        check(
            "a checkout with no release extension is refused, naming it",
            any("carries no release extension" in f.message for f in report.errors),
            "\n".join(_errors(report)),
        )
    pure = inspect_wheel(Path("hyperdjango-1-py3-none-any.whl"), WORK / "unused")
    check(
        "a pure (none-any) wheel is refused by name",
        any("none-any" in f.message for f in pure.errors),
        str(_errors(pure)),
    )
    linux = inspect_wheel(
        Path("hyperdjango-1-cp315-cp315t-linux_x86_64.whl"), WORK / "unused"
    )
    check(
        "an unrepaired linux_* wheel is refused by name",
        any("not repaired" in f.message for f in linux.errors),
        str(_errors(linux)),
    )


def _flags(machine: str, system: str, host: str, env: str | None) -> list[str] | str:
    try:
        return release_zig_flags(machine, system, host, env)
    except ReleaseTargetError as exc:
        return f"refused: {exc}"


def release_target_rule() -> None:
    print("\n--- the release target: CPU level and macOS minimum ---")
    cases: tuple[tuple[str, str, str, str | None, list[str]], ...] = (
        ("x86_64", "Linux", "", None, ["-Dcpu=x86_64_v3"]),
        ("aarch64", "Linux", "", None, ["-Dcpu=baseline"]),
        (
            "arm64",
            "Darwin",
            "14.8.2",
            None,
            ["-Dcpu=baseline", "-Dtarget=native-macos.14.0"],
        ),
        (
            "arm64",
            "Darwin",
            "15.1",
            "14",
            ["-Dcpu=baseline", "-Dtarget=native-macos.14.0"],
        ),
        (
            "x86_64",
            "Darwin",
            "14.8.2",
            "13.0",
            ["-Dcpu=x86_64_v3", "-Dtarget=native-macos.13.0"],
        ),
    )
    for machine, system, host, env, want in cases:
        got = _flags(machine, system, host, env)
        check(
            f"--relocatable on {machine} {system} {host} "
            f"(MACOSX_DEPLOYMENT_TARGET={env}) passes {want}",
            got == want,
            str(got),
        )
    minor = _flags("arm64", "Darwin", "14.8.2", "14.5")
    check(
        "a MACOSX_DEPLOYMENT_TARGET with a minor release is refused, not rounded",
        isinstance(minor, str) and "MACOSX_DEPLOYMENT_TARGET" in minor,
        str(minor),
    )
    unknown = _flags("riscv64", "Linux", "", None)
    check(
        "a machine with no stated release level is refused by name",
        isinstance(unknown, str) and "riscv64" in unknown,
        str(unknown),
    )

    def target(arch: str, os_tag: str, cpu: str, *extra: str) -> BuildTarget:
        return BuildTarget(arch, os_tag, "gnu", cpu, tuple(extra))

    accepted = (
        target("x86_64", "linux", "x86_64_v3"),
        target("x86_64", "linux", "x86_64_v2"),
        target("aarch64", "linux", "generic"),
        target("aarch64", "macos", "apple_m1"),
    )
    for t in accepted:
        check(f"{t.text} is at or below its release level", cpu_refusal(t) is None)
    refused = (
        target("x86_64", "linux", "x86_64_v4"),
        target("x86_64", "linux", "znver4"),
        target("x86_64", "linux", "x86_64_v3", "avx512f"),
        target("aarch64", "linux", "neoverse_n1"),
        target("aarch64", "linux", "generic", "lse"),
        target("aarch64", "macos", "apple_a14"),
        target("riscv64", "linux", "generic"),
    )
    for t in refused:
        check(f"{t.text} is refused", cpu_refusal(t) is not None)
    record = (
        b"\0junk hyperdjango-build-target/1 arch=x86_64 os=linux abi=gnu "
        b"cpu=x86_64_v3 cpu_extra=\0more"
    )
    check(
        "the record is read out of an object's bytes",
        read_build_target(record) == target("x86_64", "linux", "x86_64_v3"),
        str(read_build_target(record)),
    )


def checkout_build_targets() -> None:
    """The checkout's development builds state the host's CPU and are refused
    as above the release level; on macOS, a minimum above the tag is refused."""
    print("\n--- development builds are not release builds ---")
    host = Platform.MACOS if sys.platform == "darwin" else Platform.LINUX
    report = inspect_tree(
        ROOT / "hyperdjango", host, (), WheelReport(wheel="checkout hyperdjango/")
    )
    for ext in report.extensions:
        record = report.build_targets.get(ext)
        check(
            f"{ext} carries a build-target record",
            record is not None,
            str(report.build_targets),
        )
        above = [
            f for f in report.errors if f.where == ext and "release level" in f.message
        ]
        # A development build is tuned to the host's CPU, which is above the
        # release level on most hosts -- but not on one whose CPU IS that level
        # (GitHub's macOS runners are Apple M1, the aarch64-macos release CPU).
        target = read_build_target((ROOT / "hyperdjango" / ext).read_bytes())
        expected = 1 if target is not None and cpu_refusal(target) is not None else 0
        check(
            f"{ext}, built for the host's CPU ({record}), is refused as above "
            f"the release level exactly when that CPU is above it",
            len(above) == expected,
            "\n".join(_errors(report)),
        )
    if host is not Platform.MACOS:
        return
    suffix = importlib.machinery.EXTENSION_SUFFIXES[0]
    release = ROOT / "hyperdjango" / f"_hyperdjango_native{suffix}"
    minos = [i.min_macos for i in macho_images(release) if i.min_macos is not None]
    check("the development build states a macOS minimum", bool(minos), str(minos))
    if not minos:
        return
    major = minos[0][0]
    tagged = inspect_tree(
        ROOT / "hyperdjango",
        host,
        (f"macosx_{major}_0_{platform.machine()}",),
        WheelReport(wheel="checkout hyperdjango/"),
    )
    above_tag = [f for f in tagged.errors if "as its minimum" in f.message]
    check(
        f"a minimum above macosx_{major}_0 is an error exactly when minos "
        f"{'.'.join(map(str, minos[0]))} is above {major}.0",
        bool(above_tag) == (minos[0] > (major, 0, 0)),
        "\n".join(_errors(tagged)),
    )


def release_path_tools() -> tuple[str, Path] | str:
    """(uv, delocate-wheel), or why part 2 cannot run here."""
    if sys.platform != "darwin":
        return "the macOS repair runs here only on macOS (Linux: release.yml)"
    uv = shutil.which("uv")
    if uv is None:
        return "uv is not on PATH"
    delocate = Path(sys.executable).parent / "delocate-wheel"
    if not delocate.is_file():
        return (
            "delocate is not installed (the wheel-repair group): "
            "uv run --group wheel-repair hyper-test wheel_vendoring"
        )
    return uv, delocate


def stage_package() -> Path:
    if WORK.exists():
        shutil.rmtree(WORK)
    src = WORK / "src"
    src.mkdir(parents=True)
    for name in STAGE_FILES:
        shutil.copy2(ROOT / name, src / name)
    shutil.copytree(ROOT / "hyperdjango", src / "hyperdjango", ignore=STAGE_IGNORE)
    return src


def release_path(uv: str, delocate: Path) -> None:
    print("\n--- the macOS release path: relocatable build, wheel, delocate ---")
    src = stage_package()
    package = src / "hyperdjango"
    log = WORK / "release.log"
    rc = _run(
        [
            sys.executable,
            str(BUILD_SCRIPT),
            "--install",
            "--relocatable",
            "--package-dir",
            str(package),
        ],
        log,
    )
    print(f"  transcript: {log}")
    suffix = importlib.machinery.EXTENSION_SUFFIXES[0]
    extension = package / f"_hyperdjango_native{suffix}"
    check(
        "the relocatable release extension builds",
        rc == 0 and extension.is_file(),
        str(log),
    )
    if not extension.is_file():
        return
    images = macho_images(extension)
    rpaths = [r for image in images for r in image.rpaths]
    check(
        "it carries no runtime path into the build host",
        all(r.startswith("@loader_path") for r in rpaths),
        f"LC_RPATH {rpaths}",
    )
    record = read_build_target(extension.read_bytes())
    release_cpu = RELEASE_CPU_MODELS[("aarch64", "macos")][-1]
    check(
        f"it is compiled for {release_cpu}, Zig's aarch64 baseline on macOS, "
        f"with no feature beyond it",
        record is not None
        and record.cpu == release_cpu
        and not record.cpu_extra
        and record.os == "macos",
        str(record),
    )
    host_major = int(platform.mac_ver()[0].split(".")[0])
    minos = sorted({image.min_macos for image in images})
    check(
        f"it states macOS {host_major}.0 as its minimum (LC_BUILD_VERSION minos), "
        f"not the host's {platform.mac_ver()[0]}",
        minos == [(host_major, 0, 0)],
        str(minos),
    )

    raw_dir = WORK / "raw"
    rc = _run(
        [
            uv,
            "build",
            "--wheel",
            "--python",
            sys.executable,
            "--out-dir",
            str(raw_dir),
            str(src),
        ],
        log,
    )
    raw = sorted(raw_dir.glob("*.whl"))
    check("uv build makes one wheel", rc == 0 and len(raw) == 1, str(raw))
    if len(raw) != 1:
        return
    check(
        "it is a platform wheel for this interpreter",
        "-cp315-cp315t-macosx_" in raw[0].name,
        raw[0].name,
    )
    check(
        f"its tag names the minimum the extension states (macosx_{host_major}_0)",
        f"-macosx_{host_major}_0_" in raw[0].name,
        raw[0].name,
    )
    before = inspect_wheel(raw[0], WORK / "check")
    print(format_report(before))
    check(
        "the checker refuses it before the repair (OpenSSL from the build host)",
        any(f.message.startswith("OpenSSL is not bundled") for f in before.errors),
        "\n".join(_errors(before)),
    )

    repaired_dir = WORK / "repaired"
    arch = platform.machine()
    rc = _run(
        [
            str(delocate),
            "--require-archs",
            arch,
            "-w",
            str(repaired_dir),
            "-v",
            str(raw[0]),
        ],
        log,
    )
    repaired = sorted(repaired_dir.glob("*.whl"))
    check(
        f"delocate-wheel --require-archs {arch} repairs it",
        rc == 0 and len(repaired) == 1,
        str(log),
    )
    if len(repaired) != 1:
        return
    after = inspect_wheel(repaired[0], WORK / "check")
    print(format_report(after))
    (WORK / "report.json").write_text(json.dumps(_summary(after), indent=2) + "\n")
    check("the checker passes the repaired wheel", after.ok, "\n".join(_errors(after)))
    check(
        f"the repaired wheel is still tagged macosx_{host_major}_0",
        f"-macosx_{host_major}_0_" in repaired[0].name,
        repaired[0].name,
    )
    check(
        "the checker finds nothing to warn about",
        not after.findings,
        str(after.findings),
    )
    bundled = {Path(p).name for p in after.bundled_openssl}
    check(
        "libssl and libcrypto are bundled in it",
        any(n.startswith("libssl") for n in bundled)
        and any(n.startswith("libcrypto") for n in bundled),
        str(after.bundled_openssl),
    )
    check(
        "the bundled OpenSSL is 3.x",
        after.openssl_version.startswith("OpenSSL 3."),
        after.openssl_version,
    )

    venv = WORK / "venv"
    rc = _run([uv, "venv", "--python", sys.executable, str(venv)], log)
    venv_python = venv / "bin" / "python"
    rc = rc or _run(
        [
            uv,
            "pip",
            "install",
            "--python",
            str(venv_python),
            "--no-deps",
            str(repaired[0]),
        ],
        log,
    )
    check("the repaired wheel installs into a fresh venv", rc == 0, str(log))
    if rc != 0:
        return
    # The probe's whole environment: no DYLD_* / LD_* / PYTHON* / VIRTUAL_ENV,
    # so only the installed package can supply a library.
    probe = subprocess.run(
        [str(venv_python), "-I", str(PROBE)],
        cwd=WORK,
        env={"PATH": PROBE_PATH, "HOME": str(Path.home())},
        capture_output=True,
        text=True,
    )
    (WORK / "probe.json").write_text(probe.stdout)
    print(probe.stdout)
    check(
        "the extension imports from the venv",
        probe.returncode == 0,
        probe.stderr[-3000:],
    )
    if not probe.stdout.strip():
        return
    facts = json.loads(probe.stdout)
    check("the probe found no problem", not facts["problems"], str(facts["problems"]))
    check(
        "its TLS runs on OpenSSL 3",
        facts["tls_version"].startswith("OpenSSL 3."),
        facts["tls_version"],
    )
    mapped = [p for paths in facts["openssl_images"].values() for p in paths]
    venv_root = str(venv.resolve())
    check(
        "the mapped libssl/libcrypto are the venv's copies",
        len(mapped) >= 2
        and all(str(Path(p).resolve()).startswith(venv_root) for p in mapped),
        str(mapped),
    )
    check(
        "no Homebrew OpenSSL is mapped",
        not any(p.startswith(("/opt/homebrew", "/usr/local/opt")) for p in mapped),
        str(mapped),
    )


def _summary(report: WheelReport) -> dict[str, str | bool | list[str]]:
    return {
        "wheel": report.wheel,
        "ok": report.ok,
        "bundled_openssl": report.bundled_openssl,
        "openssl_version": report.openssl_version,
        "errors": _errors(report),
        "warnings": [
            f"{f.where}: {f.message}"
            for f in report.findings
            if f.severity is Severity.WARNING
        ],
    }


def main() -> bool:
    print("=" * 70)
    print("release wheels vendor OpenSSL")
    print("=" * 70)
    checker_refuses_unvendored()
    release_target_rule()
    checkout_build_targets()
    tools = release_path_tools()
    if isinstance(tools, str):
        print(f"\n  SKIP the release path: {tools}")
    else:
        release_path(*tools)
    return finish()


if __name__ == "__main__":
    run_main(main)
