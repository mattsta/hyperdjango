"""Gate: every codec entry point in the platform is audited by a round-trip family, or exempt by name.

It reads ``hyperdjango/`` and ``services/``: a bundled service that stores a
value as a document of its own is a codec owner like the platform.

A codec is anything that turns a value into a stored or transmitted form and
back — a JSON writer, a field's to_db_value/from_db_value, a serializer's
to_representation/to_internal_value, a token's encode/decode, a cookie. The
round-trip audit (``hyperdjango.testkit.roundtrip`` and the
``scripts/test_roundtrip_*.py`` families) holds each one to "gives back what it
was given, or refuses by name". This gate keeps that audit whole: it finds
every function whose NAME marks it as one half of a codec and requires it to
be listed in ``AUDITED`` (with the family that audits it) or in ``EXEMPT``
(with the reason it is not a value codec). A new codec therefore fails here
until it is audited, and an entry naming something that no longer exists
fails too.
"""

from __future__ import annotations

import ast
import re
import sys
from dataclasses import dataclass
from pathlib import Path

_SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))
from _treescan import shipped  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
PACKAGE = ROOT / "hyperdjango"
# The bundled services keep values as documents too (a book snapshot, a
# stored routing policy), so their codecs are held to the same audit.
SERVICES = ROOT / "services"

# Function names that mark one half of a value codec.
CODEC_NAMES: frozenset[str] = frozenset(
    {
        "to_representation",
        "to_internal_value",
        "to_db_value",
        "from_db_value",
        "encode_data",
        "decode_data",
        "encode_ref",
        "decode_ref",
        "encode",
        "decode",
        "encode_bytes",
        "decode_to_bytes",
        "to_json",
        "from_json",
        "to_json_bytes",
        "model_dump",
        "model_dump_json",
        "model_validate",
        "model_validate_json",
        "dumpdata",
        "loaddata",
        "set_cookie",
        "_pg_quote_literal",
        "copy_from",
        "encode_cursor",
        "decode_cursor",
        "export_policy",
        "import_policy",
        # The JSON form a model dumps and a JSON column stores, and the form
        # every ORM writer binds a container column as.
        "serialize_for_json",
        "stored_container_value",
        # The KEY=value file every installer writes and every reader reads.
        "render_env_file",
        "parse_env_file",
        "write_env_file",
        "read_env_file",
    }
)


@dataclass(frozen=True, slots=True)
class Site:
    path: str
    qualname: str

    def key(self) -> str:
        return f"{self.path}:{self.qualname}"


def _sites() -> list[Site]:
    found: list[Site] = []
    for file in sorted([*shipped(PACKAGE, "*.py"), *shipped(SERVICES, "*.py")]):
        rel = file.relative_to(ROOT).as_posix()
        if "/testkit/" in rel:
            continue
        tree = ast.parse(file.read_text(encoding="utf-8"), filename=rel)
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if node.name in CODEC_NAMES:
                    found.append(Site(rel, node.name))
            elif isinstance(node, ast.ClassDef):
                for item in node.body:
                    if (
                        isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef))
                        and item.name in CODEC_NAMES
                    ):
                        found.append(Site(rel, f"{node.name}.{item.name}"))
    return found


# Family files, by short name.
FAMILIES: dict[str, str] = {
    "json": "scripts/test_roundtrip_json.py",
    "db": "scripts/test_roundtrip_db.py",
    "fields": "scripts/test_roundtrip_fields.py",
    "rest": "scripts/test_roundtrip_rest.py",
    "transport": "scripts/test_roundtrip_transport.py",
    "carriers": "scripts/test_roundtrip_carriers.py",
    "rest_related": "scripts/test_roundtrip_rest_related.py",
    "policy": "scripts/test_roundtrip_policy.py",
    "sketch": "scripts/test_roundtrip_sketch.py",
    "marketplace": "scripts/test_roundtrip_marketplace.py",
    "envfile": "scripts/test_roundtrip_envfile.py",
}

