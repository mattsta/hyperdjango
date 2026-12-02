"""The operator's controls over the book, as the book reads them.

Two interval ledgers the operator writes
(:mod:`services.marketplace.book_operator`) and every writer of the book
reads here — the one place each question is answered:

* :func:`halt_in_force` — an instrument's book halted
  (:class:`~services.marketplace.models.BookHalt`): no bid opens on it
  (409 ``book_halted``), and the book job's step neither judges nor fills its
  bids until it is resumed;
* :func:`suspension_in_force` — an organization suspended from the book's
  bids or watches (:class:`~services.marketplace.models.BookSuspension`):
  no bid, or no watch, of it opens (403 ``book_suspended``).

Each is read in the writer's transaction, under the lock the operator's
verb takes too (the instrument's for a halt, the organization's bid or
watch lock for a suspension), so a verb that returned has every later
writer see it.
"""

from datetime import datetime

from hyperdjango.database import Database
from hyperdjango.exceptions import HTTPException
from services.marketplace.models import (
    BookHalt,
    BookSuspension,
    BookSuspensionScope,
)


class BookHalted(HTTPException):
    """An instrument's book is halted by the operator (409)."""

    def __init__(self, instrument_id: int) -> None:
        # The base is named rather than reached through super(): see
        # HTTPException. The operator's reason stays on the ledger and the
        # operator's reads: it may name what is under investigation.
        HTTPException.__init__(
            self,
            409,
            f"instrument {instrument_id}'s book is halted by the operator",
            errors={"book_halted": [str(instrument_id)]},
        )


class BookSuspended(HTTPException):
    """An organization is suspended from the book's bids or watches (403)."""

    def __init__(self, org_id: int, scope: BookSuspensionScope, reason: str) -> None:
        HTTPException.__init__(
            self,
            403,
            f"the organization's {scope.value} on the book are suspended by the "
            f"operator: {reason}",
            errors={"book_suspended": [scope.value]},
        )


async def halt_in_force(
    instrument_id: int, at: datetime, db: Database
) -> BookHalt | None:
    """The halt of ``instrument_id``'s book in force at ``at``, or ``None``."""
    return (
        await BookHalt.objects.using(db)
        .filter(instrument_id=instrument_id)
        .current(at)
        .first()
    )


async def suspension_in_force(
    org_id: int, scope: BookSuspensionScope, at: datetime, db: Database
) -> BookSuspension | None:
    """``org_id``'s suspension from the book's ``scope`` in force at ``at``."""
    return (
        await BookSuspension.objects.using(db)
        .filter(org_id=org_id, scope=scope)
        .current(at)
        .first()
    )


async def require_open(instrument_id: int, at: datetime, db: Database) -> None:
    """Refuse (409 ``book_halted``) when ``instrument_id``'s book is halted."""
    if await halt_in_force(instrument_id, at, db) is not None:
        raise BookHalted(instrument_id)


async def require_not_suspended(
    org_id: int, scope: BookSuspensionScope, at: datetime, db: Database
) -> None:
    """Refuse (403 ``book_suspended``) when ``org_id`` is suspended from the
    book's ``scope``."""
    held = await suspension_in_force(org_id, scope, at, db)
    if held is not None:
        raise BookSuspended(org_id, scope, held.set_reason)
