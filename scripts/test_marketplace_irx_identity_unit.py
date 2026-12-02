"""A peer router's identity document, verified (``federation.identity``).

With no database: documents are built and signed here the way a router
signs its own (detached JWS by the current key over the RFC 8785 form):

* a well-formed document verifies: its router id, keys, revoked kids,
  endpoints and the kid that signed it;
* refused by name: not JSON, an envelope with another member, a version
  2.x, a router id other than the host it was fetched from, no keys or more
  than MAX_KEYS, a kid listed twice, an endpoint on another host or on
  another scheme than the document was fetched over, a
  signature by a revoked kid, by a key not in the document, over another
  document (a member changed after signing), a key outside its window;
* ``origin_of`` accepts an origin and refuses a path, a query, credentials
  and a non-http scheme.

Peak RSS: about 70 MB from the run JSON (documents of a few KB).

Run: uv run hyper-test marketplace_irx_identity_unit
"""

# hyper-test: unit

from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from hyperdjango.canonical import jcs
from hyperdjango.jws import Ed25519Key, SigningKeyring
from hyperdjango.native import fast_json_dumps
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue
from services.marketplace.federation.identity import (
    MAX_KEYS,
    IdentityRefused,
    origin_of,
    verify_identity,
)

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
HOST = "peer.example.com"
KEY = Ed25519Key.generate("k1", NOW - timedelta(days=1), NOW + timedelta(days=30))
NEXT = Ed25519Key.generate("k2", NOW + timedelta(days=7), NOW + timedelta(days=90))
OLD = Ed25519Key.generate("k0", NOW - timedelta(days=60), NOW + timedelta(days=5))
STRANGER = Ed25519Key.generate("k9", NOW - timedelta(days=1), NOW + timedelta(days=30))


def _document(**changes: JSONValue) -> dict[str, JSONValue]:
    doc: dict[str, JSONValue] = {
        "irx": "1.0",
        "router_id": f"irx:{HOST}",
        "name": "Peer",
        "keys": [KEY.jwk(), NEXT.jwk(), OLD.jwk()],
        "revoked_kids": ["k0"],
        "endpoints": {"feed": f"https://{HOST}/irx/v1/feed"},
        "versions": ["1.0"],
        "contact": "mailto:peering@example.com",
    }
    doc.update(changes)
    return doc


def _signed(
    document: dict[str, JSONValue],
    key: Ed25519Key = KEY,
    signed_over: dict[str, JSONValue] | None = None,
) -> bytes:
    ring = SigningKeyring((key,), key.kid)
    signature = ring.sign(jcs(signed_over or document), at=NOW, detached=True)
    return fast_json_dumps({"document": document, "signature": signature})


def _refused(make: Callable[[], bytes], at: datetime = NOW) -> str:
    try:
        verify_identity(make(), host=HOST, at=at)
    except IdentityRefused as exc:
        return str(exc)
    return ""


def verifies() -> None:
    print("\n── a well-formed document ──")
    found = verify_identity(_signed(_document()), host=HOST, at=NOW)
    check(
        "it verifies: router id bound to the host, three keys (k0 revoked), its "
        "endpoint, signed by k1",
        found.router_id == f"irx:{HOST}"
        and [k.kid for k in found.keys] == ["k1", "k2", "k0"]
        and found.revoked == frozenset({"k0"})
        and found.endpoints == {"feed": f"https://{HOST}/irx/v1/feed"}
        and found.signed_by == "k1",
    )


def refusals() -> None:
    print("\n── refusals ──")
    too_many = [
        Ed25519Key.generate(
            f"m{n}", NOW - timedelta(days=1), NOW + timedelta(days=1)
        ).jwk()
        for n in range(MAX_KEYS + 1)
    ]
    signed = _signed(_document())
    cases: dict[str, tuple[Callable[[], bytes], str]] = {
        "not JSON": (lambda: b"{not json", "not JSON"),
        "another envelope member": (
            lambda: fast_json_dumps(
                {"document": _document(), "signature": "x", "extra": 1}
            ),
            "exactly document and signature",
        ),
        "version 2": (lambda: _signed(_document(irx="2.0")), "is not 1.x"),
        "another router id": (
            lambda: _signed(_document(router_id="irx:evil.example.com")),
            "the host it was fetched from",
        ),
        "no keys": (lambda: _signed(_document(keys=[])), "1 to 16 keys"),
        "too many keys": (lambda: _signed(_document(keys=too_many)), "1 to 16 keys"),
        "a kid twice": (
            lambda: _signed(_document(keys=[KEY.jwk(), KEY.jwk()])),
            "a kid listed twice",
        ),
        "an endpoint in the clear from an https peer": (
            lambda: _signed(
                _document(endpoints={"feed": f"http://{HOST}/irx/v1/feed"})
            ),
            "is http, not https",
        ),
        "an endpoint on another host": (
            lambda: _signed(
                _document(endpoints={"feed": "https://evil.example.com/f"})
            ),
            "is on 'evil.example.com'",
        ),
        "signed by a revoked kid": (
            lambda: _signed(_document(), key=OLD),
            "identity signature",
        ),
        "signed by a key not in the document": (
            lambda: _signed(_document(), key=STRANGER),
            "identity signature",
        ),
        "a member changed after signing": (
            lambda: _signed(_document(name="Changed"), signed_over=_document()),
            "identity signature",
        ),
    }
    found = {what: _refused(make) for what, (make, _) in cases.items()}
    wrong = {
        what: found[what]
        for what, (_make, named) in cases.items()
        if named not in found[what]
    }
    check("each hostile document is refused by its rule", not wrong, repr(wrong))
    late = _refused(lambda: signed, at=NOW + timedelta(days=31))
    check(
        "a document signed by a key past its window is refused",
        "identity signature" in late,
        late,
    )


def origins() -> None:
    print("\n── origins ──")
    refused: list[str] = []
    for url in (
        "https://peer.example.com/path",
        "https://peer.example.com/?q=1",
        "https://user:pw@peer.example.com",
        "ftp://peer.example.com",
        "https://peer.example.com:99999",
    ):
        try:
            origin_of(url)
        except IdentityRefused as exc:
            refused.append(str(exc))
    check(
        "an origin is read (host lower-cased, port kept); a path, a query, "
        "credentials, a non-http scheme and a bad port are refused",
        origin_of("https://Peer.Example.com:8443/")
        == ("https", "peer.example.com:8443")
        and len(refused) == 5,
        repr(refused),
    )


def main() -> bool:
    verifies()
    refusals()
    origins()
    return finish()


if __name__ == "__main__":
    run_main(main)
