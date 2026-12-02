"""Validation gate: no test writes into the repository's ``scripts/``.

``scripts/`` is both where ``hyper-test`` discovers script tests and what every
tree-scanning gate reads while other tests run. The runner's self-tests used to
write stub ``test_zz_*.py`` files there to drive a nested run over them; a gate
scanning at the same moment read a stub half-written, or one that broke by
design the rule the gate checks, and failed on a file no commit contains
(observed: ``test_servers_launch_through_apprunner`` failing on a tree-stop
stub). The runner now takes an explicit discovery root
(``testkit.SCRIPTS_DIR_ENV``), and stubs live under
``testkit.stub_scripts_dir``.

The first test proves the detector catches every shape the stub writers used;
the second holds the shipped tree to it. See
scripts/check_no_writes_into_scripts.py for the rule.
"""

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

import check_no_writes_into_scripts as gate  # noqa: E402

#: The shapes the stub writers took, each a write the gate must report.
_PLANTED_IN_SCRIPTS = {
    "a module-level scripts dir joined with a stub name": (
        "from pathlib import Path\n"
        "_PROJECT = Path(__file__).resolve().parent.parent\n"
        '_SCRIPTS = _PROJECT / "scripts"\n'
        'stub = _SCRIPTS / "test_zz_stub.py"\n'
        'stub.write_text("x")\n'
    ),
    "an inline project / 'scripts' / name path": (
        "from pathlib import Path\n"
        "_PROJECT = Path(__file__).resolve().parent.parent\n"
        '(_PROJECT / "scripts" / "test_zz_stub.py").write_text("x")\n'
    ),
    "a stub helper that builds the path in a function": (
        "from pathlib import Path\n"
        '_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"\n'
        "def _write(name, source):\n"
        '    path = _SCRIPTS / f"test_{name}.py"\n'
        "    path.write_text(source)\n"
    ),
    "a relative Path('scripts') joined with a name": (
        'import pathlib\n(pathlib.Path("scripts") / "test_zz_x.py").touch()\n'
    ),
    "this file's own directory, from a file in scripts/": (
        "from pathlib import Path\n"
        'TEST_DIR = Path(__file__).parent / "_templates"\n'
        "TEST_DIR.mkdir(parents=True, exist_ok=True)\n"
    ),
    "an open() for writing": (
        "from pathlib import Path\n"
        '_SCRIPTS = Path(__file__).parent.parent / "scripts"\n'
        'with open(_SCRIPTS / "test_zz_x.py", "w") as f:\n'
        '    f.write("x")\n'
    ),
    "a sibling path of a scripts file": (
        "from pathlib import Path\n"
        '_SCRIPTS = Path(__file__).parent.parent / "scripts"\n'
        '(_SCRIPTS / "a.py").with_suffix(".log").write_bytes(b"")\n'
    ),
    "a shutil copy onto it": (
        "import shutil\n"
        "from pathlib import Path\n"
        '_SCRIPTS = Path(__file__).parent.parent / "scripts"\n'
        'shutil.copy("stub.py", _SCRIPTS / "test_zz_x.py")\n'
    ),
}

#: What stays legal: reading scripts/, and writing anywhere else.
_CLEAN = (
    "from pathlib import Path\n"
    "from hyperdjango.testkit import stub_scripts_dir\n"
    '_SCRIPTS = Path(__file__).parent.parent / "scripts"\n'
    'source = (_SCRIPTS / "e2e_helper.py").read_text()\n'
    'found = sorted(_SCRIPTS.glob("test_*.py"))\n'
    'with open(_SCRIPTS / "e2e_helper.py") as f:\n'
    "    f.read()\n"
    'stubs = stub_scripts_dir("x")\n'
    "stubs.mkdir(parents=True)\n"
    '(stubs / "test_zz_x.py").write_text("x")\n'
)


def test_the_detector_catches_every_stub_writer_shape() -> None:
    missed = [
        label
        for label, source in _PLANTED_IN_SCRIPTS.items()
        if not gate.check_source(source, in_scripts=True)
    ]
    assert not missed, f"writes into scripts/ the gate did not report: {missed}"
    clean = gate.check_source(_CLEAN, in_scripts=True)
    assert not clean, f"reads, and writes elsewhere, were reported: {clean}"
    # A file OUTSIDE scripts/ writing beside itself is not writing into scripts/.
    beside = gate.check_source(
        _PLANTED_IN_SCRIPTS["this file's own directory, from a file in scripts/"],
        in_scripts=False,
    )
    assert not beside, beside


def test_no_test_writes_into_scripts() -> None:
    violations = [
        f"{path.relative_to(_ROOT)}:{violation.lineno}: {violation}"
        for path in gate.sources_under_rule(_ROOT)
        for violation in gate.check_file(path)
    ]
    assert not violations, (
        f"{len(violations)} write(s) into scripts/ from a test:\n  "
        + "\n  ".join(violations)
    )
