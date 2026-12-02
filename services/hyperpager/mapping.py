"""Declared event mappings: any source's JSON as HyperPager events (row C9).

A source that speaks neither Events v2 nor Alertmanager posts its own JSON
to ``/v2/webhook``; the integration key it presents carries a MAPPING — a
document, stored and validated as data — that says how that JSON becomes
events. No code per source. The document::

    {
      "events": "/alerts",            # a JSON Pointer to an array of items,
                                      # each one event ("" or absent: the body)
      "action":    [{"from": "/state", "map": {"alerting": "trigger",
                                               "ok": "resolve"},
                     "default": "trigger"}],
      "dedup_key": [{"template": "gf.{/fingerprint}"}],
      "summary":   [{"from": "/annotations/summary"},
                    {"from": "/labels/alertname"},
                    {"value": "Grafana alert"}],
      "source":    [{"from": "#/externalURL"}],
      "severity":  [{"from": "/labels/severity", "map": {"P1": "critical"},
                     "default": "warning"}],
      "timestamp": [{"from": "/startsAt", "format": "rfc3339"}],
      "component": [...], "group": [...], "class": [...],
      "details":   "/labels"          # kept exactly (default: the whole item)
    }

* every field is a list of RULES tried in order; the first that yields a
  value wins. A rule takes its value ``from`` a JSON Pointer (RFC 6901,
  through the ``jsonpointer`` library) into the event's item — or into the
  whole body, in its fragment form ``#/…`` — or from a ``template``
  (literal text with ``{pointer}`` fields, parsed by the stdlib
  ``string.Formatter``: a field names no key holding ``:``, ``!`` or a
  brace — use a ``from`` rule for those — and takes no conversion or
  format spec), or is a constant ``value``; then its ``map``
  (exact text → text) is applied, and when nothing was found or the value
  is not in a non-empty ``map``, its ``default`` (if any) is the value;
* a JSON string is its text; a number or a boolean its JSON text; null,
  absent or an empty string yield nothing; an object or an array in a text
  field refuses the payload, naming the event and the field;
* ``action`` must yield ``trigger``, ``acknowledge`` or ``resolve``;
  ``severity`` ``critical``, ``error``, ``warning`` or ``info`` (else
  ``warning``); a trigger needs a ``summary`` and a ``source``, an
  acknowledge or a resolve a ``dedup_key`` (and carries a payload too when
  its summary and source resolve, as ``/v2/enqueue`` records one); ``timestamp`` reads ``rfc3339``
  (the default), ``unix_s`` or ``unix_ms`` — one that does not read, or a
  zero time before 1971, falls to the next timestamp rule, and with none
  left the event has no time (it is ordered when received), never a
  refusal.

:func:`compile_mapping` refuses a document by name (``errors`` maps a path
in the document to what is wrong: a pointer that is not one, a template
field that is not a pointer, a map target that is not a word of its field,
a field with no rules, a bound exceeded); :func:`map_events` is pure — no
database, no clock — and :func:`preview` is what an operator sees before a
mapping is saved.
"""

from dataclasses import dataclass
from datetime import UTC, datetime
from string import Formatter

from jsonpointer import JsonPointer, JsonPointerException

from hyperdjango.exceptions import register_exception_status
from hyperdjango.immortal import pin_class
from hyperdjango.native import fast_json_dumps
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import parse_datetime
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from services.hyperpager.events import EventPayload, StatedEvent, shown_text
from services.hyperpager.models.events import (
    DEDUP_KEY_MAX,
    SHORT_TEXT_MAX,
    SUMMARY_MAX,
    EventAction,
    Severity,
)

EVENTS_MAX = 500
"""The most events one payload may map to."""
RULES_MAX = 8
MAP_ENTRIES_MAX = 64
POINTER_MAX = 512
TEMPLATE_MAX = 512
VALUE_MAX = 1024
BODY_PREFIX = "#"

