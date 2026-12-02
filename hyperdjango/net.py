"""SSRF address rules: which addresses an outbound request may reach.

Social/CMS features fetch user-supplied URLs (link previews, avatar-by-URL,
webhooks). Naively fetching them is a Server-Side Request Forgery hole: a URL
like ``http://169.254.169.254/latest/meta-data/`` (cloud metadata) or
``http://127.0.0.1:6379`` (internal Redis) reaches services the client could
never touch directly.

:func:`ip_is_blocked` is the one answer to "may a connection go here"
(loopback / private / link-local / reserved / multicast / unspecified, which
covers 127/8, 10/8, 172.16/12, 192.168/16, 169.254/16 incl. the metadata IP,
::1, fc00::/7, fe80::/10, ..., plus CGNAT and the IETF/benchmarking ranges),
and :func:`ipv4_literal_candidates` every address a client's parser might
read an IPv4 literal as.

FETCHING a URL someone else wrote is :func:`hyperdjango.outbound.request`: it
resolves the name once, judges every address with these rules
(:func:`hyperdjango.webhooks.resolve_target`), connects to the address it
judged (``webhooks.connect_pinned``, TLS verified against the name), and
bounds the body while reading it. Validating a URL here and then handing it
to an HTTP client that resolves the name again is the DNS-rebinding gap (a
name that answers public at the check and private at the connect), so this
module has no fetcher. JUDGING a URL without fetching it (a form's check) is
the same one check, :func:`hyperdjango.webhooks.resolve_target`: there is no
second URL validator here.
"""

import ipaddress

from hyperdjango.digits import ascii_digits

# Ranges not flagged by the ipaddress boolean properties but still internal.
_EXTRA_BLOCKED = [
    ipaddress.ip_network("100.64.0.0/10"),  # CGNAT
    ipaddress.ip_network("192.0.0.0/24"),  # IETF protocol assignments
    ipaddress.ip_network("198.18.0.0/15"),  # benchmarking
    # Azure WireServer: a public-looking address every Azure VM reaches, which
    # serves the VM's configuration and extension secrets.
    ipaddress.ip_network("168.63.129.16/32"),
    # IPv6 site-local (deprecated by RFC 3879, still routed inside some
    # networks); not in ipaddress's private list.
    ipaddress.ip_network("fec0::/10"),
]


def ipv4_literal_candidates(host: str) -> set[str]:
    """Every IPv4 address a client's parser might connect ``host`` to.

    An IPv4 literal can be written many ways — dotted-decimal (127.0.0.1),
    dotted with octal/hex octets (0177.0.0.1, 0x7f.0.0.1), fewer-than-4 parts
    whose last spans the remaining bytes (127.1), or a bare integer
    (2130706433, 0x7f000001, 017700000001). Worse, a single spelling is
    AMBIGUOUS across parsers: "010.0.0.1" is 10.0.0.1 to a decimal reader but
    8.0.0.1 to a C ``inet_aton`` (leading zero → octal). An SSRF filter that
    trusts ONE parser (or ``getaddrinfo``, whose handling of these forms varies
    by platform) is bypassed when the HTTP client disagrees.

    So decode the literal under BOTH a strict-decimal and a C-style auto-base
    reading of each octet and return every resulting address; the caller blocks
    if ANY is internal. An empty set means ``host`` is not an IPv4 literal (a
    real hostname / IPv6) and must go through DNS resolution instead.
    """
    parts = host.split(".")
    if not host or len(parts) > 4:
        return set()
    candidates: set[str] = set()
    for decimal_only in (True, False):
        values: list[int] = []
        for part in parts:
            if not part:
                break
            try:
                if decimal_only:
                    if not ascii_digits(part):
                        break
                    value = int(part, 10)
                elif part.startswith(("0x", "0X")):
                    value = int(part, 16)  # C inet_aton: 0x → hex
                elif part.startswith("0") and len(part) > 1:
                    # C inet_aton reads a leading-zero octet as OCTAL. (Python's
                    # int(x, 0) rejects "0177" — base-0 wants an explicit "0o"
                    # prefix — so decode base 8 directly.)
                    value = int(part, 8)
                else:
                    value = int(part, 10)
            except ValueError:
                break
            values.append(value)
        if len(values) != len(parts):
            continue
        # inet_aton packing: with <4 parts the final value spans the leftover
        # low-order bytes (a.b → a.<24-bit b>, a.b.c → a.b.<16-bit c>).
        n = len(values)
        leading, last = values[:-1], values[-1]
        if any(v > 0xFF for v in leading):
            continue
        if last > (0xFFFFFFFF >> (8 * (n - 1))):
            continue
        addr = last
        for i, v in enumerate(leading):
            addr |= v << (8 * (3 - i))
        candidates.add(str(ipaddress.IPv4Address(addr)))
    return candidates


def ip_is_blocked(ip_str: str) -> bool:
    """True when ``ip_str`` is not a public unicast address (or does not parse).

    The one answer to "may an outbound request connect here": loopback,
    private, link-local (the cloud metadata address included), reserved,
    multicast, unspecified, CGNAT and the IETF/benchmarking ranges are all
    blocked, and an IPv4-mapped IPv6 address is judged as the IPv4 it maps.
    """
    try:
        ip = ipaddress.ip_address(ip_str)
    except ValueError:
        return True  # unparseable → refuse
    # Map IPv4-in-IPv6 (::ffff:127.0.0.1) down to the IPv4 for the checks below.
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_loopback
        or ip.is_private
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        return True
    return any(ip in net for net in _EXTRA_BLOCKED)
