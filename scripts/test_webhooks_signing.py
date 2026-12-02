"""Webhook signatures, the replay window, backoff and target checks — no database.

# hyper-test: unit

What this proves, for ``hyperdjango.webhooks``:

* A body signed by :func:`signature_header` verifies with
  :class:`WebhookVerifier` holding the same secret, and the verified event is
  the envelope that was signed. A changed byte of the body, a different
  secret, a changed timestamp, and a signature for another body all refuse.
* Rotation: a header carrying two ``v1`` signatures (current and previous
  secret) verifies with either secret alone; a verifier holding both accepts
  a header signed by either.
* The replay window: a timestamp more than the tolerance away from the
  receiver's clock, either way, refuses — moved with the platform clock seam,
  not by waiting.
* Hostile headers are refused by bound, never parsed at length: an oversized
  header, too many signatures, a timestamp that is not digits or is absurdly
  long, a header with no timestamp or no signature.
* ``backoff_delay`` stays inside ``[nominal, 1.5 * nominal)`` for every draw,
  doubles per failure and stops at the cap.
* Target checks with a resolver seam: loopback, private, link-local, the
  metadata address, IPv4-mapped IPv6, CGNAT, non-canonical IPv4 spellings,
  credentials, fragments, plain http, non-ASCII and over-long URLs are
  refused; a name whose answers mix a public and a private address is
  refused; a name that does not resolve is ``WebhookTargetUnresolved``; a
  development allowlist lets a network through but never the metadata
  address; and the resolved target keeps the addresses it judged.

peak_rss_mb: ~70 (one small body at a time; the largest input is a 2 KiB header)
"""

import asyncio
import ipaddress
from collections.abc import Sequence
from datetime import timedelta

from hyperdjango.clock import utc_now
from hyperdjango.native import json_dumps_bind
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.testkit.clock import shifted_wall_clock
from hyperdjango.webhooks import (
    MAX_SIGNATURE_HEADER_LENGTH,
    MAX_SIGNATURES,
    MAX_URL_LENGTH,
    TargetPolicy,
    WebhookSignatureError,
    WebhookTargetRefused,
    WebhookTargetUnresolved,
    WebhookVerifier,
    backoff_delay,
    resolve_target,
    sign_payload,
    signature_header,
)

OLD = "whsec_old_secret_for_the_signing_tests_0001"
NEW = "whsec_new_secret_for_the_signing_tests_0002"


def _body(event_id: str = "evt-1") -> bytes:
    return json_dumps_bind(
        {
            "id": event_id,
            "type": "test.happened",
            "created_at": "2026-09-27T00:00:00+00:00",
            "data": {"n": 1, "text": "héllo"},
        }
    )


def _refused(verifier: WebhookVerifier, body: bytes, header: str) -> str:
    try:
        verifier.verify(body, header)
    except WebhookSignatureError as exc:
        return exc.reason
    return ""


def signatures() -> None:
    body = _body()
    ts = int(utc_now().timestamp())
    header = signature_header((OLD,), ts, body)
    verifier = WebhookVerifier(secrets=(OLD,))
    hook = verifier.verify(body, header)
    check("a signed body verifies", hook.event_id == "evt-1")
    check(
        "the verified event is the signed envelope",
        hook.data == {"n": 1, "text": "héllo"},
    )
    check("the timestamp is the signed one", hook.timestamp == ts)

    tampered = body.replace(b'"n":1', b'"n":2')
    check("a changed body refuses", _refused(verifier, tampered, header) != "")
    check(
        "a different secret refuses",
        _refused(WebhookVerifier(secrets=(NEW,)), body, header) != "",
    )
    moved = header.replace(f"t={ts}", f"t={ts - 1}")
    check("a changed timestamp refuses", _refused(verifier, body, moved) != "")
    other = signature_header((OLD,), ts, _body("evt-2"))
    check("another body's signature refuses", _refused(verifier, body, other) != "")
    check(
        "the signature is over '<t>.' + body",
        f"v1={sign_payload(OLD, ts, body)}" in header,
    )


def rotation() -> None:
    body = _body()
    ts = int(utc_now().timestamp())
    both = signature_header((NEW, OLD), ts, body)
    check("a rotating sender signs twice", both.count("v1=") == 2)
    check(
        "the old secret alone verifies a two-signature header",
        _refused(WebhookVerifier(secrets=(OLD,)), body, both) == "",
    )
    check(
        "the new secret alone verifies a two-signature header",
        _refused(WebhookVerifier(secrets=(NEW,)), body, both) == "",
    )
    receiver = WebhookVerifier(secrets=(NEW, OLD))
    check(
        "a receiver holding both accepts the old signature",
        _refused(receiver, body, signature_header((OLD,), ts, body)) == "",
    )
    check(
        "a receiver holding both accepts the new signature",
        _refused(receiver, body, signature_header((NEW,), ts, body)) == "",
    )


