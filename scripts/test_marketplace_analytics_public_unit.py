"""The public leaderboard's rules, without a database
(services.marketplace.analytics_public, the anonymous disclosure rule in
services.marketplace.policy, list_components in price_metrics).

# hyper-test: unit

Proves:
  - k-anonymity publishes a cell only with at least k distinct customer
    organizations AND at least the minimum requests — either alone is not
    enough, and the boundary is inclusive; k may not exceed the saturated
    organization set (the setting's bound);
  - the anonymous viewer sees an offer with no rules or deny rules only,
    never one with an allow rule (sold to named customers);
  - a card's list prices become the blend's components per million: the
    first priced code of each component, tokens_out before the content
    tokens, an every-token input price as the uncached price; the 3:1 list
    blend is (3 · input + output) / 4;
  - the providers page's slug is read off its ``/providers`` tail (a slug
    holding "/"), anything else is a 404;
  - a models-page cursor decodes to its slug (what keys the cache); text
    that is no cursor, a tampered one, another listing's or an oversized
    one is refused (400), never page one; a cached answer's max-age is the
    rest of its minute.

Peak RSS: about 200 MB (the service's modules imported).
"""

import base64
import sys
from datetime import UTC, datetime
from fractions import Fraction
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

from hyperdjango.conf import SETTING_DEFINITIONS  # noqa: E402
from hyperdjango.keyset import CursorRefused, encode_cursor  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.marketplace.analytics_disclosure import PUBLIC_K, KAnonymity  # noqa: E402
from services.marketplace.analytics_public import (  # noqa: E402
    models_cursor_after,
    providers_slug,
    seconds_left_in_minute,
)
from services.marketplace.market import MarketNotFound  # noqa: E402
from services.marketplace.models import (  # noqa: E402
    ORGS_SATURATE,
    AccessEffect,
    PredicatePhase,
)
from services.marketplace.policy import (  # noqa: E402
    CompiledPredicate,
    CompiledRule,
    may_disclose_anonymously,
)
from services.marketplace.price_metrics import (  # noqa: E402
    THREE_TO_ONE,
    PriceComponent,
    blended,
    blended_list,
    list_components,
)
from services.marketplace.rollups import Measures  # noqa: E402


def k_anonymity() -> None:
    print("\n── k-anonymity ──")
    k = KAnonymity(k=5, min_requests=100)
    check(
        "5 organizations and 100 requests publish (inclusive)",
        k.publishes(Measures(orgs=[1, 2, 3, 4, 5], requests=100)),
    )
    check(
        "4 organizations do not, whatever the requests",
        not k.publishes(Measures(orgs=[1, 2, 3, 4], requests=10_000)),
    )
    check(
        "99 requests do not, whatever the organizations",
        not k.publishes(Measures(orgs=list(range(20)), requests=99)),
    )
    definition = SETTING_DEFINITIONS.get(PUBLIC_K)
    check(
        f"k is bounded by the saturated organization set ({ORGS_SATURATE})",
        definition is not None and definition.max_value == ORGS_SATURATE,
    )
    check(
        "the disclosure names both thresholds",
        "at least 5 distinct customer organizations and 100 requests" in k.disclosure(),
    )


def _rule(effect: AccessEffect) -> CompiledRule:
    """A rule naming customer 7 (allow: only 7 may see it; deny: 7 may not)."""
    predicate = CompiledPredicate(
        id=1,
        code="customers",
        phase=PredicatePhase.INPUT,
        owner_provider_id=None,
        listing_id=None,
        model_id=None,
        mode_id=None,
        tier_id=None,
        window_id=None,
        window=None,
        tokens_in_from=None,
        tokens_in_until=None,
        attributes=(),
        customer_allow=frozenset({7}) if effect is AccessEffect.ALLOW else frozenset(),
        customer_deny=frozenset({7}) if effect is AccessEffect.DENY else frozenset(),
        priority=0,
        specificity=1,
    )
    return CompiledRule(effect, predicate)


def disclosure() -> None:
    print("\n── the anonymous viewer ──")
    check("an offer with no rules is shown", may_disclose_anonymously([]))
    check(
        "an offer with deny rules only is shown (the viewer is no customer)",
        may_disclose_anonymously([_rule(AccessEffect.DENY)]),
    )
    check(
        "an offer with an allow rule is never shown",
        not may_disclose_anonymously(
            [_rule(AccessEffect.DENY), _rule(AccessEffect.ALLOW)]
        ),
    )


