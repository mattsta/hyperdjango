"""An imported ad read strictly: :func:`parse_ad`'s bounds, no database.

A well-formed ad parses to its prices, promises and a digest over its
content (the digest ignores ``seq``, ``issued_at`` and ``expires_at``, so the
same ad issued again is recognised as a refresh). Every bound a peer could
break is refused by name, never coerced:

* an ad not of the peer (another origin, an ad id outside its namespace);
* a clock out of bounds — issued in the future past the skew, expired, or
  living more than 24 hours;
* a price with more decimal places than the ledger holds, a negative
  price, a zero ``per``, a metric priced twice, a unit that is not text;
* promises with no processing region, or a training use that is not one;
* a ``bounded:<days>`` retention whose days are not ASCII digits 1–3650;
* overrides: one under a platform predicate parses with its definition; an
  override of a metric the ad does not price, or the same metric twice under
  one predicate, is refused; this router's predicate maps only when it is
  the same platform predicate (owner, phase, attributes, bounds, priority).

Run: uv run hyper-test marketplace_irx_import_unit

Measured peak RSS: about 150 MB in the run JSON (imports only).
"""

# hyper-test: unit

import sys
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango.pricing import LEDGER_SCALE  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402
from services.marketplace.federation.imports import (  # noqa: E402
    CLOCK_SKEW,
    AdRefused,
    parse_ad,
    same_predicate,
)
from services.marketplace.models import Predicate, PredicatePhase  # noqa: E402

ORIGIN = "irx:peer.example"
AT = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)


def _ad(**changes: JSONValue) -> dict[str, JSONValue]:
    ad: dict[str, JSONValue] = {
        "irx": "1.0",
        "ad_id": f"{ORIGIN}/ad/abc",
        "origin": ORIGIN,
        "seq": 7,
        "issued_at": AT.isoformat(),
        "expires_at": (AT + timedelta(hours=6)).isoformat(),
        "offer_ref": "o_1",
        "model": {"canonical": "meta/llama"},
        "mode": "realtime",
        "tier": "standard",
        "currency": "USD",
        "prices": [
            {"metric": "tokens_in", "amount": "0.90", "per": "1000000", "unit": "tok"},
            {"metric": "tokens_out", "amount": "1.20", "per": "1000000"},
        ],
        "attributes": {
            "training_use": {"v": "never", "att": "self"},
            "prompt_retention": {"v": "bounded:30", "att": "self"},
            "operator_jurisdiction": {"v": "US", "att": "self"},
            "moderation": {"v": "provider", "att": "self"},
            "processing_regions": {"v": ["us-east"], "att": "self"},
            "certifications": {"v": ["soc2"], "att": {"soc2": "self"}},
            "supported_parameters": {"v": ["tools"]},
            "context_limit": {"v": 131072},
        },
    }
    ad.update(changes)
    return ad


def _price(**changes: JSONValue) -> dict[str, JSONValue]:
    return _ad(prices=[{"metric": "tokens_in", "amount": "1", **changes}])


def _refused(payload: dict[str, JSONValue], *, at: datetime = AT) -> str:
    """The reason ``payload`` is refused, or ``""`` when it parses."""
    try:
        parse_ad(payload, origin=ORIGIN, at=at)
    except AdRefused as exc:
        return exc.reason
    return ""


