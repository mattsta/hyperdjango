"""HyperPager's own alerting rules name only series that exist, as declared.

``services/hyperpager/alerts/hyperpager.rules.yml`` is what an operator loads
into Prometheus so a broken HyperPager still reaches somebody (plan row H8).
The checks are the shared rule-file gate (``scripts/_alert_rules.py``): the
file is rule-group YAML, every alert but the watchdog names an OPERATIONS.md
anchor, and every series and label it names is registered in the code
(``hyperdjango`` and ``services/hyperpager``).

Peak RSS: under 80 MB.

Run: uv run hyper-test hyperpager_alert_rules
"""

# hyper-test: unit

from __future__ import annotations

from _alert_rules import ROOT, check_rule_file

from hyperdjango.testkit import finish, run_main

RULES = ROOT / "services" / "hyperpager" / "alerts" / "hyperpager.rules.yml"
OPERATIONS = ROOT / "services" / "hyperpager" / "OPERATIONS.md"
SOURCES = (ROOT / "hyperdjango", ROOT / "services" / "hyperpager")


def main() -> bool:
    check_rule_file(
        RULES, OPERATIONS, SOURCES, unlinked=frozenset({"HyperPagerWatchdog"})
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