def components() -> None:
    print("\n── a card's components ──")
    per_token = {
        "uncached_tokens_in": Fraction(55, 100_000_000),
        "cached_tokens_in": Fraction(14, 100_000_000),
        "content_tokens_out": Fraction(219, 100_000_000),
        "reasoning_tokens": Fraction(219, 100_000_000),
    }
    got = list_components(per_token)
    check(
        "the first priced code of each component, per million",
        got
        == {
            PriceComponent.UNCACHED_INPUT: Fraction(55, 100),
            PriceComponent.CACHE_READ: Fraction(14, 100),
            PriceComponent.OUTPUT: Fraction(219, 100),
        },
        f"{got}",
    )
    check(
        "the 3:1 list blend is (3 x 0.55 + 2.19) / 4 = 0.96",
        blended_list(got, THREE_TO_ONE) == Fraction(96, 100),
    )
    check(
        "... the same as an empty cell's blend falling back to the card",
        blended(Measures(), THREE_TO_ONE, got).price == blended_list(got, THREE_TO_ONE),
    )
    check(
        "a weighted component the card does not price leaves no list blend",
        blended_list({PriceComponent.OUTPUT: Fraction(2)}, THREE_TO_ONE) is None,
    )
    both = list_components(
        {"tokens_in": Fraction(1, 1_000_000), "tokens_out": Fraction(2, 1_000_000)}
    )
    check(
        "an every-token input price is the uncached price; tokens_out wins",
        both
        == {
            PriceComponent.UNCACHED_INPUT: Fraction(1),
            PriceComponent.OUTPUT: Fraction(2),
        },
        f"{both}",
    )


def slugs() -> None:
    print("\n── the providers page's path ──")
    check(
        "a slug holding '/' is read off the /providers tail",
        providers_slug("meta-llama/llama-3.1-70b/providers")
        == "meta-llama/llama-3.1-70b",
    )
    for rest in ("meta-llama/llama-3.1-70b", "/providers", "x" * 201 + "/providers"):
        try:
            providers_slug(rest)
            refused = False
        except MarketNotFound:
            refused = True
        check(f"{rest[:40]!r} names no page (404)", refused)


def _refused_cursor(raw: str) -> str:
    """The refusal's reason (``""`` when the cursor was read)."""
    try:
        models_cursor_after(raw)
    except CursorRefused as exc:
        return exc.reason.value
    return ""


def serving() -> None:
    print("\n── cursors and caching ──")
    minted = encode_cursor("next", ("meta-llama/llama-3.1-70b",), "public.models")
    check(
        "a minted models cursor decodes to the slug it names (the cache key)",
        models_cursor_after(minted) == "meta-llama/llama-3.1-70b",
    )
    check("no cursor is the first page", models_cursor_after("") == "")
    other = encode_cursor("next", ("x",), "analytics.usage:1")
    frame = base64.urlsafe_b64decode(minted).decode()
    tampered = base64.urlsafe_b64encode(
        frame.replace("next:", "prev:", 1).encode()
    ).decode()
    for raw, what, reason in (
        ("garbage", "text that is no cursor", "malformed"),
        (tampered, "a tampered cursor", "signature"),
        (other, "another listing's cursor", "signature"),
        ("A" * 5000, "a cursor past its bound", "too_long"),
    ):
        check(
            f"{what} is refused as {reason} (400), never page one or a cache key",
            _refused_cursor(raw) == reason,
        )
    at = datetime(2026, 9, 27, 14, 37, 12, 500_000, tzinfo=UTC)
    check(
        "an answer is kept by a shared cache no longer than the rest of its "
        "minute (47 s at 14:37:12.5; 0 at the minute's last instant)",
        seconds_left_in_minute(at) == 47
        and seconds_left_in_minute(at.replace(second=59, microsecond=999_999)) == 0
        and seconds_left_in_minute(at.replace(second=0, microsecond=0)) == 60,
    )


def main() -> bool:
    k_anonymity()
    disclosure()
    components()
    slugs()
    serving()
    return finish()


if __name__ == "__main__":
    run_main(main)
