"""Explaining a decision HyperPager made (plan D23, row F7).

Every decision is recorded with its trace (``decide.trace_json``): when, the
rule sets in force (scope, version, the stored version's row), the facts it
was decided on and what each field came to. :func:`explain_trace` reads one
back and decides again over THOSE rule sets — the versions in force then,
read from the frozen ledger, whatever was published since — with every step
shown (``rules.explain``).

* A stored version's text is its row's (``RuleVersion``, frozen: never
  changed); the service's settings are the rules the trace recorded; the
  built-in rules are this release's, and ``builtin_changed`` says when the
  decision was made under others.
* The facts are the trace's, and an event's custom details its row's (the
  row keeps them; retention may since have deleted it — ``details_missing``).
* ``consistent`` says whether deciding again comes to what was recorded: it
  does, unless the built-in rules or the details are not what they were.

:func:`explain_incident` explains an incident's whole path: the event that
opened or last triggered it, the incident, and each page.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime

from hyperdjango.database import Database
from hyperdjango.immortal import pin_class
from hyperdjango.types import JSONObject, JSONValue
from services.hyperpager.decide import detail_facts
from services.hyperpager.models.escalation_runs import Page
from services.hyperpager.models.events import PagerEvent
from services.hyperpager.models.incidents import Incident
from services.hyperpager.models.rules import RuleVersion
from services.hyperpager.rules import held
from services.hyperpager.rules.catalog import Scope
from services.hyperpager.rules.explain import (
    Explanation,
    Source,
    explain,
    explanation_json,
    redact_person,
)
from services.hyperpager.rules.model import Document, Stage
from services.hyperpager.rules.parse import RuleError, parse
from services.hyperpager.rules.semantics import Fact, facts_from_json


class TraceUnreadable(ValueError):
    """A recorded trace that is not one this code wrote (500: a bug)."""


@dataclass(frozen=True, slots=True)
class Explained:
    explanation: Explanation
    builtin_changed: bool
    details_missing: bool
    consistent: bool


def _str(trace: Mapping[str, JSONValue], key: str) -> str:
    found = trace.get(key)
    if not isinstance(found, str):
        raise TraceUnreadable(f"trace {key} is {found!r}")
    return found


def _int(entry: Mapping[str, JSONValue], key: str) -> int:
    found = entry.get(key)
    if not isinstance(found, int) or isinstance(found, bool):
        raise TraceUnreadable(f"trace {key} is {found!r}")
    return found


def _obj(trace: Mapping[str, JSONValue], key: str) -> dict[str, JSONValue]:
    found = trace.get(key)
    if not isinstance(found, dict):
        raise TraceUnreadable(f"trace {key} is {found!r}")
    return found


def _document(text: str | None) -> Document | None:
    if text is None:
        return None
    try:
        return parse(text)
    except RuleError:
        return None


EXPLAINED_PAGES_MAX = 100
"""The most pages one incident's explanation explains (oldest first);
``pages_truncated`` says when there were more."""


async def explain_trace(
    trace: Mapping[str, JSONValue],
    *,
    event: PagerEvent | None,
    db: Database,
    versions: dict[int, RuleVersion] | None = None,
) -> Explained:
    """The recorded decision ``trace``, made again with its rule sets and
    facts, every step shown (``event``: the one whose details it read)."""
    stage = Stage(_str(trace, "stage"))
    at = datetime.fromisoformat(_str(trace, "at"))
    entries = trace.get("versions")
    if not isinstance(entries, list):
        raise TraceUnreadable(f"trace versions is {entries!r}")
    # ``versions``: the stored versions already read for other traces of the
    # same explanation (an incident's pages share their rule sets).
    rows = versions if versions is not None else {}
    ids = [
        i
        for e in entries
        if isinstance(e, dict) and (i := _int(e, "row_id")) and i not in rows
    ]
    if ids:
        rows.update(
            {
                r.id: r
                for r in await RuleVersion.objects.using(db).filter(id__in=ids).all()
            }
        )
    settings = _str(trace, "settings")
    sources: list[Source] = []
    for entry in entries:
        if not isinstance(entry, dict):
            raise TraceUnreadable(f"trace version {entry!r}")
        scope = Scope(_str(entry, "scope"))
        row_id = _int(entry, "row_id")
        if scope is Scope.BUILTIN:
            text: str | None = held.BUILTIN_TEXT
        elif scope is Scope.SETTINGS:
            text = settings
        else:
            row = rows.get(row_id)
            text = None if row is None else row.text
        sources.append(
            Source(scope, _int(entry, "version"), row_id, text, _document(text))
        )
    facts: dict[str, Fact] = facts_from_json(_obj(trace, "facts"))
    recorded_event = trace.get("event_id")
    details_missing = False
    if event is not None and stage in (Stage.EVENT, Stage.INCIDENT):
        detail_facts(event.custom_details, facts)
    elif isinstance(recorded_event, int):
        details_missing = True
    found = explain(sources, stage, facts, at)
    decided = _obj(trace, "decided")
    recorded = {name: _obj(decided, name).get("value") for name in decided}
    again = explanation_json(found)["decided"]
    assert isinstance(again, dict)
    recomputed = {
        name: entry.get("value")
        for name, entry in again.items()
        if isinstance(entry, dict)
    }
    return Explained(
        found,
        builtin_changed=_str(trace, "builtin") != held.BUILTIN_DIGEST,
        details_missing=details_missing,
        consistent=recomputed == recorded,
    )


def explained_json(found: Explained) -> JSONObject:
    return {
        **explanation_json(found.explanation),
        "builtin_changed": found.builtin_changed,
        "details_missing": found.details_missing,
        "consistent": found.consistent,
    }


async def explain_incident(
    incident: Incident, db: Database, *, viewer_id: int | None = None
) -> JSONObject:
    """The incident's path explained: the event that opened or last triggered
    it (when one did), the incident, and each page, in order. A page's
    person's own rules are theirs to read: shown to ``viewer_id`` only on
    their own pages (``rules.explain.redact_person``)."""
    event_id = incident.decision.get("event_id")
    event = (
        await PagerEvent.objects.using(db).filter(id=event_id).first()
        if isinstance(event_id, int)
        else None
    )
    pages = (
        await Page.objects.using(db)
        .filter(incident_id=incident.id)
        .order_by("id")
        .limit(EXPLAINED_PAGES_MAX + 1)
        .all()
    )
    truncated = len(pages) > EXPLAINED_PAGES_MAX
    pages = pages[:EXPLAINED_PAGES_MAX]
    versions: dict[int, RuleVersion] = {}
    return {
        "incident_id": incident.id,
        "event": None
        if event is None or not event.decision
        else {
            "event_id": event.id,
            **explained_json(
                await explain_trace(
                    event.decision, event=event, db=db, versions=versions
                )
            ),
        },
        "incident": explained_json(
            await explain_trace(
                incident.decision, event=event, db=db, versions=versions
            )
        )
        if incident.decision
        else None,
        "pages": [
            {
                "page_id": page.id,
                "user_id": page.user_id,
                "step": page.step,
                "level": page.level,
                **_for(
                    viewer_id,
                    page.user_id,
                    explained_json(
                        await explain_trace(
                            page.decision, event=None, db=db, versions=versions
                        )
                    ),
                ),
            }
            for page in pages
            if page.decision
        ],
        "pages_truncated": truncated,
    }


def _for(viewer_id: int | None, person: int, found: JSONObject) -> JSONObject:
    if viewer_id != person:
        redact_person(found)
    return found


pin_class(Explained)

__all__ = [
    "Explained",
    "TraceUnreadable",
    "EXPLAINED_PAGES_MAX",
    "explain_incident",
    "explain_trace",
    "explained_json",
]
