"""Measuring alert grouping (plan row C12, research note R4 §1, §4.5).

A grouping is a clustering of alerts; it is scored against a TRUE clustering
(the incidents a person would call one) by B-cubed precision and recall
(Amigó et al. 2009 — the one common measure meeting all four formal
constraints): per alert, precision = the share of its predicted incident
that truly belongs with it, recall = the share of its true incident the
prediction put with it; averaged over alerts, exactly (``Fraction``).
Precision lost is a MISSED page (two problems in one incident — the second
pages nobody), recall lost an EXTRA page (noise). The reduction ratio
(1 − incidents / alerts) is reported beside them, never instead.

* :func:`replay` groups a corpus through :func:`grouping.choose` — the
  function the intake runs — oldest first, every incident open (no person
  resolves anything mid-corpus; a resolve only splits further, the same for
  every configuration);
* :func:`bcubed`, :func:`evaluate`;
* :func:`load_corpus` reads a labelled corpus, one JSON object per line:
  ``{"at", "incident", "summary", "source", "component", "group",
  "class", "severity", "labels": {}, "details": {}}`` — the fields the rules
  name an event's by;
* :func:`synthetic_corpus` GENERATES one from a stated model (below): no
  public labelled alert corpus exists (R4 §1), so the shipped one ranks the
  modes and catches regressions; it does not claim production accuracy;
* :func:`preview` replays a service's own recent alerts under a candidate
  setting and scores AGREEMENT with their incidents as they stand
  (agreement, not accuracy: today's grouping made them).

The synthetic model (seeded, deterministic): one service, ``hours`` long.
Problems start at exponential gaps (mean ``MEAN_GAP_MINUTES``) on a
component of a small topology (two clusters; databases and caches that APIs
and queues depend on); each lasts 5–90 minutes and raises 2–10 alerts at
uniform instants — 70 % on the failing component, the rest on a component
depending on it, each from that component's kind's templates (its
``class`` the template's name, numbers drawn fresh: ``disk 91% full`` then
``disk 93% full``). Unrelated one-off alerts arrive at exponential gaps
(mean ``NOISE_GAP_MINUTES``), each its own truth. Problems overlap — the
case a plain time window merges.
"""

import random
from collections import Counter
from collections.abc import Hashable, Iterable, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction

from hyperdjango.clock import utc_now
from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.native import fast_json_loads
from hyperdjango.types import JSONObject, JSONValue
from hyperdjango.validation.core import BaseModel
from hyperdjango.validation.core import Field as VField
from hyperdjango.validation.core.coercion import format_datetime
from hyperdjango.validation.core.validator import ValidationError, ValidationErrors
from services.hyperpager.decide import detail_facts
from services.hyperpager.grouping import (
    GROUPING_AGE_MAX,
    GroupingConfig,
    OpenIncident,
    choose,
    override,
    service_config,
    signature,
)
from services.hyperpager.models.catalog import (
    GROUPING_WINDOW_MAX_SECONDS,
    Grouping,
    PagerService,
)
from services.hyperpager.models.events import (
    DEDUP_KEY_MAX,
    ORIGIN_IDS_MAX,
    SHORT_TEXT_MAX,
    SUMMARY_MAX,
    Alert,
    GroupingCorrection,
    PagerEvent,
    Severity,
)
from services.hyperpager.rules.semantics import Fact

PREVIEW_ALERTS_MAX = 5000
"""The most alerts one preview replays (the newest)."""
PREVIEW_DAYS_MAX = 30
CORPUS_LINES_MAX = 100_000
LABELS_MAX = 256
MEAN_GAP_MINUTES = 40
NOISE_GAP_MINUTES = 25
PRUNE_EVERY = 64


class CorpusRefused(ValueError):
    """A corpus line that is not one, by line number."""


@dataclass(frozen=True, slots=True)
class CorpusAlert:
    """One alert of a labelled corpus: when, its true incident, what it
    states (facts by the rules' names), and a rule's grouping decision on
    it when one was made."""

    at: datetime
    truth: str
    facts: frozendict[str, Fact]
    mode: Grouping | None = None
    window_seconds: int | None = None
    corrected: bool = False
    """A person moved it (merge, move, split): its truth is a person's."""


