#!/usr/bin/env python3
# hyper-test: unit
"""Whether a statement is DDL, decided by its first keyword past whitespace
and comments (``hyperdjango.sqlstatement.is_ddl_statement``).

What was wrong: the first WORD decided, so a statement opening with a comment
(``-- the jobs table\\nCREATE TABLE …``) read as not DDL. Every schema file a
script runs opens with a comment header, so a DDL script ran without dropping
the prepared-statement cache, and a statement cached against the old shape
kept binding its old parameter types.

What this proves: DDL is recognised plain, indented, in any case, after a
line comment, after a multi-line comment header, after a block comment and
after a NESTED block comment (PostgreSQL nests them); a read or a write after
the same comments is not DDL; a statement that is only a comment, or an
unterminated comment, is not DDL; a comment that merely mentions CREATE does
not make the statement DDL.

Peak RSS: 60 MB measured (string checks only).
"""

from hyperdjango.sqlstatement import is_ddl_statement
from hyperdjango.testkit import check, finish, run_main

DDL = (
    "CREATE TABLE t (a int)",
    "   \n\tALTER TABLE t ADD COLUMN b int",
    "drop table t",
    "TRUNCATE t",
    "-- the jobs table\nCREATE TABLE jorb (id bigint)",
    "-- header line one\n-- header line two\n\n  CREATE INDEX i ON t (a)",
    "/* a block comment */ DROP INDEX i",
    "/* outer /* nested */ still outer */\nALTER TABLE t DROP COLUMN b",
    "-- x\n/* y */ -- z\ncreate function f() returns int language sql as 'select 1'",
)

NOT_DDL = (
    "SELECT 1",
    "-- a comment\nSELECT * FROM t",
    "/* CREATE TABLE is only mentioned here */ SELECT 1",
    "-- CREATE TABLE in a comment\nINSERT INTO t VALUES (1)",
    "-- only a comment",
    "/* unterminated CREATE",
    "",
    "   ",
)


def main() -> bool:
    for sql in DDL:
        check(f"DDL: {sql[:50]!r}", is_ddl_statement(sql))
    for sql in NOT_DDL:
        check(f"not DDL: {sql[:50]!r}", not is_ddl_statement(sql))
    return finish()


if __name__ == "__main__":
    run_main(main)
