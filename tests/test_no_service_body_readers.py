"""Validation gate: no bundled service hand-writes a request-body reader.

Five services each carried their own ``validate_form(request, schema_cls)``: read
``request.form()``, flatten the value lists by keeping the first value, drop the
CSRF field, hand the result to ``schema_cls.model_validate_strings``. One also
kept a ``validate_json`` beside it. Every copy silently kept one of two values
sent for a scalar field, none of them fed OpenAPI or the native pre-validation,
and a sixth service writing its own would have been a sixth dialect of the
same thing. The platform reads request bodies itself now (``hyperdjango.body``):
a handler parameter typed as a validation model is read — JSON or a form, by
content type — and validated before the handler runs, and ``read_body(request,
Model)`` is the same reader for a handler that answers its own refusal.

This gate holds services to that. A function under ``services/`` is a
hand-written body reader when it is named like one (``validate_form``,
``validate_json``, ``validate_body``, ``parse_form``, ``form_data_from_request``,
with or without a leading underscore) or has the shape of one:

* it awaits a request's ``form()`` or ``json()`` and validates what it read
  with a model class it was handed as a parameter
  (``schema_cls.model_validate…``);
* it keeps the first of a list — ``isinstance(v, list)`` and ``v[0]`` on the
  same name — which is how a hand-written form adapter flattens the parsed
  form's value lists, silently dropping a value sent twice (the forms demo's
  ``_form_data_from_request``, and the ``title`` its attachment API read);
* it awaits a request's ``form()`` or ``files()`` and walks the result's
  ``.items()`` to build its own mapping — the adapter's other half. A
  ``Form`` reads a body with ``Form.from_request``, which applies the one
  rule to text fields and uploads alike.
The allowlist names the sites that predate the platform reader and are being
migrated; it only shrinks — an entry whose function is gone fails here, so the
list is emptied as the services move.

A handler that reads ``await request.json()`` / ``form()``
itself — no helper, no model handed in — is the inline form of the same
thing: an ``isinstance`` ladder, ``body.get`` on whatever arrived, a
hand-written 400 without the ``errors`` map. Every such read under
``services/`` is declared in ``_RAW_READS`` with the reason the body is not a
validation model: a wire format a domain parser owns, a serializer that is
the reader, a benchmark of the raw read. A new one fails until it is either a
typed parameter / ``read_body`` or declared with its reason.
"""

import ast
import sys
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "scripts"))

from _treescan import read_source, repo_files, shipped  # noqa: E402

SERVICES = REPO_ROOT / "services"

#: Names that are a hand-written body reader whatever their body does.
_READER_NAMES = frozenset(
    {
        "validate_form",
        "validate_json",
        "validate_body",
        "parse_form",
        "form_data_from_request",
    }
)

#: The request reads a body reader awaits.
_BODY_READS = frozenset({"form", "json"})

#: The request reads whose parsed mapping a form adapter walks.
_FORM_READS = frozenset({"form", "files"})

#: The validation calls a body reader makes on the model it was handed.
_VALIDATE_CALLS = frozenset({"model_validate", "model_validate_strings"})

#: (path under services/, function name) → why it is still here. Only shrinks.
_MIGRATING: dict[tuple[str, str], str] = {}

#: The request reads a handler may make itself only when declared below.
#: ``files()`` is not one: uploads are read there by design (hyperdjango.body).
_RAW_READS_OF_REQUEST = frozenset({"json", "form"})

#: The names a handler's request goes by without an annotation saying so.
_REQUEST_NAMES = frozenset({"request"})

_POLICY_LANGUAGE = (
    "the body is the routing policy language (OpenRouter's `provider` / "
    "`max_price` vocabulary), read by its strict parser; refusals are that "
    "language's documented taxonomy (errors.body / policy / unknown_codes / "
    "policy_widens), shared with accept"
)
_JWS = (
    "the body is a peer router's signed JWS: its exact bytes are what the "
    "signature covers, verified before anything in it is read; a parsed and "
    "re-serialised body would not verify"
)

#: (path under services/, function name) → why that handler reads the raw
#: body itself. Only shrinks: a function that no longer reads fails here.
_RAW_READS: frozendict[tuple[str, str], str] = frozendict(
    {
        ("marketplace/routing_api.py", "put"): _POLICY_LANGUAGE,
        (
            "marketplace/routing_api.py",
            "api_routing_policy_effective",
        ): _POLICY_LANGUAGE,
        ("marketplace/bids_api.py", "put"): _POLICY_LANGUAGE,
        ("marketplace/gateway.py", "v1_chat_completions"): (
            "the OpenAI chat-completions wire format, read by `parse_chat` "
            "against the body's byte length; the gateway answers in OpenAI's "
            "error shape, not the platform's"
        ),
        ("marketplace/federation/api.py", "irx_receipts"): _JWS,
        ("marketplace/federation/api.py", "irx_cancel"): _JWS,
        ("marketplace/federation/api.py", "irx_wake"): _JWS,
        ("hyperpager/integration_api.py", "webhook"): (
            "the body is a monitoring source's own JSON, read by the "
            "integration key's declared mapping (services/hyperpager/mapping.py), "
            "which names each refusal by event and field"
        ),
        ("hyperpager/integration_api.py", "sns"): (
            "the body is an Amazon SNS message (sent as text/plain), read by "
            "hyperdjango.sns, whose signature check covers its exact fields"
        ),
        ("benchmark_app/app.py", "body_echo"): (
            "measures the raw JSON read and echo; a model would measure "
            "validation instead"
        ),
    }
)


