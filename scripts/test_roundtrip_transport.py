"""Round-trip audit, transport family: tokens, identifiers, URLs, cookies, messages, templates, caches.

# hyper-test: unit

Run: uv run hyper-test roundtrip_transport

What this holds
---------------
Every codec that carries a value across a boundary the platform owns — a
signed token (``TokenEngine.encode_data``/``decode_data``, ``encode_ref``/
``decode_ref``), a public identifier (``BaseEncoder`` int and bytes forms), a
URL component (``url_encode``/``url_decode`` for text, ``url_decode_bytes``
for octets), a query string
(``parse_query_string`` of what ``url_encode`` wrote), a cookie
(``Response.set_cookie`` → ``parse_cookies``), a channel message
(``Message.to_json_bytes`` → ``Message.from_json``), a template's ``tojson``
payload, a declared DAG's spec (``DagSpec.to_json``/``from_json``: each
node's arguments, as the definition row stores them), a job result kept in
a result store (``StoredResults.encode``/``decode``), a worker process's
spec (``MemberSpec.encode``/``decode``: the
database URL, queue and import paths a process fleet hands each worker
process), and the in-process cache — is run over the whole
``hyperdjango.testkit.roundtrip`` corpus. For every value the codec gives back
exactly that value or refuses it by name; a value it is not built for must be
refused, never stringified.

Peak RSS: under 100 MB — the largest single value is 64 KiB.
"""

from __future__ import annotations

import json
from collections.abc import Callable

from hyperdjango.cache import LocMemCache
from hyperdjango.channels import Message
from hyperdjango.jobs.asset_partitions import (
    DynamicPartitions,
    MultiPartitions,
    StaticPartitions,
    partitions_from_json,
)
from hyperdjango.jobs.dags import DagSpec, NodeSpec, check_json
from hyperdjango.jobs.fleet import MemberSpec, WorkerPlan
from hyperdjango.jobs.stored_results import StoredResults
from hyperdjango.native import (
    fast_json_dumps,
    fast_json_loads,
    parse_cookies,
    parse_query_string,
    url_decode,
    url_decode_bytes,
    url_encode,
)
from hyperdjango.public_id import BaseEncoder, IDConfig, IDManager, IDMode, KeySlot
from hyperdjango.response import Response
from hyperdjango.signing import SigningKey, TokenEngine
from hyperdjango.storage import MemoryStorage
from hyperdjango.templating import TemplateEngine
from hyperdjango.testkit import finish, run_main
from hyperdjango.testkit.roundtrip import (
    Codec,
    Kind,
    Sample,
    Value,
    lift_untyped,
    run_audit,
)

_ENGINE = TokenEngine(keys=[SigningKey(secret="r" * 64, version=0)])
_ALPHABET = "0123456789abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ"
_ENCODER = BaseEncoder(_ALPHABET)
_ID_ALPHABET = "4fqxvPFhX5wHjc3pMVRgWJ8mrG7QC692"
_ID_MANAGERS: dict[str, IDManager] = {
    "encoded": IDManager(
        config=IDConfig(mode=IDMode.ENCODED, alphabet=_ID_ALPHABET, offset=10000)
    ),
    "signed": IDManager(
        config=IDConfig(
            mode=IDMode.SIGNED,
            alphabet=_ID_ALPHABET,
            hmac_keys=[KeySlot(key="roundtrip-" + "s" * 32, offset=50000)],
        )
    ),
}
_TEMPLATES = TemplateEngine()
_CACHE = LocMemCache(max_size=16)
_RESULTS = StoredResults(MemoryStorage(), name="roundtrip_results")

_REFUSALS: tuple[type[BaseException], ...] = (
    TypeError,
    ValueError,
    OverflowError,
    UnicodeError,
    RecursionError,
)
_TEXT = frozenset({Kind.STR, Kind.STR_NUL, Kind.STR_LARGE})
_JSON_PRIMITIVES = frozenset(
    {
        Kind.NONE,
        Kind.BOOL,
        Kind.INT,
        Kind.INT64,
        Kind.BIGINT,
        Kind.FLOAT,
        Kind.NONFINITE,
        Kind.STR,
        Kind.STR_NUL,
    }
)
_JSON_DOCUMENTS = _JSON_PRIMITIVES | {
    Kind.LIST,
    Kind.DICT,
    Kind.NONFINITE_NESTED,
}


