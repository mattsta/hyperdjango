#!/usr/bin/env python3
# hyper-test: unit
"""HyperPager's reference tables are the code's, regenerated.

What was wrong: the README's scope table named 2 of the ``pager.*`` scopes,
its metrics table 7 of the series (one with a label that does not exist),
the configuration keys were scattered over three files with no environment
spelling, and the routing-rule language had one example and no reference.
Each was hand-kept, and each drifted.

What this holds: every region ``scripts/gen_hyperpager_reference.py``
renders -- the scopes (from the application's OpenAPI document), the metrics
(from the registration calls), the configuration (from the site config's
fields and the ``PAGER_*`` settings) and the rule language (from the rule
catalog and grammar) -- is exactly what the generator renders now; and each
covers what it should: every scope a route requires, every
``hyperdjango_pager_*`` series, every configuration field.
Regenerate with ``uv run python scripts/gen_hyperpager_reference.py --write``.

Measured peak RSS: ~400 MB (the HyperPager app imported).
"""

import dataclasses
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from gen_hyperpager_reference import (  # noqa: E402
    README,
    REGIONS,
    REPO_ROOT,
    RULES_DOC,
    render_config,
    render_metrics,
    render_scopes,
    rendered_files,
)

from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from services.hyperpager.config import HyperPagerSiteConfig  # noqa: E402


def test_every_region_is_current() -> None:
    for path, (now, regenerated) in rendered_files().items():
        check(
            f"{path.relative_to(REPO_ROOT)} matches what the code renders",
            now == regenerated,
            "run: uv run python scripts/gen_hyperpager_reference.py --write",
        )


def test_every_region_is_marked() -> None:
    for region in REGIONS:
        text = region.path.read_text(encoding="utf-8")
        check(
            f"{region.name} is marked in {region.path.name}",
            region.begin in text and region.end in text,
        )
    check(
        "the regions live in the README and the rules page",
        {r.path for r in REGIONS} == {README, RULES_DOC},
    )


def test_the_tables_are_whole() -> None:
    scopes = render_scopes()
    for scope in (
        "pager.events.write",
        "pager.services.write",
        "pager.teams.write",
        "pager.incidents.write",
        "pager.rules.write",
    ):
        check(f"the scope table names {scope}", f"`{scope}`" in scopes)
    metrics = render_metrics()
    for series in (
        "hyperdjango_pager_page_messages_total",
        "hyperdjango_pager_unrouted_total",
        "hyperdjango_pager_events_total",
    ):
        check(f"the metrics table names {series}", f"`{series}`" in metrics)
    check(
        "the events series carries its real labels",
        "`hyperdjango_pager_events_total` | counter | `action`, `outcome`" in metrics,
    )
    config = render_config()
    for field in dataclasses.fields(HyperPagerSiteConfig):
        if not field.name.startswith("_"):
            check(
                f"the configuration table names {field.name}",
                f"| `{field.name}` |" in config,
            )
    check(
        "the configuration table names the PAGER_* settings",
        "`PAGER_RUNBOOK_ALLOW_HTTP`" in config and "`PAGER_CHAT_ALLOW_HTTP`" in config,
    )


def main() -> bool:
    test_every_region_is_current()
    test_every_region_is_marked()
    test_the_tables_are_whole()
    return finish()


if __name__ == "__main__":
    run_main(main)
