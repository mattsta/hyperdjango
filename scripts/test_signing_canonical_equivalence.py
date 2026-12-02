"""
Base62 canonicality: the check is the same, the cost is not.

``_base62_to_bytes`` refuses non-canonical base62 — the leading-"0" aliases
that decode to the same bytes as a genuine token and would therefore
authenticate identically (token malleability). It used to decide that by
running the ENCODER again and comparing the string with itself. ``_decode``
calls it twice per token (signature, then payload), so every signed cookie and
every API key verification in the platform paid two extra big-integer base62
encodes — measured at two thirds of the decode's cost — purely to compare a
string with itself.

The check now tests the first digit instead: ``decode`` has already refused the
empty string and any byte outside the alphabet, and among non-empty digit runs
exactly those with a nonzero leading digit are the minimal forms the encoder
emits, so "first digit is not zero" and "re-encodes to itself" accept and
reject precisely the same strings.

This test proves both halves:

* the two predicates agree — same acceptance, same bytes, same error — over
  encoder round-trips, arbitrary alphabet strings, leading-zero aliases,
  mutated tokens and non-alphabet text;
* a token decode now performs ZERO encoder calls (it performed two);
* a token whose signature carries a leading-"0" alias is still refused, and
  the genuine token still decodes — the guarantee the re-encode was there for.

Reverting the fix (restoring the re-encode) leaves the equivalence and the
malleability checks green and fails the encoder-call-count checks, which is
exactly the defect: correct, and paying twice for it.

# hyper-test: unit
"""

from collections.abc import Callable
from dataclasses import dataclass, field

from hypothesis import example, given, settings
from hypothesis import strategies as st

from hyperdjango import signing
from hyperdjango.public_id import ALPHANUMERIC_CHARS
from hyperdjango.signing import (
    SigningKey,
    TokenEngine,
    _base62_to_bytes,
    _bytes_to_base62,
)
from hyperdjango.testkit import check, finish, run_main, run_property

_EXAMPLES = 400


# ---------------------------------------------------------------------------
# The predicate as it was implemented: decode, strip sentinel, RE-ENCODE
# ---------------------------------------------------------------------------


def _legacy_base62_to_bytes(code: str) -> bytes:
    """The pre-fix implementation, kept here as the equivalence reference."""
    value = signing._BASE62.decode(code)
    byte_len = (value.bit_length() + 7) // 8
    raw = value.to_bytes(byte_len, "big")
    if not raw or raw[0] != 0x01:
        raise ValueError("Invalid base62 bytes (missing sentinel)")
    result = raw[1:]
    if _bytes_to_base62(result) != code:
        raise ValueError("Non-canonical base62 encoding")
    return result


@dataclass(frozen=True, slots=True)
class _Outcome:
    """What a caller of the decoder observes: bytes, or an error of some kind."""

    accepted: bool
    value: bytes = b""
    error: str = ""


def _outcome(fn, code: str) -> _Outcome:
    try:
        return _Outcome(True, fn(code))
    except ValueError as exc:
        return _Outcome(False, error=f"ValueError: {exc}")
    except OverflowError as exc:
        return _Outcome(False, error=f"OverflowError: {exc}")


def _agree(code: str) -> None:
    old = _outcome(_legacy_base62_to_bytes, code)
    new = _outcome(_base62_to_bytes, code)
    assert old == new, f"predicates disagree on {code!r}: old={old} new={new}"


# ---------------------------------------------------------------------------
# Properties
# ---------------------------------------------------------------------------


@given(data=st.binary(max_size=64))
@settings(max_examples=_EXAMPLES)
@example(data=b"")
@example(data=b"\x00")
@example(data=b"\x00\x00\x2a")
@example(data=b"\xff" * 64)
def prop_canonical_codes_agree(data):
    """Every string the encoder actually produces is accepted, identically."""
    code = _bytes_to_base62(data)
    _agree(code)
    assert _base62_to_bytes(code) == data, f"roundtrip lost {data!r}"


@given(code=st.text(alphabet=ALPHANUMERIC_CHARS, max_size=48))
@settings(max_examples=_EXAMPLES)
@example(code="")
@example(code="0")
@example(code="00")
@example(code="1")
def prop_alphabet_strings_agree(code):
    """Any string over the alphabet — canonical or not — decides identically."""
    _agree(code)


@given(
    data=st.binary(min_size=1, max_size=32),
    zeros=st.integers(min_value=1, max_value=6),
)
@settings(max_examples=_EXAMPLES)
def prop_leading_zero_aliases_refused(data, zeros):
    """A leading-zero alias decodes to the same bytes and must be refused."""
    code = _bytes_to_base62(data)
    alias = "0" * zeros + code
    _agree(alias)
    assert not _outcome(_base62_to_bytes, alias).accepted, (
        f"non-canonical alias accepted: {alias!r}"
    )


@given(
    data=st.binary(min_size=1, max_size=32),
    cut=st.integers(min_value=0, max_value=40),
    extra=st.text(alphabet=ALPHANUMERIC_CHARS, max_size=4),
)
@settings(max_examples=_EXAMPLES)
def prop_mutated_codes_agree(data, cut, extra):
    """Truncated and extended encoder output decides identically."""
    code = _bytes_to_base62(data)
    _agree(code[: cut % (len(code) + 1)])
    _agree(code + extra)


