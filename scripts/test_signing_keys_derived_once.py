#!/usr/bin/env python3
"""The admin panel and the mTLS attestation sign with key bytes derived once.

Every admin request signed or verified something with ``self._secret_key`` —
the session cookie, the CSRF token, the session auth hash — and every one of
those calls encoded the secret string to bytes first (``sign_data`` /
``verify_signed_data`` / ``get_session_auth_hash`` each did
``secret.encode()``). The mTLS attestation check did the same with every
registered terminator secret and with ``MTLS_PROXY_SECRET``, per attested
request. A shared string encoded per call is an allocation plus a reference
count every serving thread writes; the same helper over pinned key bytes is
what the CSRF middleware, TokenEngine and SessionAuth already use.

The admin now derives ``signing_key(secret)`` once at construction and signs
through key-taking variants (``sign_data_with_key``,
``verify_signed_data_with_key``, ``session_auth_hash_with_key``); the mTLS
registry holds each secret's key bytes, and the proxy secret's bytes are
derived once per configured value. This proves the key is the pinned encoding
of the secret, that every wire format is byte-for-byte what the string-keyed
helpers produce (so no cookie, token or hash issued before changes meaning),
and that the attestation checks accept the right secret and refuse a wrong
one through the derived bytes.

# hyper-test: unit
"""

from hyperdjango import HyperApp
from hyperdjango.admin import HyperAdmin
from hyperdjango.auth.sessions import get_session_auth_hash, session_auth_hash_with_key
from hyperdjango.immortal import is_immortal
from hyperdjango.mtls import (
    ATTEST_HEADER,
    CN_HEADER,
    _configured_proxy_key,
    _deregister_attestation,
    _register_attestation,
    resolve_client_cert,
)
from hyperdjango.native._crypto import (
    sign_data,
    sign_data_with_key,
    verify_signed_data,
    verify_signed_data_with_key,
)
from hyperdjango.testkit import check, finish, override_setting, run_main

ADMIN_SECRET = "admin-signing-key-secret-0123456789abcdef"
TERMINATOR_SECRET = "terminator-attestation-secret-0123456789abcdef"
PROXY_SECRET = "proxy-attestation-secret-0123456789abcdef0123"


class _Request:
    """The one attribute ``resolve_client_cert`` reads."""

    def __init__(self, headers: dict[str, str]) -> None:
        self.headers = headers


def main() -> bool:
    print("── admin ──")
    admin = HyperAdmin(HyperApp(title="signing-key"), secret_key=ADMIN_SECRET)
    key = admin._signing_key
    check(
        "the admin's key is the secret's encoding",
        key == ADMIN_SECRET.encode("utf-8"),
    )
    check("and it is pinned", is_immortal(key))
    signed = sign_data_with_key("session-123", key)
    check(
        "a session cookie signs byte-for-byte as the string helper did",
        signed == sign_data("session-123", ADMIN_SECRET),
        signed,
    )
    check(
        "and verifies through the key",
        verify_signed_data_with_key(signed, key) == "session-123",
    )
    check(
        "a cookie signed the old way still verifies",
        verify_signed_data_with_key(sign_data("s-9", ADMIN_SECRET), key) == "s-9",
    )
    check(
        "a cookie signed with another secret does not",
        verify_signed_data_with_key(sign_data("s-9", "another-secret-0123456789"), key)
        is None,
    )
    check(
        "the string helper verifies a key-signed cookie",
        verify_signed_data(signed, ADMIN_SECRET) == "session-123",
    )
    check(
        "the session auth hash is unchanged",
        session_auth_hash_with_key("argon2$hash", key)
        == get_session_auth_hash("argon2$hash", ADMIN_SECRET),
    )

    print("── mTLS attestation ──")
    headers_ok = {ATTEST_HEADER: TERMINATOR_SECRET, CN_HEADER: "service:api"}
    headers_bad = {ATTEST_HEADER: "not-the-secret", CN_HEADER: "service:api"}
    _register_attestation(TERMINATOR_SECRET)
    try:
        resolved = resolve_client_cert(_Request(headers_ok))
        check(
            "a registered terminator's attestation resolves the identity",
            resolved is not None and resolved.common_name == "service:api",
        )
        check(
            "a wrong attestation does not",
            resolve_client_cert(_Request(headers_bad)) is None,
        )
    finally:
        _deregister_attestation(TERMINATOR_SECRET)
    check(
        "a deregistered terminator no longer attests",
        resolve_client_cert(_Request(headers_ok)) is None,
    )

    with override_setting("MTLS_PROXY_SECRET", PROXY_SECRET):
        first = _configured_proxy_key()
        second = _configured_proxy_key()
        check(
            "the proxy secret's key is its encoding",
            first == PROXY_SECRET.encode("utf-8"),
        )
        check(
            "derived once: the same pinned bytes on every call",
            first is second and is_immortal(first),
        )
        proxied = {ATTEST_HEADER: PROXY_SECRET, CN_HEADER: "service:edge"}
        resolved = resolve_client_cert(_Request(proxied))
        check(
            "the proxy's attestation resolves the identity",
            resolved is not None and resolved.common_name == "service:edge",
        )
        check(
            "and a wrong one is refused",
            resolve_client_cert(_Request(headers_bad)) is None,
        )
    with override_setting("MTLS_PROXY_SECRET", ""):
        check("no configured proxy secret: no key", _configured_proxy_key() == b"")
    return finish()


if __name__ == "__main__":
    run_main(main)
