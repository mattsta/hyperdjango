"""The template engine's |filesizeformat prints what Python prints.

# hyper-test: unit

The native filter divided by 1024 and labelled the result ``kB``/``MB``, so
ten million bytes read ``9.5 MB`` in a template and ``10.0 MB`` from
``hyperdjango.humanize.filesizeformat`` (and from ``units.format_byte_size``,
the platform's one byte-size formatter), ``binary=`` was ignored, a string
of digits rendered as ``0 Bytes``, and an integer past ``REQUEST_MAX_RENDER_DIGITS``
was formatted where Python refuses it. The native filter now calls the Python
one, so every row here is the same text from both, or the same refusal.

Proven by the condition, over the shapes that decide a formatter: each side
of every unit boundary in both systems, exact one-fraction-digit ties (where a
reader that rounds the shortest decimal instead of the binary value disagrees
with Python), negatives, floats, a numeric string, text that is not a number,
both ``binary`` spellings, and the refusals.

Measured peak RSS: ~150 MB (one process, no server, no database).
"""

from collections.abc import Callable

from hyperdjango._hyperdjango_native import _template_compile, _template_render

from hyperdjango.humanize import filesizeformat
from hyperdjango.testkit import check, finish, run_main

_SOURCE = "{{ size|filesizeformat }}"
_BINARY_SOURCE = "{{ size|filesizeformat(binary=true) }}"
_BINARY_FALSE_SOURCE = "{{ size|filesizeformat(false) }}"

#: The unit factors of both systems; each is tried at, one under and one over.
_FACTORS: tuple[int, ...] = (
    *(1000**k for k in range(1, 6)),
    *(1024**k for k in range(1, 6)),
)

#: Values whose one-digit rounding is a tie or near one in the binary value:
#: 1.25 kB, 1.15 kB (1.149999... as a double), 2.675 MB, 9.95 kB, 999.95 kB.
_TIES: tuple[int | float, ...] = (
    1250,
    1150,
    1050,
    2_675_000,
    9_950,
    999_950,
    1_049_999,
    1_050_000,
    0.5,
    999.999,
    1000.0,
    1536.0,
    12_345_678.9,
)


def _render(source: str, size: object) -> str:
    capsule = _template_compile(source, "<filesizeformat-parity>")
    result = _template_render(capsule, {"size": size})
    return result.decode("utf-8") if isinstance(result, bytes) else result


def _sizes() -> list[int | float | str]:
    sizes: list[int | float | str] = [0, 1, 2, 999, 1000, 1023, 1024]
    for factor in _FACTORS:
        sizes += [factor - 1, factor, factor + 1, factor * 999, factor * 1001]
    sizes += list(_TIES)
    sizes += [-1, -1500, -10_000_000, -0.0]
    sizes += [10**18, 10**30, 2**63, 2**64 + 1]
    sizes += ["123", "10000000", "abc", ""]
    return sizes


def test_every_size_matches() -> None:
    for size in _sizes():
        for source, binary in (
            (_SOURCE, False),
            (_BINARY_FALSE_SOURCE, False),
            (_BINARY_SOURCE, True),
        ):
            want = filesizeformat(size, binary=binary)
            got = _render(source, size)
            check(
                f"{size!r} binary={binary}: {want!r}",
                got == want,
                f"template rendered {got!r}",
            )


def _refusal(call: Callable[[], object]) -> type[Exception] | None:
    """The exception type ``call`` raises, None when it returns."""
    try:
        call()
    except Exception as exc:  # the type is the observation
        return type(exc)
    return None


def test_the_refusals_match() -> None:
    """A non-finite size and an integer too long to render are refused by
    both, with the same exception."""
    for size in (float("inf"), float("nan"), 10**101, 10**400):
        python = _refusal(lambda size=size: filesizeformat(size))
        template = _refusal(lambda size=size: _render(_SOURCE, size))
        check(
            f"{type(size).__name__} {str(size)[:12]}: refused by both alike",
            python is not None and template is python,
            f"python={python} template={template}",
        )


def main() -> bool:
    test_every_size_matches()
    test_the_refusals_match()
    return finish()


if __name__ == "__main__":
    run_main(main)