def _signed_data(sample: Sample) -> Value:
    token = _ENGINE.encode_data({"v": sample.value})
    decoded = _ENGINE.decode_data(token)
    if decoded is None:
        raise AssertionError("decode_data answered None for a token it just signed")
    return lift_untyped(sample, decoded["v"])


def _signed_ref(sample: Sample) -> Value:
    return lift_untyped(sample, _ENGINE.decode_ref(_ENGINE.encode_ref(sample.value)))


def _public_id(sample: Sample) -> Value:
    return lift_untyped(sample, _ENCODER.decode(_ENCODER.encode(sample.value)))


def _id_manager(mode: str) -> Callable[[Sample], Value]:
    manager = _ID_MANAGERS[mode]

    def trip(sample: Sample) -> Value:
        return lift_untyped(sample, manager.decode(manager.encode(sample.value)))

    return trip


def _public_id_bytes(sample: Sample) -> Value:
    value = sample.value
    if not isinstance(value, bytes):
        raise TypeError(f"encode_bytes takes bytes, not {type(value).__name__}")
    return _ENCODER.decode_to_bytes(_ENCODER.encode_bytes(value), len(value))


def _url(sample: Sample) -> Value:
    return lift_untyped(sample, url_decode(url_encode(sample.value)))


def _url_bytes(sample: Sample) -> Value:
    value = sample.value
    if not isinstance(value, bytes):
        raise TypeError(
            f"url_decode_bytes gives bytes back, not {type(value).__name__}"
        )
    return url_decode_bytes(url_encode(value))


def _query_string(sample: Sample) -> Value:
    parsed = parse_query_string("v=" + url_encode(sample.value))
    values = parsed["v"]
    if len(values) != 1:
        raise AssertionError(f"one v= pair parsed as {values!r}")
    return lift_untyped(sample, values[0])


def _cookie(sample: Sample) -> Value:
    response = Response()
    response.set_cookie("v", sample.value)
    pair = response.headers["set-cookie"].split(";", 1)[0]
    return lift_untyped(sample, parse_cookies(pair)["v"])


def _message(sample: Sample) -> Value:
    return lift_untyped(
        sample, Message.from_json(Message("c", sample.value).to_json_bytes()).data
    )


def _tojson(sample: Sample) -> Value:
    text = _TEMPLATES.render_string("{{ v|tojson }}", {"v": sample.value})
    return lift_untyped(sample, json.loads(text))


def _locmem(sample: Sample) -> Value:
    _CACHE.set("v", sample.value)
    return _CACHE.get("v")


_PLAN = WorkerPlan(
    database_url="postgres://localhost/roundtrip",
    capabilities=("cap",),
    priority_ceiling=1000,
    app_version=None,
    max_attempts=3,
    default_timeout_seconds=60,
    poll_interval_seconds=1.0,
    heartbeat_interval_seconds=1.0,
    job_threads=2,
    reload_jobs=False,
    job_packages=("pkg",),
    pool_max_size=12,
)


def _member_spec(sample: Sample) -> Value:
    """A worker process's spec carries text a deployment chose: the database
    URL (a password of any characters), queue names, import paths."""
    value = sample.value
    if not isinstance(value, str):
        raise TypeError(f"a worker spec's text is str, not {type(value).__name__}")
    spec = MemberSpec(plan=_PLAN, queue=value, index=0, sys_path=(value, "/srv/jobs"))
    back = MemberSpec.decode(spec.encode()[4:])
    if back.sys_path != spec.sys_path or back.plan != spec.plan:
        raise AssertionError(f"the spec came back changed: {back!r}")
    return lift_untyped(sample, back.queue)


