# hyper-test: unit
"""No int is written through a format spec on the per-request path.

What was wrong, and why it mattered: an int formatted with a spec —
``f"{n:02d}"``, ``f"{n:06d}"``, ``f"{n:016x}"`` — looks ``__format__`` up on
int per call, and that lookup takes a reference on the one method every thread
shares. Measured alone at twenty-four threads each read 15-18 % of the
machine's control, where the pinned ``"00".."99"`` table read 110 %,
``str(n).zfill(k)`` 117 % and ``n.to_bytes(8).hex()`` 107 %. Such f-strings
sat on request paths: the microseconds of every ISO duration the Python writer
emits (``coercion.format_duration``), the clock of every interval literal a
``DurationField`` binds, and the trace and span ids of every traceparent header
and every log record correlated with a span.

Those now read ``hyperdjango.padded`` (``TWO_DIGITS``, ``zfill``,
``to_bytes().hex()``), and this gate refuses an int format spec — in an
f-string, ``format()`` or a constant ``str.format`` template — in the modules
``scripts/test_scaling_registry.py`` requires a workload for, and in the modules
this change moved off one, unless the statement sits inside a ``raise`` (a
refusal builds its message once) or the line before it carries
``# int-format: <why it is not per request>``.

What this proves: the detector flags every spelling of an int spec (a type of
d x X o b n c, a zero fill or grouping with no type, a nested width) and none
of a float spec, a string width, a bare field or ``%``-formatting, and honours
the raise and marker exemptions; no registered module has an unmarked one;
``TWO_DIGITS`` is pinned and spells ``f"{n:02d}"`` for 0..99; ``zfill`` and
``to_bytes().hex()`` write exactly what the specs wrote, negatives and the
64-bit edges included; and every converted writer — ``format_duration``,
``DurationField.to_db_value``, ``trace_id_hex``, ``span_id_hex``,
``to_log_extra``, ``format_traceparent``, ``format_release_stamp`` and
``released_at_text`` — writes byte for byte what its f-string wrote, over
hundreds of values.

Run: uv run hyper-test two_digit_format_gate
"""

import ast
import io
import random
import re
import string
import tokenize
from datetime import UTC, datetime, timedelta
from pathlib import Path

from _scaling_required import REQUIRED_MODULES

from hyperdjango.fields import DurationField
from hyperdjango.immortal import is_immortal
from hyperdjango.padded import TWO_DIGITS
from hyperdjango.telemetry.context import SpanContext
from hyperdjango.telemetry.w3c import TRACEPARENT_VERSION, format_traceparent
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core.coercion import format_duration
from hyperdjango.versioning import format_release_stamp, released_at_text

_ROOT = Path(__file__).resolve().parent.parent

#: Modules whose int formatting this change moved to the helpers; not all of
#: them are in the registry's list, and none may drift back.
_ALSO_CHECKED: tuple[str, ...] = (
    "hyperdjango/fields.py",
    "hyperdjango/padded.py",
    "hyperdjango/telemetry/w3c.py",
    "hyperdjango/validation/core/coercion.py",
    "hyperdjango/versioning.py",
)

_MARKER = "# int-format:"

# [[fill]align][sign][z][#][0][width][grouping][.precision][type]
_SPEC = re.compile(
    r"(?:(?P<fill>.)?(?P<align>[<>=^]))?(?P<sign>[-+ ])?z?#?(?P<zero>0)?"
    r"(?P<width>[0-9]+)?(?P<grouping>[,_])?(?:\.(?P<precision>[0-9]+))?"
    r"(?P<type>[bcdeEfFgGnosxX%])?\Z"
)
_INT_TYPES = frozenset("bcdnoxX")


