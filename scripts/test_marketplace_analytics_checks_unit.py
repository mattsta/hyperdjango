"""The analytics' doctor verdicts and Prometheus series, without a database
(services.marketplace.analytics_checks, services.marketplace.observability,
the fold's observation hook in services.marketplace.rollups).

# hyper-test: unit

Proves:
  - lag: PASS within five minutes, WARN past it, FAIL past thirty, naming
    each source's age; caught up is 0 s;
  - gaps: an id given up on after the grace, or a row passed unfoldable,
    within the last day is a WARN naming the source; ids proven empty
    (burned) never warn; a give-up older than the day no longer warns; a
    hole waited on now is a PASS that says so;
  - the attempt writer's drops (recorded by every serving process): any in
    the window is a WARN summing them and naming each process;
  - k below 3 FAILs, 3 and the default 5 pass;
  - cardinality: an hour past the cap WARNs naming it, the peak reported;
  - attribution: organizations over half unattributed are named, worst
    first; an ``other`` cell's requests are attributed (past the cap), not
    unattributed;
  - the GenAI histograms: a succeeded streamed sync attempt lands one
    time-to-first-token sample and one time-per-output-token sample
    ((e2e − ttft) / (out_gen − 1)) on the OpenTelemetry GenAI boundaries,
    labelled by mode class and streamed; a failed attempt and a one-token
    answer add no TPOT sample; the fold's hook classes an async mode's
    attempt as async.

Peak RSS: about 200 MB (the service's modules imported).
"""

import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.doctor import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.telemetry.metrics import (  # noqa: E402
    collect_prometheus_text,
    disable,
    enable,
    is_enabled,
)
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.analytics import TIMINGS_LEDGER  # noqa: E402
from services.marketplace.analytics_checks import (  # noqa: E402
    evaluate_cardinality,
    evaluate_drops,
    evaluate_gaps,
    evaluate_k,
    evaluate_lag,
    timing_writer_drops,
)
from services.marketplace.analytics_internal import (  # noqa: E402
    AttributionPart,
    attribution_by_org,
)
from services.marketplace.models import (  # noqa: E402
    AttemptOutcome,
    AttemptTiming,
    ErrorClass,
    WriterDrop,
)
from services.marketplace.observability import (  # noqa: E402
    GENAI_TPOT_BUCKETS,
    GENAI_TTFT_BUCKETS,
    AnalyticsSource,
)
from services.marketplace.rollups import SourceLag, observe_folded  # noqa: E402

NOW = datetime(2026, 9, 27, 12, 0, tzinfo=UTC)


def _lag(
    source: AnalyticsSource,
    age: timedelta | None,
    *,
    skipped: int = 0,
    skipped_at: datetime | None = None,
    burned: int = 0,
    unfoldable: int = 0,
    unfoldable_at: datetime | None = None,
    waiting: bool = False,
) -> SourceLag:
    return SourceLag(
        source,
        f"marketplace.analytics.{source.value}",
        10,
        10,
        skipped,
        waiting,
        None if age is None else NOW - age,
        burned=burned,
        skipped_at=skipped_at,
        unfoldable=unfoldable,
        unfoldable_at=unfoldable_at,
    )


