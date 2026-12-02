"""Client-app resolution and attempt-timing validation, without a database
(services.marketplace.client_apps, services.marketplace.analytics).

# hyper-test: unit

Proves:
  - resolution precedence: the key's binding > the ``X-Client-App`` slug >
    the Referer's origin > unattributed; a header naming another app than
    the binding is a conflict, a header naming nothing is unregistered, and
    neither is ever an app;
  - every header is hostile: over-long, non-ASCII, control characters,
    another scheme, credentials, a bad port, a lookalike host, a title
    alone — none attributes, none raises (a Hypothesis property over
    arbitrary text);
  - an app's origin is an https origin and nothing more; a request's origin
    drops the default port and keeps any other;
  - a timing block is bounded by the platform catalog (integers, each
    metric's bound, an hour; rebuilt when the catalog changes) and refused by name where the stream's order makes
    it impossible (route after dispatch, first byte after first token,
    content before any token, a token timing on an unstreamed response,
    a client answered before the last token, an outcome its error class
    contradicts, an upstream status its error class contradicts), and a
    trailer's ``request_duration`` must equal the block's ``e2e_us``;
  - an inter-token histogram decodes or is refused by name;
  - the request path buffers an attempt fact; the flush builds its row with
    the same columns, and a fact whose row is refused is left out of its
    batch rather than wedging the writer.

Peak RSS from the run JSON: 158–420 MB measured (the service's modules imported, no
server; every input is under 6 KB).
"""

import asyncio
import base64
import sys
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hypothesis import given, settings  # noqa: E402
from hypothesis import strategies as st  # noqa: E402

from hyperdjango.ledger import LedgerEntry  # noqa: E402
from hyperdjango.metrics_catalog import (  # noqa: E402
    MeasuredBy,
    MetricAdapter,
    MetricDirection,
    ReportContradiction,
    register_metric,
    unregister_metric,
)
from hyperdjango.sketch import LATENCY_US, ExpHistogram  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.validation.core.validator import ValidationErrors  # noqa: E402
from services.marketplace.analytics import (  # noqa: E402
    MAX_US,
    AttemptFields,
    TimingRefused,
    attempt_fact,
    attempt_report,
    check_request_duration,
    persist_timings,
    timing_json,
    timing_row,
)
from services.marketplace.client_app_attribution import (  # noqa: E402
    AppTable,
    request_origin,
    resolve_client_app,
)
from services.marketplace.client_apps import ClientAppRefused, app_origin  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    AttemptOutcome,
    ErrorClass,
    RequestSnapshot,
)
from services.marketplace.observability import AttributionSource  # noqa: E402

CHECKOUT, MOBILE, BATCH = 11, 12, 13
BOUND_KEY, FREE_KEY = 101, 102

TABLE = AppTable(
    org_id=1,
    by_slug={"checkout": CHECKOUT, "mobile": MOBILE, "batch-jobs": BATCH},
    by_origin={
        "https://shop.example.com": CHECKOUT,
        "https://m.example.com:8443": MOBILE,
    },
    by_key={BOUND_KEY: BATCH},
    slugs={CHECKOUT: "checkout", MOBILE: "mobile", BATCH: "batch-jobs"},
)


def _refused(name: str, error: type[Exception], fn, *needles: str) -> None:
    try:
        fn()
    except error as exc:
        text = str(exc)
        missing = [n for n in needles if n not in text]
        check(name, not missing, f"message {text!r} lacks {missing}")
        return
    except Exception as exc:  # noqa: BLE001 — the wrong type is reported by name
        check(name, False, f"raised {type(exc).__name__}: {exc}")
        return
    check(name, False, f"expected {error.__name__}")


# ── Resolution ───────────────────────────────────────────────────────────────


