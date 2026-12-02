"""A model handed to any JSON writer is written as its own JSON form, in the response, bind and model modes alike.

# hyper-test: unit

Run: uv run hyper-test json_writer_model_form_every_mode

What was wrong
--------------
The native JSON writer (json_writer.zig ``serializeMode``) wrote a platform
model as its own JSON form, ``model_dump(mode="json")``, only in the model mode
(the walk behind ``model_dump_json``). A response body (``fast_json_dumps``,
``Response.json``) and a template's ``tojson`` wrote it through its plain
``model_dump()``: Python values with the model's field types gone, so a
``dict[int, V]`` field — whose keys the model's own JSON form spells as text —
was refused as a non-str key, and a timedelta, an address or a zoned datetime
took the response writer's generic spelling rather than the one the model
reads back. The bind mode (``json_dumps_bind``, a json/jsonb parameter)
refused a model outright as "not a JSON value".

What the platform does now
--------------------------
In every mode a platform model is its ``model_dump(mode="json")``, and that
form is then held to the mode's own rules: a bind parameter still refuses a
NaN inside it by name.

What this proves
----------------
A model with a spelled-key field, a timedelta, a zoned datetime, an address,
a computed field and an excluded field — on its own and inside an untyped
dict and list — is written by ``fast_json_dumps`` and by ``json_dumps_bind``
as exactly the bytes of ``model_dump_json``, and reads back through
``model_validate_json`` as the model that went in; a NaN inside a model is the
bare token in a body and a named refusal in a parameter.

Peak RSS: under 60 MB — every document is a few hundred bytes.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import json
import math
import zoneinfo

from hyperdjango.native import fast_json_dumps, json_dumps_bind
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel, Field
from hyperdjango.validation.core.functional_validators import computed_field

NEW_YORK = zoneinfo.ZoneInfo("America/New_York")


class Keyed(BaseModel):
    keys: dict[int, str]
    span: dt.timedelta
    when: dt.datetime
    host: ipaddress.IPv4Address
    secret: str = Field(default="s", exclude=True)

    @computed_field
    @property
    def key_count(self) -> int:
        return len(self.keys)


class Measured(BaseModel):
    value: float


def _keyed() -> Keyed:
    return Keyed(
        keys={1: "a", -2: "b"},
        span=dt.timedelta(days=1, microseconds=1),
        when=dt.datetime(2024, 11, 3, 1, 30, fold=1, tzinfo=NEW_YORK),
        host=ipaddress.IPv4Address("192.0.2.1"),
    )


def _compact(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def test_every_writer_writes_the_model_json_form() -> None:
    model = _keyed()
    own = model.model_dump_json()
    for writer_name, write in (
        ("fast_json_dumps", fast_json_dumps),
        ("json_dumps_bind", json_dumps_bind),
    ):
        try:
            written = write(model).decode("utf-8")
        except (TypeError, ValueError) as exc:
            written = f"REFUSED {type(exc).__name__}: {exc}"
        check(
            f"{writer_name}: a model is its model_dump_json bytes",
            written == own,
            f"{written}\nwant {own}",
        )
        back = Keyed.model_validate_json(written) if written == own else None
        check(
            f"{writer_name}: the document reads back as the model",
            back is not None
            and back.keys == model.keys
            and back.span == model.span
            and back.when == model.when
            and back.when.tzinfo == NEW_YORK
            and back.host == model.host,
            repr(back),
        )
        try:
            boxed = write({"m": model, "rows": [model]}).decode("utf-8")
        except (TypeError, ValueError) as exc:
            boxed = f"REFUSED {type(exc).__name__}: {exc}"
        want = f'{{"m":{own},"rows":[{own}]}}'
        check(
            f"{writer_name}: a model inside a dict and a list is its JSON form",
            boxed == want,
            f"{boxed}\nwant {want}",
        )


def test_the_json_form_withholds_and_computes() -> None:
    written = json.loads(fast_json_dumps(_keyed()))
    check(
        "the excluded field is withheld from a response body",
        "secret" not in written,
        repr(written),
    )
    check(
        "the computed field is written in a response body",
        written.get("key_count") == 2,
        repr(written),
    )


def test_nan_in_a_model_keeps_each_mode_rule() -> None:
    model = Measured(value=math.nan)
    body = fast_json_dumps({"m": model}).decode("utf-8")
    check(
        "a NaN in a model is the bare token in a body",
        body == '{"m":{"value":NaN}}',
        body,
    )
    try:
        written = json_dumps_bind({"m": model}).decode("utf-8")
    except ValueError as exc:
        check(
            "a NaN in a model is refused by name in a parameter",
            "holds the float NaN" in str(exc),
            str(exc),
        )
    else:
        check("a NaN in a model is refused by name in a parameter", False, written)
    finite = json_dumps_bind({"m": Measured(value=-0.0)}).decode("utf-8")
    check(
        "a finite model in a parameter is its JSON form",
        finite == _compact({"m": {"value": -0.0}}),
        finite,
    )


def main() -> bool:
    test_every_writer_writes_the_model_json_form()
    test_the_json_form_withholds_and_computes()
    test_nan_in_a_model_keeps_each_mode_rule()
    return finish()


if __name__ == "__main__":
    run_main(main)