TIMESTAMP_FORMATS = frozenset({"rfc3339", "unix_s", "unix_ms"})
_NO_TIME_BEFORE = datetime(1971, 1, 1, tzinfo=UTC)
_ACTIONS = frozenset(a.value for a in EventAction)
_SEVERITIES = frozenset(s.value for s in Severity)
_TEXT_FIELDS: frozendict[str, int] = frozendict(
    {
        "dedup_key": DEDUP_KEY_MAX,
        "summary": SUMMARY_MAX,
        "source": SHORT_TEXT_MAX,
        "component": SHORT_TEXT_MAX,
        "group": SHORT_TEXT_MAX,
        "class": SHORT_TEXT_MAX,
    }
)
_WORD_FIELDS: frozendict[str, frozenset[str]] = frozendict(
    {"action": _ACTIONS, "severity": _SEVERITIES}
)


class MappingRefused(ValueError):
    """A mapping document that cannot be used (400; ``errors`` names each
    place in the document)."""

    def __init__(self, errors: dict[str, list[str]]) -> None:
        super().__init__("the mapping is not valid")
        self.errors = errors


class PayloadRefused(ValueError):
    """A payload the key's mapping cannot map (400; ``errors`` names the
    event and the field)."""

    def __init__(self, where: str, message: str) -> None:
        super().__init__(message)
        self.errors = {where: [message]}


def _errors(exc: BaseException) -> dict[str, list[str]]:
    return exc.errors if isinstance(exc, MappingRefused | PayloadRefused) else {}


register_exception_status(MappingRefused, 400, safe_detail=True, errors=_errors)
register_exception_status(PayloadRefused, 400, safe_detail=True, errors=_errors)


# ── The document, as typed data ──────────────────────────────────────────────


class RuleIn(BaseModel):
    """One way to find a field's value."""

    from_: str | None = VField(default=None, alias="from", max_length=POINTER_MAX)
    template: str | None = VField(default=None, max_length=TEMPLATE_MAX)
    value: str | None = VField(default=None, max_length=VALUE_MAX)
    map: dict[str, str] = VField(default_factory=dict)
    default: str | None = VField(default=None, max_length=VALUE_MAX)
    format: str | None = VField(default=None, max_length=16)


class MappingIn(BaseModel):
    """A mapping document (module docstring)."""

    events: str = VField(default="", max_length=POINTER_MAX)
    action: list[RuleIn] = VField(min_length=1, max_length=RULES_MAX)
    dedup_key: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    summary: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    source: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    severity: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    timestamp: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    component: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    group: list[RuleIn] = VField(default_factory=list, max_length=RULES_MAX)
    event_class: list[RuleIn] = VField(
        default_factory=list, max_length=RULES_MAX, alias="class"
    )
    details: str = VField(default="", max_length=POINTER_MAX)


# ── Compiled ─────────────────────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class Address:
    """Where a value is read: a pointer into the item, or into the body."""

    pointer: JsonPointer
    on_body: bool


@dataclass(frozen=True, slots=True)
class Rule:
    """One compiled rule: exactly one of ``address``, ``template`` (literal
    and address pieces) or ``value``; then ``table`` and ``default``."""

    address: Address | None
    template: tuple[str | Address, ...] | None
    value: str | None
    table: frozendict[str, str]
    default: str | None
    format: str


@dataclass(frozen=True, slots=True)
class Mapping:
    """A compiled mapping: what :func:`map_events` applies."""

    events: Address | None
    rules: frozendict[str, tuple[Rule, ...]]
    details: Address | None


def _address(text: str, where: str, errors: dict[str, list[str]]) -> Address | None:
    on_body = text.startswith(BODY_PREFIX)
    pointer_text = text[len(BODY_PREFIX) :] if on_body else text
    try:
        return Address(JsonPointer(pointer_text), on_body)
    except JsonPointerException as exc:
        errors.setdefault(where, []).append(
            f"{text[:80]!r} is not a JSON Pointer (RFC 6901: '' or '/a/b', "
            f"'~0' for '~', '~1' for '/'; '#' before it for the whole body): {exc}"
        )
        return None


def _template(
    text: str, where: str, errors: dict[str, list[str]]
) -> tuple[str | Address, ...] | None:
    pieces: list[str | Address] = []
    try:
        parsed = list(Formatter().parse(text))
    except ValueError as exc:
        errors.setdefault(where, []).append(f"not a template: {exc}")
        return None
    for literal, field, spec, conversion in parsed:
        if literal:
            pieces.append(literal)
        if field is None:
            continue
        if spec or conversion:
            errors.setdefault(where, []).append(
                f"template field {{{field}}}: a pointer only — no '!' conversion "
                "or ':' format (a key holding ':' or '!' is read by a 'from' rule)"
            )
            return None
        found = _address(field, where, errors)
        if found is None:
            return None
        pieces.append(found)
    return tuple(pieces)


