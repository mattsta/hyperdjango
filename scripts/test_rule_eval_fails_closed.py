#!/usr/bin/env python3
"""A permission rule that cannot be evaluated never switches a deny off.

``has_perm_with_rules`` evaluates deny rules first and denies on a match or on
INAPPLICABLE (the rule could not decide), and grants through an allow rule only
on a definite match. Three evaluation failures answered False — "did not
match" — instead: a rule whose type nobody registered, an ``ip_range`` rule
with a malformed CIDR (or an unparseable client address), and a ``custom`` rule
whose module or function cannot be imported. For a DENY rule, "did not match"
means "does not deny", so breaking a deny rule — a typo in a CIDR, a renamed
module, a rule type written by an admin form — turned it off and the request
fell through to the model-level grant.

Each now answers INAPPLICABLE. This proves the three evaluators return it, and
that a user who holds the permission at model level is refused by a deny rule
of each broken kind while an allow rule of each broken kind grants nothing.

# hyper-test: unit
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.auth.permissions import (
    INAPPLICABLE,
    PermissionChecker,
    _eval_custom,
    _eval_ip_range,
)
from hyperdjango.auth.user import CustomRuleConfig, IpRangeConfig
from hyperdjango.testkit import check, finish, run_main


@dataclass(slots=True)
class _User:
    id: int = 7
    pk: int = 7
    is_active: bool = True
    is_superuser: bool = False
    groups: frozenset[str] = frozenset()


@dataclass(slots=True)
class _Request:
    client_ip: str = "10.0.0.5"


BROKEN_RULES: dict[str, dict[str, object]] = {
    "an unregistered rule type": {"rule_type": "no_such_rule", "rule_config": {}},
    "a malformed CIDR": {
        "rule_type": "ip_range",
        "rule_config": IpRangeConfig(ranges=["10.0.0.0/33"]),
    },
    "an unimportable custom rule": {
        "rule_type": "custom",
        "rule_config": CustomRuleConfig(module="no.such.module", function="decide"),
    },
}


def checker_with(rules: list[dict[str, object]]) -> PermissionChecker:
    """A checker whose model-level answer is yes and whose rules are ``rules``."""
    checker = PermissionChecker(None)

    async def has_perm(user, perm, model_name=None):
        return True

    async def load_rules(user, codename, model_name):
        return rules

    # dynamic-attr: replacing two bound methods on this one instance is the
    # seam that isolates the rule evaluation from the database.
    checker.has_perm = has_perm
    checker._load_rules = load_rules
    return checker


async def run_tests() -> None:
    check(
        "a malformed CIDR is INAPPLICABLE",
        _eval_ip_range(_Request(), IpRangeConfig(ranges=["300.1.1.1/8"]))
        is INAPPLICABLE,
    )
    check(
        "an unparseable client address is INAPPLICABLE",
        _eval_ip_range(
            _Request(client_ip="not-an-ip"), IpRangeConfig(ranges=["10.0.0.0/8"])
        )
        is INAPPLICABLE,
    )
    check(
        "a well-formed range still decides",
        _eval_ip_range(_Request(), IpRangeConfig(ranges=["10.0.0.0/8"])) is True,
    )
    check(
        "an unimportable custom rule is INAPPLICABLE",
        await _eval_custom(
            _User(), None, None, CustomRuleConfig(module="no.such.module", function="f")
        )
        is INAPPLICABLE,
    )
    check(
        "a custom rule naming nothing is INAPPLICABLE",
        await _eval_custom(_User(), None, None, CustomRuleConfig()) is INAPPLICABLE,
    )
    unregistered = await PermissionChecker(None)._evaluate_rule(
        _User(), None, None, {"rule_type": "no_such_rule", "rule_config": {}}
    )
    check("an unregistered rule type is INAPPLICABLE", unregistered is INAPPLICABLE)

    for label, rule in BROKEN_RULES.items():
        deny = checker_with([{**rule, "is_deny": True, "priority": 0}])
        check(
            f"a deny rule with {label} still denies",
            await deny.has_perm_with_rules(
                _User(), "change_post", "post", request=_Request()
            )
            is False,
        )
        allow = checker_with([{**rule, "is_deny": False, "priority": 0}])
        check(
            f"an allow rule with {label} grants nothing",
            await allow.has_perm_with_rules(
                _User(), "change_post", "post", request=_Request()
            )
            is False,
        )


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