#: Every audited owner — a class (``path:Class``) or a module-level function
#: (``path:function``) — and the family whose codecs exercise it. A class is
#: credited for every codec method it defines.
AUDITED: dict[str, str] = {
    **{
        f"hyperdjango/fields.py:{cls}": "fields"
        for cls in (
            "MoneyField",
            "ColorField",
            "EmailField",
            "URLField",
            "SlugField",
            "PhoneField",
            "IPAddressField",
            "CIDRField",
            "UUIDField",
            "JSONField",
            "ChoiceField",
            "EncryptedField",
            "CurrencyField",
            "DurationField",
            "PercentField",
        )
    },
    **{
        f"hyperdjango/rest.py:{cls}": "rest"
        for cls in (
            "DateTimeField",
            "DateField",
            "TimeField",
            "UUIDField",
            "DecimalField",
            "EmailField",
            "URLField",
            "IPAddressField",
            "ChoiceField",
            "MultipleChoiceField",
        )
    },
    "hyperdjango/orgs/serializers.py:RoleListField": "rest",
    "hyperdjango/orgs/serializers.py:SettingsPatchField": "rest",
    "hyperdjango/orgs/serializers.py:EmailListField": "rest",
    "hyperdjango/orgs/serializers.py:PermissionListField": "rest",
    "hyperdjango/rest.py:PrimaryKeyRelatedField": "rest_related",
    "hyperdjango/rest.py:SlugRelatedField": "rest_related",
    "hyperdjango/keyset.py:encode_cursor": "rest",
    "hyperdjango/keyset.py:decode_cursor": "rest",
    "hyperdjango/validation/core/model.py:BaseModel": "json",
    "hyperdjango/database.py:Database": "db",
    "hyperdjango/validation/core/model.py:serialize_for_json": "db",
    "hyperdjango/validation/core/model.py:stored_container_value": "db",
    "hyperdjango/db/pgzig_connection.py:_pg_quote_literal": "db",
    "hyperdjango/channels.py:Message": "transport",
    "hyperdjango/public_id.py:BaseEncoder": "transport",
    "hyperdjango/jobs/fleet.py:MemberSpec": "transport",
    "hyperdjango/jobs/dags.py:DagSpec": "transport",
    **{
        f"hyperdjango/jobs/asset_partitions.py:{cls}": "transport"
        for cls in (
            "PartitionsDefinition",
            "TimeWindowPartitions",
            "StaticPartitions",
            "DynamicPartitions",
            "MultiPartitions",
        )
    },
    "hyperdjango/jobs/dags.py:NodeSpec": "transport",
    "hyperdjango/jobs/stored_results.py:StoredResults": "transport",
    "hyperdjango/public_id.py:IDManager": "transport",
    "hyperdjango/response.py:Response": "transport",
    "hyperdjango/signing.py:TokenEngine": "transport",
    "hyperdjango/fixtures.py:dumpdata": "carriers",
    "hyperdjango/fixtures.py:loaddata": "carriers",
    "hyperdjango/auth/permissions.py:PermissionChecker": "policy",
    **{
        f"hyperdjango/envfile.py:{name}": "envfile"
        for name in (
            "render_env_file",
            "parse_env_file",
            "write_env_file",
            "read_env_file",
        )
    },
    # An exponential histogram's versioned bytes, its bytea column and its
    # base64 API text.
    "hyperdjango/sketch.py:ExpHistogram": "sketch",
    "hyperdjango/fields.py:HistogramField": "sketch",
    # The marketplace's stored documents: a book snapshot's rows and its
    # instrument, the raw bid depth, a market watch's clause, a bid's stored
    # routing policy and every component a policy states.
    **{
        f"services/marketplace/book_rows.py:{cls}": "marketplace"
        for cls in (
            "MetricAsk",
            "AskRow",
            "SizeRow",
            "InstrumentInfo",
            "BidRow",
            "BookRows",
        )
    },
    "services/marketplace/book_depth.py:BidBands": "marketplace",
    "services/marketplace/book_watch.py:WhenClause": "marketplace",
    **{
        f"services/marketplace/routing.py:{cls}": "marketplace"
        for cls in (
            "ProviderPolicyBody",
            "SortSpec",
            "CodeFilter",
            "MaxPrice",
            "PinSpec",
            "PeerFilter",
            "PercentileBound",
        )
    },
}

_ANSWER = "a one-way API answer rendered from stored rows; nothing parses it back"