def _rule(
    rule: RuleIn, field: str, where: str, errors: dict[str, list[str]]
) -> Rule | None:
    given = [x for x in (rule.from_, rule.template, rule.value) if x is not None]
    if len(given) != 1:
        errors.setdefault(where, []).append(
            "a rule is exactly one of 'from', 'template' or 'value'"
        )
        return None
    if len(rule.map) > MAP_ENTRIES_MAX:
        errors.setdefault(where, []).append(
            f"a map has at most {MAP_ENTRIES_MAX} entries"
        )
    words = _WORD_FIELDS.get(field)
    if words is not None:
        named = [*rule.map.values(), *(x for x in (rule.default, rule.value) if x)]
        wrong = sorted({w for w in named if w not in words})
        if wrong:
            errors.setdefault(where, []).append(
                f"{field} is one of {', '.join(sorted(words))}, not {', '.join(wrong)}"
            )
    if field == "timestamp":
        if rule.format is not None and rule.format not in TIMESTAMP_FORMATS:
            errors.setdefault(where, []).append(
                f"a timestamp format is one of {', '.join(sorted(TIMESTAMP_FORMATS))}"
            )
    elif rule.format is not None:
        errors.setdefault(where, []).append("'format' is a timestamp rule's only")
    address = None if rule.from_ is None else _address(rule.from_, where, errors)
    template = (
        None if rule.template is None else _template(rule.template, where, errors)
    )
    return Rule(
        address=address,
        template=template,
        value=rule.value,
        table=frozendict(rule.map),
        default=rule.default,
        format=rule.format or "rfc3339",
    )


def compile_mapping(document: JSONObject | frozendict[str, JSONValue]) -> Mapping:
    """``document`` compiled, or :class:`MappingRefused` naming every place
    in it that is wrong."""
    try:
        parsed = MappingIn.model_validate(dict(document))
    except (ValidationError, ValidationErrors) as exc:
        raise MappingRefused({"mapping": [str(exc)[:1000]]}) from None
    errors: dict[str, list[str]] = {}
    fields: dict[str, list[RuleIn]] = {
        "action": parsed.action,
        "dedup_key": parsed.dedup_key,
        "summary": parsed.summary,
        "source": parsed.source,
        "severity": parsed.severity,
        "timestamp": parsed.timestamp,
        "component": parsed.component,
        "group": parsed.group,
        "class": parsed.event_class,
    }
    rules: dict[str, tuple[Rule, ...]] = {}
    for field, given in fields.items():
        compiled = [
            _rule(rule, field, f"{field}[{i}]", errors) for i, rule in enumerate(given)
        ]
        rules[field] = tuple(r for r in compiled if r is not None)
    events = _address(parsed.events, "events", errors) if parsed.events else None
    details = _address(parsed.details, "details", errors) if parsed.details else None
    if errors:
        raise MappingRefused(errors)
    return Mapping(events=events, rules=frozendict(rules), details=details)


# ── Applying ─────────────────────────────────────────────────────────────────


class _Absent:
    """What a pointer found when it found nothing (JSON null is a value)."""


_ABSENT = _Absent()


def _resolve(address: Address, item: JSONValue, body: JSONValue) -> JSONValue | _Absent:
    return address.pointer.resolve(body if address.on_body else item, _ABSENT)


def _text(found: JSONValue | _Absent, where: str) -> str | None:
    if isinstance(found, _Absent) or found is None or found == "":
        return None
    if isinstance(found, str):
        return found
    if isinstance(found, bool | int | float):
        return fast_json_dumps(found).decode("utf-8")
    raise PayloadRefused(where, "an object or an array where text was expected")


