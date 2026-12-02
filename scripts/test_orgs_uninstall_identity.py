# hyper-test: unit
"""Uninstalling the organizations layer removes the layer's own middleware.

``uninstall_organizations`` used to take its middleware back out by reaching
into ``app._middleware._middleware`` and calling ``list.remove`` on it, then
clearing ``app._cached_handler`` by hand. ``list.remove`` matches by ``==``,
and every middleware the layer installs is a plain ``@dataclass`` — so two
instances built from the same engine, resolver and flags compare EQUAL while
being different objects.

That is not a contrived shape. An application that already meters its own HTTP
requests builds ``MeteringMiddleware(engine=..., account_resolver=
resolve_account, ...)`` itself, and ``install_organizations`` does not refuse
it: it installs a second, identically-configured one of its own. On uninstall
the by-equality removal then deleted the APPLICATION's middleware — the first
equal one in the list — and left the layer's own installed and running, still
metering against organization accounts on an application that no longer has an
organizations layer.

``app.remove_middleware`` exists for exactly this and matches by identity,
invalidating the cached handler chain itself. This test installs the collision
and asserts which object survives.

Run: uv run hyper-test orgs_uninstall_identity
"""

import os

from hyperdjango import HyperApp
from hyperdjango.auth.sessions import SessionAuth
from hyperdjango.conf import get_setting
from hyperdjango.metering import MeterEngine, MeteringMiddleware
from hyperdjango.orgs import (
    OrgPolicy,
    install_organizations,
    resolve_account,
    uninstall_organizations,
)
from hyperdjango.testkit import check, finish, run_main

DB_URL = os.environ.get("DATABASE_URL", "postgres://localhost:5432/hyperdjango_test")


def _stack(app) -> list[object]:
    """The application's ordered middleware, read for assertions only."""
    return app._middleware._middleware


def test_uninstall_removes_the_layers_own_equal_middleware() -> None:
    """The layer's instance goes; the application's equal one stays."""
    app = HyperApp(title="orgs-uninstall-identity", database=DB_URL)
    app.use(SessionAuth(secret=get_setting("SESSION_SECRET")))

    engine = MeterEngine(db=app.db)
    # The application's own metering, configured exactly as the layer will
    # configure its own — the collision this test is about.
    own = MeteringMiddleware(
        engine=engine, account_resolver=resolve_account, quota_enforced=False
    )
    app.use(own)

    install_organizations(
        app,
        policy=OrgPolicy(require_org=False),
        meter_engine=engine,
        enforce_quotas=False,
        mount_routes=False,
    )

    installed = [mw for mw in _stack(app) if isinstance(mw, MeteringMiddleware)]
    check("the layer installed a second metering middleware", len(installed) == 2)
    if len(installed) != 2:
        return
    layer_own = installed[1]
    check("which is a different object", layer_own is not own)
    check("and compares equal to the application's", layer_own == own)

    check("uninstall reports the installation", uninstall_organizations(app) is True)

    remaining = _stack(app)
    check(
        "the application's own metering middleware is still installed",
        any(mw is own for mw in remaining),
        f"remaining: {[type(mw).__name__ for mw in remaining]}",
    )
    check(
        "and the layer's own is gone",
        not any(mw is layer_own for mw in remaining),
    )
    check(
        "nothing else of the layer's survived",
        [type(mw).__name__ for mw in remaining]
        == ["SessionAuth", "MeteringMiddleware"],
        str([type(mw).__name__ for mw in remaining]),
    )
    check(
        "and the cached handler chain was invalidated",
        app._cached_handler is None,
    )


def main() -> bool:
    print("\n── uninstall removes by identity ──")
    test_uninstall_removes_the_layers_own_equal_middleware()
    return finish()


if __name__ == "__main__":
    run_main(main)