def verdicts() -> None:
    print("\n── lag ──")
    caught_up = evaluate_lag(
        [_lag(AnalyticsSource.TIMING, None), _lag(AnalyticsSource.LEDGER, None)], NOW
    )
    check(
        "caught up is a PASS at 0 s",
        caught_up.status is CheckStatus.PASS and caught_up.metric_value == "0",
    )
    warn = evaluate_lag(
        [
            _lag(AnalyticsSource.TIMING, timedelta(minutes=6)),
            _lag(AnalyticsSource.LEDGER, timedelta(minutes=1)),
        ],
        NOW,
    )
    check(
        "six minutes behind WARNs, naming each source's age",
        warn.status is CheckStatus.WARN
        and warn.metric_value == "360"
        and "timing: 360 s" in warn.detail
        and "ledger: 60 s" in warn.detail,
        f"{warn}",
    )
    fail = evaluate_lag([_lag(AnalyticsSource.LEDGER, timedelta(minutes=31))], NOW)
    check("thirty-one minutes behind FAILs", fail.status is CheckStatus.FAIL)

    print("\n── gaps ──")
    holes = evaluate_gaps(
        [
            _lag(
                AnalyticsSource.TIMING,
                None,
                skipped=3,
                skipped_at=NOW - timedelta(hours=1),
            ),
            _lag(AnalyticsSource.LEDGER, None),
        ],
        NOW,
    )
    check(
        "an id given up on after the grace within the day WARNs, naming the "
        "source and when",
        holes.status is CheckStatus.WARN
        and holes.metric_value == "3"
        and "timing gave up on ids" in holes.message
        and "given up 3" in holes.detail,
        f"{holes}",
    )
    burned = evaluate_gaps(
        [
            _lag(AnalyticsSource.TIMING, None, burned=40),
            _lag(AnalyticsSource.LEDGER, None),
        ],
        NOW,
    )
    check(
        "ids proven empty (burned: rolled-back writes, conflict-spent ids) are "
        "routine: a PASS that still counts them",
        burned.status is CheckStatus.PASS and "burned 40" in burned.detail,
        f"{burned}",
    )
    old = evaluate_gaps(
        [
            _lag(
                AnalyticsSource.TIMING,
                None,
                skipped=3,
                skipped_at=NOW - timedelta(hours=25),
            )
        ],
        NOW,
    )
    check(
        "a give-up older than the window no longer warns (the doctor is not "
        "WARN forever after one)",
        old.status is CheckStatus.PASS and "given up 3" in old.detail,
        f"{old}",
    )
    orphan = evaluate_gaps(
        [
            _lag(
                AnalyticsSource.LEDGER,
                None,
                unfoldable=2,
                unfoldable_at=NOW - timedelta(minutes=5),
            )
        ],
        NOW,
    )
    check(
        "a ledger line passed unfoldable (no snapshot) within the day WARNs",
        orphan.status is CheckStatus.WARN
        and orphan.metric_value == "2"
        and "ledger passed unfoldable rows" in orphan.message,
        f"{orphan}",
    )
    waiting = evaluate_gaps([_lag(AnalyticsSource.LEDGER, None, waiting=True)], NOW)
    check(
        "a hole waited on now is a PASS that says so",
        waiting.status is CheckStatus.PASS
        and "waiting on a hole now" in waiting.message,
        waiting.message,
    )

    print("\n── drops, k, cardinality ──")
    at = datetime(2026, 9, 27, 12, tzinfo=UTC)

    def dropped(rows: int, host: str, pid: int) -> WriterDrop:
        return WriterDrop(
            ledger=TIMINGS_LEDGER,
            rows=rows,
            first_dropped_at=at,
            last_dropped_at=at + timedelta(minutes=pid),
            host=host,
            pid=pid,
        )

    drops = evaluate_drops([dropped(2, "a", 1), dropped(5, "b", 2), dropped(1, "a", 1)])
    check(
        "recorded drops WARN, summed over every process, each process named",
        drops.status is CheckStatus.WARN
        and drops.metric_value == "8"
        and "2 serving process(es)" in drops.message
        and "a:1" in drops.detail
        and "b:2" in drops.detail
        and (at + timedelta(minutes=2)).isoformat() in drops.detail,
        f"{drops}",
    )
    check(
        "no recorded drop in the window PASSes",
        evaluate_drops([]).status is CheckStatus.PASS,
    )
    no_db = timing_writer_drops(DoctorContext(skip_db=True))
    check(
        "a run without a database SKIPs through the platform's read_database, "
        "in the marketplace category",
        len(no_db) == 1
        and no_db[0].status is CheckStatus.SKIP
        and no_db[0].category == "marketplace"
        and no_db[0].name == "timing_writer_drops",
        f"{no_db}",
    )
    check(
        "k below 3 FAILs; 3 and 5 pass",
        evaluate_k(2).status is CheckStatus.FAIL
        and evaluate_k(3).status is CheckStatus.PASS
        and evaluate_k(5).status is CheckStatus.PASS,
    )
    hour = NOW.replace(minute=0)
    over = evaluate_cardinality({hour: 12, hour - timedelta(hours=1): 3}, 10)
    check(
        "an hour past the cap WARNs, naming it, the peak reported",
        over.status is CheckStatus.WARN
        and hour.isoformat() in over.detail
        and over.metric_value == "12",
        f"{over}",
    )
    check(
        "under the cap passes",
        evaluate_cardinality({hour: 10}, 10).status is CheckStatus.PASS,
    )

    print("\n── attribution ──")
    ranked = attribution_by_org(
        [
            AttributionPart(1, attributed=True, collapsed=False, requests=9),
            AttributionPart(1, attributed=False, collapsed=False, requests=1),
            AttributionPart(2, attributed=False, collapsed=False, requests=3),
            AttributionPart(2, attributed=False, collapsed=True, requests=1),
        ]
    )
    check(
        "worst share first; an other cell's requests are attributed, not unattributed",
        [(a.org_id, a.unattributed, a.collapsed, a.requests) for a in ranked]
        == [(2, 3, 1, 4), (1, 1, 0, 10)],
        f"{ranked}",
    )


