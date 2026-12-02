"""Native code asks objects for attributes by interned, pinned names, and the
JSON writer writes a datetime without calling it.

# hyper-test: unit

Run: uv run hyper-test native_attr_names

What was wrong
--------------
Every ``*String`` form of a CPython lookup — ``PyObject_GetAttrString``,
``PyObject_HasAttrString``, ``PyObject_CallMethod(obj, "name", ...)`` — builds
a new, never-interned ``str`` from the C literal on each call. The type
attribute cache is keyed on interned names, so each such lookup missed it and
walked the MRO the slow way, which the free-threaded build serialises. The
native JSON writer asked ``isoformat``, ``_value_``, ``model_dump`` and
``__dict__`` that way, TWICE per value (``HasAttrString`` then
``GetAttrString``): a dump of twenty-four plain-enum values ran at 6 % of the
machine's no-shared-state control across twenty-four threads. Template
filters, the date decoder, the native logger and the database error builder
did the same per call.

A datetime had a second, deeper cause that only a sample of the held workload
showed: the writer CALLED ``isoformat()``, and CPython's ``isoformat`` formats
every number through libc ``sprintf`` (the process-wide locale lock) and asks
an aware value's tzinfo for its offset through ``call_tzinfo_method``, which
does ``PyObject_CallMethod(tzinfo, "utcoffset", ...)`` — the same fresh-name
lookup, on the one tzinfo object every value in a zone shares. A dump of
datetimes ran at 12 % of control with every thread queued on one of those two
locks.

The fix: one registry of interned, pinned names (``zig/src/names.zig``),
interned at module exec, used by every per-call lookup; each protocol question
asked once (``GetOptionalAttr``) and the answer kept; ``model_dump(mode="json")``
one vectorcall with a pinned keyword tuple; and an exact ``datetime``/``date``/
``time`` written natively (``time_ops.isoformatNative``), its offset asked of
the tzinfo by the interned name, the UTC singleton answered without a call.

What this proves
----------------
The ANSWERS the new shapes must not move, which is where a native formatter
could silently differ: for every exact datetime, date and time the writer
emits exactly ``json.dumps(value.isoformat())`` — naive and aware, UTC and
fixed offsets east and west, offsets carrying seconds and microseconds, a zero
and a non-zero microsecond, years 1, 999 and 9999, ``fold=1`` — and a ZoneInfo
datetime its ``isoformat()`` followed by ``[key]``; a datetime SUBCLASS is
written by its own ``isoformat``; a time in a ZoneInfo zone and a foreign
tzinfo are still refused by name. An enum is its value, an object answering
``model_dump()`` is that dict, a platform model is its ``model_dump(mode="json")``,
a plain object its ``__dict__``. A value whose ``_value_`` lookup RAISES is
not written as its ``str()`` any more (a text substitution is data loss): it
goes on to the next protocol and, answering none, is refused by name. The
template engine's string tests and filters, its method calls and ``attr()``
filter answer as before through the registry names, and ``attr()`` now reads
a name longer than its old 128-byte scratch buffer instead of refusing it.

Measured peak RSS: finishes in well under a second, before the runner's
sampler takes a sample. One interpreter, no threads.
"""

import enum
import json
import sys
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta, timezone, tzinfo
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from hyperdjango.native import fast_json_dumps  # noqa: E402
from hyperdjango.templating import TemplateEngine  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.validation.core import BaseModel  # noqa: E402

_OFFSETS = (
    UTC,
    timezone(timedelta(0)),
    timezone(timedelta(hours=5, minutes=30), "IST"),
    timezone(-timedelta(hours=3)),
    timezone(timedelta(hours=23, minutes=59)),
    timezone(-timedelta(hours=23, minutes=59, seconds=59, microseconds=999999)),
    timezone(timedelta(seconds=7)),
    timezone(-timedelta(hours=3, seconds=7, microseconds=5)),
    timezone(timedelta(microseconds=1)),
)

_CIVIL = (
    (1, 1, 1, 0, 0, 0, 0),
    (999, 12, 31, 23, 59, 59, 999999),
    (2026, 9, 25, 12, 0, 0, 0),
    (2026, 9, 25, 12, 0, 0, 123456),
    (2024, 2, 29, 7, 5, 3, 10),
    (9999, 12, 31, 23, 59, 59, 999999),
)


def _dumped(value: object) -> str:
    return fast_json_dumps(value).decode("utf-8")


def _raises(value: object) -> str:
    try:
        fast_json_dumps(value)
    except (TypeError, ValueError) as exc:
        return type(exc).__name__
    return ""


