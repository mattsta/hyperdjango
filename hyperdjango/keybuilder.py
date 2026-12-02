"""Collision-free construction of composite string keys.

Single authority for building keys that concatenate several components — cache
keys, dedup keys, namespacing — where at least one component may be attacker- or
user-controlled.

The failure this prevents: a naive ``sep.join(parts)`` is NOT injective when a
component can itself contain ``sep``. Two *different* component lists then map to
the *same* string, so distinct requests collide on one key. When the components
carry identity (``user=5``, a tenant id, an auth-token hash), that collision
cross-serves or poisons another principal's cached entry — a real
confidentiality/integrity bug, not just a cache-hit-rate slip. It bit both the
``@cached`` decorator key and the HTTP page-cache key (an unauthenticated
``/p?x=1|user=5`` forged authenticated user 5's ``/p?x=1`` key).

The fix is length-prefixing: each component is emitted as ``len:value``, so a
reader consumes exactly ``len`` characters and any ``sep`` inside a component is
unambiguous data, never a boundary. Length-prefixed encoding is injective by
construction regardless of component content.

Use ``injective_join`` for EVERY new composite key. Do not hand-roll
``"|".join(...)`` over untrusted parts.
"""

from collections.abc import Iterable

from hyperdjango.digits import ascii_digits

__all__ = ["injective_join", "injective_split"]


def injective_join(parts: Iterable[str], sep: str = "|") -> str:
    """Join ``parts`` so distinct component lists never produce the same string.

    Each component is length-prefixed (``f"{len(p)}:{p}"``) before joining with
    ``sep``, making the result injective even when a component contains ``sep``.

    Args:
        parts: string components, in significant order (order is part of the key).
        sep: separator between the length-prefixed components. Its bytes may
            appear freely inside components — the length prefix disambiguates.

    Returns:
        A single string that maps 1:1 to the exact sequence of components.
    """
    return sep.join(f"{len(p)}:{p}" for p in parts)


def injective_split(key: str, sep: str = "|") -> list[str]:
    """Recover the exact components :func:`injective_join` was given.

    The inverse, here rather than at each call site, so a key that is stored
    and read back — an account id, a dedup key kept for a report — has one
    decoder and cannot drift from the encoder. The length prefixes are what
    make this possible at all: a component containing ``sep`` is read by
    length, never by looking for the next separator.

    Args:
        key: a string produced by :func:`injective_join` with the same ``sep``.
        sep: the separator that was used to join.

    Returns:
        The components, in the order they were joined.

    Raises:
        ValueError: ``key`` is not a well-formed length-prefixed join — a
            missing prefix, a non-numeric one, or a length that does not match
            the component that follows it.
    """
    if key == "":
        return []
    parts: list[str] = []
    cursor = 0
    end = len(key)
    while True:
        colon = key.find(":", cursor)
        if colon < 0:
            raise ValueError(f"not a length-prefixed key: {key!r}")
        digits = key[cursor:colon]
        if not ascii_digits(digits):
            raise ValueError(f"not a length-prefixed key: {key!r}")
        start = colon + 1
        stop = start + int(digits)
        if stop > end:
            raise ValueError(f"length prefix runs past the end of {key!r}")
        parts.append(key[start:stop])
        if stop == end:
            return parts
        if not key.startswith(sep, stop):
            raise ValueError(f"expected {sep!r} after a component in {key!r}")
        cursor = stop + len(sep)