def _value(rule: Rule, item: JSONValue, body: JSONValue, where: str) -> str | None:
    if rule.value is not None:
        found: str | None = rule.value
    elif rule.address is not None:
        found = _text(_resolve(rule.address, item, body), where)
    else:
        assert rule.template is not None  # compile_mapping gives one of three
        parts: list[str] = []
        for piece in rule.template:
            if isinstance(piece, str):
                parts.append(piece)
                continue
            text = _text(_resolve(piece, item, body), where)
            if text is None:
                # A template with a missing field yields nothing: the next
                # rule (or the default) decides.
                return rule.default
            parts.append(text)
        found = "".join(parts)
    if found is not None and rule.table:
        found = rule.table.get(found)
    return found if found is not None else rule.default


def _first(
    mapping: Mapping, field: str, item: JSONValue, body: JSONValue, where: str
) -> tuple[str | None, Rule | None]:
    for rule in mapping.rules[field]:
        found = _value(rule, item, body, f"{where}.{field}")
        if found is not None:
            return found, rule
    return None, None


def _instant(text: str, rule: Rule) -> datetime | None:
    try:
        if rule.format == "rfc3339":
            when = parse_datetime(text.replace("Z", "+00:00"))
            when = when if when.tzinfo is not None else when.replace(tzinfo=UTC)
        else:
            seconds = float(text) / (1000.0 if rule.format == "unix_ms" else 1.0)
            when = datetime.fromtimestamp(seconds, UTC)
    except ValueError, OverflowError, OSError:
        return None
    # A source's zero time (Alertmanager's and Grafana's year 1) is no time.
    return None if when < _NO_TIME_BEFORE else when


def _stamp(
    mapping: Mapping, item: JSONValue, body: JSONValue, where: str
) -> datetime | None:
    """The first timestamp rule whose value is a time (one that does not
    read, or is a zero time, falls to the next)."""
    for rule in mapping.rules["timestamp"]:
        text = _value(rule, item, body, f"{where}.timestamp")
        if text is not None:
            when = _instant(text, rule)
            if when is not None:
                return when
    return None


def _shown(text: str | None, limit: int) -> str:
    return "" if text is None else shown_text(text, limit)


def _one(mapping: Mapping, item: JSONValue, body: JSONValue, where: str) -> StatedEvent:
    action_text, _ = _first(mapping, "action", item, body, where)
    if action_text is None:
        raise PayloadRefused(f"{where}.action", "no rule yields the event's action")
    if action_text not in _ACTIONS:
        raise PayloadRefused(
            f"{where}.action",
            f"{shown_text(action_text, 40)!r} is not trigger, acknowledge or "
            "resolve (map it)",
        )
    action = EventAction(action_text)
    texts = {
        field: _first(mapping, field, item, body, where)[0] for field in _TEXT_FIELDS
    }
    dedup = texts["dedup_key"]
    if dedup is not None and len(dedup) > DEDUP_KEY_MAX:
        raise PayloadRefused(
            f"{where}.dedup_key", f"a dedup key is at most {DEDUP_KEY_MAX} characters"
        )
    stamp = _stamp(mapping, item, body, where)
    if action is not EventAction.TRIGGER:
        if dedup is None:
            raise PayloadRefused(
                f"{where}.dedup_key", f"an {action.value} names the alert's dedup_key"
            )
        if texts["summary"] is None or texts["source"] is None:
            return StatedEvent(action, dedup, None, stamp)
    for needed in ("summary", "source"):
        if texts[needed] is None:
            raise PayloadRefused(f"{where}.{needed}", f"no rule yields a {needed}")
    severity_text, _ = _first(mapping, "severity", item, body, where)
    details_found: JSONValue | _Absent = (
        item if mapping.details is None else _resolve(mapping.details, item, body)
    )
    details: dict[str, JSONValue]
    if isinstance(details_found, dict):
        details = dict(details_found)
    elif isinstance(details_found, _Absent):
        details = {}
    else:
        details = {"value": details_found}  # a scalar or a list, kept exactly
    payload = EventPayload(
        summary=_shown(texts["summary"], SUMMARY_MAX),
        source=_shown(texts["source"], SHORT_TEXT_MAX),
        severity=Severity(severity_text)
        if severity_text in _SEVERITIES
        else Severity.WARNING,
        timestamp=stamp,
        component=_shown(texts["component"], SHORT_TEXT_MAX),
        group=_shown(texts["group"], SHORT_TEXT_MAX),
        event_class=_shown(texts["class"], SHORT_TEXT_MAX),
        custom_details=details,
    )
    return StatedEvent(action, dedup, payload, stamp)