def _series(text: str, name: str, *labels: str) -> float:
    """The value of the first sample of ``name`` carrying every one of
    ``labels`` (``key="value"`` fragments, in any order); 0 when none."""
    for line in text.splitlines():
        head, _, value = line.rpartition(" ")
        if head.startswith(name + "{") and all(label in head for label in labels):
            return float(value)
    return 0.0


def _attempt(
    *,
    mode_id: int = 1,
    outcome: AttemptOutcome = AttemptOutcome.SUCCEEDED,
    out_gen: int = 11,
) -> AttemptTiming:
    return AttemptTiming(
        idempotency_key=f"u:{mode_id}:{out_gen}:{outcome.value}",
        request_id=1,
        attempt_no=1,
        observed_at=NOW,
        priced_at=NOW,
        org_id=7,
        model_id=1,
        listing_id=1,
        provider_id=1,
        provider_org_id=70,
        offer_id=1,
        mode_id=mode_id,
        tier_id=1,
        currency="USD",
        outcome=outcome,
        error_class=ErrorClass.NONE
        if outcome is AttemptOutcome.SUCCEEDED
        else ErrorClass.UPSTREAM_5XX,
        streamed=True,
        queue_us=1,
        route_us=1,
        ttft_us=200_000,
        e2e_us=1_200_000,
        out_gen=out_gen,
    )


def histograms() -> None:
    print("\n── the GenAI histograms ──")
    check(
        "the boundaries are the OpenTelemetry GenAI ones",
        GENAI_TTFT_BUCKETS[0] == 0.001
        and GENAI_TTFT_BUCKETS[-1] == 10.0
        and len(GENAI_TTFT_BUCKETS) == 16
        and GENAI_TPOT_BUCKETS[0] == 0.01
        and GENAI_TPOT_BUCKETS[-1] == 2.5,
    )
    was = is_enabled()
    enable()
    try:
        ttft = "hyperdjango_marketplace_attempt_ttft_seconds_count"
        tpot = "hyperdjango_marketplace_attempt_tpot_seconds_count"
        tpot_bucket = "hyperdjango_marketplace_attempt_tpot_seconds_bucket"
        sync = ('mode_class="sync"', 'streamed="true"')
        before = collect_prometheus_text().decode()
        observe_folded(
            [
                _attempt(out_gen=9),
                _attempt(outcome=AttemptOutcome.FAILED),
                _attempt(out_gen=1),
                _attempt(mode_id=9),
            ],
            frozenset({9}),
        )
        after = collect_prometheus_text().decode()

        def moved(name: str, *labels: str) -> float:
            return _series(after, name, *labels) - _series(before, name, *labels)

        check(
            "two succeeded sync attempts land two TTFT samples; the failed one none",
            moved(ttft, *sync) == 2,
            f"{moved(ttft, *sync)}",
        )
        check(
            "one TPOT sample ((1.2 − 0.2) s / 8 = 0.125 s: in le=0.15, not "
            "le=0.1); the one-token answer adds none",
            moved(tpot, *sync) == 1
            and moved(tpot_bucket, *sync, 'le="0.15"') == 1
            and moved(tpot_bucket, *sync, 'le="0.1"') == 0,
            f"{moved(tpot, *sync)} {moved(tpot_bucket, *sync, 'le="0.15"')}",
        )
        check(
            "an async mode's attempt is classed async",
            moved(ttft, 'mode_class="async"', 'streamed="true"') == 1,
        )
    finally:
        if not was:
            disable()


def main() -> bool:
    verdicts()
    histograms()
    return finish()


if __name__ == "__main__":
    run_main(main)
