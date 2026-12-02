"""Zero-padded numbers on a request path, without a format spec.

An int formatted with a spec — ``f"{n:02d}"``, ``f"{n:06d}"``,
``f"{n:016x}"``, ``format(n, "02d")`` — looks ``__format__`` up on int per
call, and the lookup takes a reference on the one method every thread shares.
Measured alone on the ten-core host at twenty-four threads, each of those three
f-strings read 15-18 % of the machine's control. What this module offers reads
at or above it:

``TWO_DIGITS[n]``       ``"00"`` .. ``"99"``, indexed by the number — a date or
                        time field (day, month, hour, minute, second, ISO week,
                        offset hours and minutes). Pinned. 110 %.
``str(n).zfill(k)``     any width, the same text ``f"{n:0{k}d}"`` writes,
                        negative numbers included (``"-5".zfill(3)`` is
                        ``"-05"``). 117 %.
``n.to_bytes(k).hex()`` ``2k`` lowercase hex digits for ``0 <= n < 2**(8k)``,
                        the text ``f"{n:0{2k}x}"`` writes. 107 %.

``%``-formatting (``"%02d" % n``) scales as well (132 %): it formats the int
directly rather than asking it for ``__format__``.

``scripts/test_two_digit_format_gate.py`` refuses an int format spec in the
modules on the per-request path (the ones ``scripts/test_scaling_registry.py``
requires a workload for) unless the line says why it is not on one.
"""

from hyperdjango.immortal import pin_constants

__all__ = ["TWO_DIGITS"]

TWO_DIGITS: tuple[str, ...] = tuple(str(n).zfill(2) for n in range(100))

pin_constants(globals(), ("TWO_DIGITS",))
