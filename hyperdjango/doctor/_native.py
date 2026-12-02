"""Whether this process has the compiled extension — asked once, here.

The doctor is the tool an operator reaches for when the platform will not run,
and the commonest reason it will not run is that the Zig extension is not
built. Every check module reaches the extension one way or another, so
importing the doctor package imported it too, and `hyper doctor --category
build` — the command the build-failure message itself recommends — died with an
ImportError traceback instead of reporting "native extension not built".

So the import is attempted here, once, and its outcome recorded. When it
succeeded the doctor registers every check it has. When it did not, it
registers the one check that can be answered honestly without the extension,
which says what is missing and how to build it.
"""

from collections.abc import Callable
from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class NativeAvailability:
    """Whether ``hyperdjango._hyperdjango_native`` imported, and why not."""

    available: bool
    error: str


try:
    from hyperdjango._hyperdjango_native import _db_close_pool

    NATIVE = NativeAvailability(available=True, error="")
    _close_pool: Callable[[int], None] | None = _db_close_pool
except ImportError as exc:
    NATIVE = NativeAvailability(available=False, error=f"{type(exc).__name__}: {exc}")
    _close_pool = None


def close_pool(handle: int) -> None:
    """Close a diagnostic pool the run opened, if there is a layer to close it.

    A run that opened a pool necessarily has the extension; the guard is what
    lets the runner say so without importing it.
    """
    if _close_pool is not None:
        _close_pool(handle)
