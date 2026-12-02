"""Every ``hyper jobs ...`` command, registered by importing this module.

``hyperdjango.commands.PLATFORM_COMMAND_GROUPS`` names this module for the
``jobs`` group, so the job engine's commands are ``hyper`` commands the way
its doctor checks are ``hyper doctor`` checks. Importing each module below
runs its ``@command`` declarations; the group itself (``jobs``, its
``-c/--config`` and ``--database`` options and its missing-schema answer)
is :mod:`hyperdjango.jobs.commandline`.

``hyper jobs`` lists them all.
"""

from __future__ import annotations

from hyperdjango.commands import command, echo

from . import (
    __version__,
    asset_commands,
    bench,
    cli,
    fleet,
    key_commands,
    monitor,
    scheduler,
    servers,
)
from .commandline import GROUP

#: The modules whose ``@command`` declarations this import registers: the
#: operator verbs, the asset verbs, the API keys, the worker fleet, the monitor, the scheduler,
#: the standalone web admin and live-feed servers and the benchmarks.
COMMAND_MODULES = (
    cli,
    asset_commands,
    key_commands,
    fleet,
    monitor,
    scheduler,
    servers,
    bench,
)


@command(name=f"{GROUP} version")
def version() -> None:
    """Print the platform's version (the engine has none of its own)"""
    echo(f"hyperdjango {__version__}")
