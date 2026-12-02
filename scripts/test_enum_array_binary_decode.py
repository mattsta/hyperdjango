"""An enum array column is decoded from the wire format it actually arrives in.

# hyper-test: db_isolated

Run: uv run hyper-test enum_array_binary_decode
     uv run hyper-test enum_array_binary_decode --build=debug

What was wrong
--------------
The two row decoders in ``db.zig`` that handle a registered enum type had a
branch for an enum ARRAY that first looked at the value's first byte and, if it
was ``{``, parsed the value as PostgreSQL's TEXT array literal
(``{happy,sad}``) before falling through to the binary array decoder.

That branch cannot be taken. Every result column this driver reads is requested
in binary — ``resultEncodingFor`` answers ``binary_encoding`` for an OID it does
not recognise, which is every user-created enum and every enum array, and in
fact for every OID at all, because it selects on ``@hasField`` while each type
declares its ``oid`` as a ``pub const`` — and a binary array begins with a
big-endian ``i32`` dimension count, so its first byte is ``0x00``. It is never
``{``.

A decoder with a dead second personality is not free. It reads as a supported
input format, so the next person to touch the enum path has to work out which
of the two answers is the real one, and a caller may reasonably conclude that
handing the driver text-format results is supported. It is not, anywhere.

What this proves
----------------
Against a real PostgreSQL, through the native pool:

* **The binary decoder is what serves an enum array**, and it serves it
  correctly: a one-dimensional array of labels comes back as a Python list of
  the label strings, in order, for a single element, for several, for one
  containing a label with a comma and a brace in it (which is exactly what a
  text-literal parser would get wrong), and for an empty array.
* **A NULL enum array is None**, not an empty list, so the branch removal did
  not change what absence means.
* **Scalar enum columns still decode to their label**, so the neighbouring
  branch is untouched.
* **``list_enums`` still works**, which is the one caller that really does
  hand ``parseEnumArrayText`` a text array literal: it asks the catalogue for
  ``array_agg(enumlabel)::text``. The parser stays for it; only the dead
  dispatch on the row path went.
* **The dead dispatch is gone from the source**, asserted directly, because a
  deletion of unreachable code cannot be detected by its behaviour — that is
  what unreachable means. Putting the branch back fails this check by name.

Measured peak RSS: 96 MB (one interpreter, one native pool of two connections).
"""

from pathlib import Path

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_execute,
    _db_list_enums,
    _db_query,
)

from hyperdjango.native import build_mode
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

#: The row decoders that used to carry the dead branch.
DB_ZIG = Path(__file__).resolve().parent.parent / "zig" / "src" / "db.zig"

#: Labels chosen so that a text-literal parser would be visibly wrong about
#: two of them: one holds the separator, one holds the closing brace.
LABELS: tuple[str, ...] = ("happy", "sad", "a,b", "c}d")


def setup(pool: int) -> None:
    _db_execute(pool, "DROP TABLE IF EXISTS enum_array_probe", [])
    _db_execute(pool, "DROP TYPE IF EXISTS probe_mood", [])
    quoted = ", ".join(f"'{label}'" for label in LABELS)
    _db_execute(pool, f"CREATE TYPE probe_mood AS ENUM ({quoted})", [])
    _db_execute(
        pool,
        """
        CREATE TABLE enum_array_probe (
            id SERIAL PRIMARY KEY,
            one probe_mood,
            many probe_mood[]
        )
        """,
        [],
    )
    # Registers probe_mood and its array type with the driver, which is what
    # puts the decoder under test on the path.
    _db_list_enums(pool)


def test_an_enum_array_decodes_to_its_labels(pool: int) -> None:
    rows_in: tuple[tuple[str, list[str] | None], ...] = (
        ("happy", ["happy"]),
        ("sad", ["happy", "sad", "a,b", "c}d"]),
        ("a,b", []),
        ("c}d", None),
    )
    for label, many in rows_in:
        if many == []:
            # An empty Python list carries no element type for the binder to
            # work from, so the empty array is written as the literal it is.
            _db_execute(
                pool,
                "INSERT INTO enum_array_probe (one, many) "
                "VALUES ($1::probe_mood, '{}'::probe_mood[])",
                [label],
            )
            continue
        _db_execute(
            pool,
            "INSERT INTO enum_array_probe (one, many) VALUES ($1::probe_mood, $2::probe_mood[])",
            [label, many],
        )
    # `_db_query` hands back tuples in column order: (id, one, many).
    rows = _db_query(pool, "SELECT id, one, many FROM enum_array_probe ORDER BY id", [])
    check("every inserted row came back", len(rows) == len(rows_in), str(len(rows)))
    for row, (label, many) in zip(rows, rows_in, strict=True):
        check(
            f"the scalar enum is its label: {label!r}",
            row[1] == label,
            f"got {row[1]!r}",
        )
        check(
            f"the enum array is a list of labels: {many!r}",
            row[2] == many,
            f"got {row[2]!r} ({type(row[2]).__name__})",
        )


def test_a_label_containing_the_text_separators(pool: int) -> None:
    """The two labels a text-literal parser would split or truncate.

    ``{a,b}`` as a text literal is two elements; as the binary array this
    column really carries, it is one element whose value contains a comma.
    """
    rows = _db_query(
        pool,
        "SELECT many FROM enum_array_probe WHERE 'a,b'::probe_mood = ANY(many)",
        [],
    )
    check("the comma-bearing label is one element", len(rows) == 1, str(len(rows)))
    if rows:
        check(
            "and it survived whole",
            rows[0][0] == ["happy", "sad", "a,b", "c}d"],
            f"got {rows[0][0]!r}",
        )


def test_list_enums_still_reads_the_catalogue(pool: int) -> None:
    """The one caller that really is handed a text array literal."""
    enums = _db_list_enums(pool)
    check("the probe type was discovered", "probe_mood" in enums, str(sorted(enums)))
    check(
        "its labels came back in declaration order",
        enums.get("probe_mood") == list(LABELS),
        f"got {enums.get('probe_mood')!r}",
    )


def test_the_dead_dispatch_is_gone() -> None:
    """A deletion of unreachable code is asserted on the source, not on output.

    That is what unreachable means: no input can make the old branch and the
    new one answer differently, so there is no behaviour to compare. What CAN
    be asserted is that the row decoders no longer dispatch on the first byte,
    and that the parser survives for the caller that needs it.
    """
    source = DB_ZIG.read_text()
    check(
        "no row decoder dispatches an enum array on a leading brace",
        "data[0] == '{'" not in source,
        "the text-array branch is back in db.zig",
    )
    check(
        "the text-array parser is still there for list_enums",
        "fn parseEnumArrayText(" in source,
        "the parser list_enums needs was removed with the branch",
    )
    check(
        "and list_enums is its only caller",
        source.count("parseEnumArrayText(") == 2,  # the definition and one call
        f"{source.count('parseEnumArrayText(')} mentions",
    )


def main() -> bool:
    print("=" * 70)
    print(f"Enum array decoding — build under test: {build_mode}")
    print("=" * 70)
    pool = isolated_native_pool(2)
    try:
        setup(pool)
        test_an_enum_array_decodes_to_its_labels(pool)
        test_a_label_containing_the_text_separators(pool)
        test_list_enums_still_reads_the_catalogue(pool)
        test_the_dead_dispatch_is_gone()
    finally:
        _db_close_pool(pool)
    print()
    return finish()


if __name__ == "__main__":
    run_main(main)
