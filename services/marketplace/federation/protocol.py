"""Numbers the IRX protocol fixes, the same on every router.

A peer's documents are read by each router on its own; a bound one router
applies and another does not is a document one accepts and the other refuses.
Each such number is named here once and read by every reader.
"""

__all__ = ["SEQ_LIMIT"]

#: A federation sequence number — an advertisement's ``seq``, a forwarding
#: hop's ``seq``, a spot ticker's ``tick_seq``, an export feed's cursor — is a
#: positive whole number below this: the protocol's sequence space, a quarter
#: of the BIGINT column it is stored in, so no peer can drive a counter to the
#: column's end.
SEQ_LIMIT = 2**62
