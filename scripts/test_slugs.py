"""Slugs: one rule, and it never deletes a letter.

# hyper-test: unit

Run: uv run hyper-test test_slugs

``fields.slugify`` deleted every non-ASCII letter (``аcme`` became ``cme``,
``Café`` became ``caf``); ``orgs.normalize_slug`` refused them; HyperNews
decomposed accents first; the admin's JavaScript had a fourth rule.
``hyperdjango.slugs.slugify`` is now the one rule: ASCII punctuation and
whitespace fold to hyphens, a non-ASCII letter is refused by name (or, with
``transliterate=True``, an accent is folded to its base letter first), an
over-long result is refused or with ``truncate=True`` cut at a word, and the
result is always a value ``SlugField`` accepts.
"""

from hyperdjango.fields import SlugField
from hyperdjango.orgs import OrgValidationError, normalize_slug
from hyperdjango.slugs import SlugError, slugify
from hyperdjango.testkit import check, finish, run_main


def _refused(text: str, **kwargs: int | bool) -> str:
    try:
        slugify(text, **kwargs)  # type: ignore[arg-type]  # kwargs are the knobs
    except SlugError as exc:
        return str(exc)
    return ""


def test_ascii_folding() -> None:
    for text, want in (
        ("Hello World", "hello-world"),
        ("Hello, World!", "hello-world"),
        ("hello   world", "hello-world"),
        ("  Hello World  ", "hello-world"),
        ("hello-world", "hello-world"),
        ("--a--b--", "a-b"),
        ("item 123", "item-123"),
        ("snake_case", "snake-case"),
    ):
        got = slugify(text)
        check(f"{text!r} -> {want!r}", got == want, got)


def test_a_letter_is_never_deleted() -> None:
    for text, char in (
        ("аcme", "U+0430"),  # a Cyrillic a
        ("Café", "U+00E9"),
        ("日本語", "U+65E5"),
        ("ac​me", "U+200B"),  # zero-width space
        ("a‮b", "U+202E"),  # right-to-left override
        ("a\tb", "U+0009"),
    ):
        why = _refused(text)
        check(f"{text!r} is refused naming {char}", char in why, why)
    for text, char in (
        ("аcme", "U+0430"),
        ("日本語", "U+65E5"),
        ("a​b", "U+200B"),
    ):
        why = _refused(text, transliterate=True)
        check(f"transliterate still refuses {text!r} ({char})", char in why, why)


def test_transliteration() -> None:
    for text, want in (
        ("Café", "cafe"),
        ("Ärger über Bäume", "arger-uber-baume"),
        ("Žižek on Ideology", "zizek-on-ideology"),
        ("Crème Brûlée", "creme-brulee"),
        ("Don’t panic — read this", "don-t-panic-read-this"),
        ("ﬁle", "file"),  # a ligature NFKD splits
        ("50 km", "50-km"),  # a no-break space separates
    ):
        got = slugify(text, transliterate=True)
        check(f"transliterate {text!r} -> {want!r}", got == want, got)


def test_length_and_emptiness() -> None:
    why = _refused("a" * 51)
    check("over max_length is refused without truncate", "at most 50" in why, why)
    check(
        "truncate cuts a single long word at max_length",
        slugify("a" * 100, max_length=10, truncate=True) == "a" * 10,
    )
    check(
        "truncate cuts at a word",
        slugify("Very Long Title Here", max_length=10, truncate=True) == "very-long",
        slugify("Very Long Title Here", max_length=10, truncate=True),
    )
    check(
        "truncate leaves no trailing hyphen",
        slugify("hello-world-foo", max_length=6, truncate=True) == "hello",
    )
    for text in ("", "   ", "!!!", "---"):
        check(f"{text!r} is refused (no letter)", "no letter" in _refused(text))
    check("max_length 0 is refused", "at least 1" in _refused("a", max_length=0))


def test_every_slug_is_a_slugfield_value() -> None:
    field = SlugField(max_length=80)
    for text in (
        "Hello, World!",
        "Ärger über Bäume",
        "Don’t panic — read this",
        "x" * 200,
        "a b c d e f g h i j k l m n o p q r s t u v w x y z " * 5,
    ):
        slug = slugify(text, max_length=80, transliterate=True, truncate=True)
        accepted = True
        try:
            field.validate(slug)
        except ValueError:
            accepted = False
        check(f"SlugField accepts the slug of {text[:20]!r}", accepted, slug)


def test_orgs_is_the_same_rule() -> None:
    check("orgs folds ASCII punctuation", normalize_slug("Acme  Inc!") == "acme-inc")
    for raw in ("аcme", "a" * 64, "..."):
        refused = False
        try:
            normalize_slug(raw)
        except OrgValidationError:
            refused = True
        check(f"orgs refuses {raw[:10]!r} as slugify does", refused)
        check(
            f"and slugify refuses it too ({raw[:10]!r})",
            bool(_refused(raw, max_length=63)),
        )


def main() -> bool:
    test_ascii_folding()
    test_a_letter_is_never_deleted()
    test_transliteration()
    test_length_and_emptiness()
    test_every_slug_is_a_slugfield_value()
    test_orgs_is_the_same_rule()
    return finish()


if __name__ == "__main__":
    run_main(main)
