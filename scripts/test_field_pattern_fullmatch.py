# hyper-test: unit
"""``Field(pattern=)`` holds the whole value to the pattern.

What was wrong. The validator applied a field's pattern with ``re.match``,
and a ``$`` anchor matches before a final newline, so every ``^...$`` pattern
in the services accepted one more value than it names: hypernews's vote
``direction`` ``"up\\n"`` passed ``^(up|down)$`` and was then counted as a
downvote (``1 if direction == "up" else -1``); hyperticket's role
``"agent\\n"`` passed ``^(admin|team_lead|agent)$`` and 500'd at
``AgentRole(...)``; a colour ``"#ffffff\\n"`` was stored. The patterns are
written with ``$`` because they are published in the OpenAPI document, where
they are ECMA regexes — ``\\Z`` is not one.

What the fix is. The engine full-matches a field's pattern
(``fullmatch``): the pattern text stays portable and a trailing newline is no
longer a free extra character. ``from_json_schema`` keeps JSON Schema's own
meaning — a schema ``pattern`` matches anywhere, and its ``$`` only at the
end — by wrapping what it imports.

What this proves: a ``^...$`` field refuses a trailing newline and an
embedded one, and keeps accepting its values; a pattern anchored only at the
start no longer accepts a longer value (the whole value is the pattern's); an
imported schema pattern matches anywhere, as the schema says, and its ``$``
still refuses a trailing newline.

Peak RSS: about 60 MB.
"""

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.schema_import import from_json_schema
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors


class Vote(BaseModel):
    direction: str = Field(pattern=r"^(up|down)$")


class Slug(BaseModel):
    slug: str = Field(pattern=r"^[a-z]+")


def _accepts(model: type[BaseModel], **data: str) -> bool:
    for build in (lambda: model(**data), lambda: model.model_validate(data)):
        try:
            build()
        except ValidationError, ValidationErrors:
            return False
    return True


def test_fields() -> None:
    print("\n── Field(pattern=) ──")
    check("a declared value passes", _accepts(Vote, direction="up"))
    check("a trailing newline is refused", not _accepts(Vote, direction="up\n"))
    check("an embedded newline is refused", not _accepts(Vote, direction="up\ndown"))
    check(
        "a start-anchored pattern holds the whole value",
        _accepts(Slug, slug="abc") and not _accepts(Slug, slug="abc-123"),
    )


def test_imported_schema_keeps_search_semantics() -> None:
    print("\n── from_json_schema ──")
    anywhere = from_json_schema(
        {
            "type": "object",
            "properties": {"code": {"type": "string", "pattern": "b"}},
            "required": ["code"],
        },
        name="Anywhere",
    )
    anchored = from_json_schema(
        {
            "type": "object",
            "properties": {"code": {"type": "string", "pattern": "^[a-z]+$"}},
            "required": ["code"],
        },
        name="Anchored",
    )
    check(
        "an unanchored schema pattern matches anywhere", _accepts(anywhere, code="abc")
    )
    check("…and still refuses a value without it", not _accepts(anywhere, code="xyz"))
    check("an anchored schema pattern holds", _accepts(anchored, code="ab"))
    check(
        "…and its $ is the end, as ECMA reads it: no trailing newline",
        not _accepts(anchored, code="ab\n"),
    )


def main() -> int:
    test_fields()
    test_imported_schema_keeps_search_semantics()
    return finish()


if __name__ == "__main__":
    run_main(main)
