#!/usr/bin/env python3
"""
Build the unified hyperdjango native extension.

Compiles dhi (SIMD validation), pg.zig (native Postgres), and
turboAPI patterns (HTTP server, radix trie router) into a single
shared library: _hyperdjango_native.so

Builds are ReleaseFast by default (build.zig defaults -Doptimize to fast).

Usage:
    python zig/build_hyperdjango.py              # ReleaseFast build (production)
    python zig/build_hyperdjango.py --install    # ReleaseFast build + install
    python zig/build_hyperdjango.py --safe        # ReleaseSafe build (test gate: keeps
                                                   # bounds/overflow/UB panics, ~production speed)
    python zig/build_hyperdjango.py --debug      # Debug build (opt out of release)

ReleaseFast (production) silences UB. The test gate should build --safe so that
out-of-bounds writes, integer overflow, and illegal-behavior become LOUD panics
instead of silent memory corruption.

The three modes coexist. ReleaseFast installs as
`hyperdjango/_hyperdjango_native<suffix>`; ReleaseSafe and Debug install beside
it as `_hyperdjango_native.releasesafe<suffix>` and
`_hyperdjango_native.debug<suffix>`, so building a diagnostic mode never costs
you the production one. Which build an interpreter loads is chosen by
HYPER_NATIVE_BUILD (release | releasesafe | debug; default release), or by
`uv run hyper-test --build=<mode>`, which sets it for every test child.
"""

import argparse
import importlib.machinery
import os
import platform
import shutil
import subprocess
import sys
import sysconfig
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from hyperdjango import _native_variant  # noqa: E402
from hyperdjango._release_target import (  # noqa: E402
    ReleaseTargetError,
    release_zig_flags,
)
from hyperdjango._zig_toolchain import (  # noqa: E402
    openssl_build_flags,
    resolve_zig,
    zig_floor,
)
from hyperdjango.testkit.hostlock import HostLock  # noqa: E402

ZIG_FLOOR = zig_floor()


def detect_python():
    ver = sys.version_info
    # Compile-time truth, not runtime state: the build needs the interpreter's
    # HEADERS/ABI to be free-threaded (Py_GIL_DISABLED changes the PyObject
    # field layout the Zig code compiles against). sys._is_gil_enabled() only
    # reports whether the GIL is active right now — a free-threaded interpreter run
    # with PYTHON_GIL=1 would misreport as incompatible, and that check does
    # not exist at all on older interpreters.
    free_threaded = sysconfig.get_config_var("Py_GIL_DISABLED") == 1
    include = sysconfig.get_path("include")
    libdir = sysconfig.get_config_var("LIBDIR")
    suffix = importlib.machinery.EXTENSION_SUFFIXES[0]

    label = f"{ver.major}.{ver.minor}t" if free_threaded else f"{ver.major}.{ver.minor}"

    return {
        "version": f"{ver.major}.{ver.minor}.{ver.micro}",
        "label": label,
        "free_threaded": free_threaded,
        "include": include,
        "libdir": libdir,
        "suffix": suffix,
        "gil": "DISABLED" if free_threaded else "enabled",
    }


def require_compatible_toolchain(info) -> None:
    """Abort BEFORE invoking zig when the environment cannot produce a working
    build — a wrong interpreter otherwise surfaces minutes later as a cryptic
    Zig compile error deep inside the cimport (e.g. "no field named
    'ob_refcnt'": the GIL-enabled PyObject keeps its refcount in an anonymous
    union the Zig code cannot address, and the extension's whole architecture
    assumes free-threading anyway)."""
    if not info["free_threaded"]:
        print(
            f"\nERROR: incompatible Python — {info['version']} is a standard "
            "(GIL-enabled) CPython build.\n"
            "The native extension requires FREE-THREADED CPython (3.15t): the\n"
            "PyObject ABI differs under Py_GIL_DISABLED and the runtime is\n"
            "free-threading-only. This repo pins 3.15t in .python-version.\n"
            "\n"
            "Fix (a stale .venv created with the wrong interpreter is the\n"
            "usual cause):\n"
            "    uv python install 3.15t\n"
            "    rm -rf .venv\n"
            "    uv sync --group dev\n"
            "or run `make bootstrap`, which does all of this and verifies the\n"
            "result.",
            file=sys.stderr,
        )
        sys.exit(1)


def require_zig(zig: str | None) -> str:
    """Abort with remediation when no usable Zig toolchain was found."""
    if zig is None:
        print(
            f"\nERROR: no usable Zig >= {ZIG_FLOOR.text} found (checked HYPER_ZIG, PATH, "
            ".toolchain/zig*/ and zig-*/ here and, in a git worktree, in its main "
            "checkout, ~/.zig).\n"
            "Run `make bootstrap` — it downloads the pinned Zig into "
            ".toolchain/ automatically —\nor install one from "
            "https://ziglang.org/download/.",
            file=sys.stderr,
        )
        sys.exit(1)
    return zig


