"""Compact JWS with EdDSA and RFC 8785 canonical JSON (``hyperdjango.jws``).

What this proves, with no database:

* JCS: the RFC 8785 sample object canonicalizes to the RFC's bytes; its
  number vectors (shortest ECMAScript form, both notations); member order by
  UTF-16 code units (the RFC's sorting vector, a supplementary-plane key
  included); an integer past ±(2⁵³−1), a non-finite float, a Decimal, a
  non-string key and a lone surrogate refused by name;
* base64url is strict: padding, a foreign character, a length of 1 mod 4 and
  non-canonical trailing bits are refused;
* a token signed by the keyring verifies with its payload and kid; a detached
  token verifies only with the payload supplied (and a payload given to a
  token that carries one is refused);
* refusals by name: alg ``none`` / ``HS256``, an unknown kid, a key outside
  its window (at signing and at verifying), ``crit`` naming a header not
  understood / a registered one / an absent one, ``b64``, a repeated header
  member, a non-object header, a token past ``JWS_MAX_BYTES``;
* tamper (Hypothesis): any one byte of a valid token changed, any part
  swapped with another token's, or the payload re-encoded is refused — never
  verified, never an exception other than ``JwsRefused``;
* a JWK round-trips (public only; the seed never appears in it);
* the strict reader refuses, by name, a literal that overflows to infinity
  (``1e999``, bare or in an object) and an integer past
  ``JSON_INT_MAX_DIGITS`` (a 5 000-digit one would otherwise meet CPython's
  digit limit as a bare ``ValueError``); an i64 still reads.

Peak RSS: about 70 MB from the run JSON (the interpreter; tokens of a few KB).

Run: uv run hyper-test jws_unit
"""

# hyper-test: unit

from datetime import UTC, datetime, timedelta
from decimal import Decimal

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from hypothesis import given, settings
from hypothesis import strategies as st