def main() -> bool:
    print("\n== a well-formed ad ==")
    ad = parse_ad(_ad(), origin=ORIGIN, at=AT)
    again = parse_ad(
        _ad(seq=8, issued_at=(AT + timedelta(hours=1)).isoformat()),
        origin=ORIGIN,
        at=AT + timedelta(hours=1),
    )
    changed = parse_ad(_price(amount="2"), origin=ORIGIN, at=AT)
    check(
        "a well-formed ad parses to its prices and promises",
        [(p.metric, p.amount, p.per, p.unit) for p in ad.prices]
        == [
            ("tokens_in", Decimal("0.90"), Decimal(1_000_000), "tok"),
            ("tokens_out", Decimal("1.20"), Decimal(1_000_000), ""),
        ]
        and ad.promises.regions == ("us-east",)
        and ad.promises.retention_days == 30
        and ad.promises.context_limit == 131072,
        f"{ad}",
    )
    check(
        "the digest ignores seq and the ad's dates (a re-issue is a refresh) "
        "and follows its content",
        ad.digest == again.digest and ad.digest != changed.digest,
    )

    print("\n== not the peer's ==")
    check(
        "another origin's ad, or an ad id outside the origin's namespace, is refused",
        _refused(_ad(origin="irx:other.example")) == "chain"
        and _refused(_ad(ad_id="irx:other.example/ad/abc")) == "bounds",
    )

    print("\n== the clock ==")
    check(
        "issued past the skew in the future, expired, or living over 24 h: refused",
        _refused(_ad(issued_at=(AT + CLOCK_SKEW * 2).isoformat())) == "clock"
        and _refused(_ad(), at=AT + timedelta(hours=7)) == "expiry"
        and _refused(_ad(expires_at=(AT + timedelta(hours=25)).isoformat()))
        == "expiry",
    )

    print("\n== prices ==")
    places = "0." + "0" * LEDGER_SCALE + "1"
    check(
        "a price with more places than the ledger holds, a negative price, a "
        "zero per, a number where a decimal string belongs, a metric priced "
        "twice, a unit that is not text: each refused as a bound",
        _refused(_price(amount=places)) == "bounds"
        and _refused(_price(amount="0." + "0" * (LEDGER_SCALE - 1) + "1")) == ""
        and _refused(_price(amount="-1")) == "bounds"
        and _refused(_price(per="0")) == "bounds"
        and _refused(_price(amount=1)) == "bounds"
        and _refused(_price(unit=7)) == "bounds"
        and _refused(
            _ad(
                prices=[
                    {"metric": "tokens_in", "amount": "1"},
                    {"metric": "tokens_in", "amount": "2"},
                ]
            )
        )
        == "bounds",
    )

    print("\n== promises ==")
    no_region = _ad()
    attributes = dict(no_region["attributes"])
    del attributes["processing_regions"]
    bad_training = _ad()
    trained = dict(bad_training["attributes"])
    trained["training_use"] = {"v": "sometimes"}
    check(
        "promises with no processing region, or a training use that is not "
        "one, or none at all: refused",
        _refused(_ad(attributes=attributes)) == "bounds"
        and _refused(_ad(attributes=trained)) == "bounds"
        and _refused(_ad(attributes={})) == "bounds",
    )
    retentions = []
    for days in ("²", "0", "3651", "99999999999999999999"):
        kept = dict(_ad()["attributes"])
        kept["prompt_retention"] = {"v": f"bounded:{days}", "att": "self"}
        retentions.append(_refused(_ad(attributes=kept)))
    thirty = dict(_ad()["attributes"])
    thirty["prompt_retention"] = {"v": "bounded:30", "att": "self"}
    check(
        "a bounded retention's days are ASCII digits from 1 to 3650: a "
        "superscript digit (isdigit, not int), 0, 3651 and a 20-digit number "
        "are refused bounds, never another exception; 30 parses",
        retentions == ["bounds"] * 4
        and parse_ad(
            _ad(attributes=thirty), origin=ORIGIN, at=AT
        ).promises.retention_days
        == 30,
        f"{retentions}",
    )

    print("\n== overrides ==")
    filtered = {
        "metric": "tokens_out",
        "amount": "0",
        "per": "1000000",
        "predicate": {
            "code": "content-filter",
            "phase": "output",
            "attributes": {"finish_reason": ["content_filter"]},
            "tokens_in_from": None,
            "tokens_in_until": None,
            "priority": 0,
        },
    }
    parsed = parse_ad(_ad(overrides=[filtered]), origin=ORIGIN, at=AT)
    stated = parsed.overrides[0].predicate
    platform = Predicate(
        code="content-filter",
        phase=PredicatePhase.OUTPUT,
        attributes={"finish_reason": ["content_filter"]},
    )
    owned = Predicate(
        code="content-filter",
        phase=PredicatePhase.OUTPUT,
        attributes={"finish_reason": ["content_filter"]},
        owner_provider_id=3,
    )
    other = Predicate(
        code="content-filter",
        phase=PredicatePhase.OUTPUT,
        attributes={"finish_reason": ["length"]},
    )
    check(
        "an override under a platform predicate parses with its definition; "
        "one of an unpriced metric, or twice under one predicate, is refused; "
        "only the same platform predicate maps",
        parsed.overrides[0].amount == 0
        and stated.phase is PredicatePhase.OUTPUT
        and _refused(_ad(overrides=[{**filtered, "metric": "audio_in"}])) == "bounds"
        and _refused(_ad(overrides=[filtered, filtered])) == "bounds"
        and same_predicate(platform, stated)
        and not same_predicate(owned, stated)
        and not same_predicate(other, stated),
        f"{parsed.overrides}",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