def _dag_spec(sample: Sample) -> Value:
    """A declared DAG's spec carries each node's arguments into
    jorb_dag_definition.spec and every run's copy: refused at declaration when
    it has no JSON form (the declaration's own check), else given back
    exactly, through the JSON document the row stores."""
    check_json("a DAG node argument", sample.value)
    spec = DagSpec(
        (NodeSpec("n", "job", frozendict({"v": sample.value}), frozendict()),), ()
    )
    back = DagSpec.from_json(fast_json_loads(fast_json_dumps(spec.to_json())))
    if back.digest() != spec.digest():
        raise AssertionError(f"the spec came back as another version: {back!r}")
    return lift_untyped(sample, back.nodes[0].kwargs["v"])


def _stored_result(sample: Sample) -> Value:
    """A job's result kept in a result store (``@job(result_store=...)``) is
    its JSON document in the store's object, read back by every reader: a
    value with no JSON form is refused by name, as an inline result's bind
    refuses it; any other comes back exactly."""
    return lift_untyped(sample, _RESULTS.decode(_RESULTS.encode(sample.value)))


def _partitions(sample: Sample) -> Value:
    """An asset's partitions definition carries its static keys into
    jorb_asset.partitions, read back by every process that enumerates them:
    a key it cannot hold (a control character, '|', edge whitespace, past 255
    characters) is refused at declaration, by name; else given back exactly,
    through the JSON document the row stores -- alone and as a dimension."""
    value = sample.value
    if not isinstance(value, str):
        raise TypeError(f"a partition key is str, not {type(value).__name__}")
    static = StaticPartitions([value])
    definition = MultiPartitions(keys=static, sets=DynamicPartitions("sets"))
    back = partitions_from_json(fast_json_loads(fast_json_dumps(definition.to_json())))
    if back != definition:
        raise AssertionError(f"the definition came back changed: {back!r}")
    alone = partitions_from_json(fast_json_loads(fast_json_dumps(static.to_json())))
    assert isinstance(alone, StaticPartitions)
    return lift_untyped(sample, alone.keys[0])


def _codec(
    name: str,
    trip: Callable[[Sample], Value],
    carries: frozenset[Kind],
    covers: tuple[str, ...],
) -> Codec:
    return Codec(
        name=name, trip=trip, carries=carries, covers=covers, refusals=_REFUSALS
    )


