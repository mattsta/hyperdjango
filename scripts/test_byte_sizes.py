"""Byte sizes: one grammar and one formatter, so "10 MB" means one size everywhere.

# hyper-test: unit

Run: uv run hyper-test byte_sizes

The platform read "10 MB" as 10,485,760 bytes in the log sink and 10,000,000
in ``ByteSize`` and ``units``; ``humanize.filesizeformat(10_000_000)`` printed
"9.5 MB"; ``ByteSize`` accepted "10 mb garbage" and truncated "0.1 KiB" to 102.
``hyperdjango.units.parse_byte_size`` / ``format_byte_size`` are now the one
grammar and the one formatter: SI prefixes decimal, IEC prefixes binary (the
data dimension's own units), trailing text and fractions of a byte refused by
name. This file holds every reader to the same answer and the refusals.
"""

from fractions import Fraction

from hyperdjango.humanize import filesizeformat
from hyperdjango.logging._sinks import parse_rotation
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.units import (
    ByteSizeError,
    convert,
    format_byte_size,
    parse_byte_size,
)
from hyperdjango.validation.core.special_types import ByteSize
from hyperdjango.validation.core.validator import ValidationError


def _rotation_bytes(text: str) -> int:
    return parse_rotation(text).size_bytes


def test_ten_megabytes_is_one_size_everywhere() -> None:
    readers = {
        "units.parse_byte_size": parse_byte_size("10 MB"),
        "units.convert": int(convert(10, "MB", "B")),
        "ByteSize": int(ByteSize("10 MB")),
        "log rotation": _rotation_bytes("10 MB"),
    }
    check(
        "'10 MB' is 10,000,000 bytes to every reader",
        set(readers.values()) == {10_000_000},
        repr(readers),
    )
    binary = {
        "units.parse_byte_size": parse_byte_size("10 MiB"),
        "units.convert": int(convert(10, "MiB", "B")),
        "ByteSize": int(ByteSize("10 MiB")),
        "log rotation": _rotation_bytes("10 MiB"),
    }
    check(
        "'10 MiB' is 10,485,760 bytes to every reader",
        set(binary.values()) == {10 * 1024**2},
        repr(binary),
    )
    check(
        "filesizeformat(10,000,000) prints 10.0 MB, not 9.5",
        filesizeformat(10_000_000) == "10.0 MB",
        filesizeformat(10_000_000),
    )
    check(
        "and its binary form names the binary unit",
        filesizeformat(10 * 1024**2, binary=True) == "10.0 MiB",
        filesizeformat(10 * 1024**2, binary=True),
    )
    check(
        "ByteSize.human_readable is the same formatter",
        ByteSize("10 MiB").human_readable() == "10.0 MiB"
        and ByteSize("10 MB").human_readable(decimal=True) == "10.0 MB",
        ByteSize("10 MiB").human_readable(),
    )


def test_the_grammar() -> None:
    for text, want in (
        ("0", 0),
        ("512", 512),
        ("512 B", 512),
        ("1 byte", 1),
        ("3 bytes", 3),
        ("1kb", 1000),
        ("1 KB", 1000),
        ("1 kB", 1000),
        ("1 KiB", 1024),
        ("1 kib", 1024),
        ("2.5 MB", 2_500_000),
        ("1.5 KiB", 1536),
        ("1 GB", 10**9),
        ("1 GiB", 2**30),
        ("1 TB", 10**12),
        ("1 TiB", 2**40),
        ("1 PB", 10**15),
        ("1 PiB", 2**50),
        ("  7 MB  ", 7_000_000),
        ("7\tMB", 7_000_000),
    ):
        got = parse_byte_size(text)
        check(f"{text!r} is {want} bytes", got == want, repr(got))


def _refusal(text: object) -> str:
    try:
        parse_byte_size(text)  # type: ignore[arg-type]  # hostile on purpose
    except ByteSizeError as exc:
        return str(exc)
    return ""


def test_refusals_by_name() -> None:
    for text, word in (
        ("10 mb garbage", "not a byte size"),
        ("10 MB\n", "not a byte size"),
        ("10 MBB", "not a byte unit"),
        ("10 parsecs", "not a byte unit"),
        ("10 bit", "not a byte unit"),
        ("-1 MB", "not a byte size"),
        ("+1 MB", "not a byte size"),
        ("1.5 B", "whole number of bytes"),
        ("0.1 KiB", "whole number of bytes"),
        ("1e6", "not a byte size"),
        ("", "not a byte size"),
        ("MB", "not a byte size"),
        ("1" * 31, "not a byte size"),
        ("١٠ MB", "not a byte size"),
    ):
        why = _refusal(text)
        check(f"{text[:20]!r} is refused: {word}", word in why, why)
    check("a non-string is refused", "is text" in _refusal(10))
    raised = ""
    try:
        ByteSize("10 mb garbage")
    except ValidationError as exc:
        raised = str(exc)
    check("ByteSize refuses trailing text", "not a byte size" in raised, raised)
    raised = ""
    try:
        ByteSize(1.5)
    except ValidationError as exc:
        raised = str(exc)
    check("ByteSize refuses a fraction of a byte", bool(raised), raised)


def test_the_formatter() -> None:
    for value, binary, want in (
        (0, False, "0 bytes"),
        (1, False, "1 byte"),
        (999, False, "999 bytes"),
        (1000, False, "1.0 kB"),
        (1023, True, "1023 bytes"),
        (1024, True, "1.0 KiB"),
        (-2048, True, "-2.0 KiB"),
        (10**15, False, "1.0 PB"),
        (3 * 2**50, True, "3.0 PiB"),
    ):
        got = format_byte_size(value, binary=binary)
        check(f"{value} binary={binary} prints {want}", got == want, got)
    for bad in (float("nan"), float("inf"), True, "10"):
        refused = False
        try:
            format_byte_size(bad)  # type: ignore[arg-type]  # hostile on purpose
        except ByteSizeError:
            refused = True
        check(f"{bad!r} is not a byte count", refused)
    check(
        "the decimal ladder and the data dimension agree",
        convert(1, "kB", "B") == Fraction(1000) and convert(1, "KiB", "B") == 1024,
    )


def main() -> bool:
    test_ten_megabytes_is_one_size_everywhere()
    test_the_grammar()
    test_refusals_by_name()
    test_the_formatter()
    return finish()


if __name__ == "__main__":
    run_main(main)
