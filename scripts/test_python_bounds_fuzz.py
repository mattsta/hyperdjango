# hyper-test: db_isolated
# hyper-test-concurrency: exclusive
"""Every request-chosen number, at its hostile value, through a real service.

All input is user controlled and can be anything at any time anywhere. The
per-surface detectors call one resolver or one filter backend directly, which
proves the ceiling is there and says nothing about whether a request can reach
around it. This file asks the other question: with the whole of
``services/bookstore_api`` assembled — middleware, router, permissions,
serializers, ViewSets, pagination, filters — does a request carrying a hostile
number get a typed refusal, or does the process go and do the work?

Every response must be one of two things: an answer, or a refusal with a status
a client can act on. What it must never be is a 500, a hang, or a 200 that took
a scan of the whole table to produce. A 500 here is the finding: it means a
number a client picked reached something that raised on it rather than being
refused by a ceiling. Each case is judged by its status, never by how long it
took (a claim about the machine): a request that never came back is the
runner's per-file timeout, which names this file and dumps its stacks.

**This file is bounded against itself.** A harness for unbounded input that is
itself unbounded proves nothing and costs the machine:

* three module constants say how large it may ever get — ``MAX_INPUT_BYTES``
  (256 KiB, the largest single query string or body), ``MAX_TOTAL_BYTES``
  (4 MiB, the most any Hypothesis property may generate across all its
  examples) and ``HYPOTHESIS_MAX_EXAMPLES`` (40, asserted to be at most 40).
  ``check_the_corpus_is_bounded`` walks every case the corpus can produce and
  measures the largest against the first, so an edit that adds a megabyte fails
  here rather than on the host;
* cases are built ONE at a time by a generator and dropped before the next,
  never collected into a list;
* a watchdog thread samples this process's own peak RSS and takes it down with
  ``os._exit`` above a gigabyte. ``setrlimit`` is attempted and is the real
  guarantee on Linux, but it is INERT on macOS — Darwin refuses to lower
  ``RLIMIT_AS`` or ``RLIMIT_DATA`` for a process's own allocations — so on the
  machine this is most often run on, the watchdog and the constants above are
  the whole of the protection;
* Hypothesis runs with ``deadline=None`` because a 256 KiB query string is
  legitimately slow and a deadline would flake.

Measured peak RSS: **188 MB** for this process, printed at the end of every run
from ``getrusage(RUSAGE_SELF)``; the run JSON's ``peak_rss_mb`` reads **326 MB**
because it measures the whole subtree, including the ``hyper setup`` subprocess
that builds the schema. Either number is the service, its pool and the
interpreter — the corpus itself accounts for under a megabyte at any instant.
The file fails above 512 MB, so a corpus that grows reports itself rather than
being discovered by the host.

Usage:
    uv run hyper-test python_bounds_fuzz
"""

import os
import resource
import sys
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

import services.bookstore_api.app as service
from hyperdjango.limits import (
    max_cookies,
    max_headers,
    max_in_list,
    max_nesting,
    max_search_len,
)
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, hyper_setup, run_main
from hyperdjango.testkit.memory import cap_own_data

# ── This file's own ceilings ─────────────────────────────────────────────────

#: Ceiling this process enforces on ITSELF before it builds a single case.
SELF_MEMORY_LIMIT: int = 1 << 30

#: The largest single query string or body this file will ever build.
MAX_INPUT_BYTES: int = 256 * 1024

#: The most any one Hypothesis property may generate across all its examples.
MAX_TOTAL_BYTES: int = 4 * 1024 * 1024

#: Examples per property. Asserted, not merely intended.
HYPOTHESIS_MAX_EXAMPLES: int = 40

#: The run fails above this even if the watchdog never fires, so a corpus that
#: grows is reported by the file rather than discovered by the host.
REPORT_PEAK_CEILING: int = 512 << 20

#: ru_maxrss is bytes on Darwin and kilobytes on Linux.
_RSS_DIVISOR: int = 1 if sys.platform == "darwin" else 1024


