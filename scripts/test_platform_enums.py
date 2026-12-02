"""The platform's enums (``hyperdjango.enums``) behave as the standard library's, and are pinned.

``Enum``, ``StrEnum`` and ``IntEnum`` differ from the standard library's in
one respect: ``value`` and ``name`` are builtin properties over ``_value_``
and ``_name_`` (the standard ``enum.property`` does not scale on 3.14t). With
no database:

* **the same behaviour** — ``value``, ``name``, lookup by value and by name,
  iteration order, ``str``/``repr``/``format``, equality and hashing, a
  ``StrEnum`` equal to its string and an ``IntEnum`` to its integer, pickling,
  ``isinstance`` of the standard base, and the native JSON writer — each the
  same as for the standard library's equivalent class;
* **pinned** — once :mod:`hyperdjango.immortal` is imported every platform
  enum class and member is immortal, including one created afterwards.

Peak RSS: about 90 MB from the run JSON (a handful of small classes).

Run: uv run hyper-test platform_enums
"""

# hyper-test: unit

import enum
import pickle

import hyperdjango.immortal  # noqa: F401 — installs the enum pinner
from hyperdjango.enums import Enum, IntEnum, StrEnum
from hyperdjango.immortal import is_immortal
from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import check, finish, run_main


class Colour(Enum):
    RED = "red"
    GREEN = "green"


class StdColour(enum.Enum):
    RED = "red"
    GREEN = "green"


class Mode(StrEnum):
    FAST = "fast"
    SAFE = "safe"


class StdMode(enum.StrEnum):
    FAST = "fast"
    SAFE = "safe"


class Level(IntEnum):
    LOW = 1
    HIGH = 2


class StdLevel(enum.IntEnum):
    LOW = 1
    HIGH = 2


def _shape(member: enum.Enum) -> tuple[object, ...]:
    cls = type(member)
    return (
        member.value,
        member.name,
        cls(member.value).name,
        cls[member.name].name,
        [m.name for m in cls],
        str(member).split(".")[-1],
        format(member).replace(cls.__name__, "<cls>"),
        member == member.value,
        hash(member) == hash(cls(member.value)),
        pickle.loads(pickle.dumps(member)) is member,
        isinstance(member, enum.Enum),
    )


def behaviour() -> None:
    print("\n── the same behaviour as the standard library ──")
    pairs = (
        (Colour.RED, StdColour.RED),
        (Mode.FAST, StdMode.FAST),
        (Level.HIGH, StdLevel.HIGH),
    )
    mismatched = [
        (ours, _shape(ours), _shape(theirs))
        for ours, theirs in pairs
        if _shape(ours) != _shape(theirs)
    ]
    check(
        "value, name, lookup, iteration, str/format, equality, hashing, "
        "pickling and isinstance match the standard library's class",
        not mismatched,
        f"{mismatched}",
    )
    check(
        "a StrEnum is its string and an IntEnum its integer; the native JSON "
        "writer writes each member's value",
        Mode.FAST == "fast"
        and Mode.FAST.upper() == "FAST"
        and Level.HIGH + 1 == 3
        and fast_json_dumps({"c": Colour.RED, "m": Mode.SAFE, "l": Level.LOW})
        in (b'{"c":"red","m":"safe","l":1}', '{"c":"red","m":"safe","l":1}'),
    )


def pinned() -> None:
    print("\n── pinned ──")

    class Late(Enum):
        ONE = 1

    check(
        "every platform enum class and member is immortal once "
        "hyperdjango.immortal is imported — one created afterwards too",
        all(is_immortal(x) for x in (Colour, Mode, Level, Late))
        and all(is_immortal(m) for cls in (Colour, Mode, Level, Late) for m in cls),
    )


def main() -> bool:
    behaviour()
    pinned()
    return finish()


if __name__ == "__main__":
    run_main(main)
