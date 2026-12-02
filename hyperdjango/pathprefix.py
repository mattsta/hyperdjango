"""Request-path prefixes that match on a segment boundary.

A configured prefix names a route subtree. Matched as a raw string prefix,
``"/admin"`` would also match ``/administrator`` and ``/admin-backdoor`` —
routes nobody configured, opened (or exempted, or left uncached) by an entry
that reads correctly in the configuration. A prefix here matches the path it
spells and everything BELOW it: ``"/admin"`` and ``"/admin/"`` both match
``/admin/users``; ``"/admin"`` also matches ``/admin`` itself; neither matches
``/administrator``.

Used wherever the platform decides something from a list of path prefixes the
application wrote (CSRF exemptions, the response cache's exclusions, the
organization policy's exempt routes). Glob patterns (``/api/*`` in rate-limit
rules, ``/old*`` redirects) are a different grammar: a ``*`` says "anything",
on purpose.
"""

from collections.abc import Iterable
from dataclasses import dataclass


def under_prefix(path: str, prefix: str) -> bool:
    """Whether ``path`` is ``prefix`` or lies below it, on a segment boundary —
    the one-prefix form of :meth:`PathPrefixes.matches`."""
    if path == prefix:
        return True
    return path.startswith(prefix if prefix.endswith("/") else prefix + "/")


class PathPrefixError(ValueError):
    """A configured prefix that is not a request path (no leading ``/``)."""


@dataclass(frozen=True, slots=True)
class PathPrefixes:
    """A set of request-path prefixes, each matching on a segment boundary.

    ``exact`` holds the prefixes as written (a path equal to one matches);
    ``anchored`` holds each one ending in ``/`` (a path below it matches). One
    frozenset probe and one tuple ``startswith`` per request, however many
    prefixes there are.
    """

    exact: frozenset[str]
    anchored: tuple[str, ...]

    @classmethod
    def of(cls, prefixes: Iterable[str], *, what: str) -> PathPrefixes:
        """The prefixes in ``prefixes``; refuses one that is not a request
        path, naming ``what`` configured it (a relative entry would never
        match, silently leaving the route it was meant for unmatched)."""
        written = tuple(prefixes)
        for prefix in written:
            if not prefix.startswith("/"):
                raise PathPrefixError(
                    f"{what}: {prefix!r} is not a request-path prefix — it must "
                    f"start with '/'; a relative entry would never match."
                )
        return cls(
            exact=frozenset(written),
            anchored=tuple(
                dict.fromkeys(p if p.endswith("/") else p + "/" for p in written)
            ),
        )

    def matches(self, path: str) -> bool:
        """Whether ``path`` is one of the prefixes or lies below one."""
        return path in self.exact or path.startswith(self.anchored)

    def __bool__(self) -> bool:
        return bool(self.exact)


#: No prefixes: matches nothing.
NO_PREFIXES = PathPrefixes(exact=frozenset(), anchored=())