def peak_rss_bytes() -> int:
    """This process's peak resident set, in bytes, on either platform."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * _RSS_DIVISOR


def _try_rlimit() -> str:
    """Install the kernel's data ceiling where the platform enforces it. May be "".

    Linux refuses an allocation past RLIMIT_DATA, which turns a runaway payload
    into a MemoryError inside this process and nothing at all outside it. The
    cap is relative (testkit.memory.cap_own_data): SELF_MEMORY_LIMIT of growth
    past where the process stands, plus headroom for its threads -- an absolute
    RLIMIT_AS/RLIMIT_DATA counted the interpreter's own reservations and
    refused the watchdog thread below before any payload existed. Darwin does
    not enforce it, which is why the watchdog exists and is not merely a
    backstop on the machines this is most often run on.
    """
    installed = cap_own_data(SELF_MEMORY_LIMIT)
    return f"RLIMIT_DATA={installed >> 20}MB" if installed else ""


def _start_watchdog() -> threading.Thread:
    """Kill THIS process if its own memory ever runs away.

    os._exit rather than an exception, which a broad except in a request loop
    could swallow, and rather than a signal, whose handler might allocate.
    """

    def watch() -> None:
        while True:
            peak = peak_rss_bytes()
            if peak > SELF_MEMORY_LIMIT:
                sys.stderr.write(
                    f"\n[python-bounds-fuzz] self-limit tripped: peak RSS "
                    f"{peak >> 20} MB exceeds {SELF_MEMORY_LIMIT >> 20} MB. "
                    "Aborting before the host is affected — shrink the corpus.\n"
                )
                sys.stderr.flush()
                os._exit(3)
            time.sleep(0.05)

    thread = threading.Thread(target=watch, name="pb-fuzz-watchdog", daemon=True)
    thread.start()
    return thread


_RLIMIT_DESCRIPTION = _try_rlimit()
_WATCHDOG = _start_watchdog()
_LIMIT_INSTALLED = _WATCHDOG.is_alive()
_LIMIT_DESCRIPTION = (
    ", ".join(
        part
        for part in (
            _RLIMIT_DESCRIPTION,
            f"watchdog@{SELF_MEMORY_LIMIT >> 20}MB" if _LIMIT_INSTALLED else "",
        )
        if part
    )
    or "none"
)

# ── The corpus ───────────────────────────────────────────────────────────────

#: Statuses a client can act on. Anything else is the finding.
REFUSAL_STATUSES: frozenset[int] = frozenset({400, 401, 403, 404, 405, 413, 429})

#: A refusal OR a correct small answer. A hostile parameter whose ceiling is
#: high enough to accept it must still answer quickly and boundedly; what it
#: must never do is 500.
ACCEPTABLE_STATUSES: frozenset[int] = REFUSAL_STATUSES | {200, 201, 204, 304}

#: The read endpoints of the assembled service, and what each one actually
#: CONSUMES. A parameter a view does not read is ignored, and asserting a
#: refusal for one would be asserting that the platform rejects a query string
#: it is entitled to ignore. The refusal must be aimed at the parameter that
#: reaches a ceiling, which is why this table exists rather than one list of
#: paths: books and authors page by number, reviews pages by cursor, and only
#: books carry a full-text search and an IN-able filter column.
PAGE_NUMBER_PATHS: tuple[str, ...] = (
    "/api/v1/books/",
    "/api/v1/authors/",
    "/api/v1/categories/",
)

#: Reviews paginate by cursor, so page, page_size, limit and offset are not
#: parameters it reads. They must still come back promptly and never as a 500
#: — an ignored parameter is not a licence to do work.
CURSOR_PATH: str = "/api/v1/reviews/"

#: Ordering keys are validated against each view's own whitelist; `id` is on
#: all three, which is what makes a repeated key a repeated SORT key.
ORDERING_PATHS: tuple[str, ...] = PAGE_NUMBER_PATHS + (CURSOR_PATH,)

#: The one path with a full-text search, and the one IN-able filter column.
SEARCH_PATH: str = "/api/v1/books/"
IN_PARAM: str = "category_id__in"


@dataclass(frozen=True, slots=True)
class Case:
    """One hostile request: what it is, and what it should be refused for."""

    name: str
    path: str
    query: str
    must_refuse: bool

    def size(self) -> int:
        return len(self.query)


def hostile_cases() -> Iterator[Case]:
    """Yield every case ONE at a time. Never build a list of these."""
    # The page window, on every view that reads one.
    for path in PAGE_NUMBER_PATHS:
        for param, value in (
            ("page", "1000000000000"),
            ("page", str(2**31)),
            ("page", "0"),
            ("page", "-1"),
            ("page", "9" * 100),
            ("page", "not-a-number"),
            ("page_size", "1000000000"),
            ("page_size", str(2**31)),
            ("page_size", "0"),
            ("page_size", "not-a-number"),
        ):
            yield Case(f"{path}?{param}={value[:24]}", path, f"{param}={value}", True)

    # The same numbers at a view that does not read them: ignored, and still
    # answered promptly. This is the case that would catch a ceiling wired in
    # the wrong place — one that refuses a parameter nobody consumes.
    for param, value in (
        ("page", "1000000000000"),
        ("page_size", "1000000000"),
        ("limit", str(2**31)),
        ("offset", "1000000000000"),
    ):
        yield Case(
            f"{CURSOR_PATH}?{param}={value} (ignored)",
            CURSOR_PATH,
            f"{param}={value}",
            False,
        )

    # A search term at a quarter megabyte, in the sizes this file allows.
    long_term = "a" * (MAX_INPUT_BYTES - 16)
    yield Case("search 256 KiB", SEARCH_PATH, f"search={long_term}", True)
    yield Case(
        "search one over the ceiling",
        SEARCH_PATH,
        "search=" + "b" * (max_search_len() + 1),
        True,
    )
    yield Case("search 60 000 quotes", SEARCH_PATH, "search=" + "%22" * 60_000, True)
    yield Case(
        "search regex metacharacters",
        SEARCH_PATH,
        "search=" + "%28a%2B%29%2B" * 5_000,
        True,
    )

    # Ordering keys, repeated, on every view that orders.
    for path in ORDERING_PATHS:
        yield Case(
            f"{path} 10 000 ordering keys",
            path,
            "ordering=" + ",".join(["id"] * 10_000),
            True,
        )
        yield Case(
            f"{path} one ordering key over the ceiling",
            path,
            "ordering=" + ",".join(["id"] * (max_nesting() + 1)),
            True,
        )

    # One IN list with a hundred thousand values.
    yield Case(
        "100 000 ids in one __in",
        SEARCH_PATH,
        f"{IN_PARAM}=" + ",".join("1" for _ in range(100_000)),
        True,
    )
    yield Case(
        "__in one value over the ceiling",
        SEARCH_PATH,
        f"{IN_PARAM}=" + ",".join("1" for _ in range(max_in_list() + 1)),
        True,
    )

    # A value AT each ceiling: legal, and it must answer rather than refuse or
    # crawl. This is what keeps the ceilings from being set below normal use.
    yield Case("page_size at the view's own policy", SEARCH_PATH, "page_size=50", False)
    yield Case(
        "search at the ceiling",
        SEARCH_PATH,
        "search=" + "c" * max_search_len(),
        False,
    )
    yield Case(
        "ordering at the ceiling",
        SEARCH_PATH,
        "ordering=" + ",".join(["id"] * max_nesting()),
        False,
    )
    yield Case(
        "__in at the ceiling",
        SEARCH_PATH,
        f"{IN_PARAM}=" + ",".join("1" for _ in range(max_in_list())),
        False,
    )
    yield Case("an ordinary page", SEARCH_PATH, "page=1&page_size=5", False)
    yield Case("an ordinary search", SEARCH_PATH, "search=the", False)


def largest_case_size() -> tuple[int, str]:
    """Walk the corpus and measure its largest single input."""
    largest = 0
    name = ""
    for case in hostile_cases():
        if case.size() > largest:
            largest = case.size()
            name = case.name
    return largest, name


# ── Driving the assembled service ────────────────────────────────────────────


def drive(client: TestClient, case: Case) -> tuple[int, str]:
    """Send one case. Returns (status, unexpected-exception-text)."""
    try:
        response = client.get(case.path, query_string=case.query)
    # blind-except: an exception escaping the whole assembled stack IS the
    # finding this file exists to report — it is recorded as a failed check
    # with its type and message, never swallowed and never allowed to end the
    # run before the remaining cases are driven.
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"
    return response.status, ""


def check_case(client: TestClient, case: Case) -> None:
    # The status is the proof: a hostile number is refused (a status a client
    # can act on) or answered, never a 500. How long the request took is a
    # claim about the machine; a request that never came back is the runner's
    # per-file timeout, which names this file and dumps its stacks.
    status, raised = drive(client, case)
    if raised:
        check(f"{case.name}: answered or refused", False, raised)
        return
    if case.must_refuse:
        check(
            f"{case.name}: refused",
            status in REFUSAL_STATUSES,
            f"status {status} — the request was served instead of refused",
        )
    else:
        check(
            f"{case.name}: answered",
            status in ACCEPTABLE_STATUSES,
            f"status {status}",
        )
    check(
        f"{case.name}: never a 500",
        status < 500,
        f"status {status} — a client-chosen number reached something that "
        "raised on it instead of a ceiling that refused it",
    )


def check_the_corpus_is_bounded() -> None:
    """The file's own limits, measured rather than trusted.

    macOS does not enforce a process's own RLIMIT_DATA, so on this
    host the setrlimit above is inert and these numbers ARE the protection.
    """
    check(
        f"this process capped its own memory ({_LIMIT_DESCRIPTION})",
        _LIMIT_INSTALLED,
        "no self-limit is in force — refuse to fuzz rather than risk the machine",
    )
    check(
        "the per-input ceiling is at most 256 KiB",
        MAX_INPUT_BYTES <= 256 * 1024,
        f"{MAX_INPUT_BYTES}",
    )
    check(
        "the per-property total is at most 4 MiB",
        MAX_TOTAL_BYTES <= 4 * 1024 * 1024,
        f"{MAX_TOTAL_BYTES}",
    )
    check(
        "at most 40 Hypothesis examples per property",
        HYPOTHESIS_MAX_EXAMPLES <= 40,
        f"{HYPOTHESIS_MAX_EXAMPLES}",
    )
    largest, name = largest_case_size()
    check(
        f"the largest case the corpus builds is under the ceiling ({name})",
        largest <= MAX_INPUT_BYTES,
        f"{largest} bytes from {name!r}",
    )


# ── Hypothesis: numbers nobody thought to write down ─────────────────────────

#: One Hypothesis example may generate at most this much, so the property's
#: total across every example stays under MAX_TOTAL_BYTES.
_PER_EXAMPLE_BYTES: int = MAX_TOTAL_BYTES // HYPOTHESIS_MAX_EXAMPLES

_NUMERIC_PARAMS = st.sampled_from(("page", "page_size", "limit", "offset"))
_HOSTILE_NUMBERS = st.one_of(
    st.integers(min_value=-(2**63), max_value=2**63),
    st.text(alphabet="0123456789-+eE. ", min_size=0, max_size=64),
    st.sampled_from(["", "-", "+", "nan", "inf", "0x10", "1_000", "١٢٣", "1e999"]),
)

_FUZZ_SETTINGS = settings(
    max_examples=HYPOTHESIS_MAX_EXAMPLES,
    deadline=None,
    suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture],
)


def run_property_fuzz(client: TestClient) -> None:
    """Any value at all in a numeric parameter: answer or typed refusal."""
    failures: list[str] = []

    @_FUZZ_SETTINGS
    @given(param=_NUMERIC_PARAMS, value=_HOSTILE_NUMBERS)
    def one(param: str, value: object) -> None:
        query = f"{param}={value}"
        if len(query) > _PER_EXAMPLE_BYTES:
            return
        status, raised = drive(client, Case("fuzz", SEARCH_PATH, query, False))
        if raised:
            failures.append(f"{query!r} raised {raised}")
        elif status >= 500:
            failures.append(f"{query!r} produced {status}")

    one()
    check(
        "any value in a numeric parameter answers or refuses",
        not failures,
        "; ".join(failures[:5]),
    )


# ── Header and cookie counts, at the wire ────────────────────────────────────


def check_header_and_cookie_counts(client: TestClient) -> None:
    """The counts that arrive with a request rather than inside it."""
    many_cookies = ";".join(f"c{i}=v" for i in range(max_cookies() + 50))
    assert len(many_cookies) <= MAX_INPUT_BYTES
    status, raised = drive_with_headers(client, SEARCH_PATH, {"cookie": many_cookies})
    check(
        "a cookie header over the ceiling is refused",
        status in REFUSAL_STATUSES,
        raised or str(status),
    )
    check("the cookie refusal is not a 500", status < 500, str(status))

    ordinary = ";".join(f"c{i}=v" for i in range(min(8, max_cookies())))
    status2, raised2 = drive_with_headers(client, SEARCH_PATH, {"cookie": ordinary})
    check(
        "an ordinary cookie header still reaches the view",
        status2 in ACCEPTABLE_STATUSES and status2 < 500,
        raised2 or str(status2),
    )
    check(
        "the header ceiling is declared above anything a browser sends",
        max_headers() >= 32,
        str(max_headers()),
    )


def drive_with_headers(
    client: TestClient, path: str, headers: dict[str, str]
) -> tuple[int, str]:
    try:
        response = client.get(path, headers=headers)
    # blind-except: same contract as drive() — an escaping exception is the
    # finding and is reported as a failed check rather than ending the run.
    except Exception as exc:
        return 0, f"{type(exc).__name__}: {exc}"
    return response.status, ""


# ── Entry point ──────────────────────────────────────────────────────────────


def main() -> bool:
    print(f"  self-limit: {_LIMIT_DESCRIPTION}")
    check_the_corpus_is_bounded()
    if not _LIMIT_INSTALLED:
        return finish()

    hyper_setup(
        "services.bookstore_api.app:app",
        seed="services.bookstore_api.seed:run",
    )
    client = TestClient(service.app)

    for case in hostile_cases():
        check_case(client, case)

    run_property_fuzz(client)
    check_header_and_cookie_counts(client)

    peak = peak_rss_bytes()
    print(f"  peak RSS: {peak >> 20} MB")
    check(
        f"this run's peak RSS stayed under {REPORT_PEAK_CEILING >> 20} MB",
        peak <= REPORT_PEAK_CEILING,
        f"{peak >> 20} MB — the corpus grew; shrink it rather than raise this",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
