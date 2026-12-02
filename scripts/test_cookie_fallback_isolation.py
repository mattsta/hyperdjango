"""One undecodable cookie cannot change how its siblings read.

``Response.set_cookie`` percent-encodes every value, so the read path has to
percent-decode or the round trip is lossy. The native parser raises on the
first value it cannot decode, and the hardened wrapper caught that for the
WHOLE header — falling back to a lenient split that decodes nothing. Every
cookie the application had set then came back changed: a comma as ``%2C``, a
space as ``%20``, a percent sign as ``%25``.

The attacker never needs to touch the victim's session cookie. Planting an
inert one is enough, and ``document.cookie = 'junk=%80'`` from any same-site
page does it. Everything else in the request then reads differently.

The native parser now reads the header's octets and drops a pair that is not
UTF-8 text (absent, never a value, never a refusal), so every other pair
decodes exactly as it would alone.

Run: uv run hyper-test cookie_fallback_isolation
"""

# hyper-test: unit

from hyperdjango.native import parse_cookies
from hyperdjango.testkit import check, finish, run_main

# A value that percent-decodes to a byte that is not valid UTF-8. The native
# parser cannot decode it, which is what used to trip the header-wide fallback.
POISON = "junk=%80"

# Values an application legitimately sets, each encoded on the way out.
ENCODED = {
    "sid": ("a%2Cb", "a,b"),
    "csrf": ("x%20y", "x y"),
    "pct": ("100%25done", "100%done"),
    "quote": ("a%22b", 'a"b'),
    "b64": ("v1.ab+cd/ef==", "v1.ab+cd/ef=="),
}


def _header(*pairs: str) -> str:
    return "; ".join(pairs)


def test_a_clean_header_decodes() -> None:
    """The baseline the poisoned case is compared against."""
    header = _header(*(f"{k}={wire}" for k, (wire, _) in ENCODED.items()))
    got = parse_cookies(header)
    for key, (_wire, expected) in ENCODED.items():
        check(f"{key} decodes to {expected!r}", got.get(key) == expected, str(got))


def test_a_poisoned_sibling_changes_nothing_else() -> None:
    """The defect: one inert cookie used to re-read every other one."""
    clean = _header(*(f"{k}={wire}" for k, (wire, _) in ENCODED.items()))
    poisoned = _header(clean, POISON)

    before = parse_cookies(clean)
    after = parse_cookies(poisoned)

    changed = {
        k: (before.get(k), after.get(k))
        for k in ENCODED
        if before.get(k) != after.get(k)
    }
    check(
        "no cookie changes meaning because of an unrelated sibling",
        not changed,
        f"changed: {changed} — an attacker plants one inert cookie and every "
        "value the application set reads differently",
    )
    for key, (_wire, expected) in ENCODED.items():
        check(
            f"{key} still decodes to {expected!r} alongside the poison",
            after.get(key) == expected,
            str(after),
        )


def test_the_undecodable_cookie_is_dropped() -> None:
    """A pair that is not text is absent — never its raw spelling, never a
    replacement character — and the request is never refused for it."""
    got = parse_cookies(_header("sid=a%2Cb", POISON))
    check("the undecodable cookie is absent", "junk" not in got, str(got))
    check("its sibling still reads", got == {"sid": "a,b"}, str(got))
    # A raw invalid octet (0xFF, whose Latin-1 image is 'ÿ') in a value or a
    # name is dropped the same way.
    got = parse_cookies(_header("raw=aÿb", "nÿ=1", "ok=1"))
    check("raw invalid octets drop their pair", got == {"ok": "1"}, str(got))


def test_raw_utf8_reads_as_its_text() -> None:
    """The header is the Latin-1 image of its octets; a UTF-8 value sent raw
    reads as the text it spells, not as that image."""
    wire = "café".encode().decode("latin-1")
    got = parse_cookies(_header(f"name={wire}", "enc=caf%C3%A9"))
    check(
        "raw and percent-encoded UTF-8 both read as café",
        got == {"name": "café", "enc": "café"},
        str(got),
    )


def test_the_poison_may_sit_anywhere_in_the_header() -> None:
    """Order must not matter: the native parser stops at the FIRST bad value."""
    for position, header in (
        ("first", _header(POISON, "sid=a%2Cb", "csrf=x%20y")),
        ("middle", _header("sid=a%2Cb", POISON, "csrf=x%20y")),
        ("last", _header("sid=a%2Cb", "csrf=x%20y", POISON)),
    ):
        got = parse_cookies(header)
        check(
            f"with the poison {position}, both siblings still decode",
            got.get("sid") == "a,b" and got.get("csrf") == "x y",
            f"{position}: {got}",
        )


def test_several_poisoned_cookies_are_all_contained() -> None:
    """More than one bad value must not widen the blast radius."""
    got = parse_cookies(_header("a=%80", "sid=a%2Cb", "b=%FF", "csrf=x%20y"))
    check(
        "the good cookies decode despite two bad ones",
        got.get("sid") == "a,b" and got.get("csrf") == "x y",
        str(got),
    )


def main() -> bool:
    print("\n── baseline ──")
    test_a_clean_header_decodes()
    print("\n── with a planted cookie ──")
    test_a_poisoned_sibling_changes_nothing_else()
    test_the_undecodable_cookie_is_dropped()
    test_raw_utf8_reads_as_its_text()
    test_the_poison_may_sit_anywhere_in_the_header()
    test_several_poisoned_cookies_are_all_contained()
    return finish()


if __name__ == "__main__":
    run_main(main)
