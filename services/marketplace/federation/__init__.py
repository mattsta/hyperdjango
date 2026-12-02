"""Federation between routers — the Inference Route Exchange (IRX).

Routers exchange signed catalog advertisements and forward traffic to each
other; each is a provider to the others. This package holds the router's
own identity (:mod:`.identity`: the ``/.well-known/irx`` document, signed
with the platform's Ed25519 keys, :mod:`hyperdjango.jws`), the peers it
knows (:mod:`.peers`: proposal, identity fetch and verification, key
rotation and revocation, the peering's lifecycle) and the operator's API
(:mod:`.api`). Every outbound call goes through
:mod:`hyperdjango.outbound` (SSRF-pinned, bounded).
"""
