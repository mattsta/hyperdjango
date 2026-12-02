"""``search_path_url`` replaces the schema in ``options`` and keeps every other setting.

What was wrong: ``hyperdjango.conf.search_path_url`` removed the URL's whole
``options`` parameter and wrote a new one holding only ``-csearch_path=…``. A
locator that already carried ``options=-c lock_timeout=4321`` (or any other
``-c`` setting an operator put there) lost it on the way through — and the
runner builds every per-file locator with this function, so the setting never
reached a single connection. Nothing raised.

Why it mattered: the native parser now honours every ``-c`` setting in
``options``; a helper that silently drops them undoes that for every URL it
touches.

What these checks prove: the result's ``options`` holds each prior setting
exactly as written (escapes included), in order, followed by the one new
``search_path`` — any earlier ``search_path`` in any of PostgreSQL's three
spellings is replaced, never duplicated; other query parameters are kept; the
framework's ``?search_path=`` key is taken off; and the result reads back
through ``split_search_path`` as the new schema.

Peak RSS: a pure string test, no database, no native calls beyond import.

Run: uv run hyper-test search_path_url_merges_options
"""

# hyper-test: unit

from __future__ import annotations

from urllib.parse import parse_qsl, quote, urlsplit

from hyperdjango.conf import search_path_url, split_search_path
from hyperdjango.testkit import check, finish, run_main

BASE = "postgres://u@h/db"


def _query(url: str) -> list[tuple[str, str]]:
    return parse_qsl(urlsplit(url).query, keep_blank_values=True)


def _options(url: str) -> list[str]:
    return [value for key, value in _query(url) if key == "options"]


def _with_options(options: str, extra: str = "") -> str:
    query = f"options={quote(options, safe='')}"
    return f"{BASE}?{extra + '&' if extra else ''}{query}"


def main() -> int:
    got = _options(search_path_url(_with_options("-c lock_timeout=4321"), "t17,public"))
    check(
        "a prior -c setting is kept, the schema appended",
        got == ["-c lock_timeout=4321 -csearch_path=t17,public"],
        str(got),
    )

    got = _options(
        search_path_url(
            _with_options("-csearch_path=old -c lock_timeout=5 --work-mem=64kB"),
            "t17",
        )
    )
    check(
        "an existing -csearch_path is replaced, the others kept in order",
        got == ["-c lock_timeout=5 --work-mem=64kB -csearch_path=t17"],
        str(got),
    )

    for spelling in ("-c search_path=old", "--search-path=old", "-c SEARCH_PATH=old"):
        got = _options(search_path_url(_with_options(spelling), "t17"))
        check(
            f"the {spelling!r} spelling is replaced, not duplicated",
            got == ["-csearch_path=t17"],
            str(got),
        )

    escaped = r"-c application_name=a\ b"
    got = _options(search_path_url(_with_options(escaped), "t17"))
    check(
        "an escaped setting is kept exactly as written",
        got == [escaped + " -csearch_path=t17"],
        str(got),
    )

    url = search_path_url(
        _with_options("-c lock_timeout=9", extra="sslmode=disable&search_path=old"),
        "t17",
    )
    query = _query(url)
    check(
        "other parameters are kept and ?search_path= is taken off",
        query
        == [
            ("sslmode", "disable"),
            ("options", "-c lock_timeout=9 -csearch_path=t17"),
        ],
        str(query),
    )
    back = split_search_path(url)
    check(
        "the merged locator reads back as the new schema",
        back.search_path == "t17",
        str(back),
    )

    got = _options(search_path_url(BASE, "t17,public"))
    check(
        "a locator with no options gets just the schema",
        got == ["-csearch_path=t17,public"],
        str(got),
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
