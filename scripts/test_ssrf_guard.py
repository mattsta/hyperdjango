"""SSRF guard — the one URL check, hyperdjango.webhooks.resolve_target.

# hyper-test: unit

Covers the internal-range blocks AND the IPv4-literal encoding bypasses
(octal/hex/decimal-integer) where a DNS resolver and a TCP client's libc
inet_aton disagree — e.g. getaddrinfo reads "0177.0.0.1" as 177.0.0.1 (public)
while a client connects to 127.0.0.1 (loopback). The check must refuse the
whole class, not just the canonical dotted-decimal form: a non-canonical IPv4
spelling is refused outright, whatever it decodes to.

Host names resolve through a table the test hands in (``resolver=``), so the
file needs no network and asks about the rule, not about today's DNS.
"""

import asyncio

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.webhooks import TargetPolicy, WebhookTargetRefused, resolve_target

#: Plain http allowed, so the address rule is what is asked about.
_POLICY = TargetPolicy(allow_http=True)

_NAMES: dict[str, tuple[str, ...]] = {
    "localhost": ("127.0.0.1", "::1"),
    "example.com": ("93.184.216.34",),
    # One internal answer among public ones refuses the whole name.
    "split.example": ("93.184.216.34", "10.0.0.7"),
}


async def _table_resolver(host: str, port: int) -> tuple[str, ...]:
    if host not in _NAMES:
        raise OSError(f"{host} is not in the test's table")
    return _NAMES[host]


def _refused(url: str) -> bool:
    try:
        asyncio.run(resolve_target(url, policy=_POLICY, resolver=_table_resolver))
        return False
    except WebhookTargetRefused:
        return True


# Internal ranges — every form must be refused.
MUST_BLOCK = [
    "http://127.0.0.1/",
    "http://localhost/",
    "http://split.example/",
    "http://[::1]/",
    "http://0.0.0.0/",
    "http://10.0.0.5/",
    "http://192.168.1.1/",
    "http://172.16.0.1/",
    "http://169.254.169.254/latest/meta-data/",  # cloud metadata
    "http://100.64.0.1/",  # CGNAT
    "http://[::ffff:127.0.0.1]/",  # ipv4-mapped ipv6
    "http://public.com@127.0.0.1/",  # userinfo trick
    # IPv4-literal encoding bypasses (validator vs client parser differential):
    "http://0177.0.0.1/",  # octal → 127.0.0.1
    "http://0177.0.0.01/",
    "http://0x7f.0.0.1/",  # hex → 127.0.0.1
    "http://0x7f000001/",  # single hex dword
    "http://2130706433/",  # decimal int → 127.0.0.1
    "http://017700000001/",  # octal dword
    "http://010.0.0.1/",  # octal-ambiguous 10.x
    "http://8.8.8.010/",  # non-canonical even where every reading is public
    # Non-http schemes:
    "gopher://127.0.0.1/",
    "file:///etc/passwd",
    "http:///nohost",
]

MUST_ALLOW = [
    "http://example.com/",
    "https://example.com/path?q=1",
    "http://1.1.1.1/",
    "http://8.8.8.8/",
]


def main() -> bool:
    for u in MUST_BLOCK:
        check(f"block {u}", _refused(u))
    for u in MUST_ALLOW:
        check(f"allow {u}", not _refused(u))
    check(
        "https only by default",
        _refused_by_default("http://8.8.8.8/")
        and not _refused_by_default("https://8.8.8.8/"),
    )
    print()
    return finish()


def _refused_by_default(url: str) -> bool:
    """Under the production policy (https only, public addresses only)."""
    try:
        asyncio.run(
            resolve_target(url, policy=TargetPolicy(), resolver=_table_resolver)
        )
        return False
    except WebhookTargetRefused:
        return True


if __name__ == "__main__":
    run_main(main)
