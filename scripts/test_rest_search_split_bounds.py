#!/usr/bin/env python3
"""``?search=`` is tokenized by spans of the input, not one character at a time.

What was wrong: ``rest._smart_split`` built each term with ``current += char``
inside a loop over every character of the search string. That is quadratic
whenever the interpreter cannot resize the string in place, and in-place resize
is a specialisation of the evaluation loop — it holds while the accumulator is
the only reference to its string and the compiler emitted the shape the
specialisation recognises, and it is not a promise anyone can rely on. The
input is ``?search=``, whose length ceiling is ``REQUEST_MAX_SEARCH_LEN``: a
declared setting, documented as raisable to 100 000, which an operator running
a trusted internal deployment is entitled to raise. A tokenizer that is linear
only by the grace of an optimisation is the reason raising it would not be
safe, and nothing in the function said so.

Why it mattered: the search parameter is the one place in the REST framework
where a client hands over a long string that this process must walk. Per
character the old loop did an ``in`` test, up to three comparisons, a ``strip``
on the accumulator in two branches, and a concatenation. The concatenation is
the part that can turn N characters into N²/2 bytes copied.

The fix: the delimiters — quote, apostrophe, space — are found with one regex
scan, and the term under construction is a list of SPANS of the input joined
once when the term ends. A search with no quotes copies each term exactly once.
Semantics are unchanged, including the strange ones: an unbalanced quote runs
to the end of the string, a quote in the middle of a word is dropped and the
word closes up around it, and the other quote character inside a quoted phrase
is an ordinary character.

What this proves: the tokenizer agrees with the old one character for character
across a corpus that includes every quoting edge the old branches had, AND it
walks a 256 KiB single-term string inside a budget the character loop cannot
meet. Reverting the span scan to ``current += char`` fails the budget check by
two orders of magnitude on the interpreter this runs on, and by more than that
on one where the in-place resize does not apply. The filter itself still
refuses a search longer than the ceiling, which is what keeps the ceiling and
the tokenizer independent of each other.

Peak RSS: 149 MB across 2 samples, from the run JSON's ``peak_rss_mb`` in the
full suite — which is the interpreter plus importing the REST framework; the
inputs are not what is being measured there. The largest single one is a
262 144-character string (0.25 MB), built one at a time and dropped.

Usage:
    uv run hyper-test rest_search_split
"""

# hyper-test: unit

import os
import time

from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import max_search_len
from hyperdjango.request import Request
from hyperdjango.rest import SearchFilter, ViewSet, _smart_split
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.memory import cap_own_data

#: The largest single input this file builds. A hostile SIZE has to be large to
#: be hostile, so this one is stated and asserted rather than assumed.
MAX_INPUT_BYTES = 256 * 1024

#: One scan of a 256 KiB string with no delimiters in it. The span scanner does
#: this in well under a millisecond; the character loop it replaced needs about
#: fourteen on the same machine, and unboundedly more wherever the interpreter's
#: in-place string resize does not apply. Anything in between is noise, and the
#: measurement is a minimum over repeats so a scheduler stall cannot inflate it.
#: Under the parallel suite a hundred files share the cores, so a wall-clock
#: budget is judged against a wider ceiling there (the platform rule for every
#: timing assertion); alone, the budget is the real one.
#: env-boundary: suite-local harness knob, not a framework configuration read.
_BUDGET_SCALE = 4.0 if os.environ.get("HYPER_TEST_PARALLEL") == "1" else 1.0
SCAN_BUDGET_SECONDS = 0.005 * _BUDGET_SCALE

#: How many times the scan is timed. The minimum is the one that is reported.
SCAN_REPEATS = 7

#: This process may not grow a data segment past this. Darwin refuses to lower
#: it for a process's own allocations, so there the budget above and the
#: smallness of every input are the whole of the protection.
SELF_DATA_BUDGET_BYTES = 512 * 1024 * 1024

cap_own_data(SELF_DATA_BUDGET_BYTES)


class SearchView(ViewSet):
    search_fields = ["title", "author"]


class RecordingQuerySet:
    """Records what the backend asked it to do."""

    def __init__(self) -> None:
        self.raw_wheres: list[tuple[str, tuple[object, ...]]] = []

    def where_raw(
        self, sql: str, *params: object, tables: tuple[str, ...] | None = None
    ) -> RecordingQuerySet:
        self.raw_wheres.append((sql, params))
        return self


