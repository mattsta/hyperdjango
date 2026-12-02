"""One way for a test to ask what the code does under a different setting.

``get_setting`` resolves four sources in order of permanence: a Django setting,
then a ``HYPER_*`` environment variable (and ``.env``), then ``DEFAULTS``, then
the caller's fallback. That ordering is right for a running process and useless
to a test, because the usual test gesture — ``patch.dict(DEFAULTS, ...)`` —
writes to the LOWEST tier. The test runner exports ``HYPER_DEBUG``,
``HYPER_CPU_BUDGET`` and the seed/admin secrets into every
subprocess, so a test patching ``DEFAULTS["DEBUG"]`` changes nothing that
``get_setting`` will ever read: it passes while silently measuring the branch it
meant to leave.

:func:`override_setting` is the primitive that actually answers the question. It
installs the value in a tier above all four for the duration of the block and
restores exactly what it displaced on the way out — the forced entry, the
environment variable (including its absence), and the resolution caches.
"""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass, field

from hyperdjango._native_variant import BUILD_ENV_VAR
from hyperdjango.conf import (
    clear_settings_cache,
    force_setting,
    unforce_setting,
)

# The env spellings this helper can round-trip. Anything else (a list, a dict,
# None) has no unambiguous single-line environment form, so the block removes
# the variable instead of writing a spelling that would parse back into a
# different value than the one under test.
_ENV_SCALARS = (bool, int, float, str)


def _env_spelling(value: object) -> str | None:
    """The ``HYPER_<NAME>`` text for a value, or None if it has no faithful one.

    Booleans are written as ``1``/``0`` because that is what the environment
    loader parses back, and an int must not be written for a bool: ``True``
    spelled as ``True`` and read back through ``int()`` is a different value.
    """
    if isinstance(value, bool):
        return "1" if value else "0"
    if isinstance(value, _ENV_SCALARS):
        return str(value)
    return None


@dataclass(slots=True)
class override_setting:  # noqa: N801 — a context manager used as a verb, like `patch`
    """Make ``get_setting(name)`` answer ``value`` for the duration of a block.

    Wins over a Django setting, over a ``HYPER_*`` environment variable, over
    ``.env``, and over ``DEFAULTS`` — so a test states the value it wants to
    measure and gets it, whatever the process happens to be configured with::

        with override_setting("DEBUG", False):
            assert get_setting("DEBUG") is False

    The environment variable is set to match for the same duration, so code that
    reads ``os.environ`` directly, and any subprocess started inside the block,
    agree with ``get_setting`` instead of contradicting it. A value with no
    faithful environment spelling (a list, a dict, None) removes the variable for
    the duration rather than inventing one. Either way the variable is restored
    exactly as it was found — including being absent — when the block exits.

    Nests: two blocks on the same name unwind in the order they were entered.
    It is a process-wide override, not a per-thread one, so it belongs around a
    test rather than inside concurrent work.
    """

    name: str
    value: object
    _previous_forced: object = field(default=None, init=False, repr=False)
    # None means the variable was not set when the block was entered; an
    # environment variable is always a string when it is present, so None is
    # unambiguous as "absent" and needs no separate sentinel.
    _previous_env: str | None = field(default=None, init=False, repr=False)
    _env_key: str = field(default="", init=False, repr=False)

    def __enter__(self) -> override_setting:
        self._env_key = f"HYPER_{self.name}"
        # env-boundary: not a config read — this is the variable's own value, saved so __exit__ can put back exactly what was displaced.
        self._previous_env = os.environ.get(self._env_key)
        self._previous_forced = force_setting(self.name, self.value)
        spelling = _env_spelling(self.value)
        if spelling is None:
            # env-boundary: removing a contradicting variable for the duration of the block, not reading configuration from it.
            os.environ.pop(self._env_key, None)
        else:
            os.environ[self._env_key] = spelling
        # The env tier is cached; changing the variable without dropping the
        # cache would leave readers of that tier on the old value.
        clear_settings_cache()
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        unforce_setting(self.name, self._previous_forced)
        if self._previous_env is None:
            # env-boundary: restoring the absence this block found, not reading configuration.
            os.environ.pop(self._env_key, None)
        else:
            os.environ[self._env_key] = self._previous_env
        clear_settings_cache()


def without_hyper_settings(environ: Mapping[str, str]) -> dict[str, str]:
    """``environ`` with every ``HYPER_*`` setting override removed, for a
    child process that must see the settings' defaults.

    ``HYPER_NATIVE_BUILD`` is kept: it names which compiled extension the
    process loads (``hyperdjango._native_variant``), not a setting, and a child
    that loses it loads the production build -- which a ReleaseSafe- or
    Debug-only checkout (CI's safety rungs) does not have, so the child died
    with "the native extension is not built" instead of answering the test.
    """
    return {
        key: value
        for key, value in environ.items()
        if not key.startswith("HYPER_") or key == BUILD_ENV_VAR
    }


def native_build_env() -> dict[str, str]:
    """The native build selector of this process, for a child given a minimal
    environment (``PATH`` and ``HOME`` only): empty when it is not set."""
    # env-boundary: the build selector is read by the native finder at import,
    # never through get_setting; the child must see the same value.
    selected = os.environ.get(BUILD_ENV_VAR)
    return {BUILD_ENV_VAR: selected} if selected is not None else {}
