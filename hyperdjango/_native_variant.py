"""Which native build this process loads.

The Zig extension is compiled in one of three optimize modes and they are not
interchangeable diagnostics. ReleaseFast — production — compiles Zig's bounds,
overflow and illegal-behaviour checks OUT, so an out-of-range index writes
whatever it lands on and the process carries on with corrupted memory.
ReleaseSafe keeps those checks at roughly production speed; Debug keeps them
all. A suite that has only ever run against ReleaseFast has never asked the
question those checks answer.

Building a diagnostic mode used to overwrite the production extension at
``hyperdjango/_hyperdjango_native<suffix>``, so a machine held exactly one mode
and switching meant a full rebuild each way. Each non-production mode now
installs beside it under a mode-tagged name — ``_hyperdjango_native.debug…`` and
``_hyperdjango_native.releasesafe…`` — and ``HYPER_NATIVE_BUILD`` chooses which
one the import machinery hands to ``hyperdjango._hyperdjango_native``. The
module name callers import never changes; only the file behind it does.

Selection happens through a meta-path finder rather than an eager import, so
importing ``hyperdjango`` still touches no shared object at all (the build tools
run from inside this package and must work when nothing is built yet). The
finder defers to the normal machinery for the production variant, which leaves
the default path bit-for-bit as it was.

A variant that is asked for and not built is a hard, named ImportError carrying
the command that builds it. There is deliberately no fallback to another mode:
silently loading ReleaseFast for someone who asked for Debug would answer the
bounds question with the build that cannot answer it.
"""

import importlib.machinery
import importlib.util
import os
import sys
from dataclasses import dataclass
from pathlib import Path

#: The module name every caller imports, whatever file is behind it.
NATIVE_MODULE = "hyperdjango._hyperdjango_native"

#: The environment variable naming the variant to load.
BUILD_ENV_VAR = "HYPER_NATIVE_BUILD"

#: The production variant — the one that keeps the untagged filename.
RELEASE_VARIANT = "release"

#: Every accepted value of ``HYPER_NATIVE_BUILD``, mapped to the Zig optimize
#: mode ``_build_mode()`` reports once that variant is loaded.
VARIANT_OPTIMIZE_MODES: frozendict[str, str] = frozendict(
    {
        "release": "ReleaseFast",
        "releasesafe": "ReleaseSafe",
        "debug": "Debug",
    }
)

#: Each variant's ``-Doptimize`` value — Zig's own spelling of the mode
#: (``std.lang.Optimize``), which is the toolchain's vocabulary and changes with
#: it; the names above are ours and do not. Every ``zig build`` this package
#: runs takes the flag from here.
VARIANT_ZIG_OPTIMIZE: frozendict[str, str] = frozendict(
    {
        "release": "fast",
        "releasesafe": "safe",
        "debug": "debug",
    }
)

#: How to produce each variant, quoted back at whoever asked for a missing one.
VARIANT_BUILD_COMMANDS: frozendict[str, str] = frozendict(
    {
        "release": "uv run hyper-build",
        "releasesafe": "uv run hyper-build --safe",
        "debug": "uv run hyper-build --debug",
    }
)


class NativeVariantError(ImportError):
    """A native variant was requested that this checkout cannot provide."""


@dataclass(frozen=True, slots=True)
class NativeVariant:
    """One resolved choice of native extension: its name and the file for it."""

    name: str
    path: Path
    optimize_mode: str

    @property
    def is_release(self) -> bool:
        return self.name == RELEASE_VARIANT


def extension_suffix() -> str:
    """The interpreter's extension suffix, e.g. ``.cpython-315t-darwin.so``."""
    return importlib.machinery.EXTENSION_SUFFIXES[0]


def variant_filename(variant: str, suffix: str) -> str:
    """The file a build of `variant` installs as.

    Production keeps the historical, untagged name so nothing about a release
    checkout changes; every other mode is tagged, which is what lets the modes
    coexist in one package directory.
    """
    if variant == RELEASE_VARIANT:
        return f"_hyperdjango_native{suffix}"
    return f"_hyperdjango_native.{variant}{suffix}"


def companion_library_name(variant: str, lib_ext: str) -> str:
    """The sibling dynamic library a build of `variant` installs beside it.

    macOS records the artifact name as the image's install name, so each
    variant carries its own — otherwise two modes would claim one identity and
    the loader would be free to hand either to either.
    """
    if variant == RELEASE_VARIANT:
        return f"libhyperdjango{lib_ext}"
    return f"libhyperdjango_{variant}{lib_ext}"


