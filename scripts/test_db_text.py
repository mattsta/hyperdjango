"""Text-bearing values the driver renders under a session that is not UTF8.

# hyper-test: db_isolated

Run: uv run hyper-test db_text

What was wrong
--------------
**Text-bearing types reached the binary fallback.** An enum label, an xml
value, a refcursor and the other types PostgreSQL sends as their text in the
session's encoding had no arm in ``_db_query_json``'s renderer or in the
auto-CRUD renderer, so they fell to the fallback for types the driver does not
know, which quotes bytes that happen to be UTF-8 and writes anything else as a
``\\x`` hex string. Under LATIN1 the label ``café`` arrives as ``63 61 66 e9``
and went out as the string ``"\\\\x636166e9"``, which a reader takes for the
label, while the object path refuses the same value. The object path's own
fallback did the same for a refcursor, and answered a jsonpath with its
version byte left on the front of the text.

**"char" went into the document raw.** ``charsend`` writes its one byte in no
encoding, and the JSON renderer copied it: a byte of 0x80 or above made the
document not UTF-8, and so not JSON, under any session, while the object path
refuses it.

**tsquery lexemes were walked by bytes.** The server doubles a quote or
backslash CHARACTER in a lexeme, stepping by ``pg_mblen``; the driver doubled
every 0x27 and 0x5C byte. In the client-only encodings (SJIS, BIG5, GBK, UHC,
GB18030, JOHAB) those bytes can be the second byte of a longer character, so
under ``client_encoding = SJIS`` the lexeme ``ﾂ表`` (``C2 95 5C``) came back
with a backslash the server never wrote.

Why it mattered
---------------
A document that says a column holds the text ``\\x636166e9`` is a wrong answer
delivered as success; the object path and the JSON path disagreed about one
row.

What this proves
----------------
Against real PostgreSQL through a native pool, on one connection whose
``client_encoding`` is set with SET:

* **Under LATIN1** an enum label, an xml value and a refcursor holding ``é``
  fail ``_db_query_json`` naming the column, and the refcursor fails the object
  path too; the same values in ASCII still render; a ``point``, a binary type
  the driver has no arm for, renders as the same hex string under LATIN1 as
  under UTF8.
* **Under UTF8** a jsonpath reads as its text on both paths.
* **"char"** — under UTF8 the byte 0xC8 fails ``_db_query_json`` naming the
  column, as it fails the object path; ``'a'`` renders as ``"a"``.
* **tsquery under SJIS and GBK** — a lexeme whose bytes in that encoding hold
  0x5C as the second byte of a character reads, on the object path and the
  JSON path, as exactly the server's own ``q::text`` in the same session.

Measured peak RSS: 34 MB from the run summary — one interpreter and one native
pool of two connections; no input is larger than a few bytes.
"""

from __future__ import annotations

import json

from hyperdjango._hyperdjango_native import (
    _db_close_pool,
    _db_query,
    _db_query_json,
    _db_register_enum,
)

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.nativepool import isolated_native_pool

LATIN1_E_ACUTE = "U&'caf\\00E9'"


def json_rows(handle: int, sql: str) -> object:
    return json.loads(_db_query_json(handle, sql, ()).decode("utf-8"))


def json_outcome(handle: int, sql: str) -> str:
    """What ``_db_query_json`` answered: the document, or the refusal's text."""
    try:
        raw = _db_query_json(handle, sql, ())
    # blind-except: the refusal IS the outcome this check reads, whatever type the native layer raises it as
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return f"answered {raw!r}"


def object_outcome(handle: int, sql: str) -> str:
    """What ``_db_query`` answered: the rows, or the refusal's text."""
    try:
        rows = _db_query(handle, sql, ())
    # blind-except: the refusal IS the outcome this check reads, whatever type the native layer raises it as
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"
    return f"answered {rows!r}"


# ── text-bearing types under LATIN1 ─────────────────────────────────────────


def check_text_bearing_types(handle: int) -> None:
    """An enum, xml and refcursor that are not UTF-8 fail; a binary type stays hex."""
    _db_query(handle, f"CREATE TYPE dt_mood AS ENUM ('ok', {LATIN1_E_ACUTE})", ())
    enum_oid = _db_register_enum(handle, "dt_mood")
    check("the enum registered", enum_oid > 0, repr(enum_oid))
    point_sql = "SELECT '(1,2)'::point AS t"
    utf8_point = json_rows(handle, point_sql)

    _db_query(handle, "SET client_encoding TO 'LATIN1'", ())
    try:
        refused = (
            ("enum", f"SELECT {LATIN1_E_ACUTE}::dt_mood AS t"),
            ("xml", f"SELECT XMLPARSE(CONTENT {LATIN1_E_ACUTE}) AS t"),
            ("refcursor", f"SELECT {LATIN1_E_ACUTE}::refcursor AS t"),
        )
        for name, sql in refused:
            outcome = json_outcome(handle, sql)
            check(
                f"LATIN1 {name}: a value that is not UTF-8 fails the JSON path naming the column",
                "column 0 (t)" in outcome,
                outcome,
            )
        outcome = object_outcome(handle, f"SELECT {LATIN1_E_ACUTE}::refcursor AS t")
        check(
            "LATIN1 refcursor: the object path fails it too, never a hex string",
            "column 0 (t)" in outcome,
            outcome,
        )
        # `xml_send` under a client encoding that is not UTF8 puts an XML
        # declaration naming it in front of the content, so the xml value is
        # compared with the object path's rather than with its bare text.
        ascii_sql = (
            "SELECT 'ok'::dt_mood AS e, 'c'::refcursor AS r, XMLPARSE(CONTENT 'x') AS x"
        )
        rows = _db_query(handle, ascii_sql, ())
        doc = json_rows(handle, ascii_sql)
        check(
            "LATIN1: the same types in ASCII still render, as the object path reads them",
            rows[0][:2] == ("ok", "c")
            and rows[0][2].endswith("?>x")
            and doc == [{"e": "ok", "r": "c", "x": rows[0][2]}],
            f"{doc!r} / {rows!r}",
        )
        latin1_point = json_rows(handle, point_sql)
        check(
            "LATIN1: a binary type with no arm is the same hex string as under UTF8",
            latin1_point == utf8_point
            and str(latin1_point).startswith("[{'t': '\\\\x"),
            f"{latin1_point!r} / {utf8_point!r}",
        )
    finally:
        _db_query(handle, "RESET client_encoding", ())


