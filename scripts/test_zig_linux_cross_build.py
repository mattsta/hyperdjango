"""The native extension compiles and links for Linux, from any host.

What was wrong: the Linux-only native paths — inotify in the file watcher,
`sendfile(2)` for static files, the glibc errno binding, the `fstat` that
std leaves `void` on Linux — compile only when the target is Linux, and Zig
analyzes nothing it does not compile. On a macOS development host no build,
test or gate ever looked at them: a toolchain move (Zig 0.16 -> 0.17) could
leave them broken and the first sign would be a Linux deploy.

What this proves: `zig build` cross-compiles and links the extension for
x86_64-linux-gnu and aarch64-linux-gnu, Debug (every safety check compiled
in), with the toolchain `hyper-build` resolves and this interpreter's headers.
The result is an ELF shared object for the target machine. It does not RUN
anything on Linux; CI does.

Each target is built at its release CPU level, the `-Dcpu` a release wheel
build passes (hyperdjango/_release_target.py: x86_64_v3 on x86_64, which
compiles H3's AVX2 kernels in; Zig's baseline on aarch64, `generic` on
Linux), and the object must carry the build-target record
(zig/src/build_target.zig) stating exactly that CPU with no feature beyond
it -- the record scripts/check_wheel_vendoring.py reads out of a Linux
release wheel.

libpython is left for the loader, never linked: its Python symbols bind to
the interpreter that imports it, as every CPython extension's do, and
manylinux forbids the DT_NEEDED (a statically linked interpreter has no
libpython file to load, and auditwheel recognises libpython only by a name
without the free-threaded `t`, so it would look for the library to bundle and
stop). `-Dpy-libdir` points at a stub `libpython3.15t.so` built for the target
by `zig cc`, carrying the soname `libpython3.15t.so.1.0` and defining Python
API functions the extension calls (`PYTHON_STUB_FUNCTIONS`): a build that
linked it would record it, so the object must ask its loader for no libpython.

OpenSSL the same way, because a cross build must never link the HOST's
libraries: a by-name link is resolved on the host (pkg-config answers with
Homebrew's default keg, Mach-O archives), which the x86_64 linker refuses as
"not an ELF file" and the aarch64 linker skipped silently, leaving every
OpenSSL symbol unbound and no library recorded to bind it. So this builds
`lib/libssl.so` and `lib/libcrypto.so` stubs for the target, each defining
every function `zig/src/pg/openssl.zig` declares from it and carrying the
soname a Linux OpenSSL 3 install has (`libssl.so.3`, `libcrypto.so.3`), and
passes their directory as `-Dopenssl-prefix`. The object must then RECORD
those sonames for the target's loader (DT_NEEDED) and carry no runtime path
into the build host, and the transcript must never name the host's OpenSSL.

Setup: a Zig toolchain the build script can find. No database. Outputs live
under logs/zig_cross/<target>/ (stub, install prefix, transcript).

Peak RSS from the run JSON: 761 MB with the Zig cache warm (2026-10-11); a
cold run is the Zig compiler building the library twice, under the 4 GB
ceiling declared below.

Run: uv run hyper-test zig_linux_cross_build
"""

# hyper-test-scans: scratch

# hyper-test: unit
# hyper-test-timeout: 1200
# hyper-test-concurrency: low
# hyper-test-max-rss-mb: 4096

from __future__ import annotations

import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from _binary_deps import (  # noqa: E402
    EM_AARCH64,
    EM_X86_64,
    elf_dynamic,
    elf_machine,
    elf_tls_bytes,
)
from _zig_build_test import ROOT, ZIG_DIR, zig_toolchain  # noqa: E402
from build_hyperdjango import detect_python  # noqa: E402
from test_native_tls_size import NATIVE_TLS_CEILING_BYTES  # noqa: E402

