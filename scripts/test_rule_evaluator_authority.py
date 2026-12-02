#!/usr/bin/env python3
"""A permission rule's evaluator comes from the application, never from the row.

What was wrong: a ``custom`` rule named its evaluator by ``module`` and
``function`` and the evaluator imported that module — whatever the rules row
said, a row an admin form writes — so writing the rules table was enough to
make the process import any module on its path. An evaluator that RAISED was
not caught: the exception escaped ``has_perm_with_rules``, turning the rule's
verdict into a 500 (and into "no rule applied" at any caller that catches
broadly), and ``add_rule`` stored a ``rule_type`` no evaluator exists for,
which then silently denied everything or granted nothing.

What the fix is: custom evaluators are registered (``register_custom_rule``)
and looked up by the ``module``/``function`` pair, never imported; any
evaluator that raises is INAPPLICABLE — the deny holds, the allow grants
nothing; ``add_rule`` refuses an unregistered rule type by name.

This proves: evaluating a custom rule naming an unregistered function of a
module nobody imported leaves that module unimported and is INAPPLICABLE; a
registered evaluator is called; a deny rule whose evaluator raises (a
registered custom one, and a built-in ``time_window`` with a malformed time)
still denies and an allow rule of either grants nothing, with no exception
reaching the caller; ``add_rule`` refuses an unregistered type.

Measured peak RSS: ~140 MB.

# hyper-test: unit
"""

import asyncio
import sys
from dataclasses import dataclass

from hyperdjango.auth import register_custom_rule
from hyperdjango.auth.permissions import (
    INAPPLICABLE,
    PermissionChecker,
    _eval_custom,
)
from hyperdjango.auth.user import CustomRuleConfig, TimeWindowConfig
from hyperdjango.testkit import check, finish, run_main

#: A stdlib module this process never imports on its own.
UNIMPORTED = "wave"


@dataclass(slots=True)
class _User:
    id: int = 7
    pk: int = 7
    is_active: bool = True
    is_superuser: bool = False
    groups: frozenset[str] = frozenset()


def owner_is_seven(user, obj, request, config) -> bool:
    return user.id == 7


def explodes(user, obj, request, config) -> bool:
    raise ValueError("evaluator bug")


register_custom_rule(owner_is_seven)
register_custom_rule(explodes)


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


def config_for(func) -> CustomRuleConfig:
    return CustomRuleConfig(module=func.__module__, function=func.__qualname__)


async def run_tests() -> None:
    print("\n── custom rules name registered functions ──")
    check("precondition: the module is not imported", UNIMPORTED not in sys.modules)
    verdict = await _eval_custom(
        _User(), None, None, CustomRuleConfig(module=UNIMPORTED, function="open")
    )
    check("an unregistered custom evaluator is INAPPLICABLE", verdict is INAPPLICABLE)
    check("the module a row names is not imported", UNIMPORTED not in sys.modules)
    check(
        "a registered evaluator is called",
        await _eval_custom(_User(), None, None, config_for(owner_is_seven)) is True,
    )

    print("\n── an evaluator that raises has not decided ──")
    raising = {
        "a registered custom evaluator that raises": {
            "rule_type": "custom",
            "rule_config": config_for(explodes),
        },
        "a time window with a malformed time": {
            "rule_type": "time_window",
            "rule_config": TimeWindowConfig(start="nine", end="17:00"),
        },
    }
    for label, rule in raising.items():
        deny = checker_with([{**rule, "is_deny": True, "priority": 0}])
        try:
            denied = await deny.has_perm_with_rules(_User(), "change_post", "post")
            check(f"a deny rule with {label} still denies", denied is False)
        except Exception as exc:
            check(f"a deny rule with {label} still denies", False, repr(exc))
        allow = checker_with([{**rule, "is_deny": False, "priority": 0}])
        try:
            granted = await allow.has_perm_with_rules(_User(), "change_post", "post")
            check(f"an allow rule with {label} grants nothing", granted is False)
        except Exception as exc:
            check(f"an allow rule with {label} grants nothing", False, repr(exc))

    print("\n── add_rule refuses an unregistered type ──")
    try:
        await PermissionChecker(None).add_rule(
            "change_post", "post", "no_such_type", {}
        )
        check("an unregistered rule type is refused", False)
    except ValueError as exc:
        check(
            "an unregistered rule type is refused by name",
            "no_such_type" in str(exc) and "is_owner" in str(exc),
            str(exc),
        )


def main() -> bool:
    asyncio.run(run_tests())
    return finish()


if __name__ == "__main__":
    run_main(main)
