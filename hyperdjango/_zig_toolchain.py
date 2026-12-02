"""Which Zig builds the native extension, and the floor it must meet.

The floor is ``.minimum_zig_version`` in ``zig/build.zig.zon`` — the one
statement of the Zig the extension is written against. ``hyper-build`` (via
``zig/build_hyperdjango.py``), the Zig test wrappers and the doctor all resolve
the compiler here, so the doctor reports the compiler a build would actually
use, measured against the same floor.
"""

import os
import re
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

from hyperdjango.immortal_compat import immortal

#: The source checkout this package sits in (``zig/`` beside ``hyperdjango/``).
PROJECT_DIR = Path(__file__).resolve().parent.parent

#: The package manifest stating ``.minimum_zig_version``.
ZIG_MANIFEST = PROJECT_DIR / "zig" / "build.zig.zon"

_FLOOR_PATTERN = immortal(
    re.compile(r'\.minimum_zig_version\s*=\s*"(\d+)\.(\d+)\.(\d+)"')
)
_VERSION_PATTERN = immortal(re.compile(r"^(\d+)\.(\d+)"))


@dataclass(frozen=True, slots=True)
class ZigFloor:
    """The oldest Zig the native extension builds with."""

    major: int
    minor: int
    patch: int

    @property
    def text(self) -> str:
        return f"{self.major}.{self.minor}.{self.patch}"

    def admits(self, version: str) -> bool:
        """Whether ``zig version`` output ``version`` meets this floor (a
        ``-dev`` snapshot of a later minor does)."""
        m = _VERSION_PATTERN.match(version)
        return m is not None and (int(m.group(1)), int(m.group(2))) >= (
            self.major,
            self.minor,
        )


def zig_floor(manifest: Path = ZIG_MANIFEST) -> ZigFloor:
    """The ``.minimum_zig_version`` ``manifest`` states; refuses one that states none."""
    m = _FLOOR_PATTERN.search(manifest.read_text())
    if m is None:
        raise RuntimeError(f"{manifest} states no .minimum_zig_version")
    return ZigFloor(int(m.group(1)), int(m.group(2)), int(m.group(3)))


def zig_version(zig: str) -> str | None:
    """``zig version`` output, or None when the binary does not run."""
    try:
        run = subprocess.run(
            [zig, "version"], capture_output=True, text=True, timeout=15
        )
    except OSError, subprocess.SubprocessError:
        return None
    out = run.stdout.strip()
    return out if run.returncode == 0 and out else None


def shared_checkout(project_dir: Path) -> Path | None:
    """The main checkout a linked git worktree belongs to, or None when
    ``project_dir`` is not a linked worktree.

    A linked worktree's ``.git`` is a FILE, ``gitdir: <main>/.git/worktrees/<name>``,
    and that directory's ``commondir`` names the repository's own ``.git``
    (relative to it). The main checkout is that directory's parent: where
    ``make bootstrap`` put the toolchain a worktree shares.
    """
    marker = project_dir / ".git"
    if not marker.is_file():
        return None
    head, sep, gitdir = marker.read_text().partition("gitdir:")
    if not sep or head.strip():
        return None
    worktree_git = (project_dir / gitdir.strip()).resolve()
    commondir = worktree_git / "commondir"
    if not commondir.is_file():
        return None
    common = (worktree_git / commondir.read_text().strip()).resolve()
    checkout = common.parent
    return checkout if checkout != project_dir.resolve() else None


