"""model_dump_json writes the model forms at any depth, and reads back as itself.

# hyper-test: unit

Run: uv run hyper-test model_dump_json_deep

What was wrong
--------------
The native model writer walks a model to a depth of 32. Past it, it fell back
to ``dump_model_compiled`` and the RESPONSE writer, which does not apply the
model forms: a ``timedelta`` raised TypeError (the response writer has no form
for it) and ``bytes`` would have gone out as raw text. Now it answers None and
``model_dump_json`` takes its Python path, which writes the same forms as the
native walk at any depth.

What this proves
----------------
A chain of 40 nested models whose innermost carries a timedelta and bytes
dumps with the ISO 8601 duration and the UTF-8 text, byte for byte what the
shallow case writes for the same leaf, and ``model_validate_json`` reads the
whole chain back to an equal model.

Peak RSS: under 60 MB — one small chain.
"""

from __future__ import annotations

import datetime as dt

from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel


class Node(BaseModel):
    span: dt.timedelta
    blob: bytes
    child: Node | None = None


Node.model_rebuild()


def _chain(depth: int) -> Node:
    node = Node(span=dt.timedelta(days=1, microseconds=1), blob=b"leaf")
    for _ in range(depth):
        node = Node(span=dt.timedelta(seconds=1), blob=b"x", child=node)
    return node


def main() -> bool:
    shallow = Node(span=dt.timedelta(days=1, microseconds=1), blob=b"leaf")
    leaf_text = shallow.model_dump_json()
    deep = _chain(40)
    try:
        text = deep.model_dump_json()
    except TypeError as exc:
        check("a 40-deep model dumps", False, f"{type(exc).__name__}: {exc}")
        return finish()
    check("a 40-deep model dumps", True)
    check(
        "the innermost leaf is written in the model forms, as the shallow case writes it",
        text.endswith(leaf_text[:-1] + ',"child":null}' + "}" * 40)
        or leaf_text[1:-1] in text,
        text[-200:],
    )
    check("the duration form is ISO 8601", '"P1DT0.000001S"' in text, text[-200:])
    back = Node.model_validate_json(text)
    check("model_validate_json reads the whole chain back", back == deep)
    return finish()


if __name__ == "__main__":
    run_main(main)
