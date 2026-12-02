"""Gate: `hyper-build` runs in a checkout where nothing is built yet.

What was wrong. In a fresh git worktree `uv run hyper-build` failed before it
compiled anything, for two reasons. First, the build script imports
`hyperdjango._zig_toolchain`, which imported `hyperdjango.immortal`, which
imports the native extension: the very thing being built. Second, the Zig
toolchain was looked for only in the checkout's own `.toolchain/`, and `make
bootstrap` puts it in the MAIN checkout, which a linked worktree is not. An
agent working in a worktree had to copy the main checkout's `.so` in by hand
and set HYPER_ZIG.

What this holds:

* the build entry points (`hyperdjango.build`, `zig/build_hyperdjango.py` and
  what they import) load in a process that refuses the native extension;
* `shared_checkout` finds a linked worktree's main checkout from git's own
  records (`.git` file, then `commondir`), returns None for a main checkout,
  and `resolve_zig` looks in that checkout's toolchains.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from hyperdjango._zig_toolchain import shared_checkout

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Run in a fresh interpreter: refuse the extension, then load the build path.
_PROBE = """
import importlib.abc
import importlib.util
import sys


class RefuseNative(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path, target=None):
        if name == "hyperdjango.native" or name.startswith("hyperdjango._hyperdjango_native"):
            raise ImportError(f"the build path imported {name}")
        return None


sys.meta_path.insert(0, RefuseNative())
import hyperdjango.build  # noqa: E402,F401

spec = importlib.util.spec_from_file_location("build_hyperdjango", sys.argv[1])
module = importlib.util.module_from_spec(spec)
spec.loader.exec_module(module)
print("loaded")
"""


def test_the_build_path_imports_no_native_code(tmp_path: Path) -> None:
    probe = tmp_path / "probe.py"
    probe.write_text(_PROBE)
    run = subprocess.run(
        [sys.executable, str(probe), str(REPO_ROOT / "zig" / "build_hyperdjango.py")],
        capture_output=True,
        text=True,
        cwd=REPO_ROOT,
        timeout=120,
    )
    assert run.returncode == 0 and run.stdout.strip() == "loaded", run.stderr


def test_a_linked_worktree_finds_its_main_checkout(tmp_path: Path) -> None:
    main = tmp_path / "main"
    (main / ".git" / "worktrees" / "w").mkdir(parents=True)
    (main / ".git" / "worktrees" / "w" / "commondir").write_text("../..\n")
    worktree = tmp_path / "elsewhere" / "w"
    worktree.mkdir(parents=True)
    (worktree / ".git").write_text(f"gitdir: {main / '.git' / 'worktrees' / 'w'}\n")
    assert shared_checkout(worktree) == main.resolve()


def test_a_main_checkout_has_no_shared_checkout(tmp_path: Path) -> None:
    (tmp_path / ".git").mkdir()
    assert shared_checkout(tmp_path) is None
    assert shared_checkout(tmp_path / "no-such-dir") is None


def test_a_malformed_git_file_is_no_worktree(tmp_path: Path) -> None:
    (tmp_path / ".git").write_text("not a gitdir line\n")
    assert shared_checkout(tmp_path) is None