#: Codec-named functions that carry no value to be read back, with why.
EXEMPT: dict[str, str] = {
    "services/hyperpager/rostering/catalog.py:Cap": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:Coverage": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:MaxStreak": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:RestAfterNights": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:Unavailable": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:WeekendCap": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:SlotCap": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/catalog.py:TeamSize": "a rostering constraint's CNF encoding: a one-way compilation of a rule into solver clauses, held by scripts/test_hyperpager_rostering.py (the encoding accepts exactly the reference checker's language); no value to read back",
    "services/hyperpager/rostering/generate.py:encode": "a rule set compiled into solver clauses, one way; the generator's answers are checked by the reference checkers, not read back from the clauses",
    "hyperdjango/fields.py:CustomField": "the base class's identity; every field overriding it is audited",
    "hyperdjango/rest.py:TypedField": "the base class's identity; every typed field is audited",
    "hyperdjango/rest.py:FileUploadField": "an upload's byte stream and its stored name, held by the upload suites; not a value-to-text codec",
    "hyperdjango/auth/user.py:SessionUser": "a one-way projection of the user for templates and logs; nothing reads it back",
    "hyperdjango/pricing.py:CostLine": "a one-way presentation of a rated charge for an API answer; every amount is its exact decimal string and nothing reads it back — the charge itself is what is stored",
    "hyperdjango/pricing.py:CostSummary": "a one-way presentation of rated charges for an API answer, exact amounts plus one display rounding; nothing reads it back",
    "hyperdjango/orgs/usage.py:OrgUsageReport": "a one-way presentation of metered aggregates for an API answer or a page; the aggregates stay in the meter and nothing reads the report back",
    "hyperdjango/auth/user_api_keys.py:UserKeyPrincipal": "a one-way projection of a key's owner for templates and logs, as SessionUser's is; nothing reads it back",
    "hyperdjango/native_schema.py:NativeSchema": "a schema description handed to the native validator; not a value",
    "hyperdjango/templating.py:_BytecodeMeta": "the bytecode cache's own metadata of str and int fields, held by the Merkle cache suite",
    # The marketplace's API answers: each to_json renders a value read from
    # its rows (exact decimal strings, ISO instants) for a caller to read;
    # nothing parses one back — the rows are what is stored.
    **{
        f"services/marketplace/{key}": _ANSWER
        for key in (
            "accept.py:Accepted",
            "batch.py:ItemView",
            "batch.py:JobView",
            "book_judge.py:CrossLine",
            "book_operator.py:InstrumentView",
            "capacity.py:CapacityView",
            "capacity.py:ReservationView",
            "credit.py:CreditHistory",
            "fallback.py:FellBack",
            "issues.py:IssueView",
            "market.py:LoadedCard",
            "market.py:QuoteLine",
            "quotas.py:Reading",
            "quotas.py:GrantView",
            "quotas.py:PoolUsage",
            "rating.py:SpotMark",
            "rating.py:BidMark",
            "rating.py:StatementRequest",
            "rating.py:Statement",
            "reports.py:ReportTaken",
            "route_explain.py:ExplainedCandidate",
            "route_explain.py:ExplainedExclusion",
            "route_explain.py:RouteExplanation",
            "route_explain.py:PastExclusion",
            "route_explain.py:PastRoute",
            "routing.py:EffectivePolicy",
            "settlement.py:IssuedStatement",
            "spot.py:PostedTick",
            "spot.py:PushResult",
            "spot_market.py:MetricDay",
            "spot_market.py:OfferAsk",
            "spot_market.py:BestAsk",
            "spot_market.py:BaitSignal",
            "spot_market.py:CollusionPair",
            "spot_market.py:Signals",
            "traffic.py:Ingested",
            "traffic.py:Cancelled",
            "traffic.py:Failed",
        )
    },
    "services/marketplace/price_locks.py:PriceLock": "an API answer naming a lock; its token is a TokenEngine token (the transport family's) and its terms are read from the lock row, never from this JSON",
    "hyperdjango/sns.py:SnsMessage": "a received Amazon SNS message, read once to verify its signature over the exact fields SNS sent; the platform never writes one back — the verified fields are handed on as received",
    "services/hyperpager/bus.py:Transition": "a one-way envelope of a committed transition for outbound sinks (webhook bodies, hub nudges): every field is an id, a sequence, an enum value or an ISO instant read from the rows that moved, and nothing decodes it back — receivers re-read state through the API",
    "services/hyperpager/rules/codec.py:to_json": "a one-way projection of a parsed routing-rule document for API answers and its content digest; the stored form is the author's text, parsed again on every read (rules_syntax suite), and nothing decodes this JSON",
    "services/marketplace/spot_ask.py:SpotPrices": "to_json is the request views' rendering of a frozen tick; the stored form (prices_json → decimal_pairs) is audited by the marketplace family",
    **{
        f"hyperdjango/jobs/asset_catalog.py:{cls}": (
            "`hyper jobs assets ... --json` and `GET /api/assets...`: a one-way "
            "report of the asset catalog for an operator or a dashboard to read; "
            "every value is a column of the asset tables (a materialization's "
            "metadata and value are its stored jsonb payloads, shown as they are; a "
            "stored value's row is described, never read), and nothing "
            "decodes it back -- the next listing reads the tables again"
        )
        for cls in (
            "AssetDetail",
            "AssetEventPage",
            "AssetEventView",
            "AssetSummary",
            "CheckResultView",
            "CheckView",
            "DecisionView",
            "EventInputView",
            "FreshnessMissView",
            "FreshnessView",
            "Lineage",
            "LineageEdge",
            "PartitionPage",
            "PartitionView",
        )
    },
    "hyperdjango/jobs/run_policies.py:SlaMissRecord": "`hyper jobs dags sla-misses --json` and `GET /api/sla-misses`: a one-way report of recorded SLA misses for an operator or an alert to read; every value is a column of jorb_sla_miss or its run, and nothing decodes it back -- the next listing reads the table again",
    "hyperdjango/jobs/attempt_logs.py:AttemptLogPage": "`hyper jobs jobs logs --json` and `GET /api/jobs/{id}/logs`: a one-way page of a job's attempt-log lines for an operator to read; every value is a column of jorb_log (or a count over them), and nothing decodes it back -- the next read pages the table again",
    "hyperdjango/jobs/attempt_logs.py:AttemptSummary": "one attempt's line and drop counts inside an AttemptLogPage: counts over jorb_log, read by an operator, never decoded",
    "hyperdjango/jobs/attempt_logs.py:LogLine": "one line inside an AttemptLogPage: its jorb_log columns (the logged_at an ISO instant), for an operator to read; the stored line is the row, never this JSON",
    "hyperdjango/jobs/operating.py:ClearOutcome": "the answer of `dags clear|rerun --json` and `POST /api/dag-runs/{id}/clear|rerun`: which nodes an operator's clear moved, ids, names and the run's state -- a one-way report; the run is re-read from its rows",
    "hyperdjango/jobs/operating.py:MarkOutcome": "the answer of `jobs mark|dags mark --json` and the mark endpoints: the job, the states it left and took, its run's state -- a one-way report, re-read from the rows",
    "hyperdjango/jobs/dags.py:DagRun": "the wire form of a run read from jorb_dag_status (client, admin API, web, CLI --json): a one-way report; the run is re-read from its rows, nothing decodes this JSON",
    "hyperdjango/jobs/dags.py:DagRunJob": "one job of a run's detail page, as reported: a one-way projection of its jorb row; re-read from the rows",
    "hyperdjango/jobs/dags.py:DagRunDetail": "a run with one page of its jobs, as reported (GET /api/dag-runs/{id}, dags show --json): a one-way report re-read from the rows",
    "hyperdjango/jobs/dags.py:DagRunCreated": "the answer of every trigger: the run's id and whether this call created it -- a one-way report",
    "hyperdjango/jobs/views.py:JobView": "the wire form of a job read from jorb (client, admin API, web, CLI --json): a one-way report; the job is re-read from its row, nothing decodes this JSON",
    "hyperdjango/jobs/admin_api.py:QueueStats": "a queue's counts and control row as reported (queues list/show --json, /api/queues): a one-way report, re-read from the rows",
    "hyperdjango/jobs/operating.py:CancelRunOutcome": "the answer of `dags cancel --json` and `POST /api/dag-runs/{id}/cancel`: the jobs a run's cancel reached and the run's state -- a one-way report, re-read from the rows",
    "hyperdjango/jobs/operating.py:CancelOutcome": "the answer of a job's cancel (`jobs cancel --json`, `POST /api/jobs/{id}/cancel`, the live feed's job_cancelled): its state after and whether a stop was requested -- a one-way report, re-read from the row",
    "hyperdjango/jobs/operating.py:RequeueOutcome": "the answer of a job's retry or rerun (`--json`, the web, the live feed's job_rerun): the state it was requeued into and whether it runs fresh -- a one-way report, re-read from the row",
    "hyperdjango/jobs/operating.py:DeleteOutcome": "the answer of a job's delete: the id and the state it had -- a one-way report of a row that is gone",
    "hyperdjango/jobs/operating.py:EditOutcome": "the answer of a re-prioritise or re-pin: the claim gates after -- a one-way report, re-read from the row",
    "hyperdjango/jobs/operating.py:ManyOutcome": "a job verb over many ids: each outcome above and each refused id with why -- a one-way report",
    "hyperdjango/deadletters.py:RetryOutcome": "the answer of every subsystem's dead-letter retry (`hyper <group> dead-letters retry --json`, the web routes): the ids taken and each refused with why -- a one-way report, re-read from the rows",
    "hyperdjango/deadletters.py:Refused": "one id a dead-letter retry did not take, with its reason and why -- part of RetryOutcome's one-way report",
    "hyperdjango/jobs/admin_api.py:ScheduleDeleted": "the answer of a schedule's delete (`schedules delete --json`, `DELETE /api/schedules/{name}`): its name -- a one-way report of a row that is gone",
    "hyperdjango/jobs/operating.py:ForkOutcome": "the answer of a fork (`jobs fork --json`, `POST /api/jobs/{id}/fork`): the new job's id, where it starts and what it copied -- a one-way report, re-read from the rows",
    "hyperdjango/jobs/admin_api.py:ScheduleSwitched": "the answer of a schedule's enable or disable (`--json`, the web): its name, whether it fires and when next -- a one-way report, re-read from the row",
    "hyperdjango/jobs/admin_api.py:CircuitReset": "the answer of a circuit's reset (`circuits reset --json`, the web): the circuit closed -- a one-way report, re-read from the row",
    "hyperdjango/jobs/admin_api.py:QueueControlOutcome": "a queue's jorb_queue row after a pause, resume or limits change (`--json`, the web): a one-way report, re-read from the row",
    "hyperdjango/jobs/schema.py:SchemaStatus": "`hyper jobs db status --json`: a one-way report of how a live schema differs from the models, for a deploy gate to read; every value is a table name or a phrase the platform's repair plans and drift probes wrote, and nothing decodes it back — the next status() reads the catalog again",
}