def spec_is_int(spec: str) -> bool:
    """Whether a format spec is one only an int (or a float read as one)
    takes: an int presentation type, or a zero fill or a grouping with no
    type and no precision."""
    match = _SPEC.fullmatch(spec)
    if match is None:
        return False
    kind = match.group("type")
    if kind is not None:
        return kind in _INT_TYPES
    if match.group("precision") is not None:
        return False
    return match.group("zero") is not None or match.group("grouping") is not None


def _joined_spec(spec: ast.JoinedStr) -> str:
    """A spec's text with each nested field read as a digit (a width)."""
    parts: list[str] = []
    for value in spec.values:
        if isinstance(value, ast.Constant) and isinstance(value.value, str):
            parts.append(value.value)
        else:
            parts.append("9")
    return "".join(parts)


def _template_specs(template: str) -> list[str]:
    try:
        return [
            spec
            for _text, field, spec, _conv in string.Formatter().parse(template)
            if field is not None and spec
        ]
    except ValueError:
        return []


def _int_format_nodes(tree: ast.AST) -> list[ast.AST]:
    found: list[ast.AST] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.FormattedValue) and node.format_spec is not None:
            if spec_is_int(_joined_spec(node.format_spec)):
                found.append(node)
        elif isinstance(node, ast.Call):
            func = node.func
            if (
                isinstance(func, ast.Name)
                and func.id == "format"
                and len(node.args) == 2
                and isinstance(node.args[1], ast.Constant)
                and isinstance(node.args[1].value, str)
                and spec_is_int(node.args[1].value)
            ) or (
                isinstance(func, ast.Attribute)
                and func.attr == "format"
                and isinstance(func.value, ast.Constant)
                and isinstance(func.value.value, str)
                and any(spec_is_int(s) for s in _template_specs(func.value.value))
            ):
                found.append(node)
    return found


def _marker_lines(source: str) -> set[int]:
    lines: set[int] = set()
    for token in tokenize.generate_tokens(io.StringIO(source).readline):
        if token.type == tokenize.COMMENT and token.string.startswith(_MARKER):
            lines.add(token.start[0])
    return lines


def findings(source: str) -> list[int]:
    """Line numbers of int format specs a request path may not have."""
    tree = ast.parse(source)
    parents: dict[ast.AST, ast.AST] = {}
    for parent in ast.walk(tree):
        for child in ast.iter_child_nodes(parent):
            parents[child] = parent
    markers = _marker_lines(source)
    lines: list[int] = []
    for node in _int_format_nodes(tree):
        statement: ast.AST = node
        in_raise = False
        cursor: ast.AST | None = node
        while cursor is not None:
            if isinstance(cursor, ast.Raise):
                in_raise = True
            if isinstance(cursor, ast.stmt) and statement is node:
                statement = cursor
            cursor = parents.get(cursor)
        if in_raise:
            continue
        start = statement.lineno
        end = statement.end_lineno or start
        if any(line in markers for line in range(start - 1, end + 1)):
            continue
        lines.append(node.lineno)
    return lines


def test_the_detector() -> None:
    print("\n== the detector: every int spec, nothing else ==")
    flagged = {
        "two digits": 'x = f"{n:02d}"',
        "six digits": 'x = f"{n:06d}"',
        "hex": 'x = f"{n:016x}"',
        "upper hex": 'x = f"{n:04X}"',
        "zero fill, no type": 'x = f"{n:02}"',
        "grouping": 'x = f"{n:,}"',
        "nested width": 'x = f"{n:0{k}d}"',
        "format()": 'x = format(n, "03d")',
        "str.format": 'x = "{:02d}-{}".format(n, m)',
    }
    clean = {
        "float": 'x = f"{v:.2f}"',
        "string width": 'x = f"{s:>10}"',
        "bare field": 'x = f"{n}"',
        "percent": 'x = "%02d" % n',
        "zfill": "x = str(n).zfill(2)",
        "inside a raise": 'raise ValueError(f"U+{n:04X}")',
        "marked": '# int-format: once per boot\nx = f"{n:02d}"',
        "marked, multi-line": (
            '# int-format: once per boot\nx = (\n    f"{n:02d}"\n    f"{m:02d}"\n)'
        ),
    }
    missed = [name for name, src in flagged.items() if not findings(src)]
    check("every int spelling is flagged", not missed, str(missed))
    wrong = [name for name, src in clean.items() if findings(src)]
    check("nothing else is", not wrong, str(wrong))
    check(
        "an unmarked line after a marked statement is still flagged",
        findings('# int-format: once\nx = 1\ny = f"{n:02d}"') == [3],
    )


