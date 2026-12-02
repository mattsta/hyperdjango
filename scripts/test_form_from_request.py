#!/usr/bin/env python3
# hyper-test: unit
"""A ``Form`` is bound straight from a request, by the platform's body rule.

What was wrong. ``Form`` took only a ready-made ``data`` dict, so every handler
that bound one wrote its own adapter from ``await request.form()`` — the forms
demo carried ``_form_data_from_request``, which kept the FIRST of any repeated
values (a scalar sent twice was silently half-read, a multi-valued field could
never receive more than one value), passed the CSRF token through as data, and
never reached the uploaded files at all. The JSON validation endpoint bound the
parsed JSON as-is, so a JSON array body crashed the form instead of being
refused.

What the fix is. ``Form.from_request(request)`` reads the body by content type
as ``hyperdjango.body.read_body`` does and sorts the values with the same rule
(``body.split_form_fields``): a multi-valued field (``MultipleChoiceField``)
takes every value, a single-valued field sent more than once is that field's
error by name, the CSRF token is dropped, and a multipart body's files go to
``FileField``s. A body that cannot be read — JSON that does not parse, a JSON
value that is not an object, form bytes that are not UTF-8 — is the unified
400, not a form error.

What this proves. For urlencoded, multipart and JSON bodies: the cleaned values
a handler gets; repeated keys reaching a multi-valued field as the whole list;
a scalar sent twice (repeated key, or a JSON array) refused on that field with
no value kept; the CSRF token absent from the bound data unless the form
declares it; an uploaded file reaching the ``FileField`` with its bytes, and a
disallowed one refused on the field; each malformed body answered 400.

Measured peak RSS: 167 MB (run JSON peak_rss_mb).
"""

from hyperdjango import HyperApp, Response
from hyperdjango.forms import (
    CharField,
    FileField,
    Form,
    FormMeta,
    HiddenField,
    IntegerField,
    MultipleChoiceField,
)
from hyperdjango.standalone_middleware import CSRF_FORM_FIELD
from hyperdjango.testing import TestClient
from hyperdjango.testkit import check, finish, run_main
from hyperdjango.uploads import UploadPolicy

URLENCODED = {"content-type": "application/x-www-form-urlencoded"}


class NoteForm(Form):
    name = CharField(max_length=40)
    age = IntegerField(required=False)
    tags = MultipleChoiceField(
        choices=[("a", "A"), ("b", "B"), ("c", "C")], required=False
    )
    upload = FileField(
        required=False,
        policy=UploadPolicy(types={"txt": "text/plain"}, max_file_bytes=1024),
    )


# A form that declares the CSRF field name as its own field. Built through the
# metaclass by name because the field name is the platform's constant, not an
# identifier written in a class body.
TokenForm = FormMeta(
    "TokenForm", (Form,), {"name": CharField(), CSRF_FORM_FIELD: HiddenField()}
)


app = HyperApp(title="form-from-request")


def _outcome(form: Form) -> dict[str, object]:
    valid = form.is_valid()
    cleaned: dict[str, object] = {}
    for key, value in form.cleaned_data.items():
        if key == "upload" and value is not None:
            cleaned[key] = {"filename": value.name, "data": value.data.decode()}
        else:
            cleaned[key] = value
    return {
        "valid": valid,
        "errors": form.errors,
        "cleaned": cleaned,
        "data_keys": sorted(form.data),
    }


@app.post("/note")
async def note(request):
    return Response.json(_outcome(await NoteForm.from_request(request)))


@app.post("/token")
async def token(request):
    return Response.json(_outcome(await TokenForm.from_request(request)))


def _multipart(parts: list[tuple[str, str | None, bytes]]) -> tuple[bytes, str]:
    """A multipart body with repeated names allowed (TestClient's builder
    takes a dict, which cannot repeat a key)."""
    boundary = "formfromrequestboundary"
    chunks: list[bytes] = []
    for name, filename, content in parts:
        disposition = f'form-data; name="{name}"'
        head = f"--{boundary}\r\nContent-Disposition: {disposition}"
        if filename is not None:
            head += f'; filename="{filename}"\r\nContent-Type: text/plain'
        chunks.append(head.encode() + b"\r\n\r\n" + content + b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks), f"multipart/form-data; boundary={boundary}"