#: Codecs with no family yet — each names its open plan row. An entry here is
#: a known gap, visible, and removed when the family covers it.
PENDING: dict[str, str] = {}


#: Native codec entry points. The scan above reads Python names, so a codec
#: that lives in Zig — a JSON writer that answers a request without entering
#: Python, the parameter encoder — is invisible to it. Each one here must exist
#: (``fn <name>(`` in the file) and be claimed by the family that audits it:
#: the family file names ``path:function`` in a codec's ``covers``.
NATIVE: dict[str, str] = {
    "zig/src/db.zig:extractParams": "db",
    "zig/src/pg/types.zig:bindSlice": "db",
    "zig/src/db.zig:pyListToPgArray": "db",
    "zig/src/db.zig:db_query_json": "db",
    "zig/src/pg/types/render.zig:jsonText": "db",
    "zig/src/db.zig:handleDbRoute": "db",
    "zig/src/pg/result.zig:writeJsonRow": "db",
}


def test_every_native_codec_exists_and_is_claimed() -> None:
    problems: list[str] = []
    for key, family in NATIVE.items():
        path, name = key.split(":", 1)
        source = (ROOT / path).read_text(encoding="utf-8")
        if not re.search(rf"\bfn\s+{re.escape(name)}\s*\(", source):
            problems.append(f"{key}: no fn {name} in {path}")
        if key not in (ROOT / FAMILIES[family]).read_text(encoding="utf-8"):
            problems.append(f"{key}: {FAMILIES[family]} claims it in no codec's covers")
    assert not problems, "\n".join(problems)


