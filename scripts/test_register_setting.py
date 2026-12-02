"""An application setting, once declared, is read from every tier.

What was missing: ``get_setting`` reads ``HYPER_<NAME>`` / ``.env`` / Django
only for names in ``SETTING_DEFINITIONS``, and nothing let an application add
one — so an application's own setting resolved to its ``DEFAULTS`` entry
whatever the operator exported, silently.

What the fix is: ``conf.register_setting(SettingDefinition(...))`` adds the
definition and its default and drops the resolution caches.

What this proves: an environment value exported BEFORE the declaration (and
before the caches were first filled) is read after it, coerced to the declared
type; one outside the declared range is refused and the default used; an
undeclared name ignores the environment; an equal re-declaration is a no-op;
a different one — over an application name or a platform name — raises.

# hyper-test: unit
"""

import os

from hyperdjango.conf import (
    DEFAULTS,
    SETTING_DEFINITIONS,
    SettingDefinition,
    clear_settings_cache,
    get_setting,
    register_setting,
)
from hyperdjango.testkit import check, finish, run_main

NAME = "REGISTER_SETTING_PROBE_BATCH"
OUT_OF_RANGE = "REGISTER_SETTING_PROBE_RANGE"
UNDECLARED = "REGISTER_SETTING_PROBE_UNDECLARED"


def _definition(name: str, default: float = 2.5) -> SettingDefinition:
    return SettingDefinition(
        name=name, type=float, default=default, min_value=0.5, max_value=10.0
    )


def main() -> bool:
    exported = {
        f"HYPER_{NAME}": "7.25",
        f"HYPER_{OUT_OF_RANGE}": "99",
        f"HYPER_{UNDECLARED}": "3",
    }
    os.environ.update(exported)
    try:
        # Fill the caches first, so the declaration has to drop them.
        get_setting("DEBUG")
        DEFAULTS[UNDECLARED] = 1
        check(
            "an undeclared name ignores the environment",
            get_setting(UNDECLARED) == 1,
            repr(get_setting(UNDECLARED)),
        )

        register_setting(_definition(NAME))
        value = get_setting(NAME)
        check(
            "a declared setting reads the environment, coerced to its type",
            value == 7.25 and isinstance(value, float),
            repr(value),
        )
        check(
            "and its default is in DEFAULTS",
            DEFAULTS[NAME] == 2.5 and SETTING_DEFINITIONS[NAME] == _definition(NAME),
        )

        register_setting(_definition(OUT_OF_RANGE))
        check(
            "an environment value outside the declared range gets the default",
            get_setting(OUT_OF_RANGE) == 2.5,
            repr(get_setting(OUT_OF_RANGE)),
        )

        register_setting(_definition(NAME))
        check("an equal re-declaration is a no-op", get_setting(NAME) == 7.25)

        refused: list[str] = []
        for clash in (_definition(NAME, default=3.0), _definition("DEBUG")):
            try:
                register_setting(clash)
            except ValueError as exc:
                refused.append(str(exc))
        check(
            "a different definition under a declared name — application or "
            "platform — raises",
            len(refused) == 2 and all("already declared" in r for r in refused),
            f"{refused}",
        )
        check(
            "and leaves the declared one in place",
            SETTING_DEFINITIONS[NAME] == _definition(NAME)
            and SETTING_DEFINITIONS["DEBUG"].type is bool,
        )
    finally:
        for key in exported:
            os.environ.pop(key, None)
        for name in (NAME, OUT_OF_RANGE, UNDECLARED):
            SETTING_DEFINITIONS.pop(name, None)
            DEFAULTS.pop(name, None)
        clear_settings_cache()
    return finish()


if __name__ == "__main__":
    run_main(main)