def _atomic_install(source: Path, target: Path) -> None:
    """Install a freshly built shared object WITHOUT disturbing running code.

    A plain copy opens the destination with O_TRUNC and rewrites it in place.
    The extension is a MAPPED file: every process that imported it — a live
    server, a test subprocess, this build's own earlier import — holds mmap
    pages backed by that inode's page cache. Rewriting it swaps those pages
    underneath running code, so the next call through a function pointer lands
    in whatever now occupies that file offset. Observed exactly that on the
    benchmark box:

        hyper-build[500038]: segfault at 78ecb3a04ce4 ip 000078ecb3a04ce4
        Code: ... <00> 5f 5f 67 6d 6f 6e 5f 73 74 61 72 74 5f 5f  (__gmon_start__)

    — ip equal to the fault address (an execute, not a read) at file offset
    0x4ce4, whose bytes are the ELF STRING TABLE. The process jumped into
    `.dynstr` because the text it meant to run had been replaced mid-flight.

    Writing a sibling temp file and renaming makes the swap atomic: rename
    only re-points the directory entry, so existing mappings keep the old
    inode (unlinked but alive and intact) while every new import gets the new
    one. No reader can ever observe a half-written or mixed-generation file.
    """
    tmp = target.with_name(f"{target.name}.tmp{os.getpid()}")
    try:
        shutil.copyfile(source, tmp)
        shutil.copystat(source, tmp)
        tmp.replace(target)  # atomic within the directory
    finally:
        tmp.unlink(missing_ok=True)


