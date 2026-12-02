"""Zone data a test pins, so its answer does not depend on the host's tzdata.

``ZoneInfo(key)`` reads the first file named ``key`` along ``zoneinfo.TZPATH``
(the host's system zone directory) and falls back to the ``tzdata`` package
only for keys the host lacks. So a test that exercises one edition's rules --
Morocco's permanent-DST footer, which IANA dropped in 2026c -- passes on a
host still carrying that edition and fails on one that has updated (CI's
Ubuntu had; the developer's macOS had not).

:func:`pin_zone_directory` makes ``directory`` the only system path: keys it
holds are read from it, every other key from the ``tzdata`` package the
lockfile pins. Process-wide (zoneinfo's search path is), so it is for a test
process, called before the first zone is read.
"""

import zoneinfo
from pathlib import Path
from zoneinfo import ZoneInfo


def pin_zone_directory(directory: Path) -> None:
    """Read zones from ``directory`` first, then the ``tzdata`` package."""
    if not directory.is_dir():
        raise FileNotFoundError(f"zone directory {directory} does not exist")
    zoneinfo.reset_tzpath(to=[str(directory.resolve())])
    ZoneInfo.clear_cache()


__all__ = ["pin_zone_directory"]