def test_precedence() -> None:
    bound = resolve_client_app(
        TABLE, BOUND_KEY, "checkout", "https://m.example.com:8443/"
    )
    check(
        "binding beats a header naming another app: the binding's app, counted as a conflict",
        bound.app_id == BATCH
        and bound.source is AttributionSource.BINDING
        and bound.conflict
        and not bound.unregistered,
        str(bound),
    )
    same = resolve_client_app(TABLE, BOUND_KEY, "batch-jobs", "")
    check(
        "a header naming the bound app is no conflict",
        same.app_id == BATCH and not same.conflict,
        str(same),
    )
    header = resolve_client_app(
        TABLE, FREE_KEY, "mobile", "https://shop.example.com/cart"
    )
    check(
        "an unbound key: the header's app beats the Referer's",
        header.app_id == MOBILE and header.source is AttributionSource.HEADER,
        str(header),
    )
    referer = resolve_client_app(
        TABLE, FREE_KEY, "", "https://shop.example.com/cart?x=1#y"
    )
    check(
        "no header: the Referer's origin",
        referer.app_id == CHECKOUT and referer.source is AttributionSource.REFERER,
        str(referer),
    )
    session = resolve_client_app(TABLE, None, "checkout", "")
    check(
        "a session (no key) resolves by header",
        session.app_id == CHECKOUT,
        str(session),
    )
    unknown = resolve_client_app(TABLE, FREE_KEY, "nope", "https://shop.example.com/")
    check(
        "an unregistered header name is never an app: the Referer still "
        "attributes, the name is counted, never kept",
        unknown.app_id == CHECKOUT
        and unknown.source is AttributionSource.REFERER
        and unknown.unregistered,
        str(unknown),
    )
    nothing = resolve_client_app(TABLE, FREE_KEY, "nope", "")
    check(
        "an unregistered header alone: unattributed",
        nothing.app_id is None
        and nothing.source is AttributionSource.NONE
        and nothing.unregistered,
        str(nothing),
    )
    none = resolve_client_app(TABLE, FREE_KEY, "", "")
    check(
        "nothing said: unattributed, not unregistered",
        none.app_id is None and not none.unregistered,
        str(none),
    )


def test_hostile_referers() -> None:
    for what, raw in {
        "a lookalike host": "https://shop.example.com.evil.net/",
        "a suffix host": "https://evilshop.example.com/",
        "another port": "https://shop.example.com:8443/",
    }.items():
        found = resolve_client_app(TABLE, FREE_KEY, "", raw)
        check(
            f"a Referer from {what} is another origin: it attributes nothing",
            found.app_id is None and request_origin(raw) not in TABLE.by_origin,
            f"{raw!r} → {found}",
        )
    cases = {
        "another scheme": "http://shop.example.com/",
        "credentials": "https://evil@shop.example.com/",
        "credentials with password": "https://a:b@shop.example.com/",
        "a port that does not parse": "https://shop.example.com:99999/",
        "a port that is not a number": "https://shop.example.com:https/",
        "a control character": "https://shop.example.com/\x00",
        "a newline": "https://shop.example.com\n.evil/",
        "non-ASCII": "https://shöp.example.com/",
        "over-long": "https://shop.example.com/" + "a" * 5000,
        "a relative path": "/cart",
        "no host": "https:///cart",
        "an IPv6 literal": "https://[::1]/",
        "whitespace": " https://shop.example.com/",
    }
    for what, raw in cases.items():
        found = resolve_client_app(TABLE, FREE_KEY, "", raw)
        check(
            f"a Referer with {what} attributes nothing",
            found.app_id is None and request_origin(raw) is None,
            f"{raw[:80]!r} → {found} / {request_origin(raw)!r}",
        )
    check(
        "the default port is dropped; another is kept",
        request_origin("https://shop.example.com:443/x") == "https://shop.example.com"
        and request_origin("https://m.example.com:8443/")
        == "https://m.example.com:8443",
    )
    check(
        "the host is compared lowercased",
        resolve_client_app(TABLE, FREE_KEY, "", "https://SHOP.Example.com/").app_id
        == CHECKOUT,
    )


def test_hostile_headers() -> None:
    for what, raw in {
        "over-long": "checkout" * 1000,
        "different case": "CHECKOUT",
        "padded": " checkout",
        "non-ASCII": "chéckout",
        "a NUL": "checkout\x00",
    }.items():
        found = resolve_client_app(TABLE, FREE_KEY, raw, "")
        check(
            f"a header {what} is never an app, and is counted unregistered",
            found.app_id is None and found.unregistered,
            str(found),
        )


@settings(max_examples=300, deadline=None)
@given(
    header=st.text(max_size=200),
    referer=st.text(max_size=300),
    key=st.one_of(st.none(), st.integers(min_value=-(2**63), max_value=2**63)),
)
def _never_raises(header: str, referer: str, key: int | None) -> None:
    found = resolve_client_app(TABLE, key, header, referer)
    assert found.app_id in (None, CHECKOUT, MOBILE, BATCH)
    if found.app_id is not None and found.source is AttributionSource.HEADER:
        assert header in TABLE.by_slug


def test_resolution_never_raises() -> None:
    try:
        _never_raises()
    except Exception as exc:  # noqa: BLE001 — Hypothesis reports the example
        check("resolution of arbitrary text never raises", False, repr(exc)[:400])
        return
    check("resolution of arbitrary text never raises, never invents an app", True)


