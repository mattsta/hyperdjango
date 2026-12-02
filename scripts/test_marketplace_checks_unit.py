"""The marketplace's doctor verdicts that need no database
(services.marketplace.checks).

# hyper-test: unit

Proves:
  - listings_in_review: an empty queue passes; a queue within
    ``REVIEW_STALE`` passes naming every listing with its age, oldest
    first; one listing past it WARNs, counting the stale ones and naming the
    oldest; past ``REVIEWS_SHOWN`` the rest are counted, not named; ages read
    as the platform's one span text (timedeltas.naturaldelta: 12.0m, 5.0h,
    2.1d), the grace as the window it is (2 days);
  - a run without a database SKIPs the check in the marketplace category.

Peak RSS: about 200 MB (the service's modules imported, no database).
"""

import sys
from datetime import timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.doctor import CheckStatus, DoctorContext  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.checks import (  # noqa: E402
    REVIEW_STALE,
    REVIEWS_SHOWN,
    WaitingReview,
    evaluate_reviews,
    listings_in_review,
)


def test_reviews() -> None:
    empty = evaluate_reviews([], 0)
    check(
        "no listing waiting passes",
        empty.status is CheckStatus.PASS and empty.metric_value == "0",
        f"{empty}",
    )
    fresh = [
        WaitingReview(7, "llama fp8", timedelta(hours=5)),
        WaitingReview(9, "mistral", timedelta(minutes=12)),
    ]
    within = evaluate_reviews(fresh, 2)
    check(
        "a queue within the grace passes, naming each listing with its age",
        within.status is CheckStatus.PASS
        and within.metric_value == "2"
        and "listing 7 (llama fp8): 5.0h" in within.detail
        and "listing 9 (mistral): 12.0m" in within.detail
        and "the oldest 5.0h" in within.message,
        f"{within}",
    )
    stale = [
        WaitingReview(3, "old", REVIEW_STALE + timedelta(hours=3)),
        *fresh,
    ]
    late = evaluate_reviews(stale, 3)
    check(
        "one listing past the grace WARNs, counting the stale ones and naming "
        "the oldest in the platform span text",
        late.status is CheckStatus.WARN
        and "1 for longer than 2 days" in late.message
        and "the oldest 2.1d" in late.message
        and late.detail.startswith("listing 3 (old): 2.1d"),
        f"{late}",
    )
    many = [
        WaitingReview(n, f"l{n}", timedelta(minutes=n))
        for n in range(REVIEWS_SHOWN + 5, 0, -1)
    ]
    crowded = evaluate_reviews(many, REVIEWS_SHOWN + 5)
    check(
        "past the names shown the rest are counted",
        crowded.detail.endswith("; and 5 more")
        and crowded.detail.count("listing ") == REVIEWS_SHOWN,
        crowded.detail,
    )
    no_db = listings_in_review(DoctorContext(skip_db=True))
    check(
        "a run without a database SKIPs, in the marketplace category",
        len(no_db) == 1
        and no_db[0].status is CheckStatus.SKIP
        and no_db[0].category == "marketplace",
        f"{no_db}",
    )


def main() -> bool:
    test_reviews()
    return finish()


if __name__ == "__main__":
    run_main(main)
