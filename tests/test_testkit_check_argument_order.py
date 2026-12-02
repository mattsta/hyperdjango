"""Validation gate: no ``check()`` call is written with its arguments reversed.

The testkit harness is ``check(name, cond, detail)`` — the NAME first. Written
the other way round, ``check(counter == 10, "the counter reached ten")``, the
comparison is recorded as the assertion's NAME and the message becomes the
CONDITION. A non-empty string is truthy, so the assertion passes
unconditionally for the rest of its life, printing a green line whose text
happens to be a boolean. It happened once in this cycle: a detector written
that way stayed green with the fix it existed to detect reverted, and it was
found only because somebody probed it by hand.

Nothing else in the suite can catch that. A reversed check does not fail, does
not warn, and does not change any count — it silently converts a guarantee
into a decoration, and every verdict that rests on the file it lives in
becomes worthless. So it is refused twice: statically here, over every
``scripts/test_*.py`` and ``tests/test_*.py``, and at runtime by the harness
itself, which raises a ``TypeError`` naming the call site when its first
argument is not a string — that catches the spelling the scan cannot see, a
condition computed into a variable and passed in the name's place.

Files that carry their own condition-first ``check(condition, msg)`` — a good
many older tests predate the harness — are correct as they stand and are left
alone; the scan reads the local definition to tell which convention a file is
written in. See scripts/check_testkit_check_argument_order.py for the rule.
"""

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))
import check_testkit_check_argument_order as gate  # noqa: E402
from _treescan import shipped  # noqa: E402

from hyperdjango.testkit import harness  # noqa: E402

# Spelled in pieces so this file does not itself contain the pattern its
# fixtures plant: the gate scans every test file, this one included, and would
# otherwise report its own examples.
_CALL = "check" + "("


def _format(path: pathlib.Path, violations) -> list[str]:
    return [f"{path.relative_to(_ROOT)}:{v.lineno}: {v}" for v in violations]


def _all_violations() -> list[str]:
    out: list[str] = []
    for root in (_ROOT / "scripts", _ROOT / "tests"):
        for path in sorted(shipped(root, "test_*.py")):
            out += _format(path, gate.check_file(path))
    return out


_HARNESS_IMPORT = "from hyperdjango.testkit import check, finish\n\n\n"


@pytest.mark.parametrize(
    ("condition", "shape"),
    [
        ("counter == 10", "comparison"),
        ("counter > 0 and ready", "and/or expression"),
        ("not ready", "not expression"),
        ("True", "bool literal"),
        ("thing is None", "identity test"),
        ("isinstance(thing, str)", "isinstance() call"),
        ("is_immortal(table)", "is_immortal() call"),
        ("all(values)", "all() call"),
        ("any(values)", "any() call"),
    ],
)
def test_each_reversed_shape_is_refused(condition: str, shape: str) -> None:
    """Every condition shape named in the rule is caught in the name's place."""
    planted = gate.check_source(
        _HARNESS_IMPORT + "def test_x():\n    " + _CALL + condition + ', "a message")\n'
    )
    assert planted, f"a reversed {shape} was not detected"
    assert planted[0].lineno == 5, planted
    assert shape in str(planted[0]), str(planted[0])


def test_an_fstring_message_is_refused_too() -> None:
    """The message half counts whether it is a literal or an f-string."""
    planted = gate.check_source(
        _HARNESS_IMPORT + "def test_x():\n    " + _CALL + 'n == 3, f"n was {n}")\n'
    )
    assert planted, "a reversed call with an f-string message was not detected"


def test_a_condition_first_is_refused_whatever_follows_it() -> None:
    """An assertion's name is a string; a condition there is wrong regardless."""
    planted = gate.check_source(
        _HARNESS_IMPORT + "def test_x():\n    " + _CALL + "n == 3, message)\n"
    )
    assert planted, "a reversed call with a non-literal message was not detected"


def test_the_right_way_round_is_accepted() -> None:
    """The harness order, with every shape the rule looks for as the condition."""
    body = "".join(
        f'    {_CALL}"name {i}", {condition})\n'
        for i, condition in enumerate(
            [
                "counter == 10",
                "not ready",
                "isinstance(thing, str)",
                "all(values)",
                "thing is None",
                "True",
            ]
        )
    )
    clean = gate.check_source(_HARNESS_IMPORT + "def test_x():\n" + body)
    assert not clean, clean


def test_a_computed_name_is_accepted() -> None:
    """A name built at runtime is legitimate — only a CONDITION there is not."""
    clean = gate.check_source(
        _HARNESS_IMPORT
        + "def test_x():\n    "
        + _CALL
        + 'f"row {i} survived", rows[i] is not None)\n'
    )
    assert not clean, clean


def test_a_file_with_its_own_condition_first_check_is_left_alone() -> None:
    """The older convention is correct in its own file and must not be reported."""
    own = (
        "def check(condition: bool, msg: str) -> None:\n"
        "    assert condition, msg\n"
        "\n"
        "\n"
        "def test_x():\n    " + _CALL + 'counter == 10, "the counter reached ten")\n'
    )
    assert not gate.check_source(own), gate.check_source(own)

    # ...but the same file written with a NAME-first check of its own is judged
    # exactly like one that imports the harness, because the defect is the same.
    same_shape_name_first = (
        'def check(name: str, condition, detail="") -> None:\n'
        "    assert condition, detail\n"
        "\n"
        "\n"
        "def test_x():\n    " + _CALL + 'counter == 10, "the counter reached ten")\n'
    )
    assert gate.check_source(same_shape_name_first), (
        "a name-first local check was not judged"
    )


def test_another_objects_check_method_is_not_judged() -> None:
    """``thing.check(...)`` is a different API and is none of this rule's business."""
    clean = gate.check_source(
        _HARNESS_IMPORT
        + "def test_x():\n    "
        + "validator."
        + _CALL
        + 'value == 3, "message")\n'
    )
    assert not clean, clean


def test_the_gate_reaches_most_of_the_tree() -> None:
    """A rule that stopped applying everywhere would report nothing and look clean."""
    judged = [
        path
        for root in (_ROOT / "scripts", _ROOT / "tests")
        for path in sorted(shipped(root, "test_*.py"))
        if gate.is_judged(path)
    ]
    assert len(judged) >= 400, f"only {len(judged)} file(s) in scope"


def test_the_harness_refuses_a_condition_in_the_name_position() -> None:
    """The runtime half: what the static scan cannot see still cannot pass."""
    run = harness.TestRun()
    with pytest.raises(TypeError) as caught:
        run.check(1 == 1, "one is one")
    message = str(caught.value)
    assert "check() takes the NAME first" in message, message
    assert __file__ in message, message
    assert run.passed == 0 and run.failed == 0, (run.passed, run.failed)

    # And the right way round still records a pass.
    assert run.check("one is one", 1 == 1) is True
    assert run.passed == 1 and run.failed == 0, (run.passed, run.failed)


def test_no_check_call_has_its_arguments_reversed() -> None:
    violations = _all_violations()
    assert not violations, (
        f"{len(violations)} check() call(s) with the condition where the name "
        f"belongs. These assertions pass whatever the code does — swap the "
        f"arguments to check(name, cond, detail):\n  " + "\n  ".join(violations)
    )