def test_no_request_module_formats_an_int_with_a_spec() -> None:
    print("\n== the registered request-path modules ==")
    # The registry also lists native sources; this gate reads the Python ones.
    modules = sorted(
        m for m in {*REQUIRED_MODULES, *_ALSO_CHECKED} if m.endswith(".py")
    )
    check(
        "the registry lists the modules",
        len(modules) > 40 and "hyperdjango/formats.py" in modules,
        str(len(modules)),
    )
    offenders: list[str] = []
    for module in modules:
        path = _ROOT / module
        for line in findings(path.read_text()):
            offenders.append(f"{module}:{line}")
    check(
        "no unmarked int format spec on the per-request path",
        not offenders,
        "; ".join(offenders),
    )


def test_the_helpers_write_what_the_specs_wrote() -> None:
    print("\n== TWO_DIGITS, zfill and to_bytes().hex() ==")
    check(
        "TWO_DIGITS spells f'{n:02d}' for 0..99",
        list(TWO_DIGITS) == [f"{n:02d}" for n in range(100)],
    )
    check(
        "TWO_DIGITS and every string in it are pinned",
        is_immortal(TWO_DIGITS) and all(is_immortal(s) for s in TWO_DIGITS),
    )
    rng = random.Random(30)
    ints = [0, 1, 9, 10, 99, 100, 999, 1000, 999_999, 1_000_000, -1, -5, -99, -1000]
    ints += [rng.randrange(-(10**9), 10**9) for _ in range(300)]
    bad_zfill = [
        (n, width)
        for n in ints
        for width in (2, 3, 6)
        if str(n).zfill(width) != f"{n:0{width}d}"
    ]
    check("str(n).zfill(k) is f'{n:0kd}'", not bad_zfill, str(bad_zfill[:5]))
    ids = [0, 1, 0xF, 0x10, 2**32, 2**63 - 1, 2**63, 2**64 - 1]
    ids += [rng.getrandbits(64) for _ in range(300)]
    bad_hex = [n for n in ids if n.to_bytes(8).hex() != f"{n:016x}"]
    check("n.to_bytes(8).hex() is f'{n:016x}'", not bad_hex, str(bad_hex[:5]))


def _old_format_duration(value: timedelta) -> str:
    total = (value.days * 86_400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total < 0 else ""
    all_seconds, micros = divmod(abs(total), 1_000_000)
    days, in_day = divmod(all_seconds, 86_400)
    hours, rest = divmod(in_day, 3_600)
    minutes, seconds = divmod(rest, 60)
    parts = [sign, "P"]
    if days:
        parts.append(f"{days}D")
    if in_day or micros:
        parts.append("T")
        if hours:
            parts.append(f"{hours}H")
        if minutes:
            parts.append(f"{minutes}M")
        if seconds or micros:
            parts.append(str(seconds))
            if micros:
                parts.append("." + f"{micros:06d}".rstrip("0"))
            parts.append("S")
    elif not days:
        parts.append("T0S")
    return "".join(parts)


def _old_interval(value: timedelta) -> str:
    total_us = (value.days * 86400 + value.seconds) * 1_000_000 + value.microseconds
    sign = "-" if total_us < 0 else ""
    abs_seconds, microseconds = divmod(abs(total_us), 1_000_000)
    days, day_remainder = divmod(abs_seconds, 86400)
    hours, remainder = divmod(day_remainder, 3600)
    minutes, seconds = divmod(remainder, 60)
    if microseconds:
        time_str = f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}.{microseconds:06d}"
    else:
        time_str = f"{sign}{hours:02d}:{minutes:02d}:{seconds:02d}"
    if days:
        return f"{sign}{days} days {time_str}"
    return time_str