def test_app_origin() -> None:
    check(
        "an https origin is stored canonical",
        app_origin("https://Shop.Example.com/") == "https://shop.example.com",
    )
    check("empty is no origin", app_origin("") == "")
    for what, raw in {
        "http": "http://shop.example.com",
        "a path": "https://shop.example.com/cart",
        "a query": "https://shop.example.com/?a=1",
        "a fragment": "https://shop.example.com/#x",
        "credentials": "https://u@shop.example.com",
        "no scheme": "shop.example.com",
    }.items():
        _refused(
            f"an origin with {what} is refused by name",
            ClientAppRefused,
            lambda raw=raw: app_origin(raw),
            "origin",
        )


# ── Timing ───────────────────────────────────────────────────────────────────


def _block(**over: int | str | bool | None) -> AttemptFields:
    base: dict[str, int | str | bool | None] = {
        "attempt_no": 1,
        "outcome": "succeeded",
        "queue_us": 5_000,
        "route_us": 1_200,
        "streamed": True,
        "ttfb_us": 80_000,
        "ttft_us": 120_000,
        "ttft_content_us": 150_000,
        "e2e_us": 900_000,
        "client_e2e_us": 910_000,
    }
    base.update(over)
    return AttemptFields(**base)  # type: ignore[arg-type]


def _itl() -> str:
    histogram = ExpHistogram(LATENCY_US)
    for gap in (9_000, 11_000, 12_500, 30_000):
        histogram.add(gap)
    return base64.b64encode(histogram.encode()).decode("ascii")


def test_timing_accepted() -> None:
    report = attempt_report(_block(itl=_itl()))
    check(
        "a consistent streamed block is taken, typed",
        report.outcome is AttemptOutcome.SUCCEEDED
        and report.error_class is ErrorClass.NONE
        and report.itl is not None
        and report.itl.count == 4,
        str(report)[:300],
    )
    unstreamed = attempt_report(
        _block(streamed=False, ttft_us=None, ttft_content_us=None)
    )
    check("an unstreamed block with no token timings is taken", not unstreamed.streamed)
    failed = attempt_report(
        AttemptFields(
            attempt_no=2,
            outcome="failed",
            queue_us=4_000,
            route_us=1_000,
            error_class="upstream_5xx",
            upstream_status=503,
            ttfb_us=30_000,
            client_e2e_us=40_000,
        )
    )
    check(
        "a failed fallback with no tokens is taken",
        failed.attempt_no == 2 and failed.e2e_us is None,
    )
    check_request_duration(report, {"request_duration": 900}, {})
    check_request_duration(
        report, {"request_duration": 900_000}, {"request_duration": "us"}
    )
    check("request_duration equal to e2e_us (ms or us) agrees", True)


def test_timing_refused() -> None:
    malformed = {
        "an unknown outcome": ({"outcome": "bogus"}, "outcome must be one of"),
        "outcome dispatched": ({"outcome": "dispatched"}, "accept's"),
        "an unknown error class": (
            {"error_class": "gremlins"},
            "error_class must be one of",
        ),
        "attempt_no 0": ({"attempt_no": 0}, "attempt_no"),
        "attempt_no 17": ({"attempt_no": 17}, "attempt_no"),
        "a negative timing": ({"ttfb_us": -1}, "ttfb_duration"),
        "a timing past an hour": ({"e2e_us": MAX_US + 1}, "e2e_us"),
        "a float timing": ({"queue_us": 1.5}, "queue_us"),
        "an upstream status out of range": (
            {"upstream_status": 700},
            "upstream_status",
        ),
        "an itl that is not base64": ({"itl": "!!!not base64!!!"}, "itl"),
        "an itl that is not a histogram": (
            {"itl": base64.b64encode(b"\x09\x09\x09").decode()},
            "itl",
        ),
    }
    for what, (over, needle) in malformed.items():
        _refused(
            f"a block with {what} is refused 400 by name",
            TimingRefused,
            lambda over=over: attempt_report(_block(**over)),
            needle,
        )
    contradictions = {
        "route after dispatch": ({"route_us": 6_000}, "route_us"),
        "first byte after first token": ({"ttfb_us": 130_000}, "ttfb_us=130000"),
        "first token after the last": (
            {"ttft_us": 950_000, "ttft_content_us": 960_000},
            "e2e_us",
        ),
        "content before any token": ({"ttft_content_us": 100_000}, "ttft_content_us"),
        "content without a first token": (
            {"ttft_us": None},
            "ttft_content_us without ttft_us",
        ),
        "token timings unstreamed": ({"streamed": False}, "not streamed"),
        "a client answered before the last token": (
            {"client_e2e_us": 800_000},
            "client_e2e_us",
        ),
        "success with an error class": (
            {"error_class": "upstream_5xx"},
            "error_class none",
        ),
        "success without e2e": ({"e2e_us": None, "client_e2e_us": None}, "e2e_us"),
        "a failure with no error class": (
            {"outcome": "failed"},
            "names its error_class",
        ),
        "cancelled without client_cancel": (
            {"outcome": "cancelled", "error_class": "upstream_5xx"},
            "client_cancel",
        ),
        "a timeout class on a failure": (
            {"outcome": "failed", "error_class": "timeout_total"},
            "timed_out",
        ),
        "a 5xx class with a 404 status": (
            {
                "outcome": "failed",
                "error_class": "upstream_5xx",
                "upstream_status": 404,
            },
            "disagree",
        ),
    }
    for what, (over, needle) in contradictions.items():
        _refused(
            f"a block with {what} is refused by name as a contradiction",
            ReportContradiction,
            lambda over=over: attempt_report(_block(**over)),
            needle,
        )
    report = attempt_report(_block())
    _refused(
        "a trailer's request_duration that disagrees with e2e_us is refused by name",
        ReportContradiction,
        lambda: check_request_duration(report, {"request_duration": 500}, {}),
        "request_duration",
        "e2e_us",
    )


