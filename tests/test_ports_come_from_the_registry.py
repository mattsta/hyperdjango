"""Validation gate: every test server port comes from the shared registry.

Two checkouts can run their suites at the same time because every reserved port
is shifted by ``HYPER_TEST_PORT_OFFSET``: the registry in ``scripts/e2e_helper``
adds the offset once, and every file that reads ``TEST_PORTS[...]`` moves with
it. A file that writes the number instead does not move, so both checkouts bind
the same port and one of them fails to start — with a message about binding, in
a file that has nothing to do with whatever the other checkout was running.

That is exactly how it presented: ``Failed to bind to 127.0.0.1:19187`` under an
offset of 1900, from a file whose port was the literal ``19187``. Three of the
literals this gate found were worse than un-shifted — they were already ANOTHER
file's reserved port, and only the scheduler had been keeping the two apart.

So: inside ``scripts/test_*.py`` and ``tests/**/test_*.py``, an integer in the
reserved band may not be written down. It comes from ``TEST_PORTS``, or it is
not a server port and is named below with the reason. Ports outside the band —
PostgreSQL's 5432, SMTP's 587, the 8000 an example serves on — are not this
registry's business and are not matched.

``tests/`` joined the scan after four standalone server fixtures were found on
numbers of their own: one of them sat inside another file's reserved slot, and
none of them moved with the offset.
"""

import ast
import re
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = REPO_ROOT / "scripts"
TESTS = REPO_ROOT / "tests"
sys.path.insert(0, str(SCRIPTS))

# Other test files create and delete scripts of their own while this scan runs;
# a file gone between the glob and the read is read as nothing, not a crash.
from _treescan import read_source, shipped  # noqa: E402

# The band the suite reserves for its own servers. e2e_helper's registry lives
# entirely inside it, and so does every literal this gate is looking for.
_BAND_LOW = 18000
_BAND_HIGH = 19999

# Integers in the band that are not ports, by "<file>:<line text>" — each is a
# measurement or a documented number that happens to fall in the range.
_NOT_A_PORT = re.compile(
    r"""
    ^\s*\#            # a comment line: prose about a port, not a use of one
    """,
    re.VERBOSE,
)

# Files exempt with a reason. A new entry needs a reason of the same kind: a
# number in the band that is not a port a server binds.
_ALLOWED = {
    # Throughput figures in a capacity-model unit test — requests per second,
    # written as floats, that happen to land in the port band.
    "test_bench_conn_capacity.py": "rps figures in a capacity model, not ports",
    # The registry itself.
    "e2e_helper.py": "the registry these numbers come from",
    # The band this gate scans, written as its two bounds.
    "test_ports_come_from_the_registry.py": "the band bounds the scan uses",
}


def _sources() -> list[Path]:
    return sorted(SCRIPTS.glob("test_*.py")) + sorted(shipped(TESTS, "test_*.py"))


def _in_band(node: ast.AST) -> bool:
    """An integer literal inside the reserved port band.

    ``bool`` is an ``int`` in Python and a float is not, so both are excluded:
    the rps figures a capacity test writes as ``19400.0`` are measurements, and
    ``True`` is not a port.
    """
    return (
        isinstance(node, ast.Constant)
        and type(node.value) is int
        and _BAND_LOW <= node.value <= _BAND_HIGH
    )


def _offenders() -> list[str]:
    found: list[str] = []
    for path in _sources():
        if path.name in _ALLOWED:
            continue
        text = read_source(path)
        if text is None:
            continue
        lines = text.splitlines()
        tree = ast.parse(text)
        for node in ast.walk(tree):
            targets: list[ast.AST] = []
            if isinstance(node, (ast.Assign, ast.AnnAssign)):
                targets = [node.value] if node.value is not None else []
            elif isinstance(node, ast.Call):
                targets = [kw.value for kw in node.keywords if kw.arg == "port"]
            for value in targets:
                if not _in_band(value):
                    continue
                line = lines[value.lineno - 1].strip()
                found.append(f"{path.name}:{value.lineno}: {line}")
    return found


def test_no_test_file_writes_its_own_port():
    offenders = _offenders()
    assert not offenders, (
        "a server port in the reserved band must come from "
        "e2e_helper.TEST_PORTS, so HYPER_TEST_PORT_OFFSET shifts it and two "
        "checkouts can run at once. Register a key for it and read it from "
        "there:\n\n" + "\n".join(offenders)
    )


def test_the_registry_has_no_duplicate_ports():
    """Two keys on one number is the same collision, written down."""
    import sys

    if str(SCRIPTS) not in sys.path:
        sys.path.insert(0, str(SCRIPTS))
    from e2e_helper import _TEST_PORT_BASES

    seen: dict[int, str] = {}
    clashes: list[str] = []
    for name, port in _TEST_PORT_BASES.items():
        if port in seen:
            clashes.append(f"{port}: {seen[port]} and {name}")
        seen[port] = name
    assert not clashes, (
        "two reserved keys name the same port, so the two files that read them "
        f"collide under every offset: {clashes}"
    )


def test_the_gate_reads_the_suite():
    """A gate that scanned nothing would pass forever."""
    assert len(_sources()) > 100, f"{len(_sources())} test scripts found"