def test_the_converted_writers_write_the_same_bytes() -> None:
    print("\n== every converted writer against its old f-string ==")
    rng = random.Random(3030)
    deltas = [
        timedelta(0),
        timedelta(microseconds=1),
        timedelta(microseconds=-1),
        timedelta(microseconds=10),
        timedelta(microseconds=999_999),
        timedelta(seconds=59, microseconds=500_000),
        timedelta(hours=23, minutes=59, seconds=59, microseconds=999_999),
        timedelta(days=1),
        timedelta(days=-1, seconds=5),
        timedelta(days=400, hours=3, microseconds=120),
        -timedelta(days=2, hours=5, minutes=6, seconds=7, microseconds=80_000),
    ]
    deltas += [
        timedelta(microseconds=rng.randrange(-(10**14), 10**14)) for _ in range(400)
    ]
    field = DurationField()
    bad_iso = [d for d in deltas if format_duration(d) != _old_format_duration(d)]
    check("format_duration is unchanged", not bad_iso, str(bad_iso[:3]))
    bad_db = [d for d in deltas if field.to_db_value(d) != _old_interval(d)]
    check("DurationField.to_db_value is unchanged", not bad_db, str(bad_db[:3]))

    ids = [0, 1, 2**63, 2**64 - 1] + [rng.getrandbits(64) for _ in range(200)]
    wrong_ctx: list[str] = []
    for n, high in enumerate(ids):
        low = ids[(n + 7) % len(ids)]
        span = ids[(n + 13) % len(ids)]
        ctx = SpanContext(
            trace_id_high=high,
            trace_id_low=low,
            span_id=span,
            parent_id=0,
            sampled=n % 2 == 0,
        )
        flags = "01" if ctx.sampled else "00"
        want_trace = f"{high:016x}{low:016x}"
        want_span = f"{span:016x}"
        want_header = f"{TRACEPARENT_VERSION}-{want_trace}-{want_span}-{flags}"
        extra = ctx.to_log_extra()
        if (
            ctx.trace_id_hex != want_trace
            or ctx.span_id_hex != want_span
            or extra["trace_id"] != want_trace
            or extra["span_id"] != want_span
            or format_traceparent(ctx) != want_header
        ):
            wrong_ctx.append(f"{high:x}/{low:x}/{span:x}")
    check(
        "trace ids, span ids, log extra and traceparent are unchanged",
        not wrong_ctx,
        str(wrong_ctx[:3]),
    )

    stamps_wrong: list[str] = []
    base = datetime(2026, 9, 25, 10, 41, 46, tzinfo=UTC)
    for ms in (0, 1, 9, 10, 99, 100, 999):
        dt = base.replace(microsecond=ms * 1000 + 123)
        stamp = format_release_stamp(dt)
        want = f"{dt.strftime('%Y%m%d%H%M%S')}{ms:03d}"
        shown = released_at_text(stamp)
        want_shown = f"{dt.strftime('%Y-%m-%d %H:%M:%S')}.{ms:03d}Z"
        if stamp != want or shown != want_shown:
            stamps_wrong.append(f"{stamp}/{shown}")
    check(
        "release stamps and their display are unchanged",
        not stamps_wrong,
        str(stamps_wrong),
    )


def main() -> bool:
    test_the_detector()
    test_no_request_module_formats_an_int_with_a_spec()
    test_the_helpers_write_what_the_specs_wrote()
    test_the_converted_writers_write_the_same_bytes()
    return finish()


if __name__ == "__main__":
    run_main(main)
