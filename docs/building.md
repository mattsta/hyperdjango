# Building and Releasing

HyperDjango is a Python package with one native extension,
`_hyperdjango_native`, compiled from the Zig sources in `zig/`: the HTTP
server, the PostgreSQL driver, the template engine and the rest of the native
layer. There are two ways to have it, and they need different things.

| | Install the wheel | Build from a checkout |
| --- | --- | --- |
| For | an application that depends on `hyperdjango` | working on HyperDjango itself, or running the bundled services from a clone |
| Python | CPython 3.15 **free-threaded** (`3.15t`) | the same — uv's managed `3.15t` |
| Also needs | nothing: the wheel carries the extension and its own OpenSSL 3 | Zig 0.17 or newer, OpenSSL 3 development files |
| Runs on | Linux x86-64 (an x86-64-v3 CPU) or aarch64 with glibc 2.34+; macOS on Apple silicon, at or above the wheel's stated release | the machine that built it |
| `hyper-build` | says the install already carries the extension, names each build it carries and its target, exits 0 | builds and installs the extension |

## Install the wheel

```bash
uv init --python 3.15t myapp && cd myapp
uv add hyperdjango
uv run hyper doctor --category build
```

`--python 3.15t` pins the free-threaded interpreter (`.python-version` reads
`3.15+freethreaded`). The published wheels are built for it only (`cp315t`):
under a GIL build of 3.15 there is no matching wheel, uv falls back to the
source distribution, and its build stops with "a hyperdjango wheel carries the
native extension, and … does not exist: build it first" — the sdist does not
compile the extension itself. Nothing else is installed: no Zig, no compiler,
no system OpenSSL.