@dataclass(frozen=True, slots=True)
class Score:
    """A grouping against a truth (exact fractions)."""

    alerts: int
    incidents: int
    truths: int
    precision: Fraction
    recall: Fraction

    @property
    def f1(self) -> Fraction:
        total = self.precision + self.recall
        return 2 * self.precision * self.recall / total if total else Fraction(0)

    @property
    def reduction(self) -> Fraction:
        """1 − incidents / alerts: the share of pages grouping saves."""
        return 1 - Fraction(self.incidents, self.alerts) if self.alerts else Fraction(0)


@dataclass(frozen=True, slots=True)
class Preview:
    """A candidate setting replayed over a service's recent alerts."""

    alerts: int
    actual_incidents: int
    corrected_alerts: int
    """Of ``alerts``, those a person moved — the share of the history that
    is a person's judgement, not the grouping's own output."""
    candidate: Score
    current: Score
    """The service's own setting replayed: how closely the replay
    reproduces what happened (people's resolves and rules that changed
    since make it differ)."""


for _cls in (CorpusAlert, Score, Preview):
    pin_class(_cls)


# ── Scoring ──────────────────────────────────────────────────────────────────


def bcubed(
    predicted: Sequence[Hashable], truth: Sequence[Hashable]
) -> tuple[Fraction, Fraction]:
    """B-cubed (precision, recall) of ``predicted`` against ``truth``, one
    label per item each (no items: perfect)."""
    if len(predicted) != len(truth):
        raise ValueError("one predicted and one true label per item")
    n = len(predicted)
    if n == 0:
        return Fraction(1), Fraction(1)
    pairs = Counter(zip(predicted, truth, strict=True))
    sizes, true_sizes = Counter(predicted), Counter(truth)
    precision = sum(
        (Fraction(k * k, sizes[c]) for (c, _), k in pairs.items()), Fraction(0)
    )
    recall = sum(
        (Fraction(k * k, true_sizes[t]) for (_, t), k in pairs.items()), Fraction(0)
    )
    return precision / n, recall / n


def score(predicted: Sequence[Hashable], truth: Sequence[Hashable]) -> Score:
    precision, recall = bcubed(predicted, truth)
    return Score(
        len(predicted), len(set(predicted)), len(set(truth)), precision, recall
    )


def score_json(found: Score) -> JSONObject:
    """A score as an answer reports it (fractions to 4 places)."""
    return {
        "alerts": found.alerts,
        "incidents": found.incidents,
        "true_incidents": found.truths,
        "precision": round(float(found.precision), 4),
        "recall": round(float(found.recall), 4),
        "f1": round(float(found.f1), 4),
        "reduction": round(float(found.reduction), 4),
    }


# ── Replay ───────────────────────────────────────────────────────────────────


def replay(alerts: Sequence[CorpusAlert], config: GroupingConfig) -> list[int]:
    """The incident (a number) each of ``alerts`` gets under ``config``
    (a rule's decision on an alert in its place), in the input's order."""
    order = sorted(range(len(alerts)), key=lambda i: (alerts[i].at, i))
    active: dict[int, OpenIncident] = {}
    count = 0
    out = [0] * len(alerts)
    for step, index in enumerate(order):
        alert = alerts[index]
        if step % PRUNE_EVERY == 0:
            # Past the oldest any window groups into: out for every setting.
            oldest = alert.at - GROUPING_AGE_MAX
            active = {k: i for k, i in active.items() if i.triggered_at >= oldest}
        effective = override(config, alert.mode, alert.window_seconds)
        sig = signature(alert.facts, effective)
        choice = choose(sig, effective, alert.at, list(active.values()))
        if choice.incident_id is None:
            out[index] = count
            active[count] = OpenIncident(count, sig.key, sig.tokens, alert.at, alert.at)
            count += 1
        else:
            out[index] = choice.incident_id
            active[choice.incident_id] = replace(
                active[choice.incident_id], grouped_at=alert.at
            )
    return out