def _owner(key: str) -> str:
    """``path:Class.method`` → ``path:Class``; a module function is its own owner."""
    path, qualname = key.split(":", 1)
    return f"{path}:{qualname.split('.', 1)[0]}"


def test_every_codec_is_audited_exempt_or_pending() -> None:
    owners = {_owner(site.key()) for site in _sites()}
    listed = set(AUDITED) | set(EXEMPT) | set(PENDING)
    unlisted = sorted(owners - listed)
    assert not unlisted, (
        "codec entry points no round-trip family audits — add each owner to "
        "AUDITED (with the family that exercises it), EXEMPT (with why it "
        "carries no value to read back) or PENDING (with its open plan row):\n"
        + "\n".join(unlisted)
    )
    stale = sorted(listed - owners)
    assert not stale, "entries naming no codec that exists:\n" + "\n".join(stale)
    assert not (set(AUDITED) & set(EXEMPT)), "an entry is both audited and exempt"


def test_each_family_exercises_what_it_is_credited_with() -> None:
    texts = {
        name: (ROOT / path).read_text(encoding="utf-8")
        for name, path in FAMILIES.items()
    }
    missing: list[str] = []
    for key, family in AUDITED.items():
        owner = key.split(":", 1)[1]
        if owner not in texts[family]:
            missing.append(f"{key} → {FAMILIES[family]} never names {owner}")
    assert not missing, "\n".join(missing)
