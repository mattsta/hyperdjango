"""Every ipaddress value is its str() in every JSON writer mode that writes one, and refused by name in a parameter.

# hyper-test: unit

Run: uv run hyper-test json_writer_ipaddress_every_mode

What was wrong
--------------
The native JSON writer (json_writer.zig ``serializeMode``) wrote an
``ipaddress`` address, network or interface as its ``str`` only in the model
mode (the walk behind ``model_dump_json``). A response body
(``fast_json_dumps``, ``Response.json``) and a template's ``tojson`` sent the
value down the generic fallbacks: an address (slotted, no ``__dict__``) was
refused as "not JSON serializable", and a network or an interface — which keep
computed properties in an instance ``__dict__`` — was written as that dict,
its internal attributes, or refused on the address nested inside it. An
``inet`` column reads a shorter prefix back as an interface, so a row read
from the database could not be sent as a response body.

What the platform does now
--------------------------
In the response, template and model modes each of the six classes
(``IPv4Address``, ``IPv6Address``, ``IPv4Network``, ``IPv6Network``,
``IPv4Interface``, ``IPv6Interface``) is written as its ``str``, which the
class's own constructor reads back as the same value (prefix kept). A bind
parameter still refuses every one by name: a stored document is read back
untyped, so the value would come back as text.

Peak RSS: under 60 MB — every document is a few dozen bytes.
"""

from __future__ import annotations

import ipaddress
import json

from hyperdjango.native import fast_json_dumps, fast_json_loads, json_dumps_bind
from hyperdjango.response import Response
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.validation.core import BaseModel

type IpValue = (
    ipaddress.IPv4Address
    | ipaddress.IPv6Address
    | ipaddress.IPv4Network
    | ipaddress.IPv6Network
    | ipaddress.IPv4Interface
    | ipaddress.IPv6Interface
)

VALUES: tuple[IpValue, ...] = (
    ipaddress.IPv4Address("192.0.2.1"),
    ipaddress.IPv6Address("2001:db8::1"),
    ipaddress.IPv4Network("192.0.2.0/24"),
    ipaddress.IPv6Network("2001:db8::/64"),
    ipaddress.IPv4Interface("10.1.2.3/24"),
    ipaddress.IPv6Interface("2001:db8::dead:beef/64"),
    # The full width: an interface still, and still its own text.
    ipaddress.IPv4Interface("10.1.2.3/32"),
    ipaddress.IPv6Interface("2001:db8::1/128"),
)

_TEMPLATES = TemplateEngine()


class V4Box(BaseModel):
    value: ipaddress.IPv4Address


class V6Box(BaseModel):
    value: ipaddress.IPv6Address


class V4NetBox(BaseModel):
    value: ipaddress.IPv4Network


class V6NetBox(BaseModel):
    value: ipaddress.IPv6Network


class V4IfaceBox(BaseModel):
    value: ipaddress.IPv4Interface


class V6IfaceBox(BaseModel):
    value: ipaddress.IPv6Interface


_BOX: dict[type, type[BaseModel]] = {
    ipaddress.IPv4Address: V4Box,
    ipaddress.IPv6Address: V6Box,
    ipaddress.IPv4Network: V4NetBox,
    ipaddress.IPv6Network: V6NetBox,
    ipaddress.IPv4Interface: V4IfaceBox,
    ipaddress.IPv6Interface: V6IfaceBox,
}


def _read_back(value: IpValue, text: str) -> IpValue:
    """The class's own constructor over the written text."""
    return type(value)(text)


def _label(value: IpValue) -> str:
    return f"{type(value).__name__}({value})"


def test_response_body() -> None:
    for value in VALUES:
        for writer, write in (
            ("fast_json_dumps", fast_json_dumps),
            ("Response.json", lambda v: Response.json(v).body),
        ):
            try:
                body = write({"v": value, "rows": [value]})
            except (TypeError, ValueError) as exc:
                check(f"{writer} writes {_label(value)}", False, f"{exc}")
                continue
            want = json.dumps({"v": str(value), "rows": [str(value)]}).replace(" ", "")
            text = body.decode("utf-8")
            check(f"{writer} writes {_label(value)} as its str", text == want, text)
            back = fast_json_loads(body)["v"]
            check(
                f"{writer}: {_label(value)} reads back through its class",
                _read_back(value, back) == value,
                repr(back),
            )


def test_template_tojson() -> None:
    for value in VALUES:
        try:
            text = _TEMPLATES.render_string("{{ v|tojson }}", {"v": {"v": value}})
        except (TypeError, ValueError) as exc:
            check(f"tojson writes {_label(value)}", False, f"{exc}")
            continue
        # tojson HTML-escapes nothing in these texts; json.dumps' own spelling.
        want = json.dumps({"v": str(value)})
        check(f"tojson writes {_label(value)} as its str", text == want, text)


def test_model_form() -> None:
    for value in VALUES:
        box = _BOX[type(value)]
        text = box(value=value).model_dump_json()
        check(
            f"model_dump_json writes {_label(value)} as its str",
            text == json.dumps({"value": str(value)}).replace(" ", ""),
            text,
        )
        back = box.model_validate_json(text).value
        check(
            f"model_dump_json: {_label(value)} reads back the same value and type",
            back == value and type(back) is type(value),
            repr(back),
        )
        # The model inside a response body is its own JSON form.
        check(
            f"fast_json_dumps of a model holding {_label(value)} is its JSON form",
            fast_json_dumps(box(value=value)).decode("utf-8") == text,
        )


def test_bind_refuses_by_name() -> None:
    for value in VALUES:
        try:
            written = json_dumps_bind({"v": value})
        except (TypeError, ValueError) as exc:
            check(
                f"json_dumps_bind refuses {_label(value)} by name",
                type(value).__name__ in str(exc),
                str(exc),
            )
        else:
            check(f"json_dumps_bind refuses {_label(value)} by name", False, written)


def main() -> bool:
    test_response_body()
    test_template_tojson()
    test_model_form()
    test_bind_refuses_by_name()
    return finish()


if __name__ == "__main__":
    run_main(main)
