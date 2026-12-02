"""Every organization signal is importable from ``hyperdjango.orgs``.

What was wrong. ``api_key_created`` and ``api_key_revoked`` were declared in
``hyperdjango.orgs.signals`` and listed in its ``__all__``, but the package
root exported the other nine signals and not these two. An application wiring
a receiver for key minting or revocation — the audit and alerting hooks a
machine credential most needs — had to reach into the submodule, and one that
wrote ``from hyperdjango.orgs import api_key_revoked`` got an AttributeError
from the package's lazy-export hook.

What the fix is. The package root imports and lists both, so the root's
signal surface is the signals module's.

What this proves: every name in ``hyperdjango.orgs.signals.__all__`` is in
``hyperdjango.orgs.__all__`` and is the SAME ``Signal`` object — a receiver
connected through either import receives what the service sends.

# hyper-test: unit
"""

import hyperdjango.orgs as orgs
import hyperdjango.orgs.signals as org_signals
from hyperdjango.signals import Signal
from hyperdjango.testkit import check, finish, run_main


def main() -> bool:
    print("\n── The package root carries every organization signal ──")
    for name in org_signals.__all__:
        check(f"{name} is in hyperdjango.orgs.__all__", name in orgs.__all__)
        # dynamic-attr: the names under test come from the module's __all__,
        # which is data; reading them back by name is the property checked.
        root = getattr(orgs, name, None)
        # dynamic-attr: the same name read from the declaring module.
        declared = getattr(org_signals, name)
        check(
            f"{name} from the root is the signals module's own Signal",
            isinstance(root, Signal) and root is declared,
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