CODECS: tuple[Codec, ...] = (
    _codec(
        "TokenEngine.encode_data → decode_data",
        _signed_data,
        _JSON_PRIMITIVES,
        (
            "hyperdjango/signing.py:TokenEngine.encode_data",
            "hyperdjango/signing.py:TokenEngine.decode_data",
        ),
    ),
    _codec(
        "TokenEngine.encode_ref → decode_ref",
        _signed_ref,
        _TEXT - {Kind.STR_LARGE},
        (
            "hyperdjango/signing.py:TokenEngine.encode_ref",
            "hyperdjango/signing.py:TokenEngine.decode_ref",
        ),
    ),
    _codec(
        "BaseEncoder.encode → decode",
        _public_id,
        frozenset({Kind.BIGINT}) - {Kind.BIGINT},
        (
            "hyperdjango/public_id.py:BaseEncoder.encode",
            "hyperdjango/public_id.py:BaseEncoder.decode",
        ),
    ),
    _codec(
        "IDManager.encode → decode (encoded)",
        _id_manager("encoded"),
        frozenset({Kind.INT, Kind.INT64}) - {Kind.INT, Kind.INT64},
        (
            "hyperdjango/public_id.py:IDManager.encode",
            "hyperdjango/public_id.py:IDManager.decode",
        ),
    ),
    _codec(
        "IDManager.encode → decode (signed)",
        _id_manager("signed"),
        frozenset(),
        ("hyperdjango/public_id.py:IDManager.encode",),
    ),
    _codec(
        "BaseEncoder.encode_bytes → decode_to_bytes",
        _public_id_bytes,
        frozenset({Kind.BYTES}),
        (
            "hyperdjango/public_id.py:BaseEncoder.encode_bytes",
            "hyperdjango/public_id.py:BaseEncoder.decode_to_bytes",
        ),
    ),
    _codec(
        "url_encode → url_decode",
        _url,
        _TEXT,
        ("zig/src/string_ops.zig:url_encode", "zig/src/string_ops.zig:url_decode"),
    ),
    _codec(
        "url_encode → url_decode_bytes",
        _url_bytes,
        frozenset({Kind.BYTES}),
        (
            "zig/src/string_ops.zig:url_encode",
            "zig/src/string_ops.zig:url_decode_bytes",
        ),
    ),
    _codec(
        "url_encode → parse_query_string",
        _query_string,
        _TEXT,
        ("zig/src/string_ops.zig:parse_query_string",),
    ),
    _codec(
        "Response.set_cookie → parse_cookies",
        _cookie,
        _TEXT,
        (
            "hyperdjango/response.py:Response.set_cookie",
            "hyperdjango/native/__init__.py:parse_cookies",
        ),
    ),
    _codec(
        "Message.to_json_bytes → Message.from_json",
        _message,
        _JSON_DOCUMENTS,
        (
            "hyperdjango/channels.py:Message.to_json_bytes",
            "hyperdjango/channels.py:Message.from_json",
        ),
    ),
    _codec(
        "template tojson → json.loads",
        _tojson,
        # An address, network or interface is its str (prefix kept).
        _JSON_DOCUMENTS | {Kind.IP, Kind.NETWORK, Kind.INTERFACE},
        ("zig/src/json_writer.zig:serializeForTemplate",),
    ),
    _codec(
        "DagSpec.to_json → from_json (a declared DAG's node arguments)",
        _dag_spec,
        # jsonb has no NaN or infinity: the declaration refuses them by name
        _JSON_DOCUMENTS - {Kind.NONFINITE, Kind.NONFINITE_NESTED},
        (
            "hyperdjango/jobs/dags.py:DagSpec.to_json",
            "hyperdjango/jobs/dags.py:DagSpec.from_json",
            "hyperdjango/jobs/dags.py:NodeSpec.to_json",
            "hyperdjango/jobs/dags.py:NodeSpec.from_json",
        ),
    ),
    _codec(
        "StoredResults.encode → decode (a job result kept in a store)",
        _stored_result,
        # jsonb's documents (no NaN or infinity: refused as the inline bind
        # refuses them), large text included -- what a store is for
        (_JSON_DOCUMENTS | {Kind.STR_LARGE}) - {Kind.NONFINITE, Kind.NONFINITE_NESTED},
        (
            "hyperdjango/jobs/stored_results.py:StoredResults.encode",
            "hyperdjango/jobs/stored_results.py:StoredResults.decode",
        ),
    ),
    _codec(
        "partitions to_json → partitions_from_json (an asset's partition keys)",
        _partitions,
        # A key is a declared name, not a carrier of arbitrary text: one with
        # a control character, a '|', edge whitespace or past 255 characters
        # is refused by name at declaration; every key it takes comes back
        # exactly. No kind is carried whole, so each sample is lossless or
        # refused.
        frozenset(),
        (
            "hyperdjango/jobs/asset_partitions.py:PartitionsDefinition.to_json",
            "hyperdjango/jobs/asset_partitions.py:StaticPartitions.to_json",
            "hyperdjango/jobs/asset_partitions.py:MultiPartitions.to_json",
            "hyperdjango/jobs/asset_partitions.py:DynamicPartitions.to_json",
            "hyperdjango/jobs/asset_partitions.py:TimeWindowPartitions.to_json",
        ),
    ),
    _codec(
        "MemberSpec.encode → decode (a worker process's spec)",
        _member_spec,
        _TEXT,
        (
            "hyperdjango/jobs/fleet.py:MemberSpec.encode",
            "hyperdjango/jobs/fleet.py:MemberSpec.decode",
        ),
    ),
    _codec(
        "LocMemCache.set → get",
        _locmem,
        frozenset(Kind),
        (
            "hyperdjango/cache.py:LocMemCache.set",
            "hyperdjango/cache.py:LocMemCache.get",
        ),
    ),
)

# Failures owned by an open plan row (docs/internal/scale/ScaleOutPlan.md §0).
KNOWN_OPEN: dict[tuple[str, Kind], str] = {}


def main() -> bool:
    run_audit(CODECS, KNOWN_OPEN)
    return finish()


if __name__ == "__main__":
    run_main(main)
