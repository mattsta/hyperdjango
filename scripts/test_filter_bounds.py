#!/usr/bin/env python3
"""The REST filter backends, at the sizes a client picks.

What was wrong, per backend:

``OrderingFilter`` had no ceiling of any kind on the number of sort keys. Every
field is checked against the view's whitelist, which sounds like a bound and is
not one: ``?ordering=id,id,id,…`` ten thousand times passes the whitelist ten
thousand times, and PostgreSQL is asked for a ten-thousand-key sort. The list
was also built before anything was counted, so a hundred thousand separators
became a hundred thousand str objects first.

``SearchFilter`` TRUNCATED a long search term to 200 characters and searched
for the prefix. That is the truncation failure the native half of the platform
already refuses: the query ran, matched, and reported a match for a phrase the
client never sent. Nothing bounded the TERM COUNT at all, and the terms are
what multiply the query — each one becomes its own AND group of one ILIKE per
searchable field, so a term per two characters at the length ceiling is a
hundred AND groups across every searchable column.

``FullTextSearchFilter`` and ``SearchRankOrderingFilter`` read the same
``?search=`` parameter and had no ceiling at all. Whatever arrived went whole
into ``websearch_to_tsquery``, which parses every byte of it in the database
rather than in this process — so the ILIKE backend's ceiling, which is the one
anybody would think to check, did nothing for the two backends the showcase
service actually uses.

``FieldFilter`` capped ``__in`` at a thousand values, but only after splitting,
so a hundred thousand values were a hundred thousand str objects before the
count was looked at. The cap was also a module constant, so an operator could
not move it.

What this proves: each backend refuses its hostile input with the unified 400
naming the parameter and the ceiling; the refusal happens before the queryset
is touched (the recording queryset stays empty) and before the input is split
into items (it holds at most twice the file's input cap, measured by
``testkit.allocation`` — a hundred thousand str objects are tens of times
that); and
ordinary values still filter, search and order exactly as before.

Reverting any one ceiling fails this file — the truncation case returns a
queryset carrying a 200-character prefix instead of raising, and the ordering
and ``__in`` cases return a queryset carrying every key the client sent.

Peak RSS: the run JSON reports 0 MB across 0 samples — the file finishes inside
the sampler's first tick. Its largest single input is one 200 000-character
query string (0.2 MB), built one at a time and dropped.

Usage:
    uv run hyper-test filter_bounds
"""

# hyper-test: unit