def map_events(mapping: Mapping, body: JSONValue) -> list[StatedEvent]:
    """The events ``body`` states under ``mapping``, in order (module
    docstring); :class:`PayloadRefused` naming the event and field that
    cannot be mapped."""
    if mapping.events is None:
        return [_one(mapping, body, body, "event")]
    items = _resolve(mapping.events, body, body)
    if not isinstance(items, list):
        raise PayloadRefused("events", "the events pointer does not name an array")
    if len(items) > EVENTS_MAX:
        raise PayloadRefused("events", f"a payload maps to at most {EVENTS_MAX} events")
    return [_one(mapping, item, body, f"events[{i}]") for i, item in enumerate(items)]


def event_json(event: StatedEvent) -> JSONObject:
    """An event as :func:`preview` shows it."""
    payload = event.payload
    return {
        "action": event.action.value,
        "dedup_key": event.dedup_key,
        "timestamp": None if event.timestamp is None else event.timestamp.isoformat(),
        "summary": None if payload is None else payload.summary,
        "source": None if payload is None else payload.source,
        "severity": None if payload is None else payload.severity.value,
        "component": None if payload is None else payload.component,
        "group": None if payload is None else payload.group,
        "class": None if payload is None else payload.event_class,
        "details": None if payload is None else payload.custom_details,
    }


def preview(
    document: JSONObject | frozendict[str, JSONValue], body: JSONValue
) -> list[JSONObject]:
    """What ``body`` would record under ``document`` — nothing written."""
    return [event_json(e) for e in map_events(compile_mapping(document), body)]


# ── Presets ──────────────────────────────────────────────────────────────────

EVENTS_V2: frozendict[str, JSONValue] = frozendict(
    {
        "action": [{"from": "/event_action"}],
        "dedup_key": [{"from": "/dedup_key"}],
        "summary": [{"from": "/payload/summary"}],
        "source": [{"from": "/payload/source"}],
        "severity": [{"from": "/payload/severity"}],
        "timestamp": [{"from": "/payload/timestamp"}],
        "component": [{"from": "/payload/component"}],
        "group": [{"from": "/payload/group"}],
        "class": [{"from": "/payload/class"}],
        "details": "/payload/custom_details",
    }
)
"""The Events v2 body as a mapping — the shape ``/v2/enqueue`` reads."""

_SEVERITY_WORDS: frozendict[str, JSONValue] = frozendict(
    {
        "critical": "critical",
        "page": "critical",
        "error": "error",
        "high": "error",
        "warning": "warning",
        "warn": "warning",
        "medium": "warning",
        "info": "info",
        "low": "info",
        "none": "info",
    }
)

GRAFANA: frozendict[str, JSONValue] = frozendict(
    {
        "events": "/alerts",
        "action": [
            {"from": "/status", "map": {"firing": "trigger", "resolved": "resolve"}}
        ],
        "dedup_key": [{"template": "grafana.{/fingerprint}"}],
        "summary": [
            {"from": "/annotations/summary"},
            {"from": "/annotations/description"},
            {"from": "/labels/alertname"},
            {"value": "Grafana alert"},
        ],
        "source": [
            {"from": "/labels/instance"},
            {"from": "/labels/grafana_folder"},
            {"from": "#/receiver"},
            {"value": "grafana"},
        ],
        "severity": [
            {
                "from": "/labels/severity",
                "map": dict(_SEVERITY_WORDS),
                "default": "warning",
            }
        ],
        # A firing alert's endsAt is Grafana's zero time (year 1): no time, so
        # its startsAt is read.
        "timestamp": [{"from": "/endsAt"}, {"from": "/startsAt"}],
        "component": [{"from": "/labels/job"}, {"from": "/labels/grafana_folder"}],
        "group": [{"from": "#/groupKey"}],
        "class": [{"from": "/labels/alertname"}],
    }
)
"""Grafana unified alerting's webhook contact point (``version`` 1): one
event per alert, keyed by its fingerprint."""