from hyperdjango._release_target import (  # noqa: E402
    RELEASE_CPU_MODELS,
    cpu_refusal,
    read_build_target,
    release_cpu_flag,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402

#: The hand-written OpenSSL declarations the stubs are generated from.
OPENSSL_DECLS = ZIG_DIR / "src" / "pg" / "openssl.zig"
_EXTERN_RE = re.compile(r'^pub extern "(ssl|crypto)" fn (\w+)\(', re.MULTILINE)

#: The sonames a Linux OpenSSL 3 install's libraries carry.
OPENSSL_SONAMES: dict[str, str] = {
    "ssl": "libssl.so.3",
    "crypto": "libcrypto.so.3",
}

#: CPython API functions the extension calls, defined by the libpython stub so
#: that linking the stub would bind them and record its soname.
PYTHON_STUB_FUNCTIONS: tuple[str, ...] = (
    "PyLong_FromLong",
    "PyUnicode_FromStringAndSize",
    "PyErr_SetString",
    "PyDict_New",
    "PyList_New",
)

#: Where the host's OpenSSL lives on a macOS development host; a cross
#: transcript that names it linked (or tried to link) the host's library.
HOST_OPENSSL_MARKERS: tuple[str, ...] = ("/opt/homebrew/", "/usr/local/opt/openssl")


@dataclass(frozen=True, slots=True)
class CrossTarget:
    triple: str
    elf_machine: int
    arch: str


TARGETS: tuple[CrossTarget, ...] = (
    CrossTarget("x86_64-linux-gnu", EM_X86_64, "x86_64"),
    CrossTarget("aarch64-linux-gnu", EM_AARCH64, "aarch64"),
)


def _run(cmd: list[str], cwd: Path, log: Path, env: dict[str, str]) -> int:
    with log.open("a", encoding="utf-8") as out:
        out.write("$ " + " ".join(cmd) + "\n")
        out.flush()
        return subprocess.run(
            cmd, cwd=cwd, env=env, stdout=out, stderr=subprocess.STDOUT
        ).returncode


def openssl_functions() -> dict[str, list[str]]:
    """Every function ``openssl.zig`` declares, by the library it names."""
    found: dict[str, list[str]] = {"ssl": [], "crypto": []}
    for library, name in _EXTERN_RE.findall(OPENSSL_DECLS.read_text(encoding="utf-8")):
        found[library].append(name)
    return found


def build_openssl_stubs(
    zig: str, target: CrossTarget, work: Path, log: Path, env: dict[str, str]
) -> Path | None:
    """``lib/libssl.so`` and ``lib/libcrypto.so`` for the target, with the
    sonames a real install carries; their prefix, or None if a stub failed."""
    prefix = work / "openssl"
    lib = prefix / "lib"
    lib.mkdir(parents=True, exist_ok=True)
    functions = openssl_functions()
    check(
        "openssl.zig declares functions from both libraries",
        bool(functions["ssl"]) and bool(functions["crypto"]),
        str({k: len(v) for k, v in functions.items()}),
    )
    for library, names in functions.items():
        source = lib / f"{library}_stub.c"
        source.write_text(
            "".join(f"void {name}(void) {{}}\n" for name in names), encoding="utf-8"
        )
        rc = _run(
            [
                zig,
                "cc",
                "-target",
                target.triple,
                "-shared",
                f"-Wl,-soname,{OPENSSL_SONAMES[library]}",
                "-o",
                str(lib / f"lib{library}.so"),
                str(source),
            ],
            ZIG_DIR,
            log,
            env,
        )
        check(
            f"{target.triple}: the lib{library} link stub builds",
            rc == 0,
            log.read_text()[-2000:],
        )
        if rc != 0:
            return None
    return prefix


def cross_build(zig: str, target: CrossTarget, env: dict[str, str]) -> None:
    info = detect_python()
    work = ROOT / "logs" / "zig_cross" / target.triple
    stub_dir = work / "stub"
    prefix = work / "out"
    stub_dir.mkdir(parents=True, exist_ok=True)
    log = work / "build.log"
    log.write_text("", encoding="utf-8")

    stub_c = stub_dir / "stub.c"
    stub_c.write_text(
        "".join(f"void {name}(void) {{}}\n" for name in PYTHON_STUB_FUNCTIONS),
        encoding="utf-8",
    )
    lib_name = f"libpython{info['label']}.so"
    rc = _run(
        [
            zig,
            "cc",
            "-target",
            target.triple,
            "-shared",
            f"-Wl,-soname,{lib_name}.1.0",
            "-o",
            str(stub_dir / lib_name),
            str(stub_c),
        ],
        ZIG_DIR,
        log,
        env,
    )
    check(f"{target.triple}: the link stub builds", rc == 0, log.read_text()[-2000:])
    if rc != 0:
        return
    openssl_prefix = build_openssl_stubs(zig, target, work, log, env)
    if openssl_prefix is None:
        return

    rc = _run(
        [
            zig,
            "build",
            f"-Dtarget={target.triple}",
            f"-Dcpu={release_cpu_flag(target.arch)}",
            f"-Dpython={info['label']}",
            f"-Dpy-include={info['include']}",
            f"-Dpy-libdir={stub_dir}",
            f"-Dopenssl-prefix={openssl_prefix}",
            "-Doptimize=debug",
            # As a release wheel is built: a native "cross" build (x86_64 on
            # an x86_64 Linux host) would otherwise write the stubs' directory
            # as a runtime path, which is a development build's convenience.
            "-Drelocatable=true",
            "--prefix",
            str(prefix),
            "--summary",
            "none",
        ],
        ZIG_DIR,
        log,
        env,
    )
    print(f"  {target.triple}: transcript {log}")
    check(
        f"{target.triple}: the extension compiles and links",
        rc == 0,
        log.read_text()[-4000:],
    )
    transcript = log.read_text()
    named = [marker for marker in HOST_OPENSSL_MARKERS if marker in transcript]
    check(
        f"{target.triple}: the build never names the host's OpenSSL",
        not named,
        f"{named} in {log}",
    )
    built = sorted((prefix / "lib").glob("libhyperdjango_debug.so*"))
    check(f"{target.triple}: a shared object was installed", bool(built), str(prefix))
    if not built:
        return
    machine = elf_machine(built[0])
    check(
        f"{target.triple}: it is an ELF object for that machine",
        machine == target.elf_machine,
        f"e_machine={machine}",
    )
    if machine != target.elf_machine:
        return
    record = read_build_target(built[0].read_bytes())
    release_cpu = RELEASE_CPU_MODELS[(target.arch, "linux")][-1]
    check(
        f"{target.triple}: it states it is compiled for {release_cpu}, "
        f"the release level, with no feature beyond it",
        record is not None
        and (record.arch, record.os, record.cpu) == (target.arch, "linux", release_cpu)
        and cpu_refusal(record) is None,
        str(record),
    )
    tls = elf_tls_bytes(built[0])
    check(
        f"{target.triple}: its per-thread TLS block is at most "
        f"{NATIVE_TLS_CEILING_BYTES // 1024} KiB (every thread that touches the "
        "module pays it)",
        0 < tls <= NATIVE_TLS_CEILING_BYTES,
        f"PT_TLS p_memsz={tls}",
    )
    deps = elf_dynamic(built[0])
    for soname in OPENSSL_SONAMES.values():
        check(
            f"{target.triple}: it asks the target's loader for {soname}",
            soname in deps.needed,
            f"DT_NEEDED={deps.needed}",
        )
    linked_python = [n for n in deps.needed if n.startswith("libpython")]
    check(
        f"{target.triple}: it asks its loader for no libpython",
        not linked_python,
        f"DT_NEEDED={deps.needed}",
    )
    build_host_paths = [
        p for p in deps.runpath if str(ROOT) in p or p.startswith("/opt/homebrew")
    ]
    check(
        f"{target.triple}: it carries no runtime path into the build host",
        not build_host_paths,
        f"runpath={deps.runpath}",
    )


def main() -> bool:
    print("=" * 70)
    print("native extension: Linux cross-build")
    print("=" * 70)
    zig = zig_toolchain()
    check("a Zig toolchain is available", zig is not None, "zig not found")
    if zig is None:
        return finish()
    # env-boundary: the Zig build reads the process environment (cache dirs,
    # PATH); nothing is added to it.
    env = dict(os.environ)
    for target in TARGETS:
        cross_build(zig, target, env)
    return finish()


if __name__ == "__main__":
    run_main(main)
