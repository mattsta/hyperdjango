"""Bisect the ``r`` date-filter character at 1/8/24 threads.

Each row is one construct of ``formats.format_datetime(dt, "r")`` on a
``+05:30`` datetime of the thread's own, measured with
``benchmarks.scaling.core.measure_scaling`` against the same run's control, so
the rows compare with each other and with the ``formats_rfc2822`` scaling row.

``utcoffset_method``   ``dt.utcoffset()``
``utc_offset_micros``  ``timeformat.utc_offset_micros(dt)``
``weekday``            ``dt.weekday()``
``fields``             ``dt.day``, ``dt.month``, ``dt.year``, ``dt.hour``, ``dt.minute``, ``dt.second``
``fstring``            the RFC 2822 f-string over prebuilt parts
``rfc2822``            ``formats._rfc2822(dt)``
``format_datetime``    ``formats.format_datetime(dt, "r")`` (the scaling row)

Usage: ``uv run python scripts/bench_rfc2822_bisect.py [--label L] [row ...]``.
Output: ``logs/bench_rfc2822_bisect[_L].txt``.
"""

import sys
from collections.abc import Callable
from datetime import datetime, timedelta, timezone
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    # benchmarks/ ships only in a source checkout and is not installed.
    sys.path.insert(0, str(_ROOT))

from benchmarks.scaling.core import measure_control, measure_scaling  # noqa: E402
from benchmarks.scaling.workloads._fixtures import own_str  # noqa: E402
from hyperdjango import formats  # noqa: E402
from hyperdjango.immortal import immortal  # noqa: E402
from hyperdjango.timeformat import utc_offset_micros  # noqa: E402

THREADS = (1, 8, 24)
SECONDS = 0.6
REPEATS = 3


def _value(index: int) -> datetime:
    zone = timezone(timedelta(hours=5, minutes=30))
    return datetime(2026, 9, 25, 14, 30, 5, index, tzinfo=zone)


def make_utcoffset_method(index: int) -> Callable[[int], None]:
    dt = _value(index)

    def work(_i: int) -> None:
        dt.utcoffset()

    return work


def make_utc_offset_micros(index: int) -> Callable[[int], None]:
    dt = _value(index)
    read = utc_offset_micros

    def work(_i: int) -> None:
        read(dt)

    return work


def make_weekday(index: int) -> Callable[[int], None]:
    dt = _value(index)

    def work(_i: int) -> None:
        dt.weekday()

    return work


def make_fields(index: int) -> Callable[[int], None]:
    dt = _value(index)

    def work(_i: int) -> None:
        (dt.day, dt.month, dt.year, dt.hour, dt.minute, dt.second)

    return work


def make_fstring(index: int) -> Callable[[int], None]:
    day_abbr = own_str("Fri")
    month_abbr = own_str("Sep")
    tz_str = own_str("+0530")
    day, year, hour, minute, second = 25, 2026, 14, 30, 5 + index % 2

    def work(_i: int) -> None:
        f"{day_abbr}, {day} {month_abbr} {year} {hour:02d}:{minute:02d}:{second:02d} {tz_str}"

    return work


_TWO = immortal(tuple(immortal(f"{n:02d}") for n in range(100)))


def make_fstring_table(index: int) -> Callable[[int], None]:
    day_abbr = own_str("Fri")
    month_abbr = own_str("Sep")
    tz_str = own_str("+0530")
    day, year, hour, minute, second = 25, 2026, 14, 30, 5 + index % 2

    def work(_i: int) -> None:
        f"{day_abbr}, {day} {month_abbr} {year} {_TWO[hour]}:{_TWO[minute]}:{_TWO[second]} {tz_str}"

    return work


def make_format_spec(index: int) -> Callable[[int], None]:
    hour = 14 + index % 2

    def work(_i: int) -> None:
        f"{hour:02d}"

    return work


def make_rfc2822(index: int) -> Callable[[int], None]:
    dt = _value(index)
    render = formats._rfc2822

    def work(_i: int) -> None:
        render(dt)

    return work


def make_format_datetime(index: int) -> Callable[[int], None]:
    dt = _value(index)
    spec = own_str("r")
    render = formats.format_datetime

    def work(_i: int) -> None:
        render(dt, spec)

    return work


ROWS: tuple[tuple[str, Callable[[int], Callable[[int], None]]], ...] = (
    ("utcoffset_method", make_utcoffset_method),
    ("utc_offset_micros", make_utc_offset_micros),
    ("weekday", make_weekday),
    ("fields", make_fields),
    ("fstring", make_fstring),
    ("fstring_table", make_fstring_table),
    ("format_spec", make_format_spec),
    ("rfc2822", make_rfc2822),
    ("format_datetime", make_format_datetime),
)


def main() -> int:
    args = sys.argv[1:]
    label = ""
    if len(args) >= 2 and args[0] == "--label":
        label = args[1]
        args = args[2:]
    only = set(args)
    lines: list[str] = []
    control = measure_control(THREADS, SECONDS)
    lines.append(
        "control: " + "  ".join(f"{n}:{control.speedup_at(n):.2f}x" for n in THREADS)
    )
    print(lines[-1], flush=True)
    for name, make in ROWS:
        if only and name not in only:
            continue
        result = measure_scaling(make, THREADS, SECONDS, name, REPEATS)
        cells = []
        for n in THREADS:
            frac = result.speedup_at(n) / control.speedup_at(n)
            ops = next(p.ops_per_sec for p in result.points if p.threads == n)
            cells.append(f"{n}:{ops:>12,.0f} {frac:>5.0%}")
        lines.append(f"{name:<18} " + "  ".join(cells))
        print(lines[-1], flush=True)
    suffix = f"_{label}" if label else ""
    out = Path(f"logs/bench_rfc2822_bisect{suffix}.txt")
    out.write_text("\n".join(lines) + "\n")
    print(f"-> {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