def resolve_zig(project_dir: Path = PROJECT_DIR) -> str | None:
    """A Zig that meets the floor, found without any PATH setup, or None.

    Order: ``HYPER_ZIG`` (an explicit pin — used only if it meets the floor) ->
    PATH -> repo-local toolchains (``.toolchain/zig*/zig``, where ``make
    bootstrap`` downloads it, and ``zig-*/zig`` at the repo root, the
    hand-extracted-tarball layout), this checkout's then, for a linked git
    worktree, its main checkout's (:func:`shared_checkout`) -> ``~/.zig/zig``
    (the CI action's install dir). Among the usable ones a STABLE release beats a dev snapshot (a
    ``0.18.0-dev`` beside a stable ``0.17.0`` must not win — dev compilers
    routinely fail to build code written for the stable release), then the
    newest stable, PATH position breaking ties.
    """
    floor = zig_floor(project_dir / "zig" / "build.zig.zon")
    # env-boundary: the compiler path is chosen before any settings exist (the
    # build runs with nothing configured), like PATH itself.
    env_zig = os.environ.get("HYPER_ZIG")
    if env_zig:
        ver = zig_version(env_zig)
        return env_zig if ver and floor.admits(ver) else None
    candidates: list[Path] = []
    on_path = shutil.which("zig")
    if on_path:
        candidates.append(Path(on_path))
    roots = [project_dir]
    shared = shared_checkout(project_dir)
    if shared is not None:
        roots.append(shared)
    for root in roots:
        for pattern in (".toolchain/zig*/zig", "zig-*/zig"):
            candidates.extend(sorted(root.glob(pattern)))
    candidates.append(Path.home() / ".zig" / "zig")
    usable: list[tuple[int, list[int], str]] = []
    for cand in candidates:
        if not (cand.is_file() and os.access(cand, os.X_OK)):
            continue
        ver = zig_version(str(cand))
        if ver is None or not floor.admits(ver):
            continue
        newest_first = [-int(x) for x in re.findall(r"\d+", ver)[:3]]
        usable.append((1 if "-dev" in ver else 0, newest_first, str(cand)))
    if not usable:
        return None
    usable.sort(key=lambda t: (t[0], t[1]))
    return usable[0][2]


#: Where an OpenSSL 3 install is looked for when ``HYPER_OPENSSL_PREFIX`` names
#: none: Homebrew's keg-only ``openssl@3`` (Apple silicon, then Intel). A
#: system OpenSSL in the linker's default search path (Linux ``libssl-dev``)
#: needs no prefix at all.
OPENSSL_PREFIX_CANDIDATES: tuple[Path, ...] = (
    Path("/opt/homebrew/opt/openssl@3"),
    Path("/usr/local/opt/openssl@3"),
)


def _has_libssl(prefix: Path) -> bool:
    lib = prefix / "lib"
    return any(
        (lib / name).exists() for name in ("libssl.dylib", "libssl.so", "libssl.a")
    )


def resolve_openssl_prefix() -> Path | None:
    """The OpenSSL 3 the native driver's TLS links against, or None for the
    linker's default search path.

    ``HYPER_OPENSSL_PREFIX`` (an explicit pin, refused by name when it holds no
    libssl) -> the Homebrew kegs in :data:`OPENSSL_PREFIX_CANDIDATES` -> None.
    The extension has no build without TLS: a host with no libssl fails the
    link, naming the library.

    This is the HOST's OpenSSL, for a build that runs where it is built. A
    cross build names the target's own with ``-Dopenssl-prefix`` (a target
    install, or link stubs with the target's sonames, as
    ``scripts/test_zig_linux_cross_build.py`` builds); ``build.zig`` refuses a
    cross build without one rather than resolve the name on the host, where
    pkg-config answers with the default Homebrew keg (``openssl@4``, Mach-O).
    """
    # env-boundary: chosen before any settings exist, like HYPER_ZIG.
    pinned = os.environ.get("HYPER_OPENSSL_PREFIX")
    if pinned:
        prefix = Path(pinned)
        if not _has_libssl(prefix):
            raise RuntimeError(
                f"HYPER_OPENSSL_PREFIX={pinned!r} has no lib/libssl.*: point it at "
                "an OpenSSL 3 install (the directory holding lib/ and include/)"
            )
        return prefix
    for prefix in OPENSSL_PREFIX_CANDIDATES:
        if _has_libssl(prefix):
            return prefix
    return None


def openssl_build_flags() -> list[str]:
    """The ``zig build`` flags naming :func:`resolve_openssl_prefix`'s answer
    (none when the default search path serves)."""
    prefix = resolve_openssl_prefix()
    return [] if prefix is None else [f"-Dopenssl-prefix={prefix}"]