def requested_variant(environ: dict[str, str] | None = None) -> str:
    """The variant named by the environment, defaulting to production.

    An unrecognised value is refused here rather than being rounded to the
    default: a typo that silently loaded ReleaseFast would report ReleaseFast
    everywhere and look like a passing Debug run.
    """
    # env-boundary: this resolves DURING the import of the native extension,
    # which the settings machinery itself sits on top of — reaching
    # `get_setting` from here would mean importing the very module being
    # selected. It is a build selector, not configuration.
    env = os.environ if environ is None else environ
    raw = env.get(BUILD_ENV_VAR, "").strip().lower()
    if not raw:
        return RELEASE_VARIANT
    if raw not in VARIANT_OPTIMIZE_MODES:
        accepted = ", ".join(sorted(VARIANT_OPTIMIZE_MODES))
        raise ValueError(
            f"{BUILD_ENV_VAR}={raw!r} is not a native build variant; "
            f"accepted values are: {accepted}"
        )
    return raw


def build_command(environ: dict[str, str] | None = None) -> str:
    """The command that builds the variant this process is asking for.

    Quoted by anything that has to tell a user the extension is missing — the
    CLI's refusal, the doctor's build check — so the instruction names the
    variant they selected rather than the production one they did not. An
    unreadable selector falls back to production: a refusal is no place to
    raise a second error.
    """
    try:
        variant = requested_variant(environ)
    except ValueError:
        variant = RELEASE_VARIANT
    return VARIANT_BUILD_COMMANDS[variant]


def resolve(variant: str, package_dir: Path, suffix: str) -> NativeVariant:
    """The file `variant` must be loaded from, or a named refusal.

    Raises `NativeVariantError` when the variant is not built. The message
    names the variant, the file that is missing and the command that produces
    it, because the only other thing this function could do — fall back to a
    mode that IS built — would make the caller's chosen build a suggestion.
    """
    if variant not in VARIANT_OPTIMIZE_MODES:
        accepted = ", ".join(sorted(VARIANT_OPTIMIZE_MODES))
        raise ValueError(
            f"{variant!r} is not a native build variant; accepted values are: {accepted}"
        )
    path = package_dir / variant_filename(variant, suffix)
    if not path.is_file():
        raise NativeVariantError(
            f"the {variant} native extension is not built: {path} does not exist. "
            f"Build it with: {VARIANT_BUILD_COMMANDS[variant]}",
            name=NATIVE_MODULE,
            path=str(path),
        )
    return NativeVariant(
        name=variant, path=path, optimize_mode=VARIANT_OPTIMIZE_MODES[variant]
    )


@dataclass(frozen=True, slots=True)
class NativeVariantFinder:
    """Meta-path finder that binds `NATIVE_MODULE` to the requested variant.

    Every variant is resolved first, so one that is not built is refused by
    name. Returns None for the production variant so the ordinary package finder
    handles it exactly as before; for a tagged variant it builds a spec around
    the tagged file. The module NAME in the spec stays `NATIVE_MODULE`, which
    is what makes `PyInit__hyperdjango_native` the init function CPython looks
    for regardless of the filename.
    """

    package_dir: Path

    def find_spec(
        self,
        fullname: str,
        path: object = None,
        target: object = None,
    ) -> importlib.machinery.ModuleSpec | None:
        if fullname != NATIVE_MODULE:
            return None
        variant = requested_variant()
        # Resolved for every variant, the production one included: a checkout
        # holding only a diagnostic build (CI's Debug and ReleaseSafe rungs)
        # then refuses by name -- which build is missing and the command that
        # builds it -- instead of the import system's bare "No module named
        # ... found for a different Python version".
        resolved = resolve(variant, self.package_dir, extension_suffix())
        if variant == RELEASE_VARIANT:
            return None
        loader = importlib.machinery.ExtensionFileLoader(fullname, str(resolved.path))
        return importlib.util.spec_from_file_location(
            fullname, str(resolved.path), loader=loader
        )


def install_finder(package_dir: Path) -> None:
    """Put the variant finder at the front of `sys.meta_path`, once.

    Idempotent because a re-imported package (a reload, a second interpreter
    path into the same module) must not stack duplicate finders in front of
    every import in the process.
    """
    for finder in sys.meta_path:
        if isinstance(finder, NativeVariantFinder):
            return
    sys.meta_path.insert(0, NativeVariantFinder(package_dir=package_dir))