def evaluate(alerts: Sequence[CorpusAlert], config: GroupingConfig) -> Score:
    """``config`` replayed over ``alerts``, scored against their truth."""
    return score(replay(alerts, config), [a.truth for a in alerts])


# ── Corpora ──────────────────────────────────────────────────────────────────


class CorpusLine(BaseModel):
    """One line of a labelled corpus: what :func:`event_line` writes."""

    at: datetime
    incident: str = VField(min_length=1, max_length=DEDUP_KEY_MAX)
    dedup_key: str = VField(default="", max_length=DEDUP_KEY_MAX)
    hops: int = VField(default=0, ge=0, le=ORIGIN_IDS_MAX)
    summary: str = VField(default="", max_length=SUMMARY_MAX)
    source: str = VField(default="", max_length=SHORT_TEXT_MAX)
    component: str = VField(default="", max_length=SHORT_TEXT_MAX)
    group: str = VField(default="", max_length=SHORT_TEXT_MAX)
    event_class: str = VField(default="", max_length=SHORT_TEXT_MAX, alias="class")
    severity: Severity | None = None
    labels: dict[str, str] = VField(default_factory=dict, max_length=LABELS_MAX)
    details: dict[str, JSONValue] = VField(default_factory=dict)
    grouping: Grouping | None = None
    grouping_window_seconds: int | None = VField(
        default=None, ge=0, le=GROUPING_WINDOW_MAX_SECONDS
    )
    corrected: bool = False


def _line_facts(line: CorpusLine) -> frozendict[str, Fact]:
    """The facts grouping reads (``event.*`` and ``labels.*``), as the
    intake states them (``grouping.facts_of``)."""
    facts: dict[str, Fact] = {"event.hops": Decimal(line.hops)}
    for name, value in (
        ("event.dedup_key", line.dedup_key),
        ("event.summary", line.summary),
        ("event.source", line.source),
        ("event.component", line.component),
        ("event.group", line.group),
        ("event.class", line.event_class),
    ):
        if value:
            facts[name] = value
    if line.severity is not None:
        facts["event.severity"] = line.severity.value
    for key, value in line.labels.items():
        facts[f"labels.{key}"] = value
    detail_facts(line.details, facts)
    return frozendict(facts)


def load_corpus(lines: Iterable[str]) -> list[CorpusAlert]:
    """A labelled corpus from JSON lines (blank lines skipped), refused by
    line number."""
    out: list[CorpusAlert] = []
    for number, text in enumerate(lines, start=1):
        if not text.strip():
            continue
        if len(out) >= CORPUS_LINES_MAX:
            raise CorpusRefused(f"a corpus is at most {CORPUS_LINES_MAX} alerts")
        try:
            document = fast_json_loads(text)
        except ValueError as exc:
            raise CorpusRefused(f"line {number}: not JSON ({exc})") from None
        if not isinstance(document, dict):
            raise CorpusRefused(f"line {number}: not a JSON object")
        try:
            line = CorpusLine.model_validate(document)
        except (ValidationError, ValidationErrors) as exc:
            raise CorpusRefused(f"line {number}: {str(exc)[:500]}") from None
        if line.at.tzinfo is None:
            raise CorpusRefused(f"line {number}: 'at' names no offset")
        out.append(alert_of(line))
    return out


def alert_of(line: CorpusLine) -> CorpusAlert:
    return CorpusAlert(
        line.at,
        line.incident,
        _line_facts(line),
        line.grouping,
        line.grouping_window_seconds,
        line.corrected,
    )


_CORPUS_COLUMNS = (
    "id",
    "received_at",
    "dedup_key",
    "origin",
    "summary",
    "source",
    "component",
    "group",
    "event_class",
    "stated_severity",
    "labels",
    "custom_details",
    "grouping",
    "grouping_window_seconds",
)
"""The columns of an event :func:`event_line` reads — the history loads no
other."""


