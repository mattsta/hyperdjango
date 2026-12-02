# hyper-test: unit
"""A registered health check is run by a readiness route, or startup refuses.

What was wrong. ``app.add_health_check(name, check)`` registers a check that
only the readiness route of ``app.mount_health()`` runs. An application could
register checks and never mount it — marketplace registered its settlement
scheduler's check beside a hand-written ``/health`` — and boot with checks
nobody would ever run: the service reported healthy with its scheduler
stopped. The launcher's internal ``/_ready`` says only that the process
answers.

What the fix is. ``mount_health`` records its readiness route; startup, after
every hook (a hook may register checks too), raises
``UnservedHealthCheckError`` naming the checks when there are checks and no
readiness route.

What this proves: checks without ``mount_health`` are refused at startup,
naming them; a check a startup hook registers is refused the same way; with
``mount_health`` the application boots and ``/ready`` answers 503 for a
failing check and 200 once it passes; an application with no checks boots
without ``mount_health``.
"""

import asyncio

from hyperdjango import HyperApp
from hyperdjango.app import UnservedHealthCheckError
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main


def _refused(app: HyperApp) -> str | None:
    try:
        asyncio.run(app.startup())
    except UnservedHealthCheckError as exc:
        return str(exc)
    asyncio.run(app.shutdown())
    return None


def test_checks_without_readiness() -> None:
    print("\n── checks with no readiness route ──")
    app = HyperApp(title="unserved")
    app.add_health_check("scheduler", lambda: True)
    message = _refused(app)
    check(
        "startup refuses, naming the check and mount_health",
        message is not None and "scheduler" in message and "mount_health" in message,
        str(message),
    )

    hooked = HyperApp(title="unserved-hook")

    @hooked.on_startup
    def register_late() -> None:
        hooked.add_health_check("late", lambda: True)

    message = _refused(hooked)
    check(
        "a check a startup hook registers is refused the same way",
        message is not None and "late" in message,
        str(message),
    )


def test_checks_with_readiness() -> None:
    print("\n── checks with mount_health ──")
    state = {"healthy": False}
    app = HyperApp(title="served")
    app.add_health_check("scheduler", lambda: state["healthy"])
    app.mount_health()
    check("the application boots", _refused(app) is None)
    client = TestClient(app)
    failing = client.get("/ready")
    check(
        "/ready answers 503 while the check fails",
        failing.status == 503
        and failing.json()["checks"] == {"scheduler": "unhealthy"},
        f"{failing.status} {failing.json()}",
    )
    state["healthy"] = True
    passing = client.get("/ready")
    check(
        "…and 200 once it passes",
        passing.status == 200 and passing.json()["checks"] == {"scheduler": "ok"},
        f"{passing.status} {passing.json()}",
    )


def test_no_checks() -> None:
    print("\n── no checks ──")
    check(
        "an application with no checks boots without mount_health",
        _refused(HyperApp(title="no-checks")) is None,
    )


def main() -> int:
    test_checks_without_readiness()
    test_checks_with_readiness()
    test_no_checks()
    return finish()


if __name__ == "__main__":
    run_main(main)