def replay_window() -> None:
    body = _body()
    verifier = WebhookVerifier(secrets=(OLD,), tolerance_seconds=300)
    signed_at = int(utc_now().timestamp())
    header = signature_header((OLD,), signed_at, body)
    check("inside the window verifies", _refused(verifier, body, header) == "")
    with shifted_wall_clock() as clock:
        clock.advance(timedelta(seconds=299))
        check("299 s later still verifies", _refused(verifier, body, header) == "")
        clock.advance(timedelta(seconds=2))
        check(
            "past the window refuses as a replay",
            "tolerance" in _refused(verifier, body, header),
        )
    future = signature_header((OLD,), int(utc_now().timestamp()) + 600, body)
    check("a timestamp from the future refuses", _refused(verifier, body, future) != "")


def hostile_headers() -> None:
    body = _body()
    verifier = WebhookVerifier(secrets=(OLD,))
    ts = int(utc_now().timestamp())
    good = signature_header((OLD,), ts, body)
    long_header = good + ",x=" + "a" * MAX_SIGNATURE_HEADER_LENGTH
    check(
        "an oversized header refuses",
        "too long" in _refused(verifier, body, long_header),
    )
    many = f"t={ts}," + ",".join(["v1=00"] * (MAX_SIGNATURES + 1))
    check("too many signatures refuse", _refused(verifier, body, many) != "")
    check("no header refuses", _refused(verifier, body, "") != "")
    check("no timestamp refuses", _refused(verifier, body, "v1=abc") != "")
    check("no signature refuses", _refused(verifier, body, f"t={ts}") != "")
    check(
        "a non-digit timestamp refuses", _refused(verifier, body, "t=12a,v1=00") != ""
    )
    check(
        "an absurd timestamp refuses",
        _refused(verifier, body, "t=" + "9" * 40 + ",v1=00") != "",
    )
    check("a bare word refuses", _refused(verifier, body, "garbage") != "")
    # A v1 value is 64 lowercase hex digits or a refusal — never a TypeError
    # out of the constant-time compare (a non-ASCII value raised one: a 500).
    for label, value in (
        ("non-ASCII", "é" * 64),
        ("uppercase hex", "A" * 64),
        ("too short", "a" * 63),
        ("too long", "a" * 65),
        ("not hex", "g" * 64),
    ):
        try:
            reason = _refused(verifier, body, f"t={ts},v1={value}")
        # blind-except: the defect this proves is a non-refusal exception (TypeError) escaping verify; record its type.
        except Exception as exc:
            reason = f"raised {type(exc).__name__}"
        check(
            f"a {label} v1 signature is refused as malformed",
            reason == "malformed v1 signature",
            reason,
        )
    check(
        "a non-envelope body refuses",
        _refused(verifier, b"[1,2]", signature_header((OLD,), ts, b"[1,2]")) != "",
    )
    check(
        "a non-JSON body refuses",
        _refused(verifier, b"\xff\xfe", signature_header((OLD,), ts, b"\xff\xfe"))
        != "",
    )
    try:
        WebhookVerifier(secrets=())
        empty_ok = True
    except ValueError:
        empty_ok = False
    check("a verifier with no secret is refused", not empty_ok)


def backoff() -> None:
    within = True
    for failed in range(1, 12):
        nominal = min(30.0 * 2 ** (failed - 1), 3600.0)
        for _ in range(200):
            d = backoff_delay(failed, base=30.0, cap=3600.0)
            within &= nominal <= d < 1.5 * nominal
    check("every delay is in [nominal, 1.5 * nominal)", within)
    check(
        "the cap holds far out",
        60.0 <= backoff_delay(10_000, base=30.0, cap=60.0) < 90.0,
    )
    check("a zero base is no wait", backoff_delay(3, base=0.0, cap=60.0) == 0.0)
    try:
        backoff_delay(0, base=1.0, cap=1.0)
        zero_ok = True
    except ValueError:
        zero_ok = False
    check("attempt 0 is refused", not zero_ok)


def _resolver(answers: dict[str, Sequence[str]]):
    async def resolve(host: str, port: int) -> Sequence[str]:
        if host not in answers:
            raise OSError(f"no such host {host}")
        return answers[host]

    return resolve