@dataclass(frozen=True, slots=True)
class RawRead:
    """A ``request.json()`` / ``form()`` call a service makes."""

    path: str
    function: str
    line: int


def raw_reads_in(source: str, path: str) -> list[RawRead]:
    """Every raw request-body read in ``source`` — ``.json()`` / ``.form()``
    called, or ``.body`` read — on the request, named by its innermost
    enclosing function. The request is ``request``, or a parameter annotated
    ``Request`` under any name (a ``.body`` of anything
    else is a model's field, not a request's)."""
    found: list[RawRead] = []

    def visit(node: ast.AST, function: str, receivers: frozenset[str]) -> None:
        for child in ast.iter_child_nodes(node):
            name, held = function, receivers
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef)):
                name = child.name
                params = child.args.posonlyargs + child.args.args
                held = _REQUEST_NAMES | frozenset(
                    a.arg
                    for a in params
                    if a.annotation is not None
                    and ast.unparse(a.annotation).rsplit(".", 1)[-1] == "Request"
                )
            elif (
                isinstance(child, ast.Call)
                and isinstance(child.func, ast.Attribute)
                and child.func.attr in _RAW_READS_OF_REQUEST
                and isinstance(child.func.value, ast.Name)
                and child.func.value.id in receivers
            ) or (
                isinstance(child, ast.Attribute)
                and child.attr == "body"
                and isinstance(child.ctx, ast.Load)
                and isinstance(child.value, ast.Name)
                and child.value.id in receivers
            ):
                found.append(RawRead(path=path, function=function, line=child.lineno))
            visit(child, name, held)

    visit(ast.parse(source), "<module>", _REQUEST_NAMES)
    return found


def _service_raw_reads() -> list[RawRead]:
    tracked = repo_files(REPO_ROOT)
    found: list[RawRead] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(raw_reads_in(source, path.relative_to(SERVICES).as_posix()))
    return found


@dataclass(frozen=True, slots=True)
class Reader:
    """A service function that reads and validates a request body itself."""

    path: str
    name: str
    line: int


def _awaits_body_read(function: ast.AST) -> bool:
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and isinstance(node.value.func, ast.Attribute)
            and node.value.func.attr in _BODY_READS
        ):
            return True
    return False


def _validates_with_a_parameter(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
) -> bool:
    parameters = {a.arg for a in function.args.args + function.args.kwonlyargs}
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr in _VALIDATE_CALLS
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in parameters
        ):
            return True
    return False


def _keeps_first_of_a_list(function: ast.AST) -> bool:
    """``isinstance(v, list)`` and ``v[0]`` on one name: a value list flattened
    to its first value."""
    tested: set[str] = set()
    indexed: set[str] = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id == "isinstance"
            and len(node.args) == 2
            and isinstance(node.args[0], ast.Name)
            and isinstance(node.args[1], ast.Name)
            and node.args[1].id == "list"
        ):
            tested.add(node.args[0].id)
        elif (
            isinstance(node, ast.Subscript)
            and isinstance(node.value, ast.Name)
            and isinstance(node.slice, ast.Constant)
            and node.slice.value == 0
        ):
            indexed.add(node.value.id)
    return bool(tested & indexed)


def _walks_a_parsed_form(function: ast.AST) -> bool:
    """A name bound to ``await request.form()``/``files()`` whose ``.items()``
    the function iterates."""
    parsed: set[str] = set()
    for node in ast.walk(function):
        if (
            isinstance(node, ast.Assign)
            and len(node.targets) == 1
            and isinstance(node.targets[0], ast.Name)
            and isinstance(node.value, ast.Await)
            and isinstance(node.value.value, ast.Call)
            and isinstance(node.value.value.func, ast.Attribute)
            and node.value.value.func.attr in _FORM_READS
        ):
            parsed.add(node.targets[0].id)
    if not parsed:
        return False
    for node in ast.walk(function):
        if (
            isinstance(node, (ast.For, ast.AsyncFor, ast.comprehension))
            and isinstance(node.iter, ast.Call)
            and isinstance(node.iter.func, ast.Attribute)
            and node.iter.func.attr == "items"
            and isinstance(node.iter.func.value, ast.Name)
            and node.iter.func.value.id in parsed
        ):
            return True
    return False


def readers_in(source: str, path: str) -> list[Reader]:
    """Every hand-written body reader ``source`` defines."""
    found: list[Reader] = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        shaped = (
            (_awaits_body_read(node) and _validates_with_a_parameter(node))
            or _keeps_first_of_a_list(node)
            or _walks_a_parsed_form(node)
        )
        if node.name.lstrip("_") in _READER_NAMES or shaped:
            found.append(Reader(path=path, name=node.name, line=node.lineno))
    return found


