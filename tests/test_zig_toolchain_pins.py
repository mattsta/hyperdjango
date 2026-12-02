"""Gate: every Zig download is the version `zig/build.zig.zon` states.

`.minimum_zig_version` in `zig/build.zig.zon` is the one statement of the Zig
the native extension is written against; `hyper-build` and the doctor read
their floor from it. Four places download a Zig by version and SHA-256 — the
bootstrap script, the CI toolchain action, and the two workflows that install
one directly — and a pin left behind on an older release builds nothing (the
code is written against the new one) while a SHA copied for one platform into
another refuses the tarball. This holds each of them to the manifest's version
and the same SHA per platform.

It also holds the Makefile to the resolved compiler: a recipe runs Zig through
scripts/zig_path.py (the one `hyper-build` finds), never a bare `zig`.
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from hyperdjango._zig_toolchain import zig_floor  # noqa: E402

BOOTSTRAP = REPO_ROOT / "scripts" / "dev_bootstrap.sh"
ACTION = REPO_ROOT / ".github" / "actions" / "setup-toolchain" / "action.yml"
WORKFLOWS = (
    REPO_ROOT / ".github" / "workflows" / "ci.yml",
    REPO_ROOT / ".github" / "workflows" / "deep-validation.yml",
)

_VERSION = re.compile(r"ZIG_VERSION=(\d+\.\d+\.\d+)")
#: `"Linux x86_64")  ARCH=x86_64-linux;  SHA=<hex>` (action) or `ZARCH=`/`ZSHA=` (bootstrap).
_ARCH_SHA = re.compile(r"Z?ARCH=([\w-]+);\s+Z?SHA=([0-9a-f]{64})")
_INLINE_SHA = re.compile(r'echo "([0-9a-f]{64})  /tmp/zig\.tar\.xz"')


def _versions(path: Path) -> list[str]:
    return _VERSION.findall(path.read_text())


def _arch_shas(path: Path) -> dict[str, str]:
    return dict(_ARCH_SHA.findall(path.read_text()))


def test_every_pin_is_the_manifest_version() -> None:
    floor = zig_floor().text
    for path in (BOOTSTRAP, ACTION, *WORKFLOWS):
        versions = _versions(path)
        assert versions, f"{path.relative_to(REPO_ROOT)} pins no ZIG_VERSION"
        assert set(versions) == {floor}, (
            f"{path.relative_to(REPO_ROOT)} pins Zig {sorted(set(versions))}; "
            f"zig/build.zig.zon states {floor}"
        )


def test_bootstrap_floor_is_the_manifest_minor() -> None:
    m = re.search(r"^ZIG_MIN_MINOR=(\d+)$", BOOTSTRAP.read_text(), re.MULTILINE)
    assert m is not None, "dev_bootstrap.sh states no ZIG_MIN_MINOR"
    assert int(m.group(1)) == zig_floor().minor


def test_the_same_platform_has_the_same_sha_everywhere() -> None:
    action = _arch_shas(ACTION)
    bootstrap = _arch_shas(BOOTSTRAP)
    assert action, "the toolchain action pins no per-platform SHA"
    assert bootstrap == action, (
        f"dev_bootstrap.sh {bootstrap} and the toolchain action {action} disagree"
    )
    for path in WORKFLOWS:
        shas = set(_INLINE_SHA.findall(path.read_text()))
        assert shas == {action["x86_64-linux"]}, (
            f"{path.relative_to(REPO_ROOT)} checks {sorted(shas)}; the action "
            f"pins x86_64-linux at {action['x86_64-linux']}"
        )


def test_the_detector_reads_what_it_checks() -> None:
    planted = 'case x in "Linux x86_64")  ARCH=x86_64-linux;  SHA=' + "a" * 64 + " ;;"
    assert _ARCH_SHA.findall(planted) == [("x86_64-linux", "a" * 64)]
    assert _VERSION.findall("ZIG_VERSION=0.17.0\n") == ["0.17.0"]


MAKEFILE = REPO_ROOT / "Makefile"
#: A recipe line that runs a bare `zig` — after a tab, `&&`, `;` or `|` — rather
#: than the compiler scripts/zig_path.py resolves.
_BARE_ZIG = re.compile(r"(?:^\t|&&|;|\|)\s*zig\s")


def test_makefile_runs_the_resolved_zig() -> None:
    """Every Makefile recipe that runs Zig runs the one the build resolves.

    A bare `zig` is whatever PATH holds: nothing on a host whose floor-meeting
    compiler is the repo-local .toolchain/ one, an older release elsewhere.
    """
    bare = [
        f"Makefile:{number}: {line.strip()}"
        for number, line in enumerate(MAKEFILE.read_text().splitlines(), 1)
        if _BARE_ZIG.search(line)
    ]
    assert not bare, "run Zig through scripts/zig_path.py:\n" + "\n".join(bare)
    assert "scripts/zig_path.py" in MAKEFILE.read_text()


def test_the_bare_zig_detector_sees_a_bare_recipe() -> None:
    assert _BARE_ZIG.search("\tcd zig && zig fmt src/")
    assert _BARE_ZIG.search("\tzig build test")
    assert not _BARE_ZIG.search(
        '\t@zig="$$(uv run python scripts/zig_path.py)" && cd zig && "$$zig" fmt src/'
    )