@given(code=st.text(max_size=24))
@settings(max_examples=_EXAMPLES)
@example(code="é")
@example(code="1!")
@example(code="\x00")
def prop_arbitrary_text_agrees(code):
    """Text containing bytes outside the alphabet decides identically."""
    _agree(code)


# ---------------------------------------------------------------------------
# The cost the fix removes, and the guarantee it keeps
# ---------------------------------------------------------------------------


@dataclass(slots=True)
class _CountingConverter:
    """Counts the base62 conversions a token verification asks for.

    The module converts a token's bytes through two module-level names, so
    counting means standing in front of those two for a measured run. It used
    to stand in front of the shared ``BaseEncoder`` instead, which is where
    those conversions went when they still built a Python integer on the way.
    """

    inner_encode: Callable[[bytes, str], str]
    inner_decode: Callable[[str, str], bytes]
    encodes: int = field(default=0)
    decodes: int = field(default=0)

    def encode(self, data: bytes, alphabet: str) -> str:
        self.encodes += 1
        return self.inner_encode(data, alphabet)

    def decode(self, code: str, alphabet: str) -> bytes:
        self.decodes += 1
        return self.inner_decode(code, alphabet)


def _engine() -> TokenEngine:
    return TokenEngine(
        keys=[SigningKey(secret="equivalence-secret-at-least-32-chars!!", version=0)]
    )


def _decode_encoder_calls(rounds: int) -> tuple[int, int, int]:
    """(encodes, decodes, successful refs) for ``rounds`` token verifications."""
    engine = _engine()
    token = engine.encode_ref("sess_canonicality_probe")
    counting = _CountingConverter(
        inner_encode=signing._base62_encode_bytes,
        inner_decode=signing._base62_decode_bytes,
    )
    signing._base62_encode_bytes = counting.encode
    signing._base62_decode_bytes = counting.decode
    try:
        ok = sum(
            1
            for _ in range(rounds)
            if engine.decode_ref(token) == "sess_canonicality_probe"
        )
    finally:
        signing._base62_encode_bytes = counting.inner_encode
        signing._base62_decode_bytes = counting.inner_decode
    return counting.encodes, counting.decodes, ok


def _no_encode_on_decode() -> tuple[bool, str]:
    encodes, decodes, ok = _decode_encoder_calls(50)
    if ok != 50:
        return False, f"only {ok}/50 tokens verified"
    if decodes != 100:
        return False, f"expected 2 base62 decodes per token, got {decodes} for 50"
    return encodes == 0, f"{encodes} encoder calls for 50 decodes (expected 0)"


def _encode_calls_per_decode() -> tuple[bool, str]:
    encodes, _, _ = _decode_encoder_calls(200)
    per_token = encodes / 200
    return per_token == 0.0, f"{per_token:.2f} encoder calls per token decode"


def _signature_alias_refused() -> tuple[bool, str]:
    """A leading-"0" signature alias decodes to the same HMAC bytes — refuse it."""
    engine = _engine()
    token = engine.encode_ref("sess_malleable")
    if engine.decode_ref(token) != "sess_malleable":
        return False, "the genuine token stopped decoding"
    prefix, _, sig = token.rpartition(".")
    for zeros in ("0", "00", "000"):
        alias = f"{prefix}.{zeros}{sig}"
        if signing._BASE62.decode(alias.rpartition(".")[2]) != signing._BASE62.decode(
            sig
        ):
            return False, f"alias {alias!r} is not an alias of the real signature"
        if engine.decode_ref(alias) is not None:
            return False, f"token with non-canonical signature accepted: {alias!r}"
    return True, ""


def _payload_alias_refused() -> tuple[bool, str]:
    """The payload half of the same guarantee, checked at the codec boundary."""
    engine = _engine()
    token = engine.encode_ref("sess_payload_alias")
    prefix, _, _ = token.rpartition(".")
    payload = prefix[2:]
    alias = "0" + payload
    if signing._BASE62.decode(alias) != signing._BASE62.decode(payload):
        return False, "alias is not an alias of the real payload"
    try:
        _base62_to_bytes(alias)
    except ValueError:
        return True, ""
    return False, f"non-canonical payload {alias!r} accepted"


_PROPERTIES = (
    prop_canonical_codes_agree,
    prop_alphabet_strings_agree,
    prop_leading_zero_aliases_refused,
    prop_mutated_codes_agree,
    prop_arbitrary_text_agrees,
)

_CASES = (
    ("token decode performs no base62 encode", _no_encode_on_decode),
    ("encoder calls per token decode", _encode_calls_per_decode),
    ("non-canonical signature alias refused", _signature_alias_refused),
    ("non-canonical payload alias refused", _payload_alias_refused),
)


def run_tests() -> bool:
    print("\n-- base62 canonicality: equivalence and cost --\n")
    for prop in _PROPERTIES:
        run_property(prop)
    for name, case in _CASES:
        ok, detail = case()
        check(name, ok, detail)
    return finish()


if __name__ == "__main__":
    run_main(run_tests)