def _service_readers() -> list[Reader]:
    tracked = repo_files(REPO_ROOT)
    found: list[Reader] = []
    for path in sorted(shipped(SERVICES, "*.py")):
        if path not in tracked:
            continue
        source = read_source(path)
        if source is None:
            continue
        found.extend(readers_in(source, path.relative_to(SERVICES).as_posix()))
    return found


def test_no_service_hand_writes_a_body_reader() -> None:
    offenders = [
        f"services/{r.path}:{r.line}: {r.name}"
        for r in _service_readers()
        if (r.path, r.name) not in _MIGRATING
    ]
    assert offenders == [], (
        "a service reads its request body through the platform: declare the "
        "body as a typed handler parameter (`async def h(request, body: "
        "MyModel)`), or call `hyperdjango.body.read_body(request, MyModel)` "
        "where the handler answers its own refusal:\n  " + "\n  ".join(offenders)
    )


def test_the_migrating_list_only_shrinks() -> None:
    present = {(r.path, r.name) for r in _service_readers()}
    stale = sorted(
        f"{path}::{name}" for path, name in _MIGRATING if (path, name) not in present
    )
    assert stale == [], (
        "these sites no longer define a body reader — remove them from "
        "_MIGRATING:\n  " + "\n  ".join(stale)
    )


def test_a_raw_body_read_is_declared() -> None:
    offenders = [
        f"services/{r.path}:{r.line}: {r.function} reads request.<body> itself"
        for r in _service_raw_reads()
        if (r.path, r.function) not in _RAW_READS
    ]
    assert offenders == [], (
        "declare the body as a typed handler parameter (`async def h(request, "
        "body: MyModel)`), or `read_body(request, MyModel)` where the handler "
        "answers or audits its own refusal — or, when the body is a wire "
        "format a domain parser owns, add it to _RAW_READS with that reason:"
        "\n  " + "\n  ".join(offenders)
    )


def test_the_declared_raw_reads_only_shrink() -> None:
    present = {(r.path, r.function) for r in _service_raw_reads()}
    stale = sorted(f"{p}::{f}" for p, f in _RAW_READS if (p, f) not in present)
    assert stale == [], (
        "these handlers no longer read the raw body — remove them from "
        "_RAW_READS:\n  " + "\n  ".join(stale)
    )


def test_the_raw_read_detector_fires() -> None:
    reads = raw_reads_in(
        "async def handler(request):\n"
        "    data = await request.json()\n"
        "    async def inner(request):\n"
        "        return await request.form()\n"
        "    return data\n"
        "def other(req):\n"
        "    return req.json()\n",
        "x.py",
    )
    # The innermost function names the read; a parameter not named
    # `request` is not a request (a client's response, a cached object).
    assert [(r.function, r.line) for r in reads] == [("handler", 2), ("inner", 4)]


def test_the_gate_sees_both_a_name_and_a_shape() -> None:
    by_name = readers_in("async def validate_form(request, s):\n    pass\n", "x.py")
    by_shape = readers_in(
        "async def read_it(request, schema):\n"
        "    data = await request.json()\n"
        "    return schema.model_validate(data)\n",
        "x.py",
    )
    inline = readers_in(
        "async def handler(request):\n"
        "    return NoteIn.model_validate(await request.json())\n",
        "x.py",
    )
    assert [r.name for r in by_name] == ["validate_form"]
    assert [r.name for r in by_shape] == ["read_it"]
    # The adapter the forms demo carried, and the inline flattening its
    # attachment API kept after the adapter went.
    adapter = readers_in(
        "def to_data(form_dict):\n"
        "    result = {}\n"
        "    for key, val in form_dict.items():\n"
        "        result[key] = val[0] if isinstance(val, list) else val\n"
        "    return result\n",
        "x.py",
    )
    inline_first = readers_in(
        "async def create(request):\n"
        "    form = await request.form()\n"
        "    title = form.get('title', 'Untitled')\n"
        "    if isinstance(title, list):\n"
        "        title = title[0]\n",
        "x.py",
    )
    walker = readers_in(
        "async def collect(request):\n"
        "    files = await request.files()\n"
        "    return {name: f for name, f in files.items()}\n",
        "x.py",
    )
    assert [r.name for r in adapter] == ["to_data"]
    assert [r.name for r in inline_first] == ["create"]
    assert [r.name for r in walker] == ["collect"]
    # A list checked and never flattened is not an adapter.
    checked = readers_in(
        "def keys_of(body):\n"
        "    keys = body.get('keys')\n"
        "    if not isinstance(keys, list):\n"
        "        raise ValueError(keys)\n"
        "    return keys\n",
        "x.py",
    )
    assert checked == []
    # A handler validating with a model it names is not a reader helper; the
    # typed parameter replaces it, but that is the migration's to do.
    assert inline == []