def _snapshot() -> RequestSnapshot:
    at = datetime(2026, 9, 27, tzinfo=UTC)
    return RequestSnapshot(
        request_id=1_001,
        org_id=7,
        key_id=201,
        model_id=1,
        mode_id=1,
        tier_id=1,
        listing_id=3,
        offer_id=5,
        deployment_id=None,
        provider_id=2,
        provider_org_id=9,
        rate_card_id=11,
        contract_id=13,
        currency="USD",
        priced_at=at,
        report_due_at=at,
        client_app_id=101,
    )


def test_fact_and_row() -> None:
    """The request path buffers a fact; the flush builds its row from it —
    the same columns the row always had, observed when the report came."""
    usage = {
        "tokens_in": Decimal(1000),
        "cached_tokens_in": Decimal(200),
        "tokens_out": Decimal(150),
        "content_tokens_out": Decimal(100),
        "reasoning_tokens": Decimal(50),
        "characters_in": Decimal(40),
        "characters_out": Decimal(2),
    }
    fact = attempt_fact("req_unit_1", _snapshot(), attempt_report(_block()), usage)
    receipt = timing_json(fact)
    check(
        "the receipt names the attempt from the fact",
        receipt
        == {
            "request_id": "req_unit_1",
            "attempt_no": 1,
            "outcome": "succeeded",
            "error_class": "none",
            "streamed": True,
            "idempotency_key": "req_unit_1:1",
        },
        str(receipt),
    )
    row = timing_row(fact)
    check(
        "the row carries the fact's key, instant, dimensions and counts",
        row.idempotency_key == "req_unit_1:1"
        and row.observed_at == fact.observed_at
        and row.request_id == 1_001
        and row.client_app_id == 101
        and row.input_total == 1000
        and row.cache_read == 200
        and row.cache_write is None
        and row.out_gen == 150
        and (row.content_out, row.reasoning) == (100, 50)
        and row.characters == 42
        and row.e2e_us == 900_000,
        str(row.to_dict()),
    )
    bad = attempt_fact("x" * 100, _snapshot(), attempt_report(_block()), {})
    try:
        asyncio.run(persist_timings([LedgerEntry("k", bad)]))
        survived = True
    except ValidationErrors:
        survived = False
    check(
        "a fact whose row the model refuses is left out of its batch, never "
        "wedging the writer on a batch that cannot be written",
        survived,
    )


def test_bounds_follow_the_catalog() -> None:
    """The block's bounds are the catalog's: a registration publishes a new
    table, and the next block is checked against it."""
    register_metric(
        MetricAdapter(
            "analytics_unit_probe",
            "duration",
            "us",
            MetricDirection.INTERNAL,
            MeasuredBy.ROUTER,
            Decimal(1),
        )
    )
    try:
        report = attempt_report(_block())
        check("a block is taken after the catalog changed", report.e2e_us == 900_000)
        _refused(
            "and still refused past an hour",
            TimingRefused,
            lambda: attempt_report(_block(e2e_us=MAX_US + 1)),
            "e2e_us",
        )
    finally:
        unregister_metric("analytics_unit_probe")


def main() -> bool:
    test_precedence()
    test_hostile_referers()
    test_hostile_headers()
    test_resolution_never_raises()
    test_app_origin()
    test_timing_accepted()
    test_timing_refused()
    test_fact_and_row()
    test_bounds_follow_the_catalog()
    return finish()


if __name__ == "__main__":
    run_main(main)
