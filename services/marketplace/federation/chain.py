"""An ad's provenance: the origin's signed ad inside each transit's hop.

A router re-exporting an ad it imported never edits it: it wraps the token
it received in a hop of its own (``typ: irx-hop+jws``), signed by it::

    {"irx": "1.0",
     "hop": {"router", "received_from", "seq", "issued_at", "expires_at",
             "markup_bps", "attributes_downgrade", "max_hops_remaining",
             "offer_ref"},
     "inner": "<the token it received>"}

:func:`unwrap` reads a token from the outside in: the outermost layer is
verified with the sender's keys, each hop names the router whose layer it
wraps (``received_from``) and that layer is verified with THAT router's keys
— the origin's ad with the origin's, fetched from its own identity, never
from a transit (BGPsec's model applied to catalog routes). What it returns
states the path (origin first, the sender last) and every hop, and refuses
by name what a chain may not say:

* ``loop`` — this router, or any router twice, on the path;
* ``hop_limit`` — more edges than the origin's ``max_hops`` allows, or a hop
  widening what the hop before it left (each hop's ``max_hops_remaining``
  is at most the previous one's less one), or fewer edges left at a hop
  than the path still travels after it;
* ``expiry_extended`` — a hop ending after the layer it wraps;
* ``route_leak`` — an ad its origin marked ``peer_only`` arriving through a
  transit (the scope travels signed, so a leak is caught downstream);
* ``chain`` — a hop signed by a router other than the one the layer outside
  names, an ad whose origin is not the router the innermost hop names;
* ``signature`` / ``bounds`` — a layer that does not verify, or breaks a
  size, count or type bound.

What each hop's downgrade does to the promises (they may only weaken) is the
import's to judge (:mod:`.imports`): this module keeps a downgrade as the
hop stated it.

An edge is one router handing the ad to the next: an ad the origin exports
to a consumer travels one edge; through one transit, two. The origin's
``max_hops`` is the most edges its ad may travel; a hop states how many more
it may travel from it.
"""

from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.jws import Ed25519Key, JwsRefused, strict_json, verify
from hyperdjango.types import JSONValue
from services.marketplace.federation.export import AD_TYPE, HOP_TYPE
from services.marketplace.federation.protocol import SEQ_LIMIT
from services.marketplace.models import IRX_MAX_HOPS, ExportScope

MAX_EDGES = IRX_MAX_HOPS
"""The most edges any ad travels here — the largest ``max_hops`` an export
policy may state."""

CHAIN_MAX_BYTES = 64 * 1024
"""The largest token a chain may be (each hop wraps the one before)."""

AD_MAX_BYTES = 16 * 1024
"""The largest origin ad payload a router takes."""

ROUTER_MAX = 255
DOWNGRADE_MAX_KEYS = 8


class ChainRefused(ValueError):
    """A chain that may not be taken — ``reason`` names why (module
    docstring)."""

    def __init__(self, reason: str, detail: str) -> None:
        super().__init__(f"{reason}: {detail}")
        self.reason = reason


KeysFor = Callable[[str], Awaitable[Mapping[str, Ed25519Key]]]
"""A router id's verifying keys by kid (the peer's recorded ones, or a remote
router's fetched from its own identity)."""


@dataclass(frozen=True, slots=True)
class Hop:
    """One transit's layer, as it signed it."""

    router: str
    received_from: str
    seq: int
    issued_at: datetime
    expires_at: datetime
    markup_bps: int
    downgrade: Mapping[str, JSONValue]
    max_hops_remaining: int
    offer_ref: str = ""
    """The transit's own offer of the ad (what a request forwarded to it
    pins)."""


@dataclass(frozen=True, slots=True)
class Chain:
    """A verified token: the origin's ad and the hops around it, origin
    outward (``hops[0]`` the first transit)."""

    ad: dict[str, JSONValue]
    hops: tuple[Hop, ...]
    signers: tuple[tuple[str, str], ...] = ()
    """Every layer's ``(router, kid)``, outermost (the sender's) first — a
    key any of them later revokes withdraws what it signed."""

    @property
    def sender_kid(self) -> str:
        """The key the sender signed its (outermost) layer with."""
        return self.signers[0][1] if self.signers else ""

    @property
    def origin(self) -> str:
        return str(self.ad["origin"])

    @property
    def path(self) -> tuple[str, ...]:
        """The routers the ad passed, origin first, the sender last."""
        return (self.origin, *(h.router for h in self.hops))

    @property
    def edges_left(self) -> int:
        """How many more edges the ad may travel from its sender."""
        if self.hops:
            return self.hops[-1].max_hops_remaining
        return _whole(self.ad.get("max_hops"), "max_hops", MAX_EDGES)

    @property
    def offer_ref(self) -> str:
        """The sender's offer of the ad: the last hop's, or the origin's."""
        if self.hops:
            return self.hops[-1].offer_ref
        return offer_ref(self.ad.get("offer_ref"))

    @property
    def scope(self) -> ExportScope:
        return ExportScope(str(self.ad.get("export_scope")))


def _text(value: JSONValue, what: str, limit: int = ROUTER_MAX) -> str:
    if not isinstance(value, str) or not 0 < len(value) <= limit:
        raise ChainRefused("bounds", f"{what}: text of 1 to {limit} characters")
    if not value.isprintable():
        raise ChainRefused("bounds", f"{what}: printable text")
    return value


def _whole(value: JSONValue, what: str, most: int) -> int:
    if not isinstance(value, int) or isinstance(value, bool) or not 0 <= value <= most:
        raise ChainRefused("bounds", f"{what}: a whole number 0 to {most}")
    return value