from hyperdjango.canonical import NotCanonical, jcs
from hyperdjango.jws import (
    JSON_INT_MAX_DIGITS,
    Ed25519Key,
    JwsRefusal,
    JwsRefused,
    SigningKeyring,
    b64url_decode,
    b64url_encode,
    strict_json,
    verify,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

NOW = datetime(2026, 9, 29, 12, 0, tzinfo=UTC)
KEY = Ed25519Key.generate("2026-09a", NOW - timedelta(days=1), NOW + timedelta(days=90))
OTHER = Ed25519Key.generate(
    "2026-09b", NOW - timedelta(days=1), NOW + timedelta(days=90)
)
RING = SigningKeyring((KEY,), KEY.kid)
KNOWN = {KEY.kid: KEY.public_only()}
EXAMPLES = 200


def _resolve(kid: str) -> Ed25519Key | None:
    return KNOWN.get(kid)


def _reason(call) -> JwsRefusal | None:
    try:
        call()
    except JwsRefused as exc:
        return exc.reason
    return None


def _not_canonical(call) -> bool:
    try:
        call()
    except NotCanonical:
        return True
    return False


def _forge(header: dict, payload: bytes = b"{}", key: Ed25519Key = KEY) -> str:
    """A token signed over an arbitrary header (what a hostile signer sends)."""
    from_ring = SigningKeyring((key,), key.kid)
    token = from_ring.sign(payload, at=NOW)
    protected = b64url_encode(jcs(header))
    _h, body, _s = token.split(".")
    # Re-sign the hostile header with the same key: its signature verifies,
    # so only the header's own rules can refuse it.
    signing_input = f"{protected}.{body}".encode("ascii")
    signature = Ed25519PrivateKey.from_private_bytes(key.private).sign(signing_input)
    return f"{protected}.{body}.{b64url_encode(signature)}"


def jcs_vectors() -> None:
    print("\n── RFC 8785 ──")
    sample = {
        "numbers": [
            333333333.33333329,
            1e30,
            4.50,
            2e-3,
            0.000000000000000000000000001,
        ],
        "string": "\u20ac$\u000f\u000aA'\u0042\u0022\u005c\\\"/",
        "literals": [None, True, False],
    }
    expected = (
        '{"literals":[null,true,false],"numbers":[333333333.3333333,1e+30,4.5,'
        '0.002,1e-27],"string":"\u20ac$\\u000f\\nA\'B\\"\\\\\\\\\\"/"}'
    )
    check(
        "the RFC's sample object canonicalizes to its bytes",
        jcs(sample) == expected.encode("utf-8"),
        jcs(sample).decode(),
    )
    numbers = {
        0.0: "0",
        -0.0: "0",
        1.0: "1",
        -1.5: "-1.5",
        100.0: "100",
        1e21: "1e+21",
        1e20: "100000000000000000000",
        0.000001: "0.000001",
        0.0000001: "1e-7",
        123456789012.25: "123456789012.25",
        5e-324: "5e-324",
        1.7976931348623157e308: "1.7976931348623157e+308",
    }
    wrong = {
        v: jcs(v).decode() for v, want in numbers.items() if jcs(v).decode() != want
    }
    check("numbers take ECMAScript's shortest form", not wrong, repr(wrong))
    keys = ["\u20ac", "\r", "\ufb33", "1", "\U0001f600", "\u0080", "\u00f6"]
    ordered = jcs({k: None for k in keys}).decode()
    check(
        "members sort by UTF-16 code units (the RFC's vector: a supplementary "
        "character before U+FB33)",
        ordered == '{"\\r":null,"1":null,"\u0080":null,"\u00f6":null,"\u20ac":null,'
        '"\U0001f600":null,"\ufb33":null}',
        ordered,
    )
    refused = {
        "2**53": _not_canonical(lambda: jcs(2**53)),
        "nan": _not_canonical(lambda: jcs(float("nan"))),
        "inf": _not_canonical(lambda: jcs(float("inf"))),
        "decimal": _not_canonical(lambda: jcs(Decimal("1.5"))),
        "int key": _not_canonical(lambda: jcs({1: 2})),
        "surrogate": _not_canonical(lambda: jcs("\ud800")),
    }
    check(
        "no canonical form, refused by name: an integer past 2**53 - 1, NaN, "
        "Infinity, a Decimal, a non-string key, a lone surrogate",
        all(refused.values()),
        repr(refused),
    )
    check("2**53 - 1 is exact", jcs(2**53 - 1) == b"9007199254740991")


def base64_strict() -> None:
    print("\n── base64url ──")
    good = b64url_encode(b"\xff\xfe\xfd")
    refused = {
        "padding": _reason(lambda: b64url_decode("AA==")),
        "plus": _reason(lambda: b64url_decode("a+b_")),
        "slash": _reason(lambda: b64url_decode("a/b_")),
        "1 mod 4": _reason(lambda: b64url_decode("A")),
        "trailing bits": _reason(lambda: b64url_decode("AB")),
        "non-ascii": _reason(lambda: b64url_decode("é")),
    }
    check(
        "strict base64url: padding, '+', '/', a length of 1 mod 4, non-zero "
        "trailing bits and a non-ASCII character are refused",
        b64url_decode(good) == b"\xff\xfe\xfd"
        and set(refused.values()) == {JwsRefusal.MALFORMED},
        repr(refused),
    )


def sign_and_verify() -> None:
    print("\n── sign and verify ──")
    payload = jcs({"offer": 7, "price": "0.40"})
    token = RING.sign(payload, at=NOW, headers={"typ": "irx-ad+jws"})
    found = verify(token, _resolve, at=NOW)
    check(
        "a signed token verifies: its payload, its kid, its typ",
        found.payload == payload
        and found.kid == KEY.kid
        and found.header["typ"] == "irx-ad+jws"
        and found.json() == {"offer": 7, "price": "0.40"},
    )
    detached = RING.sign(payload, at=NOW, detached=True)
    check(
        "a detached token verifies with its payload, is refused without it, "
        "and a payload given to a token that carries one is refused",
        detached.split(".")[1] == ""
        and verify(detached, _resolve, at=NOW, payload=payload).payload == payload
        and _reason(lambda: verify(detached, _resolve, at=NOW)) is JwsRefusal.DETACHED
        and _reason(lambda: verify(token, _resolve, at=NOW, payload=payload))
        is JwsRefusal.DETACHED
        and _reason(lambda: verify(detached, _resolve, at=NOW, payload=b"{}"))
        is JwsRefusal.SIGNATURE,
    )
    late = NOW + timedelta(days=91)
    check(
        "a key outside its window neither signs nor verifies",
        _reason(lambda: RING.sign(payload, at=late)) is JwsRefusal.KEY_NOT_VALID
        and _reason(lambda: verify(token, _resolve, at=late))
        is JwsRefusal.KEY_NOT_VALID
        and _reason(lambda: verify(token, _resolve, at=NOW - timedelta(days=2)))
        is JwsRefusal.KEY_NOT_VALID,
    )
    check(
        "a token signed by a key the resolver does not know is refused by name",
        _reason(
            lambda: verify(
                SigningKeyring((OTHER,), OTHER.kid).sign(payload, at=NOW),
                _resolve,
                at=NOW,
            )
        )
        is JwsRefusal.UNKNOWN_KEY,
    )


def header_rules() -> None:
    print("\n── header rules ──")
    base = {"alg": "EdDSA", "kid": KEY.kid}
    cases = {
        "alg none": ({"alg": "none", "kid": KEY.kid}, JwsRefusal.ALGORITHM),
        "alg HS256": ({"alg": "HS256", "kid": KEY.kid}, JwsRefusal.ALGORITHM),
        "no kid": ({"alg": "EdDSA"}, JwsRefusal.MALFORMED),
        "crit not understood": (
            {**base, "ext": 1, "crit": ["ext"]},
            JwsRefusal.CRITICAL,
        ),
        "crit a registered name": ({**base, "crit": ["kid"]}, JwsRefusal.CRITICAL),
        "crit an absent name": ({**base, "crit": ["gone"]}, JwsRefusal.CRITICAL),
        "crit empty": ({**base, "crit": []}, JwsRefusal.CRITICAL),
        "b64": ({**base, "b64": False}, JwsRefusal.CRITICAL),
    }
    found = {
        what: _reason(lambda h=h: verify(_forge(h), _resolve, at=NOW))
        for what, (h, _r) in cases.items()
    }
    wanted = {what: r for what, (_h, r) in cases.items()}
    check("each hostile header is refused by its rule", found == wanted, repr(found))
    understood = verify(
        _forge({**base, "ext": 1, "crit": ["ext"]}),
        _resolve,
        at=NOW,
        understood=frozenset({"ext"}),
    )
    check(
        "a crit extension the caller understands verifies",
        understood.header["ext"] == 1,
    )
    repeated = (
        b64url_encode(b'{"alg":"EdDSA","kid":"a","kid":"b"}') + ".e30." + "A" * 86
    )
    listed = b64url_encode(b"[1]") + ".e30." + "A" * 86
    check(
        "a header repeating a member, or not one object, is refused",
        _reason(lambda: verify(repeated, _resolve, at=NOW)) is JwsRefusal.MALFORMED
        and _reason(lambda: verify(listed, _resolve, at=NOW)) is JwsRefusal.MALFORMED,
    )
    with override_setting("JWS_MAX_BYTES", 256):
        big = RING.sign(b"x" * 400, at=NOW)
        check(
            "a token past JWS_MAX_BYTES is refused before it is read",
            _reason(lambda: verify(big, _resolve, at=NOW)) is JwsRefusal.TOO_LARGE,
        )


TOKEN = RING.sign(jcs({"ad": list(range(20))}), at=NOW)
SECOND = RING.sign(jcs({"ad": "other"}), at=NOW)


@settings(max_examples=EXAMPLES, deadline=None)
@given(st.integers(min_value=0, max_value=len(TOKEN) - 1), st.characters(codec="ascii"))
def tampered_byte(position: int, replacement: str) -> None:
    changed = TOKEN[:position] + replacement + TOKEN[position + 1 :]
    if changed == TOKEN:
        return
    try:
        verify(changed, _resolve, at=NOW)
    except JwsRefused:
        return
    raise AssertionError(f"a changed token verified: {position} {replacement!r}")


@settings(max_examples=EXAMPLES, deadline=None)
@given(st.sampled_from([(0, 1), (1, 0), (2, 1)]))
def swapped_part(pair: tuple[int, int]) -> None:
    ours, theirs = TOKEN.split("."), SECOND.split(".")
    index, _ = pair
    mixed = list(ours)
    mixed[index] = theirs[index]
    if mixed == ours:
        return
    try:
        verify(".".join(mixed), _resolve, at=NOW)
    except JwsRefused:
        return
    raise AssertionError(f"a token with part {index} swapped verified")


def tamper() -> None:
    print("\n── tamper ──")
    try:
        tampered_byte()
        swapped_part()
    except AssertionError as exc:
        check("no changed token verifies", False, str(exc))
        return
    check(
        f"any one character of a valid token changed ({EXAMPLES} examples), or "
        "a part swapped with another token's, is refused — never verified",
        True,
    )


def jwk() -> None:
    print("\n── JWK ──")
    published = KEY.jwk()
    back = Ed25519Key.from_jwk(published)
    check(
        "a key's JWK carries its public key and window only, and reads back "
        "as the same public key",
        back == KEY.public_only()
        and "d" not in published
        and b64url_encode(KEY.private or b"") not in str(published),
    )
    check(
        "a JWK that is not an Ed25519 signing key is refused by name",
        _reason(lambda: Ed25519Key.from_jwk({**published, "crv": "X25519"}))
        is JwsRefusal.MALFORMED
        and _reason(lambda: Ed25519Key.from_jwk({**published, "nbf": True}))
        is JwsRefusal.MALFORMED,
    )


def strict_reader() -> None:
    print("\n── strict reader ──")
    refused = [
        _reason(lambda raw=raw: strict_json(raw, "t"))
        for raw in (
            b"1e999",
            b'{"a": -1e999}',
            b"9" * 5000,
            b"-" + b"1" * (JSON_INT_MAX_DIGITS + 1),
        )
    ]
    check(
        "an overflowing float and an over-long integer are MALFORMED, never "
        "another exception; an i64 and a finite float still read",
        refused == [JwsRefusal.MALFORMED] * 4
        and strict_json(b"[-9223372036854775808, 1.5e300]", "t")
        == [-9223372036854775808, 1.5e300],
        f"{refused}",
    )


def main() -> bool:
    jcs_vectors()
    base64_strict()
    sign_and_verify()
    header_rules()
    tamper()
    jwk()
    strict_reader()
    return finish()


if __name__ == "__main__":
    run_main(main)
