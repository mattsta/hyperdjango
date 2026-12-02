"""Gate: no class body in the framework or its services defines a method twice.

A second ``def name`` in one class body silently replaces the first, so the
first body is dead code that reads as live and every caller runs whichever came
last. A linter's redefinition rule has let one through in this tree; this gate
walks every class body in ``hyperdjango/`` and ``services/``
(``scripts/check_duplicate_class_members.py``) and requires none.

The detector is driven against the shape it exists to catch, and against the
three shapes the language gives a second definition a meaning of its own
(overload stubs, property accessors, singledispatch registrations), so a change
that blinds it, or that starts flagging a legitimate pattern, fails here.
"""

from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(_ROOT / "scripts"))

from check_duplicate_class_members import check_tree, duplicates_in  # noqa: E402

_SHADOWED = """
class Hook:
    async def on_event(self, ctx):
        return "first"

    def other(self):
        return 1

    async def on_event(self, ctx):
        return "second"


def factory():
    class Inner:
        def run(self):
            return 1

        def run(self):
            return 2

    return Inner
"""

_LEGITIMATE = """
import functools
from typing import overload


class Shapes:
    @overload
    def get(self, key: int) -> int: ...
    @overload
    def get(self, key: str) -> str: ...
    def get(self, key):
        return key

    @property
    def size(self):
        return self._size

    @size.setter
    def size(self, value):
        self._size = value

    @size.deleter
    def size(self):
        del self._size

    @functools.singledispatchmethod
    def handle(self, arg):
        return arg

    @handle.register
    def _(self, arg: int):
        return arg


class Other:
    def get(self):
        return 0
"""


def test_the_detector_finds_a_shadowed_method() -> None:
    found = duplicates_in(_SHADOWED, "example.py")
    assert [(d.class_name, d.name, d.first_line, d.line) for d in found] == [
        ("Hook", "on_event", 3, 9),
        ("Inner", "run", 15, 18),
    ], found


def test_the_detector_leaves_the_language_rebindings_alone() -> None:
    assert duplicates_in(_LEGITIMATE, "example.py") == []


def test_no_class_defines_a_method_twice() -> None:
    found = check_tree()
    assert not found, "\n".join(d.render() for d in found)