def event_line(event: PagerEvent, incident_id: int, *, corrected: bool) -> JSONObject:
    """An alert as a corpus line, from the event that opened it — every field
    grouping can read, losslessly (``load_corpus`` reads it back)."""
    return {
        "at": format_datetime(event.received_at),
        "incident": str(incident_id),
        "dedup_key": event.dedup_key,
        "hops": len(event.origin),
        "summary": event.summary,
        "source": event.source,
        "component": event.component,
        "group": event.group,
        "class": event.event_class,
        "severity": None
        if event.stated_severity is None
        else event.stated_severity.value,
        "labels": dict(event.labels),
        "details": dict(event.custom_details),
        "grouping": None if event.grouping is None else event.grouping.value,
        "grouping_window_seconds": event.grouping_window_seconds,
        "corrected": corrected,
    }


@dataclass(frozen=True, slots=True)
class _Component:
    name: str
    kind: str
    cluster: str
    depends_on: tuple[str, ...]


_TOPOLOGY = (
    _Component("db-1", "db", "eu", ()),
    _Component("db-2", "db", "us", ()),
    _Component("cache-1", "cache", "eu", ()),
    _Component("cache-2", "cache", "us", ()),
    _Component("api-1", "api", "eu", ("db-1", "cache-1")),
    _Component("api-2", "api", "us", ("db-2", "cache-2")),
    _Component("queue-1", "queue", "eu", ("db-1",)),
    _Component("queue-2", "queue", "us", ("db-2",)),
)
_TEMPLATES: frozendict[str, tuple[tuple[str, str], ...]] = frozendict(
    {
        "db": (
            ("ReplicationLag", "replication lag {n}s on {c}"),
            ("DiskFull", "disk {n}% full on {c}"),
            ("SlowQueries", "slow queries on {c}: p99 {n}ms"),
            ("Connections", "connections {n}/500 on {c}"),
        ),
        "cache": (
            ("Evictions", "evictions {n}/s on {c}"),
            ("HitRate", "hit rate down to {n}% on {c}"),
            ("CacheMemory", "memory {n}% used on {c}"),
        ),
        "api": (
            ("ErrorRate", "5xx rate {n}% on {c} /checkout"),
            ("Latency", "p99 latency {n}ms on {c}"),
            ("HealthCheck", "health check failed on {c} after {n} tries"),
        ),
        "queue": (
            ("Backlog", "backlog of {n} messages on {c}"),
            ("ConsumerLag", "consumer lag {n}s on {c}"),
        ),
    }
)


def _alert(
    rng: random.Random, component: _Component, at: datetime, truth: str
) -> CorpusAlert:
    name, template = rng.choice(_TEMPLATES[component.kind])
    summary = template.format(n=rng.randint(2, 999), c=component.name)
    facts: dict[str, Fact] = {
        "event.summary": summary,
        "event.source": f"{component.name}.internal",
        "event.component": component.name,
        "event.class": name,
        "event.severity": rng.choice(("critical", "error", "warning")),
        "labels.cluster": component.cluster,
    }
    return CorpusAlert(at, truth, frozendict(facts))


def synthetic_corpus(seed: int = 7, hours: int = 24) -> list[CorpusAlert]:
    """A labelled corpus from the stated model (module docstring)."""
    rng = random.Random(seed)
    start = datetime(2026, 1, 5, tzinfo=UTC)
    end = start + timedelta(hours=hours)
    by_name = {c.name: c for c in _TOPOLOGY}
    dependents = {
        c.name: tuple(d for d in _TOPOLOGY if c.name in d.depends_on) for c in _TOPOLOGY
    }
    out: list[CorpusAlert] = []
    at, problem = start, 0
    while True:
        at += timedelta(minutes=rng.expovariate(1 / MEAN_GAP_MINUTES))
        if at >= end:
            break
        problem += 1
        root = rng.choice(_TOPOLOGY)
        span = timedelta(minutes=rng.uniform(5, 90))
        for _ in range(rng.randint(2, 10)):
            where = root
            if dependents[root.name] and rng.random() >= 0.7:
                where = rng.choice(dependents[root.name])
            when = at + span * rng.random()
            out.append(_alert(rng, by_name[where.name], when, f"p{problem}"))
    at, noise = start, 0
    while True:
        at += timedelta(minutes=rng.expovariate(1 / NOISE_GAP_MINUTES))
        if at >= end:
            break
        noise += 1
        out.append(_alert(rng, rng.choice(_TOPOLOGY), at, f"n{noise}"))
    return sorted(out, key=lambda a: (a.at, a.truth))


