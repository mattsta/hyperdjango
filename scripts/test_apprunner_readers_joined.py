"""AppRunner has finished reading its server's output by the time the server is gone.

AppRunner copies the child server's stdout and stderr into the test process
with two reader threads. They were started and never joined: ``stop()``
returned while a reader could still be printing the server's last lines
(its shutdown log), so ``captured_output`` read right after ``stop()`` could
miss them — and a test that then returned from ``main()`` could finalize its
interpreter while a reader held the stderr buffer's lock mid-print. The
runtime parks such a daemon thread for good, and the final flush of stderr
waited on that lock forever: a full suite saw content_length_hardening print
its results, then hang to the 240 s ceiling with no Python frame to show
(faulthandler is gone by then).

The readers are now joined once the child has exited — in ``stop()`` and in
``wait_exit()`` — so, every round:

* no ``apprunner-stdout`` / ``apprunner-stderr`` thread is still alive;
* ``captured_output`` already holds the server's final shutdown line.

    uv run hyper-test apprunner_readers_joined
"""

# hyper-test: e2e

import signal
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from e2e_helper import TEST_PORTS, AppRunner  # noqa: E402

from hyperdjango.testkit import check, finish, run_main  # noqa: E402

APP = "services._raw_http_fixture:app"
PORT = TEST_PORTS["apprunner_readers"]
LAST_LINE = "Cleanup complete. Exiting."
ROUNDS = 3
EXIT_WAIT_S = 30.0


def _readers_alive() -> list[str]:
    return [
        t.name
        for t in threading.enumerate()
        if t.name in {"apprunner-stdout", "apprunner-stderr"} and t.is_alive()
    ]


def main() -> bool:
    print("\n── stop() ──")
    for n in range(ROUNDS):
        runner = AppRunner(module_app=APP, port=PORT)
        with runner:
            pass
        check(
            f"round {n + 1}: no output reader is alive once stop() returns",
            _readers_alive() == [],
            str(_readers_alive()),
        )
        check(
            f"round {n + 1}: the server's last shutdown line is already captured",
            LAST_LINE in runner.captured_output,
            runner.captured_output[-300:],
        )

    print("\n── wait_exit() after the test signals the server ──")
    runner = AppRunner(module_app=APP, port=PORT)
    with runner:
        runner.send_signal(signal.SIGTERM)
        code = runner.wait_exit(EXIT_WAIT_S)
        check(
            "wait_exit() returns once the readers have ended too",
            code == 0 and _readers_alive() == [],
            f"{code} {_readers_alive()}",
        )
        check(
            "and the server's last shutdown line is captured",
            LAST_LINE in runner.captured_output,
            runner.captured_output[-300:],
        )
    return finish()


if __name__ == "__main__":
    run_main(main)
