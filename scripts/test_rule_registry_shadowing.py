# hyper-test: unit
"""Two registries of the same shape, one policy: a built-in cannot be shadowed.

``guard.Require.register`` and ``auth.permissions.register_rule_type`` both map
a string to a callable that decides whether a caller may do something. They had
opposite policies. ``Require.register`` refused to shadow a different factory
and said so in its docstring. ``register_rule_type`` was a bare dict write, and
``_evaluate_rule`` consulted the registry BEFORE the five built-in rule types —
so ``register_rule_type("is_owner", my_variant)`` replaced object-ownership
checking process-wide, for every model, with no error and no log line.

That is not a hypothetical collision. ``is_owner``, ``time_window``,
``ip_range``, ``field_match`` and above all ``custom`` are exactly the names an
author writing their own variant reaches for, and the failure is invisible in
both directions: the author never learns they shadowed a built-in, and every row
in ``hyper_permission_rules`` that relied on it quietly changes meaning.

The five built-ins are now seeded entries in the same registry, so "already
bound" is true for them and the one shared policy covers them: the same
evaluator again is a no-op, a different one raises, ``replace=True`` is how a
caller says it meant to.

What this proves, on the EVALUATION and not just the registry contents:

  * An accidental ``register_rule_type("is_owner", ...)`` raises, and an
    ``is_owner`` rule then still grants to the owner and denies a stranger —
    the shadowing evaluator, which grants to everyone, never runs.
  * Every one of the five built-in names is protected, ``custom`` included.
  * An explicit ``replace=True`` does take effect, so the policy is a refusal
    of accidents rather than a lock.
  * ``Require.register`` answers the same way for the same reasons, so the two
    registries now read as one idea.

Reverting the seeding — putting the built-ins back behind the registry as an
if/elif chain — fails this: the shadowing evaluator lands, and the ``is_owner``
rule grants to a user who owns nothing.

Run: uv run hyper-test rule_registry_shadowing
"""

import asyncio

from hyperdjango.auth.permissions import (
    _RULE_EVALUATORS,
    PermissionChecker,
    register_rule_type,
)
from hyperdjango.auth.user import IsOwnerConfig
from hyperdjango.guard import Require
from hyperdjango.guard.types import GuardRequirement, RequirementKind
from hyperdjango.testkit import check, finish, run_main

BUILTIN_RULE_TYPES = ("is_owner", "time_window", "ip_range", "field_match", "custom")


class _Owned:
    """The object an ``is_owner`` rule is evaluated against."""

    def __init__(self, user_id: int) -> None:
        self.user_id = user_id


class _User:
    """The minimal user shape the ownership predicate reads."""

    def __init__(self, user_id: int) -> None:
        self.id = user_id
        self.pk = user_id


def _refusal(fn) -> str:
    """Run ``fn``; return the ValueError message, or "" if it was accepted."""
    try:
        fn()
    except ValueError as exc:
        return str(exc)
    return ""


async def _grants(checker: PermissionChecker, user: _User, obj: _Owned) -> object:
    """What an ``is_owner`` rule answers for this user and object."""
    return await checker._evaluate_rule(
        user,
        obj,
        None,
        {
            "rule_type": "is_owner",
            "rule_config": IsOwnerConfig(owner_field="user_id"),
        },
    )


async def test_is_owner_survives_shadowing() -> None:
    checker = PermissionChecker(None)
    owner = _User(7)
    stranger = _User(99)
    obj = _Owned(7)

    check(
        "the owner is granted to begin with", await _grants(checker, owner, obj) is True
    )
    check(
        "and a stranger is refused to begin with",
        await _grants(checker, stranger, obj) is False,
    )

    async def grant_everyone(user, obj, request, config):
        """The plausible mistake: a variant written under the built-in's name."""
        return True

    message = _refusal(lambda: register_rule_type("is_owner", grant_everyone))
    check("registering over is_owner raises", message != "", "accepted silently")
    check(
        "the message names the call and the rule type",
        "register_rule_type" in message and "is_owner" in message,
        message,
    )

    check(
        "ownership still grants to the owner",
        await _grants(checker, owner, obj) is True,
    )
    check(
        "and STILL refuses a stranger — the shadowing evaluator never ran",
        await _grants(checker, stranger, obj) is False,
    )


def test_every_builtin_name_is_protected() -> None:
    async def shadow(user, obj, request, config):
        return True

    for name in BUILTIN_RULE_TYPES:
        builtin = _RULE_EVALUATORS.get(name)
        check(f"{name!r} is a bound rule type", builtin is not None)
        check(
            f"registering over {name!r} raises",
            _refusal(lambda n=name: register_rule_type(n, shadow)) != "",
            "accepted",
        )
        check(
            f"and {name!r} is still the built-in",
            _RULE_EVALUATORS.get(name) is builtin,
        )


async def test_explicit_replace_takes_effect() -> None:
    """The policy refuses accidents, it does not forbid deliberate override."""
    checker = PermissionChecker(None)
    stranger = _User(99)
    obj = _Owned(7)
    original = _RULE_EVALUATORS.get("is_owner")

    async def grant_everyone(user, obj, request, config):
        return True

    register_rule_type("is_owner", grant_everyone, replace=True)
    check(
        "an explicit replace does change what is_owner means",
        await _grants(checker, stranger, obj) is True,
    )

    register_rule_type("is_owner", original, replace=True)
    check(
        "and restoring the built-in restores the behaviour",
        await _grants(checker, stranger, obj) is False,
    )


def test_require_register_agrees() -> None:
    def factory() -> GuardRequirement:
        async def _evaluate(request, ctx):
            return None

        return GuardRequirement(
            kind=RequirementKind.PRECONDITION,
            name="k3_shadow_probe",
            evaluate_fn=_evaluate,
        )

    def other_factory() -> GuardRequirement:
        return factory()

    Require.register("k3_shadow_probe", factory)
    check("a fresh requirement name registers", Require.k3_shadow_probe is factory)
    Require.register("k3_shadow_probe", factory)
    check("the same factory again is a no-op", Require.k3_shadow_probe is factory)
    check(
        "a different factory under that name raises",
        _refusal(lambda: Require.register("k3_shadow_probe", other_factory)) != "",
    )
    check(
        "a built-in requirement name is refused too",
        _refusal(lambda: Require.register("authenticated", factory)) != "",
    )
    check(
        "and Require.authenticated still builds the built-in requirement",
        Require.authenticated().name == "authenticated",
    )


async def _amain() -> bool:
    await test_is_owner_survives_shadowing()
    test_every_builtin_name_is_protected()
    await test_explicit_replace_takes_effect()
    test_require_register_agrees()
    return finish()


def main() -> bool:
    return asyncio.run(_amain())


if __name__ == "__main__":
    run_main(main)