DATADOG: frozendict[str, JSONValue] = frozendict(
    {
        "action": [
            {
                "from": "/transition",
                "map": {
                    "Triggered": "trigger",
                    "Re-Triggered": "trigger",
                    "Warn": "trigger",
                    "Re-Warn": "trigger",
                    "No Data": "trigger",
                    "Re-No Data": "trigger",
                    "Renotify": "trigger",
                    "Recovered": "resolve",
                },
                "default": "trigger",
            }
        ],
        "dedup_key": [
            {"template": "datadog.{/alert_id}.{/scope}"},
            {"template": "datadog.{/alert_id}"},
        ],
        "summary": [{"from": "/title"}, {"value": "Datadog monitor alert"}],
        "source": [{"from": "/hostname"}, {"from": "/scope"}, {"value": "datadog"}],
        "severity": [
            {
                "from": "/priority",
                "map": {
                    "P1": "critical",
                    "P2": "error",
                    "P3": "warning",
                    "P4": "info",
                    "P5": "info",
                },
            },
            {
                "from": "/type",
                "map": {
                    "error": "error",
                    "warning": "warning",
                    "info": "info",
                    "success": "info",
                },
                "default": "warning",
            },
        ],
        "timestamp": [{"from": "/date", "format": "unix_ms"}],
        "group": [{"template": "datadog.{/alert_id}"}],
        "class": [{"from": "/type"}],
    }
)
"""Datadog's webhook integration, with the payload template HyperPager's
README gives (``$ALERT_ID``, ``$ALERT_TRANSITION``, ``$ALERT_SCOPE`` …): one
event per notification, keyed by monitor and scope."""

CLOUDWATCH: frozendict[str, JSONValue] = frozendict(
    {
        "action": [
            {
                "from": "/NewStateValue",
                "map": {
                    "ALARM": "trigger",
                    "OK": "resolve",
                    "INSUFFICIENT_DATA": "trigger",
                },
                "default": "trigger",
            }
        ],
        "dedup_key": [
            {"template": "cloudwatch.{/AlarmArn}"},
            {"template": "cloudwatch.{/AWSAccountId}.{/Region}.{/AlarmName}"},
        ],
        "summary": [
            {"template": "{/AlarmName}: {/NewStateReason}"},
            {"from": "/AlarmName"},
        ],
        "source": [
            {"template": "{/Region} {/AWSAccountId}"},
            {"from": "/Region"},
            {"value": "cloudwatch"},
        ],
        "severity": [
            {
                "from": "/NewStateValue",
                "map": {"ALARM": "error", "INSUFFICIENT_DATA": "warning"},
                "default": "error",
            }
        ],
        "timestamp": [{"from": "/StateChangeTime"}],
        "component": [{"from": "/Trigger/Namespace"}],
        "group": [{"from": "/AlarmName"}],
        "class": [{"from": "/Trigger/MetricName"}],
    }
)
"""A CloudWatch alarm's state change as SNS delivers it (the notification's
``Message``): ALARM triggers, OK resolves, keyed by the alarm's ARN."""

PRESETS: frozendict[str, frozendict[str, JSONValue]] = frozendict(
    {
        "events_v2": EVENTS_V2,
        "grafana": GRAFANA,
        "datadog": DATADOG,
        "cloudwatch": CLOUDWATCH,
    }
)
"""Mappings an operator picks by name instead of writing one."""


def preset(name: str) -> frozendict[str, JSONValue]:
    """A preset's document, or :class:`MappingRefused` naming the presets."""
    found = PRESETS.get(name)
    if found is None:
        raise MappingRefused(
            {"preset": [f"one of {', '.join(sorted(PRESETS))}, not {name[:40]!r}"]}
        )
    return found


for _cls in (Address, Rule, Mapping):
    pin_class(_cls)
del _cls

__all__ = [
    "CLOUDWATCH",
    "DATADOG",
    "EVENTS_MAX",
    "EVENTS_V2",
    "GRAFANA",
    "PRESETS",
    "TIMESTAMP_FORMATS",
    "Mapping",
    "MappingIn",
    "MappingRefused",
    "PayloadRefused",
    "compile_mapping",
    "event_json",
    "map_events",
    "preset",
    "preview",
]