from hyperdjango.exceptions import HTTPException
from hyperdjango.limits import max_in_list, max_nesting, max_search_len
from hyperdjango.request import Request
from hyperdjango.rest import (
    FieldFilter,
    FullTextSearchFilter,
    OrderingFilter,
    SearchFilter,
    SearchRankOrderingFilter,
    ViewSet,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.allocation import measure_allocation

#: The largest single input this file builds. A hostile SIZE has to be large to
#: be hostile, so this one is stated and asserted rather than assumed.
MAX_INPUT_BYTES = 256 * 1024

#: The most a refusal may hold at once. Reading the parameter costs about its
#: own length (the query string is parsed inside the call); splitting a
#: hostile list into its items — the work each ceiling refuses before — costs
#: an object per item, tens of times more. What was built, never how fast the
#: machine is.
REFUSAL_ALLOCATION_BYTES = 2 * MAX_INPUT_BYTES


class RecordingQuerySet:
    """Records what a filter backend asked it to do."""

    def __init__(self) -> None:
        self.raw_wheres: list[tuple[str, tuple[object, ...]]] = []
        self.orderings: list[tuple[str, ...]] = []
        self.filters: dict[str, object] = {}

    def where_raw(
        self, sql: str, *params: object, tables: tuple[str, ...] | None = None
    ) -> RecordingQuerySet:
        self.raw_wheres.append((sql, params))
        return self

    def order_by(self, *fields: str) -> RecordingQuerySet:
        self.orderings.append(fields)
        return self

    def filter(self, **kwargs: object) -> RecordingQuerySet:
        self.filters.update(kwargs)
        return self

    def touched(self) -> bool:
        return bool(self.raw_wheres or self.orderings or self.filters)


class SearchView(ViewSet):
    search_fields = ["title", "author", "summary"]


class OrderView(ViewSet):
    ordering_fields = ["id", "title", "created_at"]


class FilterView(ViewSet):
    filterset_fields = ["status"]


def make_request(query: str) -> Request:
    assert len(query) <= MAX_INPUT_BYTES, f"input {len(query)} over the file's own cap"
    return Request(method="GET", path="/items", query_string=query)


def run_backend(backend, view, query: str):
    """Return (refusal, queryset, the most bytes the call held at once)."""
    qs = RecordingQuerySet()
    request = make_request(query)
    out: list[RecordingQuerySet] = []
    measured = measure_allocation(
        lambda: out.append(backend.filter_queryset(request, qs, view))
    )
    match measured.raised:
        case None:
            return None, out[0], measured.peak_bytes
        case HTTPException() as exc:
            return exc, qs, measured.peak_bytes
        case other:
            raise other


def assert_refused(label: str, backend, view, query: str, param: str) -> None:
    exc, qs, held = run_backend(backend, view, query)
    check(f"{label} refuses", exc is not None, "the filter was applied instead")
    if exc is None:
        return
    check(f"{label} refuses with 400", exc.status_code == 400, str(exc.status_code))
    check(f"{label} names the parameter", f"'{param}'" in exc.detail, exc.detail)
    check(
        f"{label} maps the parameter in errors",
        exc.errors is not None and param in exc.errors,
        repr(exc.errors),
    )
    check(
        f"{label} never touched the queryset",
        not qs.touched(),
        "SQL was built for a request that was refused",
    )
    check(
        f"{label} refuses before splitting the input into items",
        held < REFUSAL_ALLOCATION_BYTES,
        f"held {held} bytes for a {len(query)}-byte query",
    )


def test_search_hostile() -> None:
    backend = SearchFilter()
    view = SearchView()

    # A term at 200 000 characters. Truncation used to run the query on the
    # first 200 of these and report the match.
    assert_refused(
        "a 200 000-character search term",
        backend,
        view,
        "search=" + "a" * 200_000,
        "search",
    )
    # 80 000 quote characters: the smart splitter walks them one at a time.
    # (80 000 rather than 100 000 only because this file caps its own inputs
    # at 256 KiB and each one is three percent-encoded bytes.)
    assert_refused(
        "80 000 quote characters",
        backend,
        view,
        "search=" + "%22" * 80_000,
        "search",
    )
    # Regex metacharacters, at length. The $ prefix operator sends a term into
    # PostgreSQL's regex engine; the length ceiling is what keeps it small.
    assert_refused(
        "regex metacharacters at length",
        backend,
        view,
        "search=" + "%28a%2B%29%2B" * 5_000,
        "search",
    )
    # At the length ceiling but every other character a separator: the LENGTH
    # is legal and the TERM COUNT is what refuses.
    terms = "a+" * (max_search_len() // 2)
    assert_refused(
        "one term per two characters", backend, view, f"search={terms}", "search"
    )


def test_search_ordinary() -> None:
    backend = SearchFilter()
    view = SearchView()
    exc, qs, _ = run_backend(backend, view, "search=django+rest")
    check("an ordinary search is not refused", exc is None, str(exc))
    if exc is None:
        check(
            "an ordinary search builds one group per term",
            len(qs.raw_wheres) == 2,
            str(len(qs.raw_wheres)),
        )
        check(
            "each group covers every searchable field",
            all(len(params) == 3 for _sql, params in qs.raw_wheres),
        )
    exc2, qs2, _ = run_backend(backend, view, "")
    check("an empty search passes through", exc2 is None and not qs2.touched())


def test_ordering_hostile() -> None:
    backend = OrderingFilter()
    view = OrderView()
    assert_refused(
        "10 000 ordering keys",
        backend,
        view,
        "ordering=" + ",".join(["id"] * 10_000),
        "ordering",
    )
    assert_refused(
        "50 000 bare separators",
        backend,
        view,
        "ordering=" + "," * 50_000,
        "ordering",
    )
    over = ",".join(["id"] * (max_nesting() + 1))
    assert_refused(
        "one key over the ceiling", backend, view, f"ordering={over}", "ordering"
    )


def test_ordering_ordinary() -> None:
    backend = OrderingFilter()
    view = OrderView()
    exc, qs, _ = run_backend(backend, view, "ordering=-created_at,title")
    check("an ordinary ordering is not refused", exc is None, str(exc))
    if exc is None:
        check(
            "the ordering reaches the queryset",
            qs.orderings == [("-created_at", "title")],
            str(qs.orderings),
        )
    at_ceiling = ",".join(["id"] * max_nesting())
    exc2, qs2, _ = run_backend(backend, view, f"ordering={at_ceiling}")
    check("the ceiling itself is allowed", exc2 is None, str(exc2))
    if exc2 is None:
        check(
            "every key at the ceiling is kept", len(qs2.orderings[0]) == max_nesting()
        )


def test_in_list_hostile() -> None:
    backend = FieldFilter()
    view = FilterView()
    assert_refused(
        "100 000 ids in one __in",
        backend,
        view,
        "status__in=" + ",".join("1" for _ in range(100_000)),
        "status__in",
    )
    over = ",".join(str(i) for i in range(max_in_list() + 1))
    assert_refused(
        "one id over the ceiling", backend, view, f"status__in={over}", "status__in"
    )


def test_in_list_ordinary() -> None:
    backend = FieldFilter()
    view = FilterView()
    exc, qs, _ = run_backend(backend, view, "status__in=new,open,closed")
    check("an ordinary __in is not refused", exc is None, str(exc))
    if exc is None:
        check(
            "the values reach the filter",
            qs.filters.get("status__in") == ["new", "open", "closed"],
            str(qs.filters),
        )
    at_ceiling = ",".join(str(i) for i in range(max_in_list()))
    exc2, qs2, _ = run_backend(backend, view, f"status__in={at_ceiling}")
    check("the ceiling itself is allowed", exc2 is None, str(exc2))
    if exc2 is None:
        check(
            "every value at the ceiling is kept",
            len(qs2.filters["status__in"]) == max_in_list(),
        )


def test_full_text_search_hostile() -> None:
    """The tsquery backends read the same parameter and hand it all to Postgres.

    A term that reaches websearch_to_tsquery is parsed byte by byte by the
    database, and the ILIKE backend's ceiling does nothing for it — they are
    different classes that happen to read the same query parameter. Both are
    checked here so a ceiling added to one and not the other is caught.
    """
    view = SearchView()
    for backend in (FullTextSearchFilter(), SearchRankOrderingFilter()):
        label = type(backend).__name__
        assert_refused(
            f"{label} with a 200 000-character term",
            backend,
            view,
            "search=" + "a" * 200_000,
            "search",
        )
        assert_refused(
            f"{label} one character over the ceiling",
            backend,
            view,
            "search=" + "b" * (max_search_len() + 1),
            "search",
        )
        exc, qs, _ = run_backend(backend, view, "search=django")
        check(f"{label} still searches an ordinary term", exc is None, str(exc))
        if exc is None:
            check(
                f"{label} builds one match clause",
                len(qs.raw_wheres) == 1,
                str(len(qs.raw_wheres)),
            )


def main() -> bool:
    test_search_hostile()
    test_search_ordinary()
    test_full_text_search_hostile()
    test_ordering_hostile()
    test_ordering_ordinary()
    test_in_list_hostile()
    test_in_list_ordinary()
    return finish()


if __name__ == "__main__":
    run_main(main)