def _instant(value: JSONValue, what: str) -> datetime:
    if not isinstance(value, str) or len(value) > 40:
        raise ChainRefused("bounds", f"{what}: an ISO 8601 instant")
    try:
        found = datetime.fromisoformat(value)
    except ValueError:
        raise ChainRefused("bounds", f"{what}: an ISO 8601 instant") from None
    if found.tzinfo is None:
        raise ChainRefused("bounds", f"{what}: an instant with its offset")
    return found


def offer_ref(value: JSONValue) -> str:
    """An ``offer_ref`` as a router states it: ``o_`` and the offer's
    number."""
    if (
        not isinstance(value, str)
        or not value.startswith("o_")
        or not value[2:].isascii()
        or not value[2:].isdigit()
        or not 0 < len(value) <= 24
    ):
        raise ChainRefused("bounds", "offer_ref: o_ and a number")
    return value


def _hop(doc: dict[str, JSONValue]) -> tuple[Hop, str]:
    """A hop layer's hop and the token it wraps, bounds checked."""
    hop = doc.get("hop")
    inner = doc.get("inner")
    if doc.get("irx") != "1.0" or not isinstance(hop, dict):
        raise ChainRefused("bounds", "a hop layer states irx 1.0 and its hop")
    if not isinstance(inner, str) or not 0 < len(inner) <= CHAIN_MAX_BYTES:
        raise ChainRefused("bounds", "a hop wraps a token")
    downgrade = hop.get("attributes_downgrade", {})
    if not isinstance(downgrade, dict) or len(downgrade) > DOWNGRADE_MAX_KEYS:
        raise ChainRefused("bounds", "attributes_downgrade: a small object")
    seq = hop.get("seq")
    if not isinstance(seq, int) or isinstance(seq, bool) or not 0 < seq < SEQ_LIMIT:
        raise ChainRefused("bounds", "hop seq: a positive whole number")
    return (
        Hop(
            router=_text(hop.get("router"), "hop router"),
            received_from=_text(hop.get("received_from"), "received_from"),
            seq=seq,
            issued_at=_instant(hop.get("issued_at"), "hop issued_at"),
            expires_at=_instant(hop.get("expires_at"), "hop expires_at"),
            markup_bps=_whole(hop.get("markup_bps", 0), "markup_bps", 10_000),
            downgrade=downgrade,
            max_hops_remaining=_whole(
                hop.get("max_hops_remaining"), "max_hops_remaining", MAX_EDGES
            ),
            offer_ref=offer_ref(hop.get("offer_ref")),
        ),
        inner,
    )


async def unwrap(
    token: str, *, sender: str, keys_for: KeysFor, at: datetime, ours: str
) -> Chain:
    """``token`` as ``sender`` sent it, verified layer by layer and checked
    (module docstring) — or :class:`ChainRefused`."""
    if len(token) > CHAIN_MAX_BYTES:
        raise ChainRefused("bounds", f"a token of at most {CHAIN_MAX_BYTES} bytes")
    layers: list[Hop] = []
    signer = sender
    current = token
    signers: list[tuple[str, str]] = []
    for _ in range(MAX_EDGES + 1):
        keys = await keys_for(signer)
        try:
            verified = verify(current, keys.get, at=at)
            doc = strict_json(verified.payload, "layer")
        except JwsRefused as exc:
            raise ChainRefused("signature", f"{signer}: {exc}") from None
        if not isinstance(doc, dict):
            raise ChainRefused("bounds", "a layer is an object")
        signers.append((signer, verified.kid))
        typ = verified.header.get("typ")
        if typ == AD_TYPE:
            if len(verified.payload) > AD_MAX_BYTES:
                raise ChainRefused("bounds", f"an ad of at most {AD_MAX_BYTES} bytes")
            if doc.get("origin") != signer:
                raise ChainRefused("chain", f"the ad's origin is not {signer}")
            return _checked(
                Chain(doc, tuple(reversed(layers)), tuple(signers)), at, ours
            )
        if typ != HOP_TYPE:
            raise ChainRefused("bounds", "a layer is an irx ad or an irx hop")
        hop, current = _hop(doc)
        if hop.router != signer:
            raise ChainRefused("chain", f"a hop of {hop.router} signed by {signer}")
        layers.append(hop)
        signer = hop.received_from
    raise ChainRefused("hop_limit", f"more than {MAX_EDGES} layers")


def _checked(chain: Chain, at: datetime, ours: str) -> Chain:
    path = chain.path
    chain.offer_ref  # noqa: B018 — refused here, with the chain, when malformed
    if ours in path or len(set(path)) != len(path):
        raise ChainRefused("loop", "this router, or a router twice, on the path")
    try:
        scope = chain.scope
    except ValueError:
        raise ChainRefused("bounds", "export_scope: not one") from None
    if chain.hops and scope is ExportScope.PEER_ONLY:
        raise ChainRefused("route_leak", "a peer_only ad arrived through a transit")
    left = _whole(chain.ad.get("max_hops"), "max_hops", MAX_EDGES)
    if len(path) > left:
        raise ChainRefused("hop_limit", f"{len(path)} edges past max_hops {left}")
    inner_end = _instant(chain.ad.get("expires_at"), "expires_at")
    for index, hop in enumerate(chain.hops, start=1):
        if hop.max_hops_remaining > left - 1:
            raise ChainRefused("hop_limit", f"{hop.router} widened the hop limit")
        if len(path) - index > hop.max_hops_remaining:
            raise ChainRefused("hop_limit", f"past {hop.router}'s hop limit")
        if hop.expires_at > inner_end:
            raise ChainRefused("expiry_extended", f"{hop.router} extended the expiry")
        left = hop.max_hops_remaining
        inner_end = hop.expires_at
    if inner_end <= at:
        raise ChainRefused("expiry", "the chain's end passed")
    return chain