async def _why(
    url: str, policy: TargetPolicy, answers: dict[str, Sequence[str]]
) -> str:
    try:
        await resolve_target(url, policy=policy, resolver=_resolver(answers))
    except WebhookTargetUnresolved as exc:
        return f"unresolved: {exc}"
    except WebhookTargetRefused as exc:
        return str(exc)
    return ""


async def targets() -> None:
    prod = TargetPolicy()
    public = {"hooks.example.test": ("93.184.216.34",)}
    refused_urls = {
        "plain http": "http://hooks.example.test/in",
        "loopback literal": "https://127.0.0.1/in",
        "private literal": "https://10.1.2.3/in",
        "link-local metadata": "https://169.254.169.254/latest",
        "IPv6 loopback": "https://[::1]/in",
        "IPv4-mapped loopback": "https://[::ffff:127.0.0.1]/in",
        "CGNAT": "https://100.64.0.1/in",
        "octal spelling": "https://0177.0.0.1/in",
        "integer spelling": "https://2130706433/in",
        "short spelling": "https://127.1/in",
        "credentials": "https://user:pw@hooks.example.test/in",
        "fragment": "https://hooks.example.test/in#frag",
        "non-ASCII": "https://hööks.example.test/in",
        "a space": "https://hooks.example.test/a b",
        "no host": "https:///in",
        "ftp": "ftp://hooks.example.test/in",
        "too long": "https://hooks.example.test/" + "a" * MAX_URL_LENGTH,
        "EKS Pod Identity": "https://169.254.170.23/v1/credentials",
        "EKS Pod Identity IPv6": "https://[fd00:ec2::23]/v1/credentials",
        "Azure WireServer": "https://168.63.129.16/machine",
        "IPv6 site-local": "https://[fec0::1]/in",
        "an empty host label": "https://a..example.test/in",
        "a 64-character label": f"https://{'a' * 64}.example.test/in",
    }
    for label, url in refused_urls.items():
        why = await _why(url, prod, public)
        check(f"refused: {label}", why != "" and not why.startswith("unresolved"), why)
    pinned = TargetPolicy(allowed_ports=(443,))
    check(
        "a port outside the allowlist is refused; the default port passes it",
        "not an allowed webhook port"
        in await _why("https://hooks.example.test:8443/in", pinned, public)
        and await _why("https://hooks.example.test/in", pinned, public) == "",
    )

    check(
        "a public name is accepted",
        await _why("https://hooks.example.test/in", prod, public) == "",
    )
    mixed = {"hooks.example.test": ("93.184.216.34", "10.0.0.5")}
    check(
        "a name with one private answer among public ones is refused",
        "10.0.0.5" in await _why("https://hooks.example.test/in", prod, mixed),
    )
    rebinder = {"hooks.example.test": ("127.0.0.1",)}
    check(
        "a name resolving to loopback is refused",
        "127.0.0.1" in await _why("https://hooks.example.test/in", prod, rebinder),
    )
    check(
        "a name that does not resolve is unresolved",
        (await _why("https://nowhere.example.test/in", prod, public)).startswith(
            "unresolved"
        ),
    )
    dev = TargetPolicy(
        allow_http=True,
        allowed_networks=(
            ipaddress.ip_network("127.0.0.0/8"),
            ipaddress.ip_network("169.254.0.0/16"),
        ),
    )
    check(
        "the development allowlist lets loopback http through",
        await _why("http://127.0.0.1:9/in", dev, {}) == "",
    )
    check(
        "the metadata address is refused whatever the allowlist says",
        "metadata" in await _why("http://169.254.169.254/latest", dev, {}),
    )
    target = await resolve_target(
        "https://hooks.example.test:8443/in?x=1",
        policy=prod,
        resolver=_resolver({"hooks.example.test": ("93.184.216.34", "93.184.216.35")}),
    )
    check(
        "the resolved target keeps the addresses it judged",
        target.addresses == ("93.184.216.34", "93.184.216.35"),
    )
    check(
        "the Host header keeps the port",
        target.host_header == "hooks.example.test:8443",
    )
    check("the request target keeps the query", target.request_target == "/in?x=1")
    v6 = await resolve_target(
        "https://[2606:4700::1]/in", policy=prod, resolver=_resolver({})
    )
    check("an IPv6 literal is bracketed in Host", v6.host_header == "[2606:4700::1]")


def main() -> bool:
    signatures()
    rotation()
    replay_window()
    hostile_headers()
    backoff()
    asyncio.run(targets())
    return finish()


if __name__ == "__main__":
    run_main(main)