`hyper doctor --category build` reports, under `build/native_extension`, the
extension it loaded, the OpenSSL it runs on, the CPU it was compiled for and
its macOS minimum, and whether this host's CPU can run it — before a request
ever reaches an instruction the CPU lacks
([what machines a wheel runs on](#what-machines-a-release-wheel-runs-on)).

## Build from a checkout

### Requirements

- **Zig 0.17 or newer** — the floor is `.minimum_zig_version` in
  `zig/build.zig.zon`. The build finds a compiler without any PATH setup:
  `HYPER_ZIG` (an explicit path, used only if it meets the floor), then `zig`
  on PATH, then a repo-local toolchain (`.toolchain/zig*/zig`, where the
  bootstrap downloads one; `zig-*/zig` at the repo root), then `~/.zig/zig`; a
  stable release wins over a dev snapshot. `uv run --no-sync scripts/zig_path.py`
  prints the one it would use.
- **OpenSSL 3 development files** — the PostgreSQL driver's TLS links
  `libssl` and `libcrypto`: `libssl-dev` (Debian/Ubuntu), `openssl-devel`
  (RHEL/Alma), or Homebrew's `openssl@3` on macOS (found by itself);
  `HYPER_OPENSSL_PREFIX` names any other install (the directory holding
  `lib/` and `include/`). There is no build without TLS: a host without them
  fails the link, naming the library.
- **CPython 3.15t headers** — uv's managed interpreter carries them; the
  build compiles against the same Python uv runs.

`make bootstrap` (or `scripts/dev_bootstrap.sh`) sets all of it up on a fresh
machine: uv, the pinned Python, the OpenSSL development files on apt and
Homebrew hosts, a SHA-verified Zig download into `.toolchain/`, the native
build and an import check. `make bootstrap-db` also provisions PostgreSQL
([Running services](running-services.md)).

### The three builds

| Command | Optimize mode | File | Use |
| ------- | ------------- | ---- | --- |
| `uv run hyper-build` | ReleaseFast | `_hyperdjango_native.cpython-315t-<platform>.so` | the default, and the only one to serve production from |
| `uv run hyper-build --safe` | ReleaseSafe | `_hyperdjango_native.releasesafe.cpython-315t-<platform>.so` | the CI gate build: safety checks at about production speed |
| `uv run hyper-build --debug` | Debug | `_hyperdjango_native.debug.cpython-315t-<platform>.so` | Zig's safety checks trap what ReleaseFast accepts (overflow, out of bounds, an invalid enum) |

Each installs beside the others in `hyperdjango/` (`--no-install` builds
without copying). The production extension is what loads unless
`HYPER_NATIVE_BUILD=debug|releasesafe|release` asks for another; a build asked
for and not present is an error naming the command that builds it, never a
silent fall back. `hyperdjango.native.build_mode` reports the build the
process loaded, and `uv run hyper-test --build=debug` runs the suite under the
Debug build. After any Zig change rebuild all three: the variant gate imports
every sibling that exists, and a stale one fails it.

Further switches, for deep validation only: `--heap-safety` (Zig's checking
allocator on the database path), `--sanitize-thread` (ThreadSanitizer; needs
an instrumented CPython to run), `--template-coverage` (template branch
coverage). `uv run hyper-build --help` lists them.

The Zig unit tests run as part of the suite: `uv run hyper-test
zig_unit_tests` (and `zig_pg_driver` for the driver's), at the optimize mode of
the loaded build. To run them by hand, `cd zig && zig build test` with the
`-Dpython=`, `-Dpy-include=` and `-Dpy-libdir=` flags copied from a
`hyper-build` log.

### Cross builds

A build for another OS or CPU must name the TARGET's OpenSSL with
`-Dopenssl-prefix` — an install, or link stubs carrying the sonames
`libssl.so.3` / `libcrypto.so.3` (`scripts/test_zig_linux_cross_build.py`
builds those) — and is refused without one: the host's OpenSSL is never
linked into another target.

## Release wheels

A release is a `v*` tag. `.github/workflows/release.yml` builds the wheels
from the same toolchain composite CI uses, checks each, and publishes them and
the source distribution to PyPI. `uv run hyper release` mints the next version
stamp (`--apply` writes it into `pyproject.toml`;
[Versioning](versioning.md)).

### Release wheels carry their own OpenSSL

The release build compiles the extension `--relocatable` (no runtime path
into the build machine), and a repair step copies `libssl` and `libcrypto`
into the wheel and points the extension at those copies — `auditwheel repair`
on Linux (built in the `manylinux_2_34` image, so the wheel is
`manylinux_2_34_<arch>`: glibc 2.34 or newer, the bundled libraries in
`hyperdjango.libs/`), `delocate-wheel` on macOS (`.dylibs/` inside the wheel's `hyperdjango` package).
Installing a wheel needs no system OpenSSL, and the host's OpenSSL is never
used by it. The OpenSSL a wheel runs on is the one it was built with
(`hyper doctor --category build` names it), so **an OpenSSL security update
ships as a new hyperdjango wheel**: upgrade hyperdjango to take it, not the
host's OpenSSL package. A source build links the host's OpenSSL dynamically
and takes the host's updates.

### What machines a release wheel runs on

A local build is compiled for the build machine's own CPU and states its
exact macOS version as its minimum. A release wheel names its target instead
(`--relocatable`, `hyperdjango/_release_target.py`):

| wheel | CPU it is compiled for | runs on |
| --- | --- | --- |
| `manylinux_2_34_x86_64` | `x86_64_v3` (AVX2, FMA, BMI2) | x86-64-v3 CPUs: Intel Core since Haswell (2013; not every Pentium, Celeron or Atom), AMD since Excavator (2015); an older CPU stops on an illegal instruction |
| `manylinux_2_34_aarch64` | Zig's aarch64 baseline, `generic` (ARMv8-A with NEON) | every 64-bit Arm Linux machine |
| `macosx_<major>_0_arm64` | Zig's macOS baseline, `apple_m1` | every Apple silicon Mac running macOS `<major>.0` or later |

The macOS extension states `<major>.0` as its minimum — the release the wheel
tag names: the build machine's major release, or `MACOSX_DEPLOYMENT_TARGET`
when set (a major release only: `14` or `14.0`). Every extension records the
CPU it was compiled for (`zig/src/build_target.zig`), because neither ELF nor
Mach-O does.

**Check a host before you deploy to it:**

```bash
uv run hyper doctor --category build
uv run hyper doctor --category build --json   # the same, for a pipeline
```

`build/native_extension` reports `built for <target> cpu=<level>`, the macOS
minimum, and the host CPU's verdict: on x86-64 it says whether the CPU
supports x86-64-v3, and an extension compiled for v3 on a host without it
fails the check, naming the fix, rather than the server stopping on an illegal
instruction at some later request. In a wheel install, `uv run hyper-build`
prints the same recorded target for every build the install carries; both
read it from the file, and so does `strings -a <extension> | grep
hyperdjango-build-target` on a host where nothing Python runs yet.

### How a release wheel is checked

Every release wheel is checked before it is uploaded: the extension's
OpenSSL dependencies must resolve to the bundled copies, no runtime path may
point outside the wheel, the bundled library must be OpenSSL 3.x, no object
may state a macOS minimum above the tag, and the extension's CPU must be at or
below its architecture's release level (`scripts/check_wheel_vendoring.py
<wheel>`); the wheel is then installed into a fresh venv and imported with no
loader variables set, and the libraries the process maps must be the wheel's
own (`scripts/wheel_import_probe.py`). The macOS path runs locally:

```bash
uv run --group wheel-repair hyper-test wheel_vendoring
```

## Containers

[Deployment → Docker](deployment.md#docker) is a wheel-based image: a
glibc ≥ 2.34 base, uv, the free-threaded Python, and no compiler.
