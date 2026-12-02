"""Transit chains and what they promise and cost here — no database.

Three routers' keys made in this process (origin ``O``, transits ``T`` and
``U``) and a resolver over them stand in for the identities:

* **a direct ad** — unwraps to the origin alone (path ``[O]``, the edges it
  may still travel its ``max_hops``);
* **one transit** — ``T``'s hop around ``O``'s ad unwraps to path
  ``[O, T]``, each layer verified with its own router's keys; the
  import owes ``T``'s markup on the origin's price exactly, and across two
  transits the owed price is folded hop by hop at the ledger's scale;
* **refused by name** — this router on the path (``loop``); more edges than
  ``max_hops`` or a hop widening its limit (``hop_limit``); a hop ending after
  what it wraps (``expiry_extended``); a ``peer_only`` ad through a transit
  (``route_leak``); a hop signed by another router than the one it names
  (``chain``); an origin layer signed by the transit (``signature``);
* **the lattice** — a hop may weaken training use and retention, add
  regions and drop certifications; strengthening any is
  ``attribute_upgrade``; a claim a hop touched loses its attestation, the
  rest keep theirs only as far as the peer's tier allows (bilateral: up to
  ``third_party``; community: ``self``) and only until their stated lapse.

Run: uv run hyper-test marketplace_irx_chain_unit

Measured peak RSS: about 150 MB in the run JSON (imports only).
"""

# hyper-test: unit

import asyncio
import sys
from collections.abc import Mapping
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from hyperdjango.canonical import jcs  # noqa: E402
from hyperdjango.jws import Ed25519Key, SigningKeyring  # noqa: E402
from hyperdjango.pricing import quantize_for_ledger  # noqa: E402
from hyperdjango.testkit import check, finish, run_main  # noqa: E402
from hyperdjango.types import JSONValue  # noqa: E402
from services.marketplace.federation.chain import (  # noqa: E402
    Chain,
    ChainRefused,
    Hop,
    unwrap,
)
from services.marketplace.federation.export import AD_TYPE, HOP_TYPE  # noqa: E402
from services.marketplace.federation.imports import (  # noqa: E402
    AdRefused,
    effective_promises,
    parse_ad,
    path_owed,
)
from services.marketplace.models import Attestation, PeerTier  # noqa: E402

AT = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
O, T, U, US = "irx:origin.example", "irx:transit.example", "irx:u.example", "irx:us"
LAPSE = AT + timedelta(days=30)


def _ring(kid: str) -> SigningKeyring:
    key = Ed25519Key.generate(kid, AT - timedelta(days=1), AT + timedelta(days=30))
    return SigningKeyring((key,), kid)


RINGS = {O: _ring("o1"), T: _ring("t1"), U: _ring("u1")}


async def keys_for(router_id: str) -> Mapping[str, Ed25519Key]:
    ring = RINGS.get(router_id)
    return {} if ring is None else {k.kid: k.public_only() for k in ring.keys}


def _ad(**changes: JSONValue) -> dict[str, JSONValue]:
    ad: dict[str, JSONValue] = {
        "irx": "1.0",
        "ad_id": f"{O}/ad/abc",
        "origin": O,
        "seq": 7,
        "issued_at": AT.isoformat(),
        "expires_at": (AT + timedelta(hours=6)).isoformat(),
        "offer_ref": "o_1",
        "model": {"canonical": "meta/llama"},
        "mode": "realtime",
        "tier": "standard",
        "currency": "USD",
        "prices": [{"metric": "tokens_in", "amount": "0.90", "per": "1000000"}],
        "attributes": {
            "training_use": {
                "v": "never",
                "att": "third_party",
                "evidence": "https://audits.example/o",
                "until": LAPSE.isoformat(),
            },
            "prompt_retention": {
                "v": "bounded:30",
                "att": "third_party",
                "evidence": "https://audits.example/o",
                "until": LAPSE.isoformat(),
            },
            "operator_jurisdiction": {"v": "US", "att": "self"},
            "moderation": {"v": "provider", "att": "self"},
            "processing_regions": {"v": ["us-east"], "att": "self"},
            "certifications": {
                "v": ["iso27001", "soc2"],
                "att": {"iso27001": "self", "soc2": "third_party"},
                "evidence": {"soc2": "https://audits.example/soc2"},
                "until": LAPSE.isoformat(),
            },
            "supported_parameters": {"v": ["tools"]},
        },
        "max_hops": 2,
        "export_scope": "anyone",
    }
    ad.update(changes)
    return ad


def _signed_ad(signer: str = O, **changes: JSONValue) -> str:
    return RINGS[signer].sign(jcs(_ad(**changes)), at=AT, headers={"typ": AD_TYPE})


def _hop(inner: str, *, signer: str = T, **changes: JSONValue) -> str:
    hop: dict[str, JSONValue] = {
        "router": T,
        "received_from": O,
        "seq": 3,
        "issued_at": AT.isoformat(),
        "expires_at": (AT + timedelta(hours=5)).isoformat(),
        "markup_bps": 300,
        "attributes_downgrade": {},
        "max_hops_remaining": 1,
        "offer_ref": "o_5",
    }
    hop.update(changes)
    envelope = {"irx": "1.0", "hop": hop, "inner": inner}
    return RINGS[signer].sign(jcs(envelope), at=AT, headers={"typ": HOP_TYPE})


def _run(token: str, *, sender: str, ours: str = US) -> Chain | str:
    """The chain, or the reason it is refused."""
    try:
        return asyncio.run(
            unwrap(token, sender=sender, keys_for=keys_for, at=AT, ours=ours)
        )
    except ChainRefused as exc:
        return exc.reason