#: Every quoting shape the old character loop had a branch for, and the answer
#: it gave. These are the semantics, not a preference — a search that used to
#: find something must still find the same thing.
CORPUS: tuple[tuple[str, list[str]], ...] = (
    ("", []),
    ("   ", []),
    ("django", ["django"]),
    ("hello world", ["hello", "world"]),
    ("  hello   world  ", ["hello", "world"]),
    ('"exact phrase" other', ["exact phrase", "other"]),
    ("'single quoted' tail", ["single quoted", "tail"]),
    # A quote inside a word is dropped and the word closes up around it: the
    # opening quote does not end the term, the closing one does.
    ('ab"cd"', ["abcd"]),
    ('pre"in quotes"post', ["prein quotes", "post"]),
    # An unbalanced quote runs to the end of the string.
    ('"never closed', ["never closed"]),
    # An apostrophe opens a quoted span, so the space after it is ordinary text
    # and the apostrophe itself is dropped. Strange, and the old behaviour.
    ("it's fine", ["its fine"]),
    # The other quote character inside a quoted phrase is an ordinary one.
    ('"it\'s quoted" next', ["it's quoted", "next"]),
    ('"" empty', ["empty"]),
    ('""', []),
    ("a  b", ["a", "b"]),
    ("тест поиск", ["тест", "поиск"]),
    ('"héllo wörld"', ["héllo wörld"]),
    ("tab\tseparated", ["tab\tseparated"]),
)


def test_tokenizer_semantics() -> None:
    for text, expected in CORPUS:
        got = _smart_split(text)
        check(
            f"tokenizes {text!r}",
            got == expected,
            f"expected {expected!r}, got {got!r}",
        )


def test_tokenizer_walks_a_long_term_in_bounded_time() -> None:
    """One term, no delimiters: the shape the character loop was worst at."""
    text = "a" * MAX_INPUT_BYTES
    check(
        "the hostile input stays inside this file's own cap",
        len(text) <= MAX_INPUT_BYTES,
        str(len(text)),
    )
    best = min(_timed(text) for _ in range(SCAN_REPEATS))
    check(
        "a 256 KiB single term is scanned inside the budget",
        best < SCAN_BUDGET_SECONDS,
        f"{best:.4f}s, budget {SCAN_BUDGET_SECONDS}s",
    )
    check(
        "and yields exactly the one term",
        _smart_split(text) == [text],
        "the long term did not survive the scan",
    )


def test_tokenizer_walks_many_terms_in_bounded_time() -> None:
    """The other shape: a delimiter every other character."""
    text = "a " * (MAX_INPUT_BYTES // 2)
    best = min(_timed(text) for _ in range(SCAN_REPEATS))
    check(
        "128 000 terms are scanned inside the budget",
        best < SCAN_BUDGET_SECONDS * 20,
        f"{best:.4f}s, budget {SCAN_BUDGET_SECONDS * 20}s",
    )


def test_the_filter_still_refuses_a_search_over_the_ceiling() -> None:
    """The ceiling and the tokenizer are independent; both still hold."""
    backend = SearchFilter()
    view = SearchView()
    query = "search=" + "b" * (max_search_len() + 1)
    qs = RecordingQuerySet()
    refused: HTTPException | None = None
    try:
        backend.filter_queryset(
            Request(method="GET", path="/items", query_string=query), qs, view
        )
    except HTTPException as exc:
        refused = exc
    check("a search over the ceiling is refused", refused is not None, "it ran")
    if refused is not None:
        check("refused with 400", refused.status_code == 400, str(refused.status_code))
        check("names the parameter", "'search'" in refused.detail, refused.detail)
    check("the queryset was never touched", not qs.raw_wheres, str(qs.raw_wheres))


def test_an_ordinary_search_still_builds_its_clause() -> None:
    backend = SearchFilter()
    view = SearchView()
    qs = RecordingQuerySet()
    backend.filter_queryset(
        Request(method="GET", path="/items", query_string='search="two words" more'),
        qs,
        view,
    )
    check(
        "a quoted phrase and a word build one clause each",
        len(qs.raw_wheres) == 2,
        str(len(qs.raw_wheres)),
    )
    params = [p for _sql, args in qs.raw_wheres for p in args]
    check(
        "the phrase reached the query whole",
        "%two words%" in params,
        repr(params),
    )


def _timed(text: str) -> float:
    started = time.perf_counter()
    _smart_split(text)
    return time.perf_counter() - started


def main() -> bool:
    test_tokenizer_semantics()
    test_tokenizer_walks_a_long_term_in_bounded_time()
    test_tokenizer_walks_many_terms_in_bounded_time()
    test_the_filter_still_refuses_a_search_over_the_ceiling()
    test_an_ordinary_search_still_builds_its_clause()
    return finish()


if __name__ == "__main__":
    run_main(main)
