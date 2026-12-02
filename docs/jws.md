# JWS: signatures anyone can verify

`hyperdjango.jws` signs documents with a public-key signature, so a third
party can verify them without sharing anything with the author. A token is
an RFC 7515 compact JWS whose algorithm is always `EdDSA` over Ed25519
(RFC 8037), computed through `cryptography` (OpenSSL).

The platform's other signatures are HMAC ([signing](signing.md)). With HMAC,
anyone who can verify a token can also make one, so only parties that share
the key can check it. Some documents are published by one party and relayed
by another: an advertisement, a usage receipt, a server's own identity. Those
need a signature anyone can check, which is what this module provides.
[IRX](irx.md) signs everything it federates this way.

## Sign and verify

```python
from datetime import timedelta

from hyperdjango.canonical import jcs
from hyperdjango.clock import utc_now
from hyperdjango.jws import Ed25519Key, SigningKeyring, verify

now = utc_now()
key = Ed25519Key.generate("k1", not_before=now, expires=now + timedelta(days=90))
ring = SigningKeyring(keys=(key,), current="k1")

token = ring.sign(
    jcs({"order": 42, "total": "19.90"}), at=now, headers={"typ": "receipt+jws"}
)

published = {k.kid: k.public_only() for k in ring.keys}
verified = verify(token, published.get, at=now)
assert verified.kid == "k1"
assert verified.json() == {"order": 42, "total": "19.90"}
```

A token is `<header>.<payload>.<signature>`. Each part is base64url with no
padding. The header is a JSON object that names `alg` (always `EdDSA`, the
constant `hyperdjango.jws.ALG`) and `kid`, the id of the key that signed it.

**Sign canonical JSON.** A relay may re-serialize a payload, and the
signature must still verify afterwards. So sign the bytes of
`hyperdjango.canonical.jcs`, which is RFC 8785 canonical JSON:

- object members sorted, no whitespace, numbers in their shortest form;
- an integer beyond ±(2⁵³−1), a non-finite float or a `Decimal` is refused
  with `hyperdjango.canonical.NotCanonical`, not rounded. Send money as a
  decimal string.

### `SigningKeyring.sign`

`SigningKeyring(keys, current)` holds one purpose's keys. The `current` key
signs, and every key in the ring can be resolved by `kid`. The constructor
raises `ValueError` if a `kid` appears twice, or if `current` is not one of
the keys or has no private seed.

`SigningKeyring.sign(payload, *, at, headers=None, crit=(), detached=False)`
returns a compact token:

| Argument | Meaning |
|---|---|
| `payload` | The bytes to sign. |
| `at` | An aware instant. If the current key is not valid then, signing raises `JwsRefused` (`KEY_NOT_VALID`): rotate the key. |
| `headers` | Extra header members, such as `typ`. Passing `alg`, `kid` or `crit` here raises `ValueError`, because the signer sets those itself. |
| `crit` | Header names the verifier must understand. Each must be present in `headers` and must not be a name RFC 7515 registers; otherwise `ValueError`. |
| `detached` | Leave the payload out of the token (RFC 7515 appendix F): `<header>..<signature>`. The verifier supplies the payload it already holds, for example a document served next to its signature. |

```python
document = jcs({"router": "irx:a.example", "keys": [key.jwk()]})
signature = ring.sign(document, at=now, detached=True)
verify(signature, published.get, at=now, payload=document)
```

### `verify`

`verify(token, resolver, *, at, payload=None, understood=frozenset())`
returns a `VerifiedJws` with `header`, `payload` (bytes) and `kid`.
`VerifiedJws.json()` parses the payload strictly.

| Argument | Meaning |
|---|---|
| `resolver` | Maps a `kid` to its `Ed25519Key`, or to `None` when the key is unknown. A dict's `get` works. |
| `at` | The instant the key's validity window is judged at. It must be aware. |
| `payload` | The payload of a detached token. |
| `understood` | The `crit` extensions the caller knows how to process. |

The token never chooses the algorithm: only `EdDSA` is accepted.

## What is refused

`verify` raises `JwsRefused`, a `ValueError`. Its `reason` is a `JwsRefusal`
naming the rule that failed, and the message gives the detail. If a handler
lets it escape, the response is a 400 with that detail.

| `JwsRefusal` | When |
|---|---|
| `TOO_LARGE` | The token, or a detached payload, is longer than `JWS_MAX_BYTES`. |
| `MALFORMED` | Any of: the token is not three parts; a part is not strict base64url (padding, a foreign character, or non-canonical trailing bits, since one byte string has exactly one spelling); the header is not one JSON object, repeats a member, or holds a non-finite number; `kid` is missing or longer than `KID_MAX`. |
| `ALGORITHM` | `alg` is anything but `EdDSA` (`none` and `HS256` included). |
| `CRITICAL` | `crit` is not a non-empty list, or names a header the caller did not list in `understood`, a registered header, or a header that is absent; or the header uses the unencoded-payload extension (`b64`). |
| `DETACHED` | A detached token arrived without its payload, or a payload was given for a token that carries its own. |
| `UNKNOWN_KEY` | The resolver does not know the `kid`. |
| `KEY_NOT_VALID` | The key is outside its window at `at`. `SigningKeyring.sign` raises this too, for the signing key. |
| `SIGNATURE` | The signature is not 64 bytes, or does not verify. |