def main():
    # A build holds the host lock exclusively: the compiler is several
    # gigabytes, and a build overlapping a running suite has put the host into
    # swap. Inside a runner that holds the lock, the build inherits it.
    lock = HostLock(
        kind="hyper-build", exclusive=True, log=lambda m: print(f"→ {m}", flush=True)
    )
    lock.acquire()
    parser = argparse.ArgumentParser(description="Build hyperdjango native extension")
    parser.add_argument(
        "--install", action="store_true", help="Install into hyperdjango/ package"
    )
    parser.add_argument(
        "--safe",
        action="store_true",
        help="Build with ReleaseSafe (test/CI gate: keeps safety+UB checks at ~production speed)",
    )
    parser.add_argument(
        "--debug",
        action="store_true",
        help="Build with Debug (opt out of the release default)",
    )
    parser.add_argument(
        "--heap-safety",
        action="store_true",
        help=(
            "Swap the raw c_allocator for Zig's safety-checking SafeAllocator on "
            "the pool/db path (double-free / UAF / OOB detection). Composes with "
            "--safe/--debug. Slower; for memory-safety hunting, not production."
        ),
    )
    parser.add_argument(
        "--relocatable",
        action="store_true",
        help=(
            "Build for a release wheel: write no runtime path into the build "
            "host's OpenSSL (the wheel's repair step, auditwheel / delocate, "
            "copies libssl/libcrypto into the wheel and points the extension "
            "at the copies), and name the target instead of taking the host's: "
            "the architecture's release CPU level (x86_64: x86_64_v3; aarch64: "
            "Zig's baseline) and, on macOS, the host's major release as the "
            "minimum (hyperdjango/_release_target.py). "
            "scripts/check_wheel_vendoring.py verifies all three."
        ),
    )
    parser.add_argument(
        "--package-dir",
        type=Path,
        default=None,
        help=(
            "With --install: install into this package directory instead of "
            "the checkout's hyperdjango/, building under a zig-out beside it "
            "(scripts/test_wheel_vendoring.py stages a release wheel there "
            "without touching the checkout's extensions)."
        ),
    )
    parser.add_argument(
        "--template-coverage",
        action="store_true",
        help=(
            "Compile in template branch-coverage recording, so "
            "scripts/template_coverage.py can report which if/elif/else arms a "
            "fixture set reaches. A COMPTIME switch: without it the recorder "
            "folds away entirely and the render path is unchanged, because a "
            "thread-local read inside renderIf costs a __tlv_get_addr call on "
            "every branch of every render."
        ),
    )
    parser.add_argument(
        "--sanitize-thread",
        action="store_true",
        help=(
            "Compile the Zig code with ThreadSanitizer (data-race detection). "
            "Requires a ThreadSanitizer-instrumented CPython to RUN — the stock "
            "free-threaded interpreter SIGSEGVs under TSan. Deep-validation lane "
            "only, never production."
        ),
    )
    args = parser.parse_args()

    info = detect_python()
    zig_dir = Path(__file__).resolve().parent
    project_dir = zig_dir.parent

    print(f"Python {info['version']} (GIL: {info['gil']})")
    print(f"Extension suffix: {info['suffix']}")
    print(f"Include: {info['include']}")
    print(f"Lib: {info['libdir']}")

    require_compatible_toolchain(info)
    zig = require_zig(resolve_zig(project_dir))
    print(f"Zig: {zig}")

    cmd = [
        zig,
        "build",
        f"-Dpython={info['label']}",
        f"-Dpy-include={info['include']}",
        f"-Dpy-libdir={info['libdir']}",
        *openssl_build_flags(),
    ]

    # The variant decides everything: the mode's name (ours), the -Doptimize
    # value (Zig's), and the filename it installs under — all read from
    # hyperdjango._native_variant, so the writer and the loader cannot drift.
    if args.debug:
        variant = "debug"
    elif args.safe:
        variant = "releasesafe"
    else:
        variant = _native_variant.RELEASE_VARIANT
    optimize = _native_variant.VARIANT_OPTIMIZE_MODES[variant]
    cmd.append(f"-Doptimize={_native_variant.VARIANT_ZIG_OPTIMIZE[variant]}")

    if args.heap_safety:
        cmd.append("-Dheap-safety=true")
    if args.sanitize_thread:
        cmd.append("-Dsanitize-thread=true")
    if args.template_coverage:
        cmd.append("-Dtemplate-coverage=true")
    target_flags: list[str] = []
    if args.relocatable:
        cmd.append("-Drelocatable=true")
        try:
            target_flags = release_zig_flags(
                platform.machine(),
                platform.system(),
                platform.mac_ver()[0],
                # env-boundary: the variable hatchling tags a macOS wheel from;
                # the extension's stated minimum must agree with that tag.
                os.environ.get("MACOSX_DEPLOYMENT_TARGET"),
            )
        except ReleaseTargetError as exc:
            print(f"\nERROR: {exc}", file=sys.stderr)
            sys.exit(1)
        cmd.extend(target_flags)
    zig_out = zig_dir / "zig-out"
    if args.package_dir is not None:
        zig_out = args.package_dir.resolve().parent / "zig-out"
        cmd.extend(["--prefix", str(zig_out)])

    print(f"\nOptimize mode: {optimize}")
    if args.template_coverage:
        print("Template branch coverage: ON (instrumented render path)")
    if args.heap_safety:
        print("Heap safety: SafeAllocator (double-free/UAF/OOB detection)")
    if args.sanitize_thread:
        print("ThreadSanitizer: ON (needs a --with-thread-sanitizer CPython to run)")
    if args.relocatable:
        print(
            "Relocatable: no runtime path into the build host's OpenSSL (release wheel)"
        )
        print(f"Release target: {' '.join(target_flags)}")
    else:
        print("Target: the build host's own CPU and OS version (local build)")
    print(f"\n{' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=zig_dir)
    if result.returncode != 0:
        print("Build failed!")
        sys.exit(result.returncode)

    # Each optimize mode installs under its own name so the modes coexist: a
    # Debug or ReleaseSafe build no longer overwrites the production extension,
    # and HYPER_NATIVE_BUILD picks which one an interpreter loads. Naming is
    # shared with the loader so the writer and the reader cannot drift.
    lib_ext = ".dylib" if platform.system() == "Darwin" else ".so"
    dylib = zig_out / "lib" / _native_variant.companion_library_name(variant, lib_ext)
    package_dir = (
        args.package_dir.resolve()
        if args.package_dir is not None
        else project_dir / "hyperdjango"
    )
    target = package_dir / _native_variant.variant_filename(variant, info["suffix"])

    if args.install:
        _atomic_install(dylib, target)
        # Also copy with original name — the .so's install_name references
        # libhyperdjango*.dylib and the dynamic linker needs to find it
        if platform.system() == "Darwin":
            original_name = package_dir / dylib.name
            _atomic_install(dylib, original_name)
            # Ad-hoc codesign — macOS kills unsigned .so files with SIGKILL (exit 137)
            subprocess.run(["codesign", "-s", "-", target], check=False)
            if original_name.exists():
                subprocess.run(["codesign", "-s", "-", original_name], check=False)
        print(f"\nInstalled: {target}")
        if variant != _native_variant.RELEASE_VARIANT:
            print(
                f"This build is loaded only when "
                f"{_native_variant.BUILD_ENV_VAR}={variant} "
                f"(or `uv run hyper-test --build={variant}`); the production "
                f"extension beside it is untouched."
            )
    else:
        print(f"\nBuilt: {dylib}")
        print(f"To install: cp {dylib} {target}")

    print(f"Python: {sys.executable}")
    if info["free_threaded"]:
        print("Free-threaded build (GIL disabled)")


if __name__ == "__main__":
    main()