def check_jsonpath(handle: int) -> None:
    """A jsonpath is its text on both paths, without the version byte."""
    sql = "SELECT '$.a[*] ? (@ > 1)'::jsonpath AS p"
    text = _db_query(handle, "SELECT '$.a[*] ? (@ > 1)'::jsonpath::text AS p", ())[0][0]
    rows = _db_query(handle, sql, ())
    check(
        "jsonpath: the object path's str is the server's text",
        rows == [(text,)],
        f"{rows!r} / {text!r}",
    )
    doc = json_rows(handle, sql)
    check(
        "jsonpath: the JSON path's string is the server's text",
        doc == [{"p": text}],
        f"{doc!r} / {text!r}",
    )


# ── "char" under UTF8 ───────────────────────────────────────────────────────


def check_char(handle: int) -> None:
    """A "char" byte of 0x80 or above fails both paths; an ASCII one renders."""
    sql = 'SELECT (-56)::"char" AS t'
    outcome = json_outcome(handle, sql)
    check(
        '"char" 0xC8: the JSON path fails naming the column, never a document that is not UTF-8',
        "column 0 (t)" in outcome,
        outcome,
    )
    outcome = object_outcome(handle, sql)
    check(
        '"char" 0xC8: the object path fails it the same way',
        "column 0 (t)" in outcome,
        outcome,
    )
    doc = json_rows(handle, "SELECT 'a'::\"char\" AS t")
    check('"char" a: renders as its character', doc == [{"t": "a"}], repr(doc))


# ── tsquery text under a client-only encoding ────────────────────────────────


def unicode_literal(text: str) -> str:
    """``text`` as an ASCII-only SQL literal, so the statement reads the same in any client encoding."""
    return "U&'" + "".join(f"\\+{ord(ch):06X}" for ch in text) + "'"


#: (client encoding, Python codec, lexeme): each lexeme's bytes in that encoding
#: hold 0x5C as the second byte of a character, and the whole value's bytes
#: happen to be valid UTF-8, so both paths hand the text back rather than
#: refusing it.
TSQUERY_ENCODINGS = (
    # SJIS: half-width katakana TSU (0xC2) and the kanji 0x95 0x5C.
    ("SJIS", "shift_jis", "\uff82\u8868"),
    # GBK: the pairs 0xE2 0x82 and 0xAC 0x5C.
    ("GBK", "gbk", b"\xe2\x82".decode("gbk") + b"\xac\x5c".decode("gbk")),
)


def check_tsquery_encodings(handle: int) -> None:
    """A trail byte of 0x5C is not doubled: both paths answer the server's own text."""
    for encoding, codec, lexeme in TSQUERY_ENCODINGS:
        sql = f"SELECT q, q::text AS t FROM (SELECT quote_literal({unicode_literal(lexeme)})::tsquery AS q) s"
        expected = ("'" + lexeme + "'").encode(codec).decode("utf-8")
        _db_query(handle, f"SET client_encoding TO '{encoding}'", ())
        try:
            rows = _db_query(handle, sql, ())
            doc = json_rows(handle, sql)
        finally:
            _db_query(handle, "RESET client_encoding", ())
        server_text = rows[0][1]
        check(
            f"{encoding}: the server's text carries the 0x5C trail byte once",
            server_text == expected and server_text.count("\\") == 1,
            f"{server_text!r} / {expected!r}",
        )
        check(
            f"{encoding}: the object path's tsquery str is the server's text",
            rows[0][0] == server_text,
            f"{rows[0][0]!r} / {server_text!r}",
        )
        check(
            f"{encoding}: the JSON path's tsquery string is the server's text",
            doc == [{"q": server_text, "t": server_text}],
            f"{doc!r} / {server_text!r}",
        )


def main() -> bool:
    handle = isolated_native_pool(2)
    try:
        check_text_bearing_types(handle)
        check_jsonpath(handle)
        check_char(handle)
        check_tsquery_encodings(handle)
    finally:
        _db_close_pool(handle)
    return finish()


if __name__ == "__main__":
    run_main(main)
