"""Gate: every vendored source under `zig/priv/` is tracked, none is ignored.

The native build compiles vendored code from `zig/priv/` — the H3 library and
the translate-c package that turns the CPython headers into Zig. A repo-wide
ignore rule written for build OUTPUT (`build/`) once matched translate-c's
`build/Translator.zig`, a source file `zig/build.zig` imports: the working
tree built, the commit did not contain the file, and a fresh checkout could
not build at all. This holds that no file under `zig/priv/` is ignored by any
rule, so what builds here is what a checkout gets.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))
from _treescan import shipped  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
PRIV = REPO_ROOT / "zig" / "priv"


def _ignored(paths: list[str]) -> list[str]:
    run = subprocess.run(
        ["git", "check-ignore", "--no-index", "--stdin"],
        cwd=REPO_ROOT,
        input="\n".join(paths),
        capture_output=True,
        text=True,
        check=False,
    )
    # 0: some path is ignored; 1: none is; anything else is git failing.
    assert run.returncode in (0, 1), run.stderr
    return [line for line in run.stdout.splitlines() if line]


def test_no_vendored_source_is_ignored() -> None:
    files = sorted(
        str(p.relative_to(REPO_ROOT))
        for p in shipped(PRIV, "*")
        if p.is_file() and ".zig-cache" not in p.parts
    )
    assert files, "zig/priv/ holds no files"
    ignored = _ignored(files)
    assert not ignored, (
        f"{len(ignored)} vendored source file(s) are git-ignored, so a checkout "
        "lacks them; un-ignore them in .gitignore:\n" + "\n".join(ignored)
    )


def test_the_detector_sees_an_ignored_path() -> None:
    # `build/` is ignored repo-wide outside the vendored package.
    assert _ignored(["some/other/build/thing.zig"]) == ["some/other/build/thing.zig"]