def _check_datetimes() -> None:
    mismatches: list[str] = []
    for fields in _CIVIL:
        naive = datetime(*fields)
        candidates: list[datetime | date | time] = [
            naive,
            naive.date(),
            naive.time(),
            naive.replace(fold=1),
        ]
        for tz in _OFFSETS:
            candidates.append(naive.replace(tzinfo=tz))
            candidates.append(naive.time().replace(tzinfo=tz))
        for value in candidates:
            want = json.dumps(value.isoformat())
            got = _dumped(value)
            if got != want:
                mismatches.append(f"{value!r}: {got} != {want}")
    check(
        "every exact datetime/date/time is written as json.dumps(isoformat())",
        not mismatches,
        "; ".join(mismatches[:5]),
    )

    # A list of them, the shape a response carries.
    row = [datetime(2026, 9, 25, 12, 0, tzinfo=UTC), date(2026, 9, 25), time(8, 30)]
    check(
        "a list of values is each value's isoformat",
        _dumped(row) == json.dumps([v.isoformat() for v in row], separators=(",", ":")),
        _dumped(row),
    )

    new_york = ZoneInfo("America/New_York")
    for fields in _CIVIL[2:5]:
        zoned = datetime(*fields, tzinfo=new_york)
        want = json.dumps(f"{zoned.isoformat()}[America/New_York]")
        check(
            f"a ZoneInfo datetime {fields} is isoformat()[key]",
            _dumped(zoned) == want,
            _dumped(zoned),
        )

    check(
        "a time in a ZoneInfo zone is still refused",
        _raises(time(8, 0, tzinfo=new_york)) == "ValueError",
    )

    class Foreign(tzinfo):
        def utcoffset(self, dt: datetime | None) -> timedelta:
            return timedelta(hours=1)

        def dst(self, dt: datetime | None) -> timedelta:
            return timedelta(0)

    check(
        "a datetime with a foreign tzinfo is still refused",
        _raises(datetime(2026, 1, 1, tzinfo=Foreign())) == "ValueError",
    )

    class Stamp(datetime):
        def isoformat(self, sep: str = "T", timespec: str = "auto") -> str:
            return "stamped"

    check(
        "a datetime subclass is written by its own isoformat",
        _dumped(Stamp(2026, 1, 1)) == '"stamped"',
        _dumped(Stamp(2026, 1, 1)),
    )


class Colour(enum.Enum):
    RED = "red"
    GREEN = 2


@dataclass(slots=True)
class Principal:
    id: int
    name: str

    def model_dump(self) -> dict[str, int | str]:
        return {"id": self.id, "name": self.name}


class Article(BaseModel):
    id: int
    when: datetime


@dataclass
class Plain:
    """Not slotted, so it has an instance `__dict__`."""

    a: int = 1
    b: str = "x"


@dataclass
class Late:
    """Gains and loses `model_dump` after it has been dumped."""

    n: int = 1


def _late_dump(self: Late) -> dict[str, bool]:
    return {"late": True}


class RaisingValue:
    __slots__ = ()

    @property
    def _value_(self) -> str:
        raise RuntimeError("no value")


def _check_protocols() -> None:
    check(
        "an enum member is its value",
        _dumped({"a": Colour.RED, "b": Colour.GREEN}) == '{"a":"red","b":2}',
        _dumped({"a": Colour.RED, "b": Colour.GREEN}),
    )
    check(
        "an object answering model_dump() is that dict",
        _dumped(Principal(7, "ann")) == '{"id":7,"name":"ann"}',
        _dumped(Principal(7, "ann")),
    )
    article = Article(id=3, when=datetime(2026, 9, 25, 1, 2, 3, tzinfo=UTC))
    check(
        "a platform model is its model_dump(mode='json')",
        json.loads(_dumped(article)) == article.model_dump(mode="json"),
        _dumped(article),
    )
    check(
        "a plain object is its __dict__",
        _dumped(Plain()) == '{"a":1,"b":"x"}',
        _dumped(Plain()),
    )
    # The per-thread "does this class define model_dump" answer is keyed on
    # the class's version tag: a class that gains or loses the method is asked
    # again, never answered from what it used to be.
    late = Late()
    # Twice, so the second answer comes from the remembered probe.
    _dumped(late)
    before = _dumped(late)
    Late.model_dump = _late_dump
    gained = _dumped(late)
    del Late.model_dump
    lost = _dumped(late)
    check("a class without model_dump is its __dict__", before == '{"n":1}', before)
    check(
        "the same class, given model_dump, is dumped through it",
        gained == '{"late":true}',
        gained,
    )
    check("and, losing it again, is its __dict__ again", lost == '{"n":1}', lost)
    check(
        "a value whose _value_ lookup raises is refused, not written as its str()",
        _raises(RaisingValue()) == "TypeError",
        _raises(RaisingValue()),
    )


@dataclass(slots=True)
class Holder:
    title: str


def _check_templates() -> None:
    engine = TemplateEngine()
    long_name = "n" * 200
    holder = Holder(title="Dune")
    context = {"s": "Hello", "h": holder, "t": "a-b", "d": {"b": 1, "a": 2}}
    cases = (
        ("{{ s.upper() }}", "HELLO"),
        ("{{ s|upper }}|{{ s|lower }}|{{ ' x '|trim }}", "HELLO|hello|x"),
        ("{{ s is upper }}|{{ 'abc' is lower }}", "False|True"),
        ("{{ h|attr('title') }}", "Dune"),
        ("{{ t|replace('-', '+') }}", "a+b"),
        ("{{ 2.567|round(2) }}", "2.57"),
        ("{% for k, v in d|dictsort %}{{ k }}{{ v }}{% endfor %}", "a2b1"),
        ("{% for k, v in d|items %}{{ k }}{% endfor %}", "ba"),
    )
    for source, want in cases:
        got = engine.render_string(source, context)
        check(f"template {source!r} renders {want!r}", got == want, got)
    # A name past the old 128-byte scratch buffer is looked up, not refused:
    # an absent attribute is an undefined, which renders as nothing.
    got = engine.render_string("[{{ h|attr('" + long_name + "') }}]", context)
    check(
        "attr() with a 200-byte name reads the attribute (absent: undefined)",
        got == "[]",
        got,
    )


def main() -> bool:
    _check_datetimes()
    _check_protocols()
    _check_templates()
    return finish()


if __name__ == "__main__":
    run_main(main)