def test_urlencoded(client: TestClient) -> None:
    print("\n── urlencoded ──")
    r = client.post(
        "/note",
        data=f"name=Al&age=5&tags=a&tags=c&{CSRF_FORM_FIELD}=tok",
        headers=URLENCODED,
    )
    got = r.json()
    check("a urlencoded body binds and validates", got["valid"] is True, repr(got))
    check(
        "its text is cleaned to the field types",
        got["cleaned"]["name"] == "Al" and got["cleaned"]["age"] == 5,
        repr(got),
    )
    check(
        "a multi-valued field takes every repeated value, in order",
        got["cleaned"]["tags"] == ["a", "c"],
        repr(got),
    )
    check(
        "the CSRF token is not part of the bound data",
        CSRF_FORM_FIELD not in got["data_keys"],
        repr(got),
    )

    r = client.post("/note", data="name=first&name=second", headers=URLENCODED)
    got = r.json()
    check(
        "a scalar sent twice is refused on that field by name",
        got["valid"] is False
        and got["errors"].get("name") == ["Expected one value, got 2"],
        repr(got),
    )
    check(
        "and neither of its values is kept",
        "name" not in got["cleaned"] and "name" not in got["data_keys"],
        repr(got),
    )

    r = client.post("/note", data="name=Al&tags=a&tags=zzz", headers=URLENCODED)
    got = r.json()
    check(
        "a multi-valued field refuses a value outside its choices",
        got["valid"] is False and "tags" in got["errors"],
        repr(got),
    )

    r = client.post("/token", data=f"name=x&{CSRF_FORM_FIELD}=kept", headers=URLENCODED)
    got = r.json()
    check(
        "a form that declares the CSRF field name keeps its value",
        got["valid"] is True and got["cleaned"].get(CSRF_FORM_FIELD) == "kept",
        repr(got),
    )


def test_multipart(client: TestClient) -> None:
    print("\n── multipart ──")
    body, content_type = _multipart(
        [
            ("name", None, b"Bea"),
            ("tags", None, b"b"),
            ("tags", None, b"a"),
            (CSRF_FORM_FIELD, None, b"tok"),
            ("upload", "notes.txt", b"file bytes"),
        ]
    )
    r = client.post("/note", data=body, headers={"content-type": content_type})
    got = r.json()
    check("a multipart body binds and validates", got["valid"] is True, repr(got))
    check(
        "its text fields are read, repeated keys to the multi-valued field",
        got["cleaned"]["name"] == "Bea" and got["cleaned"]["tags"] == ["b", "a"],
        repr(got),
    )
    check(
        "the uploaded file reaches the FileField with its bytes",
        got["cleaned"]["upload"] == {"filename": "notes.txt", "data": "file bytes"},
        repr(got),
    )
    check(
        "the CSRF token is not part of the bound data",
        CSRF_FORM_FIELD not in got["data_keys"],
        repr(got),
    )

    body, content_type = _multipart(
        [("name", None, b"Bea"), ("upload", "evil.exe", b"MZ")]
    )
    r = client.post("/note", data=body, headers={"content-type": content_type})
    got = r.json()
    check(
        "a file the FileField does not allow is refused on that field",
        got["valid"] is False and "upload" in got["errors"],
        repr(got),
    )

    body, content_type = _multipart([("name", None, b"one"), ("name", None, b"two")])
    r = client.post("/note", data=body, headers={"content-type": content_type})
    got = r.json()
    check(
        "a multipart scalar sent twice is refused on that field by name",
        got["valid"] is False
        and got["errors"].get("name") == ["Expected one value, got 2"],
        repr(got),
    )


def test_json(client: TestClient) -> None:
    print("\n── JSON ──")
    r = client.post(
        "/note",
        json={"name": "Cy", "age": 9, "tags": ["c"], CSRF_FORM_FIELD: "tok"},
    )
    got = r.json()
    check(
        "a JSON object binds and validates",
        got["valid"] is True
        and got["cleaned"]["name"] == "Cy"
        and got["cleaned"]["age"] == 9
        and got["cleaned"]["tags"] == ["c"],
        repr(got),
    )
    check(
        "the CSRF token is not part of the bound data",
        CSRF_FORM_FIELD not in got["data_keys"],
        repr(got),
    )

    r = client.post("/note", json={"name": ["a", "b"]})
    got = r.json()
    check(
        "a JSON array for a single-valued field is refused on it by name",
        got["valid"] is False
        and got["errors"].get("name") == ["Expected one value, got 2"],
        repr(got),
    )

    r = client.post("/note", json={"name": "Cy", "tags": "a"})
    got = r.json()
    check(
        "a JSON scalar for a multi-valued field is refused on it",
        got["valid"] is False
        and got["errors"].get("tags") == ["Enter a list of values"],
        repr(got),
    )


def test_malformed(client: TestClient) -> None:
    print("\n── malformed bodies ──")
    r = client.post(
        "/note", data=b"{not json", headers={"content-type": "application/json"}
    )
    check("a JSON body that does not parse is a 400", r.status == 400, str(r.status))

    r = client.post("/note", json=["name", "Al"])
    check(
        "a JSON value that is not an object is a 400 naming what it got",
        r.status == 400 and "list" in r.json().get("detail", ""),
        repr(r.json()),
    )

    r = client.post("/note", data=b"name=\xff\xfe", headers=URLENCODED)
    check(
        "a urlencoded body that is not UTF-8 is a 400", r.status == 400, str(r.status)
    )


def main() -> int:
    client = TestClient(app)
    test_urlencoded(client)
    test_multipart(client)
    test_json(client)
    test_malformed(client)
    return finish()


if __name__ == "__main__":
    run_main(main)
