"""The gates' one exemption table for code under conversion stays honest.

``scripts/_under_conversion.py`` names each directory copied whole into the
repository and being converted in place (PyJobby: internal plan JobsPlan),
each gate it is still exempt from, and the conversion row that ends the
exemption. This holds the table to what is true:

* every directory it names exists;
* every gate it names is a gate file that exists (``tests/<name>.py`` or
  ``scripts/<name>.py``) and that consults the table (calls ``exempt``) — an
  entry for a gate that does not ask is a dead exemption;
* every entry says which conversion row clears it;
* :func:`exempt` answers only for paths inside the named directory.
"""

import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from _under_conversion import UNDER_CONVERSION, exempt  # noqa: E402


def _gate_file(name: str) -> Path | None:
    for candidate in (_ROOT / "tests" / f"{name}.py", _ROOT / "scripts" / f"{name}.py"):
        if candidate.is_file():
            return candidate
    return None


def test_every_named_directory_exists() -> None:
    missing = [d for d in UNDER_CONVERSION if not (_ROOT / d).is_dir()]
    assert not missing, f"exemption table names directories that are gone: {missing}"


def test_every_named_gate_exists_and_consults_the_table() -> None:
    problems: list[str] = []
    for directory, gates in UNDER_CONVERSION.items():
        for gate, row in gates.items():
            path = _gate_file(gate)
            if path is None:
                problems.append(f"{directory}: no gate file {gate!r}")
            elif f'"{gate}"' not in path.read_text(encoding="utf-8"):
                problems.append(f"{directory}: {gate} never asks exempt() for itself")
            if not row.strip():
                problems.append(f"{directory}: {gate} names no conversion row")
    assert not problems, "\n".join(problems)


def test_exempt_answers_only_inside_the_directory() -> None:
    directory, gates = next(iter(UNDER_CONVERSION.items()))
    gate = next(iter(gates))
    inside = _ROOT / directory / "x.py"
    assert exempt(inside, gate)
    assert not exempt(_ROOT / "services" / "hyperpager" / "app.py", gate)
    assert not exempt(_ROOT / f"{directory}_other.py", gate)
    assert not exempt(inside, "a_gate_not_listed")


def test_converted_code_is_exempt_from_nothing() -> None:
    """PyJobby's own code finished conversion (JobsPlan P4): every gate holds
    it like any other service. Only its test tree is still listed."""
    assert "services/pyjobby" not in UNDER_CONVERSION
    db = _ROOT / "services" / "pyjobby" / "pyjobby" / "db.py"
    for gates in UNDER_CONVERSION.values():
        for gate in gates:
            assert not exempt(db, gate), gate
