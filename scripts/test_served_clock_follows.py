# hyper-test: e2e
"""A served app's wall clock moves with the test's, when the test names it.

Run: uv run hyper-test served_clock_follows

What this is for
----------------
``shifted_wall_clock`` moves the native clock of the process it runs in. An
e2e test also writes through a served app, another process: when the test
opens a row on the moved clock and the server then writes the same row on the
real one, two clocks are in force where one deployment has one, and a ledger
that refuses time going backwards refuses the server's write (the marketplace
e2e files accepted, over HTTP, an issue opened a day ahead in process).
``AppRunner(follows_clock=True)`` gives the child a pipe pair; a
``shifted_wall_clock(runner)`` block applies every move in the child before
the move returns.

What this proves, by outcome
----------------------------
The server reads the real clock until a block moves it; inside a block naming
it, the server reads past the instant the test advanced past, and reads before
it again after a step back; leaving the block puts the server back on the real
clock. A server restarted while moved starts on the moved clock. A runner
started without ``follows_clock`` refuses to be moved, by name. A block that
does not name the server leaves it alone.

Measured peak RSS: ~120 MB (run JSON ``peak_rss_mb``), one native server.
"""

import sys
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner, http_get  # noqa: E402

from hyperdjango.clock import utc_now  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.testkit.clock import shifted_wall_clock  # noqa: E402

PORT = TEST_PORTS["served_clock_follows"]

#: Far enough that no run's own duration can make up the difference.
AHEAD = timedelta(days=30)
BACK = timedelta(days=10)

APP_SOURCE = (
    "from hyperdjango import HyperApp, Response\n"
    "from hyperdjango.clock import utc_now\n"
    "app = HyperApp(title='served-clock-follows')\n"
    "@app.get('/now')\n"
    "async def now(request):\n"
    "    return Response.json({'now': utc_now().isoformat()})\n"
    f"app.run(host='127.0.0.1', port={PORT})\n"
)


def _server_now(runner: AppRunner) -> datetime:
    return datetime.fromisoformat(http_get(runner.url("/now")).field("now", str))


def test_server_follows_the_block() -> None:
    with AppRunner(app_source=APP_SOURCE, port=PORT, follows_clock=True) as runner:
        moment = utc_now() + AHEAD
        check(
            "with no block open the server reads the real clock",
            _server_now(runner) < moment,
        )
        with shifted_wall_clock() as clock:
            clock.advance_past(moment)
            check(
                "a block that does not name the server leaves its clock alone",
                _server_now(runner) < moment,
            )
        with shifted_wall_clock(runner) as clock:
            clock.advance_past(moment)
            ahead = _server_now(runner)
            check(
                "inside a block naming it, the server reads past the instant "
                "the test advanced past",
                ahead > moment,
                f"{ahead} vs {moment}",
            )
            clock.step_back(BACK)
            back = _server_now(runner)
            check(
                "a step back moves the server back too",
                back < moment and back > moment - BACK - BACK,
                f"{back} vs {moment}",
            )
            clock.advance(BACK)
            runner.stop()
            runner.start()
            restarted = _server_now(runner)
            check(
                "a server restarted while moved starts on the moved clock",
                restarted > moment,
                f"{restarted} vs {moment}",
            )
        after = _server_now(runner)
        check(
            "leaving the block puts the server back on the real clock",
            after < moment,
            f"{after} vs {moment}",
        )


def test_unfollowing_runner_refuses() -> None:
    runner = AppRunner(app_source=APP_SOURCE, port=PORT)
    refused = ""
    try:
        runner.follow_clock(0)
    except RuntimeError as exc:
        refused = str(exc)
    check(
        "a runner started without follows_clock refuses to be moved, by name",
        "follows_clock=True" in refused,
        refused or "moved without complaint",
    )


def main() -> bool:
    test_server_follows_the_block()
    test_unfollowing_runner_refuses()
    return finish()


if __name__ == "__main__":
    run_main(main)