The resolver is called only after the size, shape and header rules have
passed. A malformed token, or one naming another algorithm, never reaches
your key lookup.

`JWS_MAX_BYTES` is a setting: the longest token or detached payload that
verification reads. The default is 256 KiB; the allowed range is 256 bytes to
16 MiB.

The module's strict readers are public, so a service can parse the same way:

- `hyperdjango.jws.strict_json` reads one JSON text. It refuses with
  `JwsRefused` (`MALFORMED`), and never any other exception, on: invalid
  UTF-8, a repeated member, a `NaN`/`Infinity` token or a literal that
  overflows (`1e999`), or an integer longer than `JSON_INT_MAX_DIGITS` digits.
- `hyperdjango.jws.b64url_encode` and `hyperdjango.jws.b64url_decode` handle
  base64url strictly.

## Keys

`Ed25519Key(kid, public, not_before, expires, private=None)` is one key:

- its id, its 32-byte public key and its validity window;
- for a key of ours, its 32-byte private seed (left out of the key's repr).

A key is valid from `not_before` up to, but not including, `expires`. The
constructor raises `ValueError` when:

- the `kid` is empty, longer than `KID_MAX`, or not printable;
- a key is not 32 bytes;
- either instant is naive;
- the window does not end after it begins.

| Member | What it does |
|---|---|
| `Ed25519Key.generate(kid, not_before, expires)` | Creates a fresh key pair. |
| `Ed25519Key.valid_at(at)` | Whether the key is valid at `at`. |
| `Ed25519Key.public_only()` | Returns the same key without its seed. This is what you publish. |
| `Ed25519Key.jwk()` | Returns the public key as an RFC 8037 JWK (`kty: OKP`, `crv: Ed25519`, `use: sig`), with its window as `nbf`/`exp` NumericDates. |
| `Ed25519Key.from_jwk(doc)` | Reads a published key strictly. Anything else is refused with `JwsRefused` (`MALFORMED`). |

## Platform keys, stored as rows

The platform's own keys are `JwsKey` rows in `hyper_jws_keys`, filed under a
**purpose**: `irx`, for example, is a marketplace router's identity.

- The private seed is held in an `EncryptedField`, encrypted with the
  `SECRET_KEY` ring ([fields](fields.md)).
- The table's only writer is this module (`Meta.write_authority`).
- `hyper setup` creates the table in any application that imports
  `hyperdjango.jws`.

```python
from datetime import timedelta

from hyperdjango.jws import (
    generate_key,
    load_keyring,
    published_keys,
    revoke_key,
    revoked_kids,
)

now = await db.query_val("SELECT clock_timestamp()")

# The successor: published now, signing from next week.
await generate_key(
    "receipts",
    "receipts-2027-01",
    not_before=now + timedelta(days=7),
    expires=now + timedelta(days=187),
    db=db,
)

ring = await load_keyring("receipts", now, db)  # the current key signs
keys = [k.jwk() for k in await published_keys("receipts", now, db)]
revoked = await revoked_kids("receipts", db)

await revoke_key("receipts", "receipts-2026-07", reason="seed exposed", db=db)
```

- **`generate_key(purpose, kid, *, not_before, expires, db)`** creates a key
  pair, stores it, and returns the key. A `kid` is unique within its purpose.
  A purpose is 1 to `PURPOSE_MAX` ASCII characters; any other string is
  refused with `ValueError`.
- **`load_keyring(purpose, at, db)`** returns a `SigningKeyring` of every
  unrevoked key. The current key is the unrevoked key that is valid at `at`
  and has the latest `not_before`. If no key is valid at `at`, it raises
  `LookupError`.
- **`published_keys(purpose, at, db)`** returns the public keys to publish:
  every unrevoked key that has not yet expired, including a successor whose
  window has not opened.
- **`revoked_kids(purpose, db)`** returns the key ids to list as revoked.
- **`revoke_key(purpose, kid, *, reason, db)`** revokes the key at the
  database's `clock_timestamp()`. A revoked key never signs again and is no
  longer published. It returns `False` when the `kid` is unknown or already
  revoked.

Keys are never deleted, and a revocation is set only once. So the process
caches each purpose's keyring, with its seeds decrypted, and keys the cache
by a fingerprint of the purpose's rows: the count, the highest id and the
number revoked. Loading a keyring therefore costs one aggregate read. A key
that is generated or revoked changes the fingerprint, so the very next load
sees it.

### Rotate with overlap

Generate the successor well before the current key ends, with a
`not_before` in the future. Peers then see it published before it starts
signing, and a token signed by either key verifies during the overlap. Once
the successor's window opens it takes over, because it has the later
`not_before`. Publish a successor at least a week before it becomes current.

## Doctor

`hyper doctor`'s [`security/jws_keys`](doctor.md#securityjws_keys) check reads
`hyper_jws_keys` purpose by purpose:

- **FAIL**: a purpose has keys, but none is valid now. Its peers refuse
  everything it signs.
- **WARN**: the current key ends within `ROTATION_WARN` (14 days) and no
  unrevoked key ends later.
- **SKIP**: the application has no keys table, or the run has no database.

The check's hint names `hyperdjango.jws.generate_key`. Keys are managed from
Python: there is no `hyper` command for them.
