# hyper-test: unit
"""One reader for a serializer-shaped request body.

What was wrong: two readers did one job. ``hyperdjango.orgs.serializers``
kept a ``read_body(request, Serializer)`` (JSON object or 400, the
serializer's ``errors`` map), while rest_api read ``await request.json()``
by hand in three handlers and answered with its own ``_invalid`` — a body
that was a JSON list or a scalar reached the serializer, and the refusal's
detail differed from the organizations API's for the same mistake.

What the fix is: ``hyperdjango.serializers.read_serializer_body(request,
Serializer, partial=)``, used by both.

What this proves: a valid object's validated fields come back; a list, a
scalar and a body that is not JSON are each a 400 before validation; a
field that fails is a 400 whose ``errors`` names it; ``partial`` accepts a
subset and an empty object.

Peak RSS: about 80 MB.
"""

import asyncio
from dataclasses import dataclass

from hyperdjango.exceptions import HTTPException
from hyperdjango.serializers import (
    SERIALIZER_REFUSAL_DETAIL,
    Serializer,
    SerializerField,
    read_serializer_body,
)
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.types import JSONValue


class _PostWrite(Serializer):
    title: str = SerializerField(min_length=1, max_length=20)
    views: int = SerializerField(min_value=0, required=False)


@dataclass(slots=True)
class _Body:
    """What the reader reads off a request: its JSON, or a parse failure."""

    document: JSONValue
    parses: bool = True

    async def json(self) -> JSONValue:
        if not self.parses:
            raise ValueError("not JSON")
        return self.document


def _refusal(body: _Body, *, partial: bool = False) -> HTTPException | None:
    try:
        asyncio.run(read_serializer_body(body, _PostWrite, partial=partial))
    except HTTPException as exc:
        return exc
    return None


def main() -> int:
    print("\n── read_serializer_body ──")
    fields = asyncio.run(read_serializer_body(_Body({"title": "Hello"}), _PostWrite))
    check(
        "a valid object's fields come back", fields == {"title": "Hello"}, str(fields)
    )
    for document, what in ((["title"], "a list"), ("Hello", "a scalar")):
        exc = _refusal(_Body(document))
        check(
            f"{what} is a 400 before validation",
            exc is not None and exc.status_code == 400 and "JSON object" in exc.detail,
        )
    exc = _refusal(_Body(None, parses=False))
    check(
        "a body that is not JSON is a 400", exc is not None and exc.status_code == 400
    )
    exc = _refusal(_Body({"title": ""}))
    check(
        "a field that fails is the 400 naming it",
        exc is not None
        and exc.detail == SERIALIZER_REFUSAL_DETAIL
        and "title" in (exc.errors or {}),
        "" if exc is None else str(exc.errors),
    )
    partial = asyncio.run(
        read_serializer_body(_Body({"views": 3}), _PostWrite, partial=True)
    )
    check("partial takes a subset", partial == {"views": 3}, str(partial))
    empty = asyncio.run(read_serializer_body(_Body({}), _PostWrite, partial=True))
    check("partial takes an empty object", empty == {}, str(empty))
    return finish()


if __name__ == "__main__":
    run_main(main)
