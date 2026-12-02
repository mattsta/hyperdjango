"""Flash messages in a session: a key the store merges, never overwrites.

A session is written back WHOLE after the response. Two requests carrying one
session each read it, change it and write their copy, so the second write
discards what the first one did to the key both touched. For most keys that is
last-writer-wins on a value one person set; for the flash-message list it lost
messages outright — a redirect's "saved" notice vanished when an htmx poll
finished after it, and a page's spent messages came back when a request that
never looked at them finished last.

So the list under :data:`FLASH_KEY` belongs to the store. A request records
what it did — the messages it added and the ids of the ones it spent — in a
:class:`FlashChange`, and the store applies that to the messages it holds, in
one atomic step, beside the whole-session write of every other key. A
whole-session write never replaces the list.

How a store holds them is its own. The database store
(``hyperdjango.auth.db_sessions``) keeps each pending message as a row of
``hyper_session_flash`` — its id, level and text as columns, ordered, the
session's foreign key cascading — and applies a change row by row: inserts
the added, deletes the spent and the oldest past the bound. Its ``data``
column is the application's session data alone. The in-memory store keeps
the list in the session it holds and applies the change with
:func:`merge_flash` under its lock. Either way the session a request reads
carries the pending messages under :data:`FLASH_KEY`, oldest first, as
:data:`FlashMessage` dicts (``id``, ``level``, ``text``), and the API callers
use (``hyperdjango.messages``) is one.

This module sits beneath both of its users. ``hyperdjango.messages`` adds and
spends messages through :class:`FlashSession`; the session layer
(``hyperdjango.auth.sessions``) builds ``request.session`` as a subclass of it
that also guards the keys only a sign-in may write, and its stores merge a
:class:`FlashChange` with :func:`merge_flash`. Holding the shared piece here is
what lets the flash-message API — and the template context that reads pending
messages — be imported without importing the authorization layer.
"""

from dataclasses import dataclass

from hyperdjango.immortal import pin_class

#: The session key flash messages are held under.
FLASH_KEY = "_messages"

#: Most flash messages a session holds pending. A session that never renders a
#: page (an API client, a loop of redirects) would otherwise grow its list —
#: and the cookie or row carrying it — without end. Past the bound the oldest
#: pending message goes.
FLASH_MAX_PENDING = 50

#: The longest message id a store keeps. ``hyperdjango.messages`` mints 16
#: hex characters; the bound is the column's.
FLASH_ID_MAX_LENGTH = 64

#: One pending message: ``{"id": str, "level": int, "text": str}``.
type FlashMessage = dict[str, int | str]


@dataclass(slots=True)
class FlashChange:
    """What one request did to its session's flash messages.

    ``added`` in the order they were added; ``spent`` the ids of the messages
    a page showed. The store appends, drops the spent, and keeps the newest
    ``FLASH_MAX_PENDING`` — against the list it holds now, not the one this
    request read.
    """

    added: list[FlashMessage]
    spent: list[str]


def merge_flash(
    stored: list[FlashMessage], change: FlashChange | None
) -> list[FlashMessage]:
    """The pending list after ``change``: appended, spent dropped, bounded."""
    if change is None:
        return stored
    spent = frozenset(change.spent)
    # bounded: the stored list holds at most FLASH_MAX_PENDING and ``added``
    # what one request added; the result is cut to FLASH_MAX_PENDING
    merged = [m for m in stored + change.added if m.get("id") not in spent]
    return merged[-FLASH_MAX_PENDING:]


class FlashSession(dict):
    """A session-data dict that records whether it was mutated and what a
    request did to its flash messages.

    ``modified`` tells the session layer the dict must be persisted after the
    response; ``flash`` is the :class:`FlashChange` it hands its store to
    merge. The session layer's ``request.session`` is a subclass that adds the
    guard on the keys only a sign-in may write.
    """

    # Subclasses the builtin ``dict`` (a C type) to intercept every mutation.
    # slots-required: a @dataclass cannot model a ``dict`` subclass.
    __slots__ = ("flash", "modified")

    # Every method below names ``dict`` rather than reaching it through a
    # zero-argument ``super()``: that compiles to a ``__class__`` free
    # variable, so each call would load a closure cell every thread in the
    # process shares. Naming the base is the identical call with no cell.

    def __init__(self, *args, **kwargs):
        # Trusted store data is loaded here; dict.__init__ does NOT route
        # through __setitem__, so a subclass's write guard never refuses what
        # the store itself loaded.
        dict.__init__(self, *args, **kwargs)
        self.modified = False
        # What this request did to the flash messages, for the store to merge;
        # None until a request adds or spends one.
        self.flash = None

    def _flash_change(self) -> FlashChange:
        change = self.flash
        if change is None:
            change = FlashChange(added=[], spent=[])
            self.flash = change
        self.modified = True
        return change

    def add_flash(self, message: FlashMessage) -> None:
        """Queue ``message`` for the next page, here and in the store."""
        self._flash_change().added.append(message)
        pending = dict.get(self, FLASH_KEY) or []
        # A new list, never the loaded one appended in place: the in-memory
        # store hands out the list it holds.
        dict.__setitem__(self, FLASH_KEY, (pending + [message])[-FLASH_MAX_PENDING:])

    def spend_flash(self, ids: list[str]) -> None:
        """Mark the messages with ``ids`` shown, here and in the store."""
        self._flash_change().spent.extend(ids)
        spent = frozenset(ids)
        pending = dict.get(self, FLASH_KEY) or []
        dict.__setitem__(
            self, FLASH_KEY, [m for m in pending if m.get("id") not in spent]
        )


# Type-tested by every flash-message call and the base of the session mapping
# every request carrying a session builds.
pin_class(FlashSession)
