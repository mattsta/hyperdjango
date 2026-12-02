"""One worker process of a process fleet (``[worker] isolation = "processes"``).

``hyper jobs worker --isolation processes`` starts one of these per
worker (:class:`hyperdjango.jobs.fleet.ProcessFleet`)::

    python -m hyperdjango.jobs.fleet_member --channel-fd N

It runs exactly what a thread fleet's worker runs: a
:class:`~hyperdjango.jobs.fleet.Fleet` of one, on its own pool, with the
fleet's stop signals (SIGTERM and SIGINT: finish the current job, claim
nothing more). Everything it runs with arrives on its channel ``N`` -- one
end of a socket pair whose other end the supervisor holds -- as a
:class:`~hyperdjango.jobs.fleet.MemberSpec`, never on the command line,
which every account on the host can read and which would carry the database
password.

The channel is also how each side learns the other is gone. The supervisor
sees end-of-file when this process exits, however it exits; this process
sees end-of-file when the supervisor exits, and stops after its current
job, so a worker never polls on for a fleet nobody supervises (a supervisor
killed with SIGKILL would otherwise leave every worker running, reparented
to init).
"""

from __future__ import annotations

import os
import socket
import sys
from collections.abc import Callable

from hyperdjango.digits import ascii_digits
from hyperdjango.logging import logger
from hyperdjango.threadstart import platform_thread

from .fleet import Fleet, MemberSpecError, receive_member_spec

#: The exit status of a worker process handed no usable spec: a startup
#: precondition, as the command's own refusals are.
EXIT_NO_SPEC = 2


def _channel_fd(argv: list[str]) -> int | None:
    """The ``--channel-fd`` value, or None when it is missing or not a
    descriptor number."""
    if len(argv) != 2 or argv[0] != "--channel-fd" or not ascii_digits(argv[1]):
        return None
    return int(argv[1])


def _watch_supervisor(
    channel: socket.socket, fleet: Fleet, index: int
) -> Callable[[], None]:
    """The thread target that stops this worker when the supervisor goes.

    The supervisor never writes after the spec, so the read returns only at
    end-of-file: its exit. That wait is unbounded on purpose -- it lasts
    exactly as long as the supervisor does -- and on a daemon thread, so it
    never holds this process's own exit."""

    def watch() -> None:
        try:
            while channel.recv(4096):
                pass
        except OSError:
            pass  # a reset is the supervisor gone too
        if not fleet.stopping:
            logger.warning(
                "[worker {}] the fleet process that started this worker is "
                "gone; stopping after the current job",
                index,
            )
            fleet.request_stop()

    return watch


def main(argv: list[str]) -> int:
    """Run the worker this process was started for; its exit status."""
    fd = _channel_fd(argv)
    if fd is None:
        logger.error(
            "usage: python -m hyperdjango.jobs.fleet_member --channel-fd N "
            "(started by `hyper jobs worker --isolation processes`, never "
            "by hand); got {!r}",
            argv,
        )
        return EXIT_NO_SPEC
    channel = socket.socket(fileno=fd)
    # Job code that starts processes of its own must not hand them the
    # channel: one that outlived this process would hide its exit.
    os.set_inheritable(fd, False)
    try:
        spec = receive_member_spec(channel)
    except (MemberSpecError, OSError) as e:
        logger.error(
            "worker process {}: no usable spec on its channel: {}", os.getpid(), e
        )
        return EXIT_NO_SPEC
    # The supervisor's import path, --sys-path entries included: the job modules
    # resolve here exactly as they would have in a thread of the supervisor.
    sys.path[:] = spec.sys_path
    fleet = spec.fleet()
    platform_thread(
        _watch_supervisor(channel, fleet, spec.index),
        name=f"jobs-worker-{spec.index}-supervisor",
        daemon=True,
    ).start()
    outcome = fleet.run()
    if outcome.abandoned_job_threads:
        # As the thread fleet's command does: the interpreter's exit would
        # join a timed-out synchronous job's thread forever.
        logger.warning(
            "[worker {}] {} job thread(s) from timed-out synchronous jobs are "
            "still running; exiting without waiting for them",
            spec.index,
            outcome.abandoned_job_threads,
        )
        logger.complete()
        os._exit(outcome.exit_code)
    return outcome.exit_code


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