# ── A service's own history ──────────────────────────────────────────────────


@dataclass(frozen=True, slots=True)
class History:
    """A service's recent alerts as corpus lines, and its setting."""

    current: GroupingConfig
    lines: tuple[JSONObject, ...]


async def history(
    service_id: int, *, days: int = 7, at: datetime | None = None, db: Database
) -> History | None:
    """The service's alerts of the last ``days`` that got an incident (the
    newest ``PREVIEW_ALERTS_MAX``), each as the line of the event that opened
    it, its truth the incident it is in now and whether a person moved it;
    None: no such service in the organization."""
    service = await PagerService.objects.using(db).filter(id=service_id).first()
    if service is None:
        return None
    now = at if at is not None else utc_now()
    since = now - timedelta(days=min(max(days, 1), PREVIEW_DAYS_MAX))
    alerts = (
        await Alert.objects.using(db)
        .filter(service_id=service_id, valid_from__gte=since, incident_id__isnull=False)
        .order_by("-valid_from", "-id")
        .only("id", "opened_by_event_id", "incident_id")
        .limit(PREVIEW_ALERTS_MAX)
        .all()
    )
    ids = sorted({a.opened_by_event_id for a in alerts})
    openers = (
        {
            e.id: e
            for e in await PagerEvent.objects.using(db)
            .filter(id__in=ids)
            .only(*_CORPUS_COLUMNS)
            .all()
        }
        if ids
        else {}
    )
    moved = (
        {
            c.alert_id
            for c in await GroupingCorrection.objects.using(db)
            .filter(alert_id__in=[a.id for a in alerts])
            .all()
        }
        if alerts
        else set()
    )
    lines = tuple(
        event_line(opener, alert.incident_id, corrected=alert.id in moved)
        for alert in reversed(alerts)
        if alert.incident_id is not None
        and (opener := openers.get(alert.opened_by_event_id)) is not None
    )
    return History(service_config(service), lines)


async def preview(
    service_id: int,
    candidate: GroupingConfig,
    *,
    days: int = 7,
    at: datetime | None = None,
    db: Database,
) -> Preview | None:
    """``candidate`` replayed over the service's :func:`history`, scored for
    agreement with the incidents its alerts are in — beside the setting in
    force replayed the same way; None: no such service."""
    found = await history(service_id, days=days, at=at, db=db)
    if found is None:
        return None
    corpus = [alert_of(CorpusLine.model_validate(line)) for line in found.lines]
    truth = [a.truth for a in corpus]
    return Preview(
        len(corpus),
        len(set(truth)),
        sum(1 for a in corpus if a.corrected),
        score(replay(corpus, candidate), truth),
        score(replay(corpus, found.current), truth),
    )


def preview_json(found: Preview) -> JSONObject:
    return {
        "alerts": found.alerts,
        "actual_incidents": found.actual_incidents,
        "corrected_alerts": found.corrected_alerts,
        "candidate": score_json(found.candidate),
        "current": score_json(found.current),
    }


__all__ = [
    "PREVIEW_ALERTS_MAX",
    "CorpusAlert",
    "CorpusLine",
    "History",
    "CorpusRefused",
    "Preview",
    "Score",
    "bcubed",
    "alert_of",
    "evaluate",
    "event_line",
    "history",
    "load_corpus",
    "preview",
    "preview_json",
    "replay",
    "score",
    "score_json",
    "synthetic_corpus",
]