def _promised(hops: tuple[Hop, ...], tier: PeerTier) -> object:
    ad = parse_ad(_ad(), origin=O, at=AT)
    try:
        return effective_promises(ad.promises, hops, tier, AT)
    except AdRefused as exc:
        return exc.reason


def _hop_of(**downgrade: JSONValue) -> Hop:
    return Hop(
        router=T,
        received_from=O,
        seq=3,
        issued_at=AT,
        expires_at=AT + timedelta(hours=5),
        markup_bps=300,
        downgrade=downgrade,
        max_hops_remaining=1,
    )


def main() -> bool:
    print("\n== a direct ad ==")
    direct = _run(_signed_ad(), sender=O)
    check(
        "a direct ad unwraps to its origin alone: path [O], the edges left its max_hops",
        isinstance(direct, Chain)
        and direct.path == (O,)
        and direct.edges_left == 2
        and not direct.hops,
        f"{direct}",
    )

    print("\n== one transit ==")
    through = _run(_hop(_signed_ad()), sender=T)
    check(
        "a transit's hop around the origin's ad unwraps to path [O, T], each "
        "layer verified with its own router's keys; the price factor is T's "
        "markup exactly",
        isinstance(through, Chain)
        and through.path == (O, T)
        and through.edges_left == 1
        and path_owed(Decimal(1), through.hops) == Decimal("1.03"),
        f"{through}",
    )
    one_bps = replace(through.hops[0], markup_bps=1)
    origin = Decimal("0.123456789012345677")
    once = quantize_for_ledger(origin * Decimal("1.0001"))
    check(
        "across two transits the owed price is folded hop by hop at the "
        "ledger's scale — what the last transit's card bills — not the "
        "product rounded once (they differ by 1e-18 on this price)",
        path_owed(origin, (one_bps, one_bps))
        == quantize_for_ledger(once * Decimal("1.0001"))
        != quantize_for_ledger(origin * Decimal("1.0001") * Decimal("1.0001")),
        f"{path_owed(origin, (one_bps, one_bps))}",
    )

    print("\n== refused by name ==")
    check(
        "this router on the path, or a router twice: loop",
        _run(_hop(_signed_ad()), sender=T, ours=O) == "loop"
        and _run(_hop(_signed_ad()), sender=T, ours=T) == "loop",
    )
    check(
        "more edges than max_hops, a hop widening its limit, or a limit the "
        "path passes: hop_limit",
        _run(_hop(_signed_ad(max_hops=1)), sender=T) == "hop_limit"
        and _run(_hop(_signed_ad(), max_hops_remaining=2), sender=T) == "hop_limit"
        and _run(
            _hop(
                _hop(_signed_ad(max_hops=3), max_hops_remaining=1),
                signer=U,
                router=U,
                received_from=T,
                max_hops_remaining=0,
            ),
            sender=U,
        )
        == "hop_limit",
    )
    check(
        "a hop ending after what it wraps: expiry_extended",
        _run(
            _hop(_signed_ad(), expires_at=(AT + timedelta(hours=7)).isoformat()),
            sender=T,
        )
        == "expiry_extended",
    )
    check(
        "a peer_only ad through a transit: route_leak (a direct one is taken)",
        _run(_hop(_signed_ad(export_scope="peer_only")), sender=T) == "route_leak"
        and isinstance(_run(_signed_ad(export_scope="peer_only"), sender=O), Chain),
    )
    check(
        "a hop naming another router than its signer: chain; an origin layer "
        "signed by the transit: signature",
        _run(_hop(_signed_ad(), router=U), sender=T) == "chain"
        and _run(_hop(_signed_ad(signer=T)), sender=T) == "signature",
    )

    print("\n== the lattice ==")
    bilateral = _promised((), PeerTier.BILATERAL)
    community = _promised((), PeerTier.COMMUNITY)
    check(
        "untouched attested claims keep their level up to the tier's cap "
        "until their stated lapse: bilateral third_party, community none",
        isinstance(bilateral, tuple)
        and dict(bilateral[1].levels)
        == {
            "training_use": Attestation.THIRD_PARTY.value,
            "prompt_retention": Attestation.THIRD_PARTY.value,
            "cert:soc2": Attestation.THIRD_PARTY.value,
        }
        and bilateral[1].until == LAPSE
        and isinstance(community, tuple)
        and not community[1].levels,
        f"{bilateral} {community}",
    )
    weakened = _promised(
        (
            _hop_of(
                training_use="opt_out",
                prompt_retention="bounded:60",
                processing_regions=["eu-west"],
                certifications=["iso27001"],
            ),
        ),
        PeerTier.BILATERAL,
    )
    check(
        "a hop weakens training use and retention, adds a region and drops a "
        "certification; every claim it touched loses its attestation",
        isinstance(weakened, tuple)
        and weakened[0].training_use.value == "opt_out"
        and weakened[0].retention_days == 60
        and weakened[0].regions == ("us-east", "eu-west")
        and weakened[0].certifications == ("iso27001",)
        and not weakened[1].levels,
        f"{weakened}",
    )
    check(
        "a hop strengthening training use, retention or certifications: "
        "attribute_upgrade",
        _promised((_hop_of(prompt_retention="bounded:10"),), PeerTier.BILATERAL)
        == "attribute_upgrade"
        and _promised((_hop_of(prompt_retention="none"),), PeerTier.BILATERAL)
        == "attribute_upgrade"
        and _promised((_hop_of(certifications=["hipaa"]),), PeerTier.BILATERAL)
        == "attribute_upgrade",
    )
    return finish()


if __name__ == "__main__":
    run_main(main)
